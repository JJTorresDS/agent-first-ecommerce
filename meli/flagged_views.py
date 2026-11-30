"""Flagged tab (Mercado Libre section): listings Mercado Libre moderated, why, an AI proposal, Fix and relist.

Copy listing (a Listings row's Copy) is here too: both end on a new draft to review before posting.
"""

import logging

from django.contrib import messages
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.access import require_app
from accounts.models import AppAccess, can_edit_products, membership_for
from vimple.ai import enabled as ai_enabled

from .listing_copy import copy_draft
from .models import MeliListing, MeliModeration, MercadoLibreAccount
from .moderation import FLAGGED, dispatch_moderations, family_of, flagged_listings, sub_status_labels, summary

logger = logging.getLogger(__name__)

READ_ONLY = "Only owners and admins can copy or relist Mercado Libre listings."


def _scope(request):
    membership = membership_for(request.user)
    return membership.organization, can_edit_products(membership)


def _link_choices(organization):
    from .link_views import link_choices

    return link_choices(organization)


def _characteristics(listing):
    """[{id, name, value}] from the synced payload: what the AI reads (names and values as words)."""
    rows = []
    for attribute in (listing.payload or {}).get("attributes") or []:
        if isinstance(attribute, dict) and attribute.get("id") and attribute.get("value_name"):
            rows.append({
                "id": str(attribute["id"]),
                "name": str(attribute.get("name") or "")[:120],
                "value": str(attribute["value_name"])[:255],
            })
    return rows


def _groups(organization):
    """Moderated items grouped by family (variations made as separate items), each with its moderation."""
    listings = flagged_listings(organization)
    moderations = {
        row.item_id: row
        for row in MeliModeration.objects.filter(organization=organization, item_id__in=[row.item_id for row in listings])
    }
    groups = {}
    for listing in listings:
        moderation = moderations.get(listing.item_id)
        listing.moderation = moderation
        listing.labels = sub_status_labels(listing.sub_status)
        listing.reasons = [summary(item) for item in (moderation.infractions if moderation else [])]
        listing.forbidden = "forbidden" in (listing.sub_status or [])
        group = groups.setdefault(family_of(listing), {"family": family_of(listing), "listings": [], "fix": {}})
        group["listings"].append(listing)
    for group in groups.values():
        items = {listing.item_id for listing in group["listings"]}
        # The newest proposal made for exactly this family.
        for listing in group["listings"]:
            fix = listing.moderation.ai_fix if listing.moderation else {}
            if fix and set(fix.get("items") or []) == items:
                group["fix"] = fix
                break
        group["item_ids"] = ",".join(sorted(items))
        group["reading"] = any(listing.moderation is None or listing.moderation.busy() for listing in group["listings"])
        group["description"] = next(
            (listing.moderation.description for listing in group["listings"] if listing.moderation and listing.moderation.description), ""
        )
    return list(groups.values()), listings, moderations


def _family(organization, posted):
    """The moderated listings named by a posted item_ids list, this organization's only."""
    item_ids = [item.strip() for item in str(posted or "").split(",") if item.strip()][:20]
    rows = {}
    for row in MeliListing.objects.filter(organization=organization, status=FLAGGED, item_id__in=item_ids).order_by(
        "item_id", "variation_id"
    ):
        rows.setdefault(row.item_id, row)
    return list(rows.values())


@require_app(AppAccess.App.CATALOG)
def meli_flagged(request):
    organization, can_edit = _scope(request)
    connected = MercadoLibreAccount.objects.filter(organization=organization).exists()
    if request.method == "POST":
        if not can_edit:
            return HttpResponseForbidden(READ_ONLY)
        return _flagged_post(request, organization, connected)
    groups, listings, moderations = _groups(organization)
    if request.GET.get("poll") == "reasons" and request.headers.get("HX-Request") == "true":
        response = HttpResponse(status=204)
        if not any(group["reading"] for group in groups):
            response["HX-Refresh"] = "true"
        return response
    unread = [listing.item_id for listing in listings if listing.item_id not in moderations]
    if connected and unread:
        # First look at an item: why it was moderated, without waiting for a click.
        dispatch_moderations(organization, unread)
        groups, listings, moderations = _groups(organization)
    return render(request, "meli/flagged.html", {
        "groups": groups,
        "connected": connected,
        "can_edit": can_edit,
        "ai": ai_enabled() and can_edit,
        "reading": any(group["reading"] for group in groups),
        "link_choices": _link_choices(organization) if can_edit and any(
            not listing.product_id and not listing.combo_id for group in groups for listing in group["listings"]
        ) else [],
        "active_tab": "flagged",
    })


def _flagged_post(request, organization, connected):
    action = request.POST.get("action")
    back = reverse("meli_flagged")
    if action == "refresh":
        listings = flagged_listings(organization)
        if connected and listings:
            dispatch_moderations(organization, [row.item_id for row in listings])
        return redirect(back)
    family = _family(organization, request.POST.get("items"))
    if not family:
        messages.warning(request, "Those listings aren't under review any more.")
        return redirect(back)
    if action == "suggest":
        return _suggest(request, organization, family, back)
    if action == "relist":
        return _relist(request, organization, family, back)
    return redirect(back)


