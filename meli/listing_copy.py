"""Copy listing: a new draft with a Mercado Libre listing's values, to fix and post as a new item.

Built from the synced payload (MeliListing.payload), with no Mercado Libre call on the page. A listing linked to
a product or combo is copied as that product's or combo's draft (its SKU links the new item); any other as a
fast draft with its own title, pictures and package. The description is read in the worker (copy_description),
which then checks the draft as usual. changes (an AI proposal from the Flagged tab) replace the title, the
description and attributes before the draft is saved.
"""

import logging
from decimal import Decimal, InvalidOperation

from .client import describe_failure, fetch_item_description
from .drafts import OWN_ATTRIBUTES, TAX_DEFAULTS
from .models import ListingDraft, MeliModeration

logger = logging.getLogger(__name__)

# Never copied: Vimple sends these itself (SKU, condition, taxes, package, regulatory number).
SKIPPED = {*OWN_ATTRIBUTES, *TAX_DEFAULTS}
# A product's or combo's draft takes these from the product (and its no-GTIN rules), not from the listing.
FROM_PRODUCT = {"BRAND", "MODEL", "GTIN", "EMPTY_GTIN_REASON"}
PACKAGE_FIELDS = {
    "SELLER_PACKAGE_HEIGHT": "height_cm",
    "SELLER_PACKAGE_WIDTH": "width_cm",
    "SELLER_PACKAGE_LENGTH": "length_cm",
}
TO_CM = {"cm": Decimal(1), "mm": Decimal("0.1"), "m": Decimal(100)}
TO_G = {"g": Decimal(1), "kg": Decimal(1000)}


def _amount(text, units):
    """ "21 cm" → Decimal(21) in the first unit of units; "0.45 kg" → 450 for TO_G. None when it doesn't read."""
    parts = str(text or "").strip().replace(",", ".").split()
    if len(parts) != 2 or parts[1].lower() not in units:
        return None
    try:
        return Decimal(parts[0]) * units[parts[1].lower()]
    except InvalidOperation:
        return None


def _variation(listing):
    """The listing row's own variation in the payload, or {}."""
    if not listing.variation_id:
        return {}
    for variation in (listing.payload or {}).get("variations") or []:
        if isinstance(variation, dict) and str(variation.get("id")) == str(listing.variation_id):
            return variation
    return {}


def listing_values(listing):
    """(title, pictures, picture_ids, attributes, package) read from the synced payload.

    attributes maps Mercado Libre ids to value names; package maps the draft's package fields to numbers.
    """
    payload = listing.payload or {}
    variation = _variation(listing)
    # A user-products seller's title is built from family_name; any other seller's is its title.
    title = str(payload.get("family_name") or payload.get("title") or listing.title or "").strip()[:255]
    pictures, picture_ids = [], {}
    wanted = [str(pk) for pk in variation.get("picture_ids") or []]
    by_id = {str(item.get("id")): item for item in payload.get("pictures") or [] if isinstance(item, dict)}
    for item in [by_id[pk] for pk in wanted if pk in by_id] or list(by_id.values()):
        url = str(item.get("secure_url") or item.get("url") or "")
        if url and url not in picture_ids:
            pictures.append(url)
            # The seller's own picture on Mercado Libre: posted again by its id, nothing uploaded.
            if item.get("id"):
                picture_ids[url] = str(item["id"])[:64]
    attributes, package = {}, {}
    entries = list(payload.get("attributes") or []) + list(variation.get("attribute_combinations") or []) + list(
        variation.get("attributes") or []
    )
    for attribute in entries:
        if not isinstance(attribute, dict) or not attribute.get("id"):
            continue
        key, value = str(attribute["id"]), str(attribute.get("value_name") or "").strip()
        if key in PACKAGE_FIELDS:
            amount = _amount(value, TO_CM)
            if amount is not None:
                package[PACKAGE_FIELDS[key]] = amount.quantize(Decimal("0.1"))
        elif key == "SELLER_PACKAGE_WEIGHT":
            amount = _amount(value, TO_G)
            if amount is not None:
                package["weight_g"] = int(amount)
        elif key not in SKIPPED and value:
            attributes[key] = value[:255]
    return title, pictures[:10], picture_ids, attributes, package


