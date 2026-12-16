"""Integrations → Mercado Pago: connect the account (OAuth) and import its money into Cashflow.

Anyone with Cashflow sees the page; owners and admins connect, disconnect and import. The import runs in
the worker (mercadopago.imports); the page only reads the import record and polls its card while it runs.
"""

from datetime import datetime, time
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from accounts.access import require_app
from accounts.models import AppAccess, can_manage_members, membership_for

from .client import describe_failure, exchange_code
from .imports import FIRST_IMPORT_DAYS, dispatch_import
from .models import MercadoPagoAccount, MercadoPagoImport

READ_ONLY = "Only an owner or admin can change the Mercado Pago connection."
STATE_SALT = "mercadopago-connect"


def _scope(request):
    membership = membership_for(request.user)
    return membership.organization, can_manage_members(membership)


def _callback_uri(request):
    return request.build_absolute_uri(reverse("mercadopago_callback"))


def _context(organization, can_edit):
    account = MercadoPagoAccount.objects.filter(organization=organization).first()
    record = MercadoPagoImport.objects.filter(organization=organization).first()
    first_from = (timezone.localdate() - timezone.timedelta(days=FIRST_IMPORT_DAYS)).isoformat()
    return {
        "account": account,
        "record": record,
        "can_edit": can_edit,
        "configured": bool(settings.MERCADOPAGO_CLIENT_ID and settings.MERCADOPAGO_CLIENT_SECRET),
        "first_from": first_from,
        # The first import asks where to start; later ones go on from the last.
        "first_import": record is None or record.synced_until is None,
    }


@require_app(AppAccess.App.CASHFLOW)
def mercadopago_settings(request):
    organization, can_edit = _scope(request)
    context = _context(organization, can_edit)
    if request.GET.get("poll") == "import" and request.headers.get("HX-Request") == "true":
        record = context["record"]
        # Still running: nothing to swap. Done: the card with the result.
        if record is not None and record.busy():
            return HttpResponse(status=204)
        return render(request, "mercadopago/_import.html", context)
    return render(request, "mercadopago/settings.html", context)


@require_app(AppAccess.App.CASHFLOW)
def mercadopago_connect(request):
    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    if not settings.MERCADOPAGO_CLIENT_ID:
        messages.error(request, "Mercado Pago isn't set up on this server yet.")
        return redirect("mercadopago_settings")
    state = signing.dumps({"organization": str(organization.pk)}, salt=STATE_SALT)
    query = urlencode(
        {
            "client_id": settings.MERCADOPAGO_CLIENT_ID,
            "response_type": "code",
            "platform_id": "mp",
            "state": state,
            "redirect_uri": _callback_uri(request),
        }
    )
    return redirect(f"{settings.MERCADOPAGO_AUTH_URL}?{query}")


@require_app(AppAccess.App.CASHFLOW)
def mercadopago_callback(request):
    import logging

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    if request.GET.get("error") or not request.GET.get("code"):
        messages.error(request, "Mercado Pago did not authorize the connection.")
        return redirect("mercadopago_settings")
    try:
        payload = signing.loads(request.GET.get("state", ""), salt=STATE_SALT, max_age=600)
    except signing.BadSignature:
        return HttpResponseForbidden("The Mercado Pago connection expired. Connect again.")
    if payload.get("organization") != str(organization.pk):
        return HttpResponseForbidden("The Mercado Pago connection expired. Connect again.")
    try:
        token = exchange_code(request.GET["code"], _callback_uri(request))
    except (OSError, ValueError) as error:
        logging.getLogger(__name__).warning("Mercado Pago connect failed: %s", describe_failure(error))
        messages.error(request, "Mercado Pago could not be connected. Try again.")
        return redirect("mercadopago_settings")
    user_id = str(token.get("user_id") or "")
    if not user_id or not token.get("access_token"):
        messages.error(request, "Mercado Pago could not be connected. Try again.")
        return redirect("mercadopago_settings")
    account = MercadoPagoAccount.objects.filter(organization=organization).first() or MercadoPagoAccount(
        organization=organization, mp_user_id=user_id
    )
    account.store_token_response(token)
    account.connected_by = request.user.email or ""
    account.save()
    account.share_tokens()
    messages.success(request, "Mercado Pago connected. Import its movements into Cashflow below.")
    return redirect("mercadopago_settings")


@require_app(AppAccess.App.CASHFLOW)
@require_POST
def mercadopago_disconnect(request):
    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    MercadoPagoAccount.objects.filter(organization=organization).delete()
    messages.success(request, "Mercado Pago disconnected. Movements already imported stay in Cashflow.")
    return redirect("mercadopago_settings")


@require_app(AppAccess.App.CASHFLOW)
@require_POST
def mercadopago_import(request):
    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    if not MercadoPagoAccount.objects.filter(organization=organization).exists():
        messages.error(request, "Connect Mercado Pago first.")
        return redirect("mercadopago_settings")
    start = None
    day = parse_date(request.POST.get("start") or "")
    if day is not None:
        if day > timezone.localdate():
            messages.error(request, "Choose a day that has already passed.")
            return redirect("mercadopago_settings")
        start = timezone.make_aware(datetime.combine(day, time.min))
    dispatch_import(organization, start=start)
    return redirect("mercadopago_settings")