def _suggest(request, organization, family, back):
    from catalog.suggest import fix_flagged
    from vimple import ai

    if not ai_enabled():
        return HttpResponseForbidden("The AI isn't set up.")
    moderations = {
        row.item_id: row for row in MeliModeration.objects.filter(organization=organization, item_id__in=[r.item_id for r in family])
    }
    rows = [
        {
            "item_id": listing.item_id,
            "title": listing.title,
            "category_id": listing.category_id,
            "status": listing.status,
            "sub_status": list(listing.sub_status or []),
            "characteristics": _characteristics(listing),
        }
        for listing in family
    ]
    description = next((row.description for row in moderations.values() if row.description), "")
    infractions = [summary(item) for row in moderations.values() for item in row.infractions or []]
    try:
        fix = fix_flagged(rows, description, infractions)
    except ai.SuggestionFailed as error:
        logger.warning("Flagged fix for %s failed: %s", ",".join(r["item_id"] for r in rows), error)
        messages.error(request, "The AI didn't answer. Try again in a moment.")
        return redirect(back)
    fix["items"] = sorted(row["item_id"] for row in rows)
    for listing in family:
        MeliModeration.objects.update_or_create(
            organization=organization, item_id=listing.item_id, defaults={"ai_fix": fix},
        )
    return redirect(f"{back}#family-{fix['items'][0]}")


def _relist(request, organization, family, back):
    """Fix and relist: one corrected draft per item of the family, from the AI proposal. Nothing is posted."""
    items = sorted(listing.item_id for listing in family)
    fix = next(
        (row.ai_fix for row in MeliModeration.objects.filter(organization=organization, item_id__in=items)
         if row.ai_fix and sorted(row.ai_fix.get("items") or []) == items),
        {},
    )
    if not fix:
        messages.warning(request, "Ask for a fix first.")
        return redirect(back)
    if fix.get("verdict") == "not_allowed":
        messages.error(request, "The AI found this product can't be sold on Mercado Libre as it is, so it isn't relisted.")
        return redirect(back)
    drafts = [
        copy_draft(organization, listing, request.user, changes={
            "title": (fix.get("titles") or {}).get(listing.item_id, ""),
            # One new listing for the whole family, under the AI's name (when it gave one).
            "family_name": fix.get("family_name", "") if len(family) > 1 else "",
            "description": fix.get("description", ""),
            "attributes": fix.get("attributes") or {},
        })
        for listing in family
    ]
    return _opened(request, drafts, "Fixed copy")


def _opened(request, drafts, what):
    if len(drafts) == 1:
        messages.success(request, f"{what} made as draft #{drafts[0].pk}. Review it, then post it.")
        return redirect("meli_draft", pk=drafts[0].pk)
    numbers = ", ".join(f"#{draft.pk}" for draft in drafts)
    messages.success(request, f"{what} made as drafts {numbers}. Review each one, then post them.")
    return redirect("meli_drafts")


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_listing_copy(request, pk):
    """Copy listing: a new draft with this listing's values, opened to edit before posting."""
    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    listing = get_object_or_404(MeliListing, organization=organization, pk=pk)
    if not MercadoLibreAccount.objects.filter(organization=organization).exists():
        messages.warning(request, "Connect Mercado Libre to list it.")
        return redirect("meli_listings")
    return _opened(request, [copy_draft(organization, listing, request.user)], f"Copy of {listing.item_id}")


@require_app(AppAccess.App.CATALOG)
def meli_listing_variation(request, pk):
    """Add variation: pick the product the new variation sells (or none), then edit its draft."""
    from catalog.models import MasterProduct

    from .drafts import uses_user_products
    from .variations import family_members, variation_draft, variation_keys

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    listing = get_object_or_404(MeliListing.objects.select_related("product"), organization=organization, pk=pk)
    payload = listing.payload or {}
    members = family_members(organization, payload.get("family_id")) or [listing]
    keys = variation_keys(members)
    user_products = uses_user_products(organization)
    error = ""
    if request.method == "POST" and user_products and payload.get("family_name"):
        sku = request.POST.get("sku", "").strip().upper()
        product = None
        if sku:
            product = MasterProduct.objects.filter(organization=organization, sku=sku).first()
            if product is None:
                error = f"No product with SKU {sku} in this organization."
        if not error:
            draft = variation_draft(organization, listing, request.user, product=product)
            messages.success(request, f"Variation draft #{draft.pk}: set what makes it different, then Save and check.")
            return redirect("meli_draft", pk=draft.pk)
    for member in members:
        values = {
            str(attribute.get("id")): attribute.get("value_name")
            for attribute in (member.payload or {}).get("attributes") or [] if isinstance(attribute, dict)
        }
        member.differs = [(key, values.get(key) or "—") for key in keys]
        member.picture = next(
            (str(item.get("secure_url") or item.get("url")) for item in (member.payload or {}).get("pictures") or []
             if isinstance(item, dict)), member.thumbnail,
        )
    # Mercado Libre's own names for them ("Color"), from the family's items.
    names = {}
    for member in members:
        for attribute in (member.payload or {}).get("attributes") or []:
            if isinstance(attribute, dict) and attribute.get("id") in keys and attribute.get("name"):
                names.setdefault(attribute["id"], str(attribute["name"]))
    linked = {member.product_id for member in members if member.product_id}
    products = (
        MasterProduct.objects.filter(organization=organization).exclude(pk__in=linked)
        .exclude(status="archived").only("sku", "title").order_by("sku")[:500]
    )
    return render(request, "meli/variation.html", {
        "listing": listing,
        "family_name": payload.get("family_name") or "",
        "members": members,
        "key_names": [names.get(key, key.replace("_", " ").capitalize()) for key in keys],
        "user_products": user_products,
        "products": products,
        "sku": request.POST.get("sku", ""),
        "error": error,
        "active_tab": "meli",
    })
