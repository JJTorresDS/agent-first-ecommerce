"""Mercado Pago's released-money report into Cashflow.

An import asks Mercado Pago for the report of everything released into the account between the last import
and now (POST /v1/account/release_report), waits for it (task status), downloads the CSV and turns each
release row into CashflowMovements. A sale is split: the gross as income, then Mercado Libre's or Mercado
Pago's fee, the financing cost, shipping and taxes as costs, and whatever is left to match what was
credited as an adjustment, so the movements of a row always add up to what it did to the balance.
Refunds, shipping charges, withholdings, reserves and withdrawals are one movement each; withdrawals and
reserves are transfers (money between your own accounts), so they can be told apart from income and cost.

Every movement has source_file_id "mp:…" from the row's own values: importing the same report again
changes nothing. Runs in the worker only; pages never call Mercado Pago.
"""

import csv
import hashlib
import io
import logging
import time
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from tasks.models import CashflowMovement

from . import client
from .client import MercadoPagoError, describe_failure
from .models import MercadoPagoAccount, MercadoPagoImport

logger = logging.getLogger(__name__)

FIRST_IMPORT_DAYS = 30
POLL_SECONDS = 90
POLL_EVERY = 5
UPLOADER = "mercadopago@vimple.app"
COUNTERPARTY = "Mercado Pago"

# The report settings Vimple creates when the account has none. An account that already has its own
# (an accountant's emails, SFTP…) is never changed: its report just needs the REQUIRED columns.
COLUMNS = [
    "DATE", "SOURCE_ID", "EXTERNAL_REFERENCE", "RECORD_TYPE", "DESCRIPTION", "NET_CREDIT_AMOUNT",
    "NET_DEBIT_AMOUNT", "GROSS_AMOUNT", "MP_FEE_AMOUNT", "FINANCING_FEE_AMOUNT", "SHIPPING_FEE_AMOUNT",
    "TAXES_AMOUNT", "CURRENCY", "ORDER_ID", "PACK_ID", "PAYMENT_METHOD",
]
REQUIRED = ("DATE", "SOURCE_ID", "RECORD_TYPE", "DESCRIPTION", "NET_CREDIT_AMOUNT", "NET_DEBIT_AMOUNT")
CONFIG = {
    "file_name_prefix": "vimple-release",
    "columns": [{"key": name} for name in COLUMNS],
    # Required by Mercado Pago; nothing is generated on a schedule unless automatic generation is turned on.
    "frequency": {"hour": 0, "type": "monthly", "value": 1},
    "display_timezone": "GMT-03",
    "report_translation": "en",
    "separator": ",",
    # Mercado Pago refuses the settings without these ("Invalid execute_after_withdrawal"): send every switch.
    "include_withdrawal_at_end": False,
    "check_available_balance": False,
    "compensate_detail": False,
    "execute_after_withdrawal": False,
    "scheduled": False,
}

# Cashflow's categories: profit (income), cost, transfer (between your own accounts).
PROFIT, COST, TRANSFER = "profit", "cost", "transfer"
SALES = (PROFIT, "Ventas Mercado Libre / Mercado Pago")
FEES = (COST, "Comisiones Mercado Libre / Mercado Pago")
FINANCING = (COST, "Costo de cuotas sin interés")
SHIPPING = (COST, "Envíos")
TAXES = (COST, "Impuestos y retenciones")
ADJUSTMENTS = (COST, "Otros ajustes Mercado Pago")
REFUNDS = (PROFIT, "Devoluciones y contracargos")
PAYOUTS = (TRANSFER, "Retiro a cuenta bancaria")
RESERVES = (TRANSFER, "Dinero retenido por Mercado Pago")
LOANS = (TRANSFER, "Préstamo Mercado Pago")
INVESTMENT = (PROFIT, "Rendimientos Mercado Pago")
OTHER = ("other", "Otros movimientos Mercado Pago")


class ImportProblem(Exception):
    """Something the user has to fix (shown as is)."""


def category_of(description):
    """The (category, sub_category) of a release row that isn't a sale."""
    description = (description or "").strip().lower()
    if description in {"refund", "chargeback", "dispute", "mediation", "mediation_cancel"}:
        return REFUNDS
    if description.startswith("shipping"):
        return SHIPPING
    if description.startswith("tax"):
        return TAXES
    if description == "payout":
        return PAYOUTS
    if description.startswith("reserve_for") or description == "restriction":
        return RESERVES
    if description.startswith("fee"):
        return FEES
    if description == "credit_payment":
        return LOANS
    if description.startswith("asset_management"):
        return INVESTMENT
    return OTHER


