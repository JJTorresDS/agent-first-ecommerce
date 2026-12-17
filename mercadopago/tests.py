from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import AppAccess, Membership, Organization
from catalog.test_views import member
from meli.tokens import decrypt_secret, encrypt_secret
from tasks.models import CashflowMovement

from . import imports
from .client import MercadoPagoError
from .imports import ImportProblem, movements_for, read_rows, run_import, store_rows
from .models import MercadoPagoAccount, MercadoPagoImport

HEADER = (
    "DATE,SOURCE_ID,EXTERNAL_REFERENCE,RECORD_TYPE,DESCRIPTION,NET_CREDIT_AMOUNT,NET_DEBIT_AMOUNT,GROSS_AMOUNT,"
    "MP_FEE_AMOUNT,FINANCING_FEE_AMOUNT,SHIPPING_FEE_AMOUNT,TAXES_AMOUNT,CURRENCY,ORDER_ID,PACK_ID,PAYMENT_METHOD"
)
REPORT = "\n".join([
    HEADER,
    "2026-12-01T00:00:00.000-03:00,,,initial_available_balance,,5000.00,0.00,,,,,,ARS,,,",
    "2026-12-02T10:15:00.000-03:00,111,2000001,release,payment,640.00,0.00,1000.00,-130.00,0.00,-200.00,-30.00,ARS,2000001,,visa",
    "2026-12-03T09:00:00.000-03:00,222,2000002,release,refund,0.00,250.00,,,,,,ARS,2000002,,",
    "2026-12-04T12:00:00.000-03:00,333,,release,payout,0.00,4000.00,,,,,,ARS,,,",
    "2026-12-05T12:00:00.000-03:00,444,,release,tax_withholding_collector,0.00,12.50,,,,,,ARS,,,",
    "2026-12-05T23:59:00.000-03:00,,,total,,1390.00,0.00,,,,,,ARS,,,",
])


def account(organization, user_id="900"):
    return MercadoPagoAccount.objects.create(
        organization=organization,
        mp_user_id=user_id,
        access_token=encrypt_secret("mp-access"),
        refresh_token=encrypt_secret("mp-refresh"),
        expires_at=timezone.now() + timedelta(days=100),
        connected_by="ada@example.com",
    )


class SplitTests(TestCase):
    def rows(self):
        return read_rows(REPORT)

    def test_a_sale_is_split_and_adds_up_to_what_was_credited(self):
        sale = self.rows()[1]
        parts = movements_for(sale)
        self.assertEqual(
            [(part, kind[0], amount) for part, kind, amount, _note in parts],
            [("gross", "profit", Decimal("1000.00")), ("fee", "cost", Decimal("-130.00")),
             ("shipping", "cost", Decimal("-200.00")), ("taxes", "cost", Decimal("-30.00"))],
        )
        self.assertEqual(sum(amount for _p, _k, amount, _n in parts), Decimal("640.00"))

    def test_what_the_columns_dont_explain_is_an_adjustment(self):
        sale = dict(self.rows()[1], NET_CREDIT_AMOUNT="600.00")
        parts = movements_for(sale)
        self.assertEqual(parts[-1][0], "adjustment")
        self.assertEqual(parts[-1][2], Decimal("-40.00"))
        self.assertEqual(sum(amount for _p, _k, amount, _n in parts), Decimal("600.00"))

    def test_other_rows_are_one_movement_and_balances_are_left_out(self):
        rows = self.rows()
        self.assertEqual(movements_for(rows[0]), [])
        self.assertEqual(movements_for(rows[-1]), [])
        refund, payout, tax = (movements_for(row)[0] for row in rows[2:5])
        self.assertEqual((refund[1], refund[2]), (imports.REFUNDS, Decimal("-250.00")))
        self.assertEqual((payout[1][0], payout[2]), ("transfer", Decimal("-4000.00")))
        self.assertEqual((tax[1], tax[2]), (imports.TAXES, Decimal("-12.50")))

    def test_a_report_without_the_needed_columns_says_which(self):
        with self.assertRaisesMessage(ImportProblem, "NET_CREDIT_AMOUNT, NET_DEBIT_AMOUNT"):
            read_rows("DATE;SOURCE_ID;RECORD_TYPE;DESCRIPTION\n2026-12-02;1;release;payment")

    def test_a_semicolon_report_reads_the_same(self):
        rows = read_rows(REPORT.replace(",", ";"))
        self.assertEqual(movements_for(rows[1])[0][2], Decimal("1000.00"))

    def test_storing_twice_adds_nothing_and_stays_in_the_organization(self):
        organization = Organization.objects.create(name="Seller")
        other = Organization.objects.create(name="Other")
        self.assertEqual(store_rows(organization, self.rows()), 7)
        self.assertEqual(store_rows(organization, self.rows()), 0)
        self.assertEqual(CashflowMovement.objects.filter(organization=organization).count(), 7)
        self.assertFalse(CashflowMovement.objects.filter(organization=other).exists())
        total = sum(CashflowMovement.objects.filter(organization=organization).values_list("amount", flat=True))
        self.assertEqual(total, Decimal("640.00") - 250 - 4000 - Decimal("12.50"))
        sale = CashflowMovement.objects.get(organization=organization, source_file_id__endswith=":gross")
        self.assertEqual((sale.transaction_date.isoformat(), sale.receipt_id, sale.currency), ("2026-12-02", "111", "ARS"))
        self.assertIn("orden 2000001", sale.description)


