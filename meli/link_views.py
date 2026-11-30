"""Link product: tie a fast draft, or a posted listing with no product, to a Vimple product by SKU.

Optional, one step. A linked draft becomes that product's draft (its own title, pictures, attributes and family
kept; brand, model, GTIN and stock from the product). A posted listing gets the SKU on Mercado Libre in the worker
(listing_sku → prospects.link_listing), so the sync links it and its waiting sales apply.
"""

from django.contrib import messages
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST

from accounts.access import require_app
from accounts.models import AppAccess, can_edit_products, membership_for

from .models import ListingDraft, MeliListing

READ_ONLY = "Only owners and admins can link products."


def _scope(request):
    membership = membership_for(request.user)
    return membership.organization, can_edit_products(membership)


def product_for(organization, sku):
    """This organization's product with that SKU, or None."""
    from catalog.models import MasterProduct

    sku = str(sku or "").strip().upper()
    return MasterProduct.objects.filter(organization=organization, sku=sku).first() if sku else None


def link_choices(organization):
    """[(sku, title)] for the Link product datalist: this organization's products that aren't archived."""
    from catalog.models import MasterProduct

    return list(
        MasterProduct.objects.filter(organization=organization).exclude(status="archived")
        .order_by("sku").values_list("sku", "title")[:1000]
    )


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_draft_link(request, pk):
    """Link a fast draft to a product (action link), or turn a product draft back into a fast one (unlink)."""
    from catalog.models import PACKAGE_FIELDS, package_missing

    from .jobs import dispatch_drafts

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    draft = get_object_or_404(ListingDraft.objects.select_related("product"), organization=organization, pk=pk)
    if draft.locked():
        messages.error(request, "A draft that's posting or posted can't change its product.")
        return redirect("meli_draft", pk=draft.pk)
    if request.POST.get("action") == "unlink":
        if draft.kind != ListingDraft.Kind.PRODUCT or draft.product_id is None:
            return redirect("meli_draft", pk=draft.pk)
        product = draft.product
        draft.title = draft.title or product.title
        for name in PACKAGE_FIELDS:
            if getattr(draft, name) is None:
                setattr(draft, name, getattr(product, name))
        draft.pictures = draft.pictures or [url for url in [product.image_url] if url]
        draft.kind, draft.product = ListingDraft.Kind.FAST, None
        note = f"Unlinked from {product.sku}: it's a fast listing again."
    else:
        if draft.kind != ListingDraft.Kind.FAST:
            return redirect("meli_draft", pk=draft.pk)
        product = product_for(organization, request.POST.get("sku"))
        if product is None:
            messages.error(request, f"No product with SKU {request.POST.get('sku', '').strip() or '—'} in this organization.")
            return redirect(f"/catalog/meli/new/{draft.pk}/#link-product")
        saved_package = ""
        if request.POST.get("save_package") and package_missing(product) and not package_missing(draft):
            # The draft's package fills what the product lacks, so its next listing has it too.
            for name in package_missing(product):
                setattr(product, name, getattr(draft, name))
            product.save(update_fields=[*PACKAGE_FIELDS, "updated_at"])
            saved_package = " Package saved to the product."
        draft.kind, draft.product = ListingDraft.Kind.PRODUCT, product
        note = f"Linked to {product.sku}: stock, brand and SKU now come from the product.{saved_package}"
    draft.status, draft.error, draft.error_details = ListingDraft.Status.CHECKING, "", {}
    draft.save()
    dispatch_drafts(organization, "check", [draft.pk])
    messages.success(request, note)
    return redirect("meli_draft", pk=draft.pk)


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_listing_link(request, pk):
    """Link a posted listing with no product: its SKU is set on Mercado Libre in the worker."""
    from .jobs import dispatch_drafts_job

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    listing = get_object_or_404(MeliListing, organization=organization, pk=pk)
    back = request.POST.get("next") or "/catalog/meli/"
    if not back.startswith("/"):
        back = "/catalog/meli/"
    product = product_for(organization, request.POST.get("sku"))
    if product is None:
        messages.error(request, f"No product with SKU {request.POST.get('sku', '').strip() or '—'} in this organization.")
        return redirect(back)
    MeliListing.objects.filter(organization=organization, item_id=listing.item_id).update(action_error="")
    # A fast draft that posted this item now belongs to the product too.
    ListingDraft.objects.filter(organization=organization, item_id=listing.item_id, kind=ListingDraft.Kind.FAST).update(
        kind=ListingDraft.Kind.PRODUCT, product=product
    )
    dispatch_drafts_job(organization, "listing_sku", item_id=listing.item_id, sku=product.sku)
    messages.success(request, f"Linking {listing.item_id} to {product.sku}: its SKU is being set on Mercado Libre.")
    return redirect(back)