def _amount(value):
    text = (value or "").strip()
    if not text:
        return Decimal("0")
    if "," in text and "." not in text:
        text = text.replace(",", ".")
    try:
        return Decimal(text)
    except InvalidOperation:
        return Decimal("0")


def _date(value):
    text = (value or "").strip()
    moment = parse_datetime(text.replace(" ", "T")) if text else None
    if moment is not None:
        return moment.date()
    from datetime import date

    return date.fromisoformat(text[:10])


def read_rows(text):
    """The CSV's rows as dicts with upper-case keys. Raises ImportProblem when a needed column is missing."""
    first = text.split("\n", 1)[0]
    separator = ";" if first.count(";") > first.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=separator)
    header = {(name or "").strip().upper() for name in reader.fieldnames or []}
    missing = [name for name in REQUIRED if name not in header]
    if missing:
        raise ImportProblem(
            "Mercado Pago's report settings for this account leave out "
            + ", ".join(missing)
            + " (or name the columns in another language). Add them in Mercado Pago → Reports → Released money"
            " settings, with the columns in English, then import again."
        )
    return [{(key or "").strip().upper(): (value or "").strip() for key, value in row.items()} for row in reader]


def movements_for(row):
    """The movements of one report row: [(part, (category, sub_category), amount, note)]. Empty for non-release rows."""
    if row.get("RECORD_TYPE", "").lower() != "release":
        return []
    description = row.get("DESCRIPTION", "").strip().lower()
    net = _amount(row.get("NET_CREDIT_AMOUNT")) - _amount(row.get("NET_DEBIT_AMOUNT"))
    gross = _amount(row.get("GROSS_AMOUNT"))
    if description != "payment" or gross <= 0:
        return [("net", category_of(description) if description != "payment" else SALES, net, description)] if net else []
    parts = [("gross", SALES, gross, "venta")]
    for part, column, kind in (
        ("fee", "MP_FEE_AMOUNT", FEES),
        ("financing", "FINANCING_FEE_AMOUNT", FINANCING),
        ("shipping", "SHIPPING_FEE_AMOUNT", SHIPPING),
        ("taxes", "TAXES_AMOUNT", TAXES),
    ):
        value = abs(_amount(row.get(column)))
        if value:
            parts.append((part, kind, -value, part))
    rest = net - sum(amount for _part, _kind, amount, _note in parts)
    if rest:
        parts.append(("adjustment", ADJUSTMENTS, rest, "ajuste"))
    return parts


def _row_key(row):
    values = "|".join(
        row.get(name, "")
        for name in ("DATE", "SOURCE_ID", "RECORD_TYPE", "DESCRIPTION", "NET_CREDIT_AMOUNT", "NET_DEBIT_AMOUNT", "GROSS_AMOUNT")
    )
    return hashlib.sha1(values.encode()).hexdigest()[:24]


def _note(row, note):
    bits = [f"Mercado Pago · {note}"]
    if row.get("SOURCE_ID"):
        bits.append(f"operación {row['SOURCE_ID']}")
    if row.get("ORDER_ID"):
        bits.append(f"orden {row['ORDER_ID']}")
    if row.get("PACK_ID"):
        bits.append(f"pack {row['PACK_ID']}")
    if row.get("PAYMENT_METHOD"):
        bits.append(row["PAYMENT_METHOD"])
    return " · ".join(bits)


def store_rows(organization, rows, uploader=""):
    """Write the rows' movements into this organization's Cashflow. Returns how many were new."""
    seen = {}
    pending = []
    for row in rows:
        key = _row_key(row)
        # Two identical rows in one report (two equal partial refunds) stay two.
        seen[key] = seen.get(key, 0) + 1
        for part, (category, sub_category), amount, note in movements_for(row):
            pending.append(
                CashflowMovement(
                    organization=organization,
                    uploader_email=uploader or UPLOADER,
                    transaction_date=_date(row.get("DATE")),
                    category=category,
                    sub_category=sub_category,
                    amount=amount,
                    currency=(row.get("CURRENCY") or "ARS")[:8],
                    counterparty_name=COUNTERPARTY,
                    description=_note(row, note),
                    source_file_id=f"mp:{key}:{seen[key]}:{part}",
                    receipt_id=row.get("SOURCE_ID", "")[:128],
                    white=True,
                )
            )
    keys = [movement.source_file_id for movement in pending]
    known = set(
        CashflowMovement.objects.filter(organization=organization, source_file_id__in=keys).values_list(
            "source_file_id", flat=True
        )
    )
    new = [movement for movement in pending if movement.source_file_id not in known]
    CashflowMovement.objects.bulk_create(new, ignore_conflicts=True)
    return len(new)