@patch("mercadopago.imports.time.sleep", lambda seconds: None)
class ImportTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Seller")
        self.account = account(self.organization)

    def run_with(self, *, config=None, task=None, report=REPORT, create=None):
        task = task or {"id": 77, "status": "processed", "file_name": "vimple-release-1.csv"}
        with patch("mercadopago.client.report_config", return_value=config) as get_config, patch(
            "mercadopago.client.create_report_config"
        ) as make_config, patch(
            "mercadopago.client.create_report", side_effect=create, return_value={"id": 77, "status": "pending"}
        ) as make_report, patch("mercadopago.client.report_task", return_value=task), patch(
            "mercadopago.client.download_report", return_value=report
        ) as download:
            record = run_import(self.organization)
        return record, get_config, make_config, make_report, download

    def test_an_import_creates_the_report_settings_once_and_imports(self):
        record, _get, make_config, make_report, download = self.run_with()
        self.assertEqual(record.state, MercadoPagoImport.State.OK)
        make_config.assert_called_once()
        self.assertEqual(make_config.call_args.args[0], "mp-access")
        self.assertEqual(make_config.call_args.args[1]["report_translation"], "en")
        # Mercado Pago refuses settings without the switches ("Invalid execute_after_withdrawal").
        self.assertIs(make_config.call_args.args[1]["execute_after_withdrawal"], False)
        self.assertIs(make_config.call_args.args[1]["include_withdrawal_at_end"], False)
        begin, end = make_report.call_args.args[1:]
        self.assertAlmostEqual((end - begin).days, imports.FIRST_IMPORT_DAYS, delta=1)
        download.assert_called_once_with("mp-access", "vimple-release-1.csv")
        self.assertEqual((record.rows, record.created, record.synced_until, record.task_id), (6, 7, end, None))
        self.assertEqual(CashflowMovement.objects.filter(organization=self.organization).count(), 7)
        self.assertEqual(CashflowMovement.objects.filter(organization=self.organization).first().uploader_email, "ada@example.com")
        # Within the same minute there's nothing to ask for.
        record, _get, _make_config, make_report, _download = self.run_with()
        make_report.assert_not_called()
        self.assertEqual(record.state, MercadoPagoImport.State.OK)
        # The next one starts where this one ended and adds nothing new from the same rows.
        earlier = end - timedelta(hours=1)
        MercadoPagoImport.objects.filter(organization=self.organization).update(synced_until=earlier)
        record, _get, make_config, make_report, _download = self.run_with(config={"columns": []})
        make_config.assert_not_called()
        self.assertEqual(make_report.call_args.args[1], earlier)
        self.assertEqual(record.created, 0)

    def test_a_report_still_being_prepared_waits_and_is_picked_up_next_time(self):
        with patch.object(imports, "POLL_SECONDS", 0):
            record, *_ = self.run_with(task={"id": 77, "status": "processing", "file_name": None})
        self.assertEqual((record.state, record.task_id), (MercadoPagoImport.State.WAITING, 77))
        self.assertIsNone(record.synced_until)
        record, _get, _make_config, make_report, _download = self.run_with()
        make_report.assert_not_called()
        self.assertEqual((record.state, record.created), (MercadoPagoImport.State.OK, 7))

    def test_a_refusal_shows_mercado_pagos_reason_and_a_problem_its_text(self):
        record, *_ = self.run_with(create=MercadoPagoError("invalid_begin_date", 400))
        self.assertEqual((record.state, record.error), (MercadoPagoImport.State.FAILED, "invalid_begin_date"))
        record, *_ = self.run_with(create=MercadoPagoError("Invalid token", 401))
        self.assertEqual(record.error, "Mercado Pago refused the connection. Connect it again.")
        with patch("mercadopago.client.create_report_config", side_effect=MercadoPagoError("Invalid columns", 400)), patch(
            "mercadopago.client.report_config", return_value=None
        ), patch("mercadopago.client.create_report") as make_report:
            record = run_import(self.organization)
        make_report.assert_not_called()
        self.assertEqual(record.error, "Mercado Pago refused Vimple's report settings: Invalid columns.")
        record, *_ = self.run_with(report="DATE,SOURCE_ID\n")
        self.assertIn("leave out RECORD_TYPE", record.error)
        self.assertIsNone(record.task_id)
        self.assertFalse(CashflowMovement.objects.exists())

    def test_without_a_connection_nothing_is_called(self):
        self.account.delete()
        record, get_config, *_ = self.run_with()
        get_config.assert_not_called()
        self.assertEqual(record.error, "Mercado Pago isn't connected.")

    def test_an_expiring_token_is_refreshed_for_every_organization_with_the_account(self):
        other = Organization.objects.create(name="Other")
        sibling = account(other)
        MercadoPagoAccount.objects.update(expires_at=timezone.now() + timedelta(hours=2))
        self.account.refresh_from_db()
        with patch(
            "mercadopago.client.refresh_access_token",
            return_value={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 15552000, "user_id": 900},
        ) as refresh:
            self.assertEqual(self.account.fresh_access_token(), "new-access")
        refresh.assert_called_once_with("mp-refresh")
        sibling.refresh_from_db()
        self.assertEqual(decrypt_secret(sibling.refresh_token), "new-refresh")