def copy_draft(organization, listing, user, changes=None):
    """A new draft with this listing's values (and changes over them), saved and sent to the worker."""
    from .jobs import dispatch_drafts_job

    changes = changes or {}
    title, pictures, picture_ids, attributes, package = listing_values(listing)
    if listing.product_id:
        kind = ListingDraft.Kind.PRODUCT
    elif listing.combo_id:
        kind = ListingDraft.Kind.COMBO
    else:
        kind = ListingDraft.Kind.FAST
    if kind != ListingDraft.Kind.FAST:
        attributes = {key: value for key, value in attributes.items() if key not in FROM_PRODUCT}
    for key, value in (changes.get("attributes") or {}).items():
        if key in SKIPPED or (kind != ListingDraft.Kind.FAST and key in FROM_PRODUCT):
            continue
        # null: leave it out (the draft's own "Leave out").
        attributes[key] = None if value is None else str(value)[:255]
    payload = listing.payload or {}
    # A copy of an item in a family stays in that listing (the draft page can take it out); a fixed relist
    # of a moderated family becomes one new listing under the AI's family name.
    family_id, family_name = "", ""
    if changes.get("family_name"):
        family_name = str(changes["family_name"]).strip()[:255]
    elif payload.get("family_id") and payload.get("family_name"):
        family_id, family_name = str(payload["family_id"])[:32], str(payload["family_name"])[:255]
    draft = ListingDraft(
        organization=organization,
        kind=kind,
        product_id=listing.product_id,
        combo_id=listing.combo_id if kind == ListingDraft.Kind.COMBO else None,
        source_item_id=listing.item_id,
        family_id=family_id,
        family_name=family_name,
        title=str(changes.get("title") or title).strip()[:255],
        pictures=pictures,
        picture_ids=picture_ids,
        price=listing.price if listing.price is not None else Decimal(str(payload.get("price") or 0)),
        quantity=1,
        category_id=listing.category_id or str(payload.get("category_id") or ""),
        attributes=attributes,
        status=ListingDraft.Status.CHECKING,
        created_by=user,
        **(package if kind == ListingDraft.Kind.FAST else {}),
    )
    description = str(changes.get("description") or "").strip()
    if description:
        draft.description_parts = [{"text": description[:50000]}]
    draft.save()
    if description:
        dispatch_drafts_job(organization, "check", [draft.pk])
    else:
        # The listing's own description first (read from Mercado Libre), then the usual check.
        dispatch_drafts_job(organization, "copy_description", [draft.pk])
    return draft


def copy_description(organization, draft_ids):
    """Worker: give copied drafts their listing's description, then check them."""
    from . import drafts
    from .postsale import _account_for

    rows = list(ListingDraft.objects.filter(organization=organization, pk__in=draft_ids).exclude(source_item_id=""))
    stored = dict(
        MeliModeration.objects.filter(organization=organization, item_id__in=[row.source_item_id for row in rows])
        .exclude(description="")
        .values_list("item_id", "description")
    )
    token = None
    for draft in rows:
        text = stored.get(draft.source_item_id, "")
        if not text:
            try:
                if token is None:
                    account = _account_for(organization)
                    token = account.fresh_access_token() if account else ""
                text = fetch_item_description(token, draft.source_item_id) if token else ""
            except Exception as error:
                # The draft still opens; its description is written by hand.
                logger.warning("Description of %s not copied to draft %s: %s", draft.source_item_id, draft.pk,
                               describe_failure(error))
        if text.strip():
            draft.description_parts = [{"text": text.strip()[:50000]}]
            draft.save(update_fields=["description_parts", "updated_at"])
    drafts.check(organization, [row.pk for row in rows])
