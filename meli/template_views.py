"""Templates tab: each category's template listing, kept apart from the Listings tab.

A template is a real Mercado Libre item kept paused (ListingTemplate, by item_id). It's made from a listing
with Make template on the Listings tab, or by ticking Template for this category on a draft; from then on it
shows here only.
"""

from django.contrib import messages
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.access import require_app
from accounts.models import AppAccess, can_edit_products, membership_for

from .models import ListingTemplate, MercadoLibreAccount, MeliListing

# A catalog listing takes its characteristics from the catalog product, and it sells: never a template.
CATALOG_REFUSED = (
    "A catalog listing can't be a template: it takes its characteristics from the catalog product, "
    "and a template is kept paused for good."
)


def template_refusal(listing):
    """Why this listing can't be its category's template, or ""."""
    if not listing.category_id:
        return "It has no category."
    if listing.catalog_state() in ("competing", "twin"):
        return CATALOG_REFUSED
    if listing.status == "closed":
        return "It's closed on Mercado Libre."
    return ""


@require_app(AppAccess.App.CATALOG)
def meli_templates(request):
    membership = membership_for(request.user)
    organization = membership.organization
    templates = list(ListingTemplate.objects.filter(organization=organization).order_by("category_id"))
    # One row per item for its picture, status and product; a template's variations share them.
    listings = {}
    for row in (
        MeliListing.objects.filter(organization=organization, item_id__in=[template.item_id for template in templates])
        .select_related("product", "combo")
        .order_by("item_id", "variation_id")
    ):
        listings.setdefault(row.item_id, row)
    for template in templates:
        template.listing = listings.get(template.item_id)
        template.catalog = template.listing is not None and template.listing.catalog_state() in ("competing", "twin")
    return render(request, "meli/templates.html", {
        "templates": templates,
        "connected": MercadoLibreAccount.objects.filter(organization=organization).exists(),
        "can_edit": can_edit_products(membership),
        "active_tab": "templates",
    })


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_template_stop(request, pk):
    """Stop using as template: only the mark goes. The item stays paused; Vimple never activates a template."""
    membership = membership_for(request.user)
    if not can_edit_products(membership):
        return HttpResponseForbidden("Only owners and admins can change templates.")
    template = get_object_or_404(ListingTemplate, organization=membership.organization, pk=pk)
    template.delete()
    messages.success(
        request,
        f"{template.item_id} is no longer the {template.category_id} template. It stays paused: "
        "reactivate it from Listings if it should sell.",
    )
    return redirect("meli_templates")