@override_settings(MERCADOPAGO_CLIENT_ID="app-1", MERCADOPAGO_CLIENT_SECRET="secret-1")
class PageTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Seller")
        self.user = member(self.organization, apps=(AppAccess.App.CASHFLOW,))
        self.client.force_login(self.user)

    def test_connect_sends_the_seller_to_mercado_pago_and_the_callback_stores_encrypted_tokens(self):
        page = self.client.get("/mercadopago/")
        self.assertContains(page, "Connect Mercado Pago")
        start = self.client.get("/mercadopago/connect/")
        self.assertTrue(start["Location"].startswith("https://auth.mercadopago.com/authorization?client_id=app-1"))
        self.assertIn("platform_id=mp", start["Location"])
        state = start["Location"].split("state=")[1].split("&")[0]
        from urllib.parse import unquote

        token = {"access_token": "APP_USR-x", "refresh_token": "TG-y", "expires_in": 15552000, "user_id": 900}
        with patch("mercadopago.views.exchange_code", return_value=token) as exchange:
            done = self.client.get("/mercadopago/callback/", {"code": "TG-code", "state": unquote(state)})
        self.assertRedirects(done, "/mercadopago/")
        self.assertEqual(exchange.call_args.args[1], "http://testserver/mercadopago/callback/")
        saved = MercadoPagoAccount.objects.get(organization=self.organization)
        self.assertNotIn("APP_USR", saved.access_token)
        self.assertEqual((decrypt_secret(saved.access_token), saved.connected_by), ("APP_USR-x", "ada@example.com"))
        page = self.client.get("/mercadopago/")
        self.assertContains(page, "Import now")
        self.assertNotContains(page, "APP_USR")

    def test_a_state_from_another_organization_is_refused(self):
        from django.core import signing

        other = Organization.objects.create(name="Other")
        state = signing.dumps({"organization": str(other.pk)}, salt="mercadopago-connect")
        response = self.client.get("/mercadopago/callback/", {"code": "x", "state": state})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(MercadoPagoAccount.objects.exists())

    def test_import_starts_from_the_chosen_day_and_shows_only_this_organizations_account(self):
        account(self.organization)
        other = Organization.objects.create(name="Other")
        account(other, user_id="555")
        MercadoPagoImport.objects.create(organization=other, state="failed", error="Theirs")
        page = self.client.get("/mercadopago/")
        self.assertContains(page, "900")
        self.assertNotContains(page, "555")
        self.assertNotContains(page, "Theirs")
        with patch("mercadopago.imports.run_import") as run:
            response = self.client.post("/mercadopago/import/", {"start": "2026-11-01"})
        self.assertRedirects(response, "/mercadopago/")
        run.assert_called_once_with(self.organization)
        record = MercadoPagoImport.objects.get(organization=self.organization)
        self.assertEqual(timezone.localtime(record.synced_until).date().isoformat(), "2026-11-01")
        self.assertEqual(MercadoPagoImport.objects.get(organization=other).error, "Theirs")

    def test_only_owners_and_admins_connect_or_import(self):
        account(self.organization)
        contributor = member(self.organization, role=Membership.Role.CONTRIBUTOR, apps=(AppAccess.App.CASHFLOW,), username="bea")
        self.client.force_login(contributor)
        page = self.client.get("/mercadopago/")
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "Import now")
        self.assertEqual(self.client.post("/mercadopago/import/").status_code, 403)
        self.assertEqual(self.client.post("/mercadopago/disconnect/").status_code, 403)
        self.assertEqual(self.client.get("/mercadopago/connect/").status_code, 403)
        self.assertTrue(MercadoPagoAccount.objects.filter(organization=self.organization).exists())

    def test_without_cashflow_the_page_is_closed(self):
        stranger = member(self.organization, apps=(), username="cleo")
        self.client.force_login(stranger)
        self.assertEqual(self.client.get("/mercadopago/").status_code, 403)

    def test_the_card_polls_while_an_import_runs(self):
        account(self.organization)
        MercadoPagoImport.objects.create(organization=self.organization, state="running")
        page = self.client.get("/mercadopago/")
        self.assertContains(page, "?poll=import")
        poll = self.client.get("/mercadopago/?poll=import", HTTP_HX_REQUEST="true")
        self.assertEqual(poll.status_code, 204)
        MercadoPagoImport.objects.filter(organization=self.organization).update(state="ok", created=3, rows=2, finished_at=timezone.now())
        poll = self.client.get("/mercadopago/?poll=import", HTTP_HX_REQUEST="true")
        self.assertContains(poll, "3 new movements")


