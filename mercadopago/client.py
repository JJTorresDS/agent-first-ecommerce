"""Mercado Pago's API: OAuth tokens and the released-money report. Never logs or returns a token."""

import json
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from django.conf import settings


class MercadoPagoError(ValueError):
    """Mercado Pago refused the call. message is its own reason, safe to show."""

    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.payload = payload


def describe_failure(error):
    """A log line for a failed call: the error class and Mercado Pago's reason. Never a token."""
    if isinstance(error, MercadoPagoError):
        return f"MercadoPagoError: {error.message}"
    if error.__class__.__name__ == "InvalidToken":
        return "InvalidToken: the saved token was encrypted with another SECRET_KEY"
    return error.__class__.__name__


def _reason(error):
    try:
        text = error.read().decode(errors="replace")
    except OSError:
        text = ""
    try:
        payload = json.loads(text or "null")
    except ValueError:
        payload = text[:2000]
    reason = ""
    if isinstance(payload, dict):
        reason = str(payload.get("message") or payload.get("error_description") or payload.get("error") or "")
    reason = " ".join(reason.split())[:300] or f"HTTP {error.code}"
    return MercadoPagoError(reason, error.code, payload)


def _call(url, *, token=None, payload=None, method=None, raw=False):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=30) as response:
            content = response.read()
    except HTTPError as error:
        raise _reason(error) from None
    if raw:
        return content.decode("utf-8-sig", errors="replace")
    return json.loads(content.decode() or "null")


def _token(fields):
    return _call(
        f"{settings.MERCADOPAGO_API_URL}/oauth/token",
        payload={
            "client_id": settings.MERCADOPAGO_CLIENT_ID,
            "client_secret": settings.MERCADOPAGO_CLIENT_SECRET,
            **fields,
        },
    )


def exchange_code(code, redirect_uri):
    return _token({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri})


def refresh_access_token(refresh_token):
    return _token({"grant_type": "refresh_token", "refresh_token": refresh_token})


REPORTS = "/v1/account/release_report"


def report_config(token):
    """The account's released-money report settings, or None when it has none yet."""
    try:
        return _call(f"{settings.MERCADOPAGO_API_URL}{REPORTS}/config", token=token)
    except MercadoPagoError as error:
        if error.status == 404:
            return None
        raise


def create_report_config(token, body):
    return _call(f"{settings.MERCADOPAGO_API_URL}{REPORTS}/config", token=token, payload=body)


def create_report(token, begin, end):
    """Ask for the report of releases between begin and end (UTC). Answers the task, whose id says when it's ready."""
    return _call(
        f"{settings.MERCADOPAGO_API_URL}{REPORTS}",
        token=token,
        payload={"begin_date": _utc(begin), "end_date": _utc(end)},
    )


def report_task(token, task_id):
    return _call(f"{settings.MERCADOPAGO_API_URL}{REPORTS}/task/{int(task_id)}", token=token)


def download_report(token, file_name):
    return _call(f"{settings.MERCADOPAGO_API_URL}{REPORTS}/{quote(file_name)}", token=token, raw=True)


def _utc(moment):
    from datetime import timezone as dt_timezone

    return moment.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