def _ensure_config(token):
    if client.report_config(token) is None:
        try:
            client.create_report_config(token, CONFIG)
        except MercadoPagoError as error:
            if error.status == 409:  # Created meanwhile: fine.
                return
            if error.status == 400:
                raise ImportProblem(f"Mercado Pago refused Vimple's report settings: {error.message}.") from None
            raise


def _wait(token, task_id):
    """The report's file name once Mercado Pago has it, None while it's still preparing it."""
    waited = 0
    while True:
        task = client.report_task(token, task_id)
        status = str(task.get("status") or "").lower()
        if status == "processed" and task.get("file_name"):
            return task["file_name"]
        if status in {"failed", "deleted"}:
            raise ImportProblem("Mercado Pago couldn't prepare the report. Import again.")
        if waited >= POLL_SECONDS:
            return None
        time.sleep(POLL_EVERY)
        waited += POLL_EVERY


def run_import(organization):
    """One import for this organization, in the worker. Leaves the record ok, waiting or failed."""
    record, _ = MercadoPagoImport.objects.get_or_create(organization=organization)
    account = MercadoPagoAccount.objects.filter(organization=organization).first()
    if account is None:
        _finish(record, MercadoPagoImport.State.FAILED, "Mercado Pago isn't connected.")
        return record
    record.state = MercadoPagoImport.State.RUNNING
    record.error = ""
    record.save(update_fields=["state", "error", "updated_at"])
    try:
        token = account.fresh_access_token()
        if record.task_id is None:
            end = timezone.now().replace(second=0, microsecond=0)
            begin = record.synced_until or end - timedelta(days=FIRST_IMPORT_DAYS)
            if begin >= end:
                _finish(record, MercadoPagoImport.State.OK)
                return record
            _ensure_config(token)
            task = client.create_report(token, begin, end)
            record.task_id = int(task["id"])
            record.range_begin, record.range_end = begin, end
            record.save(update_fields=["task_id", "range_begin", "range_end", "updated_at"])
        file_name = _wait(token, record.task_id)
        if file_name is None:
            _finish(record, MercadoPagoImport.State.WAITING)
            return record
        rows = read_rows(client.download_report(token, file_name))
        with transaction.atomic():
            created = store_rows(organization, rows, account.connected_by)
            record.synced_until = record.range_end
            record.task_id = None
            record.rows = len(rows)
            record.created = created
            _finish(record, MercadoPagoImport.State.OK)
        logger.info("Mercado Pago import for %s: %s rows, %s new movements", organization.pk, len(rows), created)
    except ImportProblem as problem:
        record.task_id = None
        _finish(record, MercadoPagoImport.State.FAILED, str(problem))
    except Exception as error:
        logger.warning("Mercado Pago import for %s failed: %s", organization.pk, describe_failure(error))
        reason = error.message if isinstance(error, MercadoPagoError) else "Mercado Pago couldn't be reached. Try again."
        if isinstance(error, MercadoPagoError) and error.status in {401, 403}:
            reason = "Mercado Pago refused the connection. Connect it again."
        _finish(record, MercadoPagoImport.State.FAILED, reason)
    return record


def _finish(record, state, error=""):
    record.state = state
    record.error = error
    if state != MercadoPagoImport.State.WAITING:
        record.finished_at = timezone.now()
    record.save()


def dispatch_import(organization, start=None):
    """Queue an import (drafts' worker, PAYMENTS_QUEUE). start sets where the first one begins."""
    import json
    import threading

    from meli import jobs

    record, _ = MercadoPagoImport.objects.get_or_create(organization=organization)
    if record.busy():
        return record
    if start is not None and record.synced_until is None and record.task_id is None:
        record.synced_until = start
    record.state = MercadoPagoImport.State.QUEUED
    record.error = ""
    record.save()
    if jobs._under_test():
        run_import(organization)
    elif jobs.postsale_queue_enabled():
        try:
            jobs._client().lpush(jobs.PAYMENTS_QUEUE, json.dumps({"organization_id": str(organization.pk)}))
        except Exception as error:
            logger.warning("Could not queue the Mercado Pago import: %s", describe_failure(error))
            _finish(record, MercadoPagoImport.State.FAILED, "The import could not be queued. Try again.")
    else:
        threading.Thread(target=run_payload, args=(json.dumps({"organization_id": str(organization.pk)}),), daemon=True).start()
    record.refresh_from_db()
    return record


def run_payload(payload):
    """The worker's handler for PAYMENTS_QUEUE."""
    import json

    from django.db import close_old_connections

    from accounts.models import Organization

    close_old_connections()
    try:
        organization_id = json.loads(payload).get("organization_id")
        organization = Organization.objects.filter(pk=organization_id).first()
        if organization is not None:
            run_import(organization)
    except Exception:
        logger.exception("Mercado Pago import job failed")
    finally:
        close_old_connections()