class TokenApiTests(TestCase):
    URL = "/api/mercadopago/token"

    def setUp(self):
        from accounts.models import OrganizationApiKey

        self.organization = Organization.objects.create(name="Seller")
        self.owner = member(self.organization, apps=(AppAccess.App.CASHFLOW,))
        self.account = account(self.organization)
        self.raw = OrganizationApiKey.generate(self.organization, self.owner)

    def get(self, organization=None, key=None):
        return self.client.get(
            self.URL, {"organization": str(organization or self.organization.pk)},
            HTTP_AUTHORIZATION=f"Bearer {key or self.raw}",
        )

    def test_the_key_gets_its_organizations_token_and_never_the_refresh_token(self):
        from accounts.models import OrganizationApiKey

        response = self.get()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["access_token"], body["token_type"], body["mp_user_id"]), ("mp-access", "Bearer", "900"))
        self.assertNotIn("mp-refresh", response.content.decode())
        self.assertIsNotNone(OrganizationApiKey.objects.get().last_used_at)

    def test_no_or_wrong_key_is_refused(self):
        self.assertEqual(self.client.get(self.URL, {"organization": str(self.organization.pk)}).status_code, 401)
        self.assertEqual(self.get(key="vk_nope").status_code, 401)

    def test_a_key_never_reaches_another_organization(self):
        from accounts.models import OrganizationApiKey

        other = Organization.objects.create(name="Other")
        account(other, user_id="555")
        theirs = OrganizationApiKey.generate(other, member(other, username="bea"))
        self.assertEqual(self.get(organization=other.pk).status_code, 404)
        self.assertEqual(self.get(key=theirs).status_code, 404)
        self.assertEqual(self.get(organization="not-a-uuid").status_code, 422)

    def test_not_connected(self):
        self.account.delete()
        response = self.get()
        self.assertEqual(response.status_code, 404)
        self.assertIn("Mercado Pago isn't connected", response.json()["detail"])

    def test_an_expiring_token_is_renewed_by_vimple_and_a_refusal_answers_503(self):
        MercadoPagoAccount.objects.update(expires_at=timezone.now() + timedelta(hours=1))
        answer = {"access_token": "mp-access-2", "refresh_token": "mp-refresh-2", "expires_in": 15552000, "user_id": 900}
        with patch("mercadopago.client.refresh_access_token", return_value=answer) as refresh:
            response = self.get()
        refresh.assert_called_once_with("mp-refresh")
        self.assertEqual(response.json()["access_token"], "mp-access-2")
        self.assertNotIn("mp-refresh-2", response.content.decode())
        MercadoPagoAccount.objects.update(expires_at=timezone.now() + timedelta(hours=1))
        with patch("mercadopago.client.refresh_access_token", side_effect=MercadoPagoError("invalid_grant", 400)):
            response = self.get()
        self.assertEqual(response.status_code, 503)
        self.assertIn("invalid_grant", response.json()["detail"])
        self.assertNotIn("mp-refresh", response.content.decode())
