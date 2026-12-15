"""Listing groups: several products posted as one Mercado Libre listing (one item each, one family).

The happy path starts from a model's variants: the model's Mercado Libre name and category, each variant's own
value. The hack path takes any products: a typed family name, the attribute buyers pick by (COLOR holding a
plant's name), and one brand for all (the seller's nickname, or Generic). Each product gets a regular draft with
the group's settings; posting them one by one lets the first item's family_id reach the rest.
"""

from django.db import transaction

from .models import ListingDraft, ListingGroup, ListingGroupItem, SellerProfile

DEFAULT_ATTRIBUTE = ("COLOR", "Color")
GENERIC = "Generic"
NO_GTIN_REASON = "Otra razón"


def seller_nickname(organization):
    profile = SellerProfile.objects.filter(organization=organization).only("nickname").first()
    return (profile.nickname if profile else "") or ""


def is_combo(listed):
    from catalog.models import Combo

    return isinstance(listed, Combo)


def _item(group, listed, **fields):
    """A group item for a product or a combo."""
    return ListingGroupItem(group=group, **{"combo" if is_combo(listed) else "product": listed}, **fields)


def _model_id(listed):
    return None if is_combo(listed) else listed.product_model_id


def _brand_id(listed):
    """A combo has no brand of its own (it's sent as Generic): it counts as one brand apart."""
    if is_combo(listed):
        return "combo"
    return listed.product_model.brand_id if listed.product_model_id else None


def _value_for(product, attribute, same_model):
    """What tells an item apart in the group: its own attribute value, else its variant (with its model's
    name when the group mixes models); a combo's title."""
    own = (product.attributes or {}).get(attribute)
    if own:
        return str(own)[:255]
    if is_combo(product):
        return product.title[:255]
    variant = (product.variant or "").replace("-", " ").strip().title()
    if same_model:
        return variant or product.title
    name = product.product_model.name if product.product_model_id else ""
    return " ".join(part for part in (name, variant) if part)[:255] or product.title


def new_group(organization, products, user):
    """A group for these products and combos (this organization's, in the order given), prefilled as well as it
    can be."""
    products = [product for product in products if product.organization_id == organization.pk]
    models = {_model_id(product) for product in products}
    brands = {_brand_id(product) for product in products} - {None}
    model = products[0].product_model if len(models) == 1 and products and models != {None} else None
    categories = {product.listing_category_id for product in products if product.listing_category_id}
    group = ListingGroup(
        organization=organization,
        product_model=model,
        family_name=(model.family_name or model.name) if model else "",
        category_id=(model.meli_category_id if model and model.meli_category_id else
                     next(iter(categories)) if len(categories) == 1 else ""),
        variation_attribute=DEFAULT_ATTRIBUTE[0],
        variation_name=DEFAULT_ATTRIBUTE[1],
        # Different brands in one listing: one brand for all, the seller's own name to start with.
        brand_override=seller_nickname(organization) if len(brands) > 1 else "",
        created_by=user,
    )
    with transaction.atomic():
        group.save()
        ListingGroupItem.objects.bulk_create([
            _item(group, product, position=position,
                  value=_value_for(product, group.variation_attribute, model is not None))
            for position, product in enumerate(products)
        ])
    return group


def add_products(group, products):
    """More products and combos into a group (those already in it are skipped)."""
    have = {("combo", c) for c in group.items.exclude(combo=None).values_list("combo_id", flat=True)} | {
        ("product", p) for p in group.items.exclude(product=None).values_list("product_id", flat=True)
    }
    start = group.items.count()
    same_model = group.product_model_id is not None and all(_model_id(p) == group.product_model_id for p in products)
    fresh = [
        p for p in products
        if ("combo" if is_combo(p) else "product", p.pk) not in have and p.organization_id == group.organization_id
    ]
    new = [
        _item(group, product, position=start + offset, value=_value_for(product, group.variation_attribute, same_model))
        for offset, product in enumerate(fresh)
    ]
    ListingGroupItem.objects.bulk_create(new)
    return len(new)


def mixed(group, items):
    """True when the group mixes models or brands: the hack path, where one brand for all is offered."""
    listed = [item.listed for item in items]
    return len({_model_id(p) for p in listed}) > 1 or len({_brand_id(p) for p in listed} - {None}) > 1


def repeated_values(items):
    """The values used by more than one item (case-insensitive): each item needs its own."""
    seen, repeated = {}, set()
    for item in items:
        key = item.value.strip().casefold()
        if key and key in seen:
            repeated.add(key)
        seen.setdefault(key, item)
    return repeated


def draft_fields(group, item):
    """A member draft's settings from its group: family name, category, title, the variation value, the brand."""
    from .drafts import GENERIC_BRAND

    attributes = {group.variation_attribute: item.value.strip()}
    brand = group.brand_override.strip()
    if brand:
        attributes["BRAND"] = GENERIC_BRAND if brand.casefold() == GENERIC.casefold() else brand
        if brand.casefold() != GENERIC.casefold() and not getattr(item.listed, "gtin", ""):
            # Not Generic and no barcode: Mercado Libre wants a reason (the check says if it refuses it).
            attributes["EMPTY_GTIN_REASON"] = NO_GTIN_REASON
    return {
        "group": group,
        "family_name": group.family_name,
        "family_id": group.family_id,
        "category_id": group.category_id,
        "title": f"{group.family_name.strip()} {item.value.strip()}".strip()[:255],
        "attributes": attributes,
    }


def create_drafts(group, user):
    """One draft per item: new ones through product_draft or combo_draft, unposted ones updated and checked again."""
    from .draft_views import combo_draft, product_draft
    from .jobs import dispatch_drafts

    made, rechecked = [], []
    items = list(group.items.select_related("product__product_model", "combo", "draft"))
    for item in items:
        fields = draft_fields(group, item)
        draft = item.draft
        if draft is not None and not draft.locked():
            wanted = fields.pop("attributes")
            attributes = {**(draft.attributes or {}), **wanted}
            if "EMPTY_GTIN_REASON" not in wanted:
                # The group adds it only for its own non-Generic brand; Generic needs none.
                attributes.pop("EMPTY_GTIN_REASON", None)
            if not group.brand_override.strip():
                # No brand for all any more: each product's own brand (and its no-GTIN rule) again.
                attributes.pop("BRAND", None)
                attributes.pop("EMPTY_GTIN_REASON", None)
            for name, value in fields.items():
                setattr(draft, name, value)
            draft.attributes = attributes
            draft.status, draft.error, draft.error_details = ListingDraft.Status.CHECKING, "", {}
            draft.save()
            rechecked.append(draft.pk)
        elif draft is None:
            if item.combo_id:
                draft = combo_draft(group.organization, item.combo, user, fields=fields)
            else:
                draft = product_draft(group.organization, item.product, user, category_id=group.category_id, fields=fields)
            item.draft = draft
            item.save(update_fields=["draft"])
            made.append(draft)
    if rechecked:
        dispatch_drafts(group.organization, "check", rechecked)
    return made, rechecked


def post_group(group, pause_after=False):
    """Queue the group's ready drafts, in the group's order, as one job: the first item's family reaches the rest."""
    from .jobs import dispatch_drafts

    ids = [
        item.draft_id for item in group.items.select_related("draft")
        if item.draft_id and item.draft.status == ListingDraft.Status.READY
    ]
    if not ids:
        return []
    ListingDraft.objects.filter(pk__in=ids, status=ListingDraft.Status.READY).update(
        status=ListingDraft.Status.QUEUED, pause_after=pause_after
    )
    dispatch_drafts(group.organization, "publish", ids)
    return ids
