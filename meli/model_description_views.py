"""The model page's "Use a listing's description": the description of a Mercado Libre listing linked to one of the
model's variants, put in the model's description box to edit. Nothing is saved until the model is.

Loaded by htmx from the model page (catalog never imports meli). The listings come from this organization's synced
rows; the description is one GET /items/<id>/description, read only when the user asks.
"""

import json
import logging

from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, render

from accounts.access import require_app
from accounts.models import AppAccess

from .client import describe_failure, fetch_item_description
from .draft_views import READ_ONLY, _scope
from .models import MeliListing
from .postsale import _account_for

logger = logging.getLogger(__name__)

DESCRIPTION_LIMIT = 50000  # Mercado Libre's own limit for a description


def _linked_items(organization, model):
    """[(item_id, title, status)] of this organization's listings linked to the model's variants, active first."""
    rows = (
        MeliListing.objects.filter(organization=organization, product__product_model=model)
        .exclude(status="closed")
        .order_by("item_id")
        .values_list("item_id", "title", "status")
    )
    seen = {}
    for item_id, title, status in rows:
        seen.setdefault(item_id, (item_id, title, status))
    return sorted(seen.values(), key=lambda row: (row[2] != "active", row[0]))


def _answer(values, message):
    response = HttpResponse(status=204)
    response["HX-Trigger"] = json.dumps({"ai-suggested": {"values": values, "message": message}})
    return response


@require_app(AppAccess.App.CATALOG)
def meli_model_description(request, pk):
    from catalog.models import ProductModel

    organization, can_edit = _scope(request)
    model = get_object_or_404(ProductModel, organization=organization, pk=pk)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY) if request.method == "POST" else HttpResponse("")
    account = _account_for(organization)
    items = _linked_items(organization, model) if account is not None else []
    if request.method != "POST":
        if not items:
            return HttpResponse("")
        return render(request, "meli/_model_description.html", {"model": model, "items": items})
    item_id = (request.POST.get("item_id") or "").strip()
    if item_id not in {row[0] for row in items}:
        # Only a listing of this model's variants, in this organization.
        return _answer({}, "Pick one of this model's listings.")
    try:
        text = fetch_item_description(account.fresh_access_token(), item_id).strip()
    except Exception as error:
        logger.warning("Description of %s not read for model %s: %s", item_id, model.pk, describe_failure(error))
        return _answer({}, "Mercado Libre didn't send the description. Try again in a moment.")
    if not text:
        return _answer({}, f"{item_id} has no description on Mercado Libre.")
    clipped = len(text) > DESCRIPTION_LIMIT
    message = f"Description of {item_id} copied in. Edit it if you like, then Save model."
    if clipped:
        message += f" It was cut to {DESCRIPTION_LIMIT:,} characters."
    return _answer({"description": text[:DESCRIPTION_LIMIT]}, message)
