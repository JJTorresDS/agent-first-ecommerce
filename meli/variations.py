"""Add variation: a new item that Mercado Libre shows in an existing listing, as another color or size.

This seller lists with user products: every variation is its own item (its own MLA id, pictures and stock), and
Mercado Libre groups items into one listing (family_id) when they share the family_name, exactly, and the
category, and differ in the attributes variations differ in (COLOR, SIZE…). A variation draft keeps the family's
name and category, starts without the differing values, and its check refuses one that matches a variation
already in the listing. Once posted, the draft says whether Mercado Libre put it in the same family.
"""

from .models import ListingDraft, MeliListing

# Never what makes a variation: Vimple's own, the package, the barcode and the taxes.
NOT_VARIATION_PREFIXES = ("SELLER_", "PACKAGE_")
NOT_VARIATION = {"GTIN", "EMPTY_GTIN_REASON", "ITEM_CONDITION", "VALUE_ADDED_TAX", "IMPORT_DUTY", "BRAND", "MODEL"}
# What variations differ in when the family alone doesn't say (a family of one item).
USUAL = ("COLOR", "MAIN_COLOR", "SIZE")


def _values(payload):
    """{attribute id: value name} of one item's payload."""
    return {
        str(attribute["id"]): str(attribute.get("value_name") or "").strip()
        for attribute in (payload or {}).get("attributes") or []
        if isinstance(attribute, dict) and attribute.get("id")
    }


def family_members(organization, family_id):
    """This organization's items in one family, one row per item, active first."""
    if not family_id:
        return []
    try:
        key = int(family_id)
    except (TypeError, ValueError):
        key = family_id
    rows = {}
    order = {"active": 0, "paused": 1, "under_review": 2}
    listings = MeliListing.objects.filter(organization=organization, payload__family_id=key).exclude(status="closed")
    for row in sorted(listings, key=lambda row: (order.get(row.status, 3), row.item_id, row.variation_id)):
        rows.setdefault(row.item_id, row)
    return list(rows.values())


def variation_keys(members, schema=None):
    """The attribute ids this family's variations differ in.

    The category's own variation attributes when its schema says, among those the family uses; else the ones
    that differ between the family's items; else the usual ones (color, size) the family has.
    """
    values = [_values(member.payload) for member in members]
    used = set().union(*values) if values else set()
    flagged = [item["id"] for item in schema or [] if item.get("variation")]
    if flagged:
        keys = [key for key in flagged if key in used] or [key for key in flagged if key in USUAL]
        if keys:
            return keys
    differing = sorted(
        key for key in used
        if len({value.get(key, "").casefold() for value in values}) > 1
        and key not in NOT_VARIATION and not key.startswith(NOT_VARIATION_PREFIXES)
        # A yes/no (Es regalable) is never what a buyer picks a variation by.
        and not {value.get(key, "").casefold() for value in values} <= {"sí", "si", "no", ""}
    )
    return differing or [key for key in USUAL if key in used] or ["COLOR"]


def variation_draft(organization, listing, user, product=None):
    """A new draft joining listing's family: its name and category, without what makes a variation different.

    product: the Vimple product this variation sells (its pictures, SKU and stock); None makes a fast draft
    with the listing's package and no pictures yet.
    """
    from .jobs import dispatch_drafts_job
    from .listing_copy import FROM_PRODUCT, listing_values

    payload = listing.payload or {}
    members = family_members(organization, payload.get("family_id")) or [listing]
    keys = set(variation_keys(members))
    _title, _pictures, _ids, attributes, package = listing_values(listing)
    attributes = {key: value for key, value in attributes.items() if key not in keys}
    if product is not None:
        attributes = {key: value for key, value in attributes.items() if key not in FROM_PRODUCT}
    family_name = str(payload.get("family_name") or listing.title)[:255]
    draft = ListingDraft(
        organization=organization,
        kind=ListingDraft.Kind.PRODUCT if product is not None else ListingDraft.Kind.FAST,
        product=product,
        source_item_id=listing.item_id,
        family_id=str(payload.get("family_id") or "")[:32],
        family_name=family_name,
        title=family_name.strip(),
        price=(product.list_price if product is not None and product.list_price else None)
        or listing.price or 0,
        quantity=1,
        category_id=listing.category_id or str(payload.get("category_id") or ""),
        attributes=attributes,
        status=ListingDraft.Status.CHECKING,
        created_by=user,
        **(package if product is None else {}),
    )
    draft.save()
    # The family's description first (read from Mercado Libre), then the usual check.
    dispatch_drafts_job(organization, "copy_description", [draft.pk])
    return draft


def _sent_values(body, schema):
    """{attribute id: value name} of a body about to be sent: a value_id becomes its name from the schema."""
    names = {
        item["id"]: dict(zip(item.get("value_ids") or [], item.get("values") or [])) for item in schema or []
    }
    values = {}
    for attribute in body.get("attributes") or []:
        key = attribute.get("id")
        value = attribute.get("value_name") or names.get(key, {}).get(str(attribute.get("value_id") or ""), "")
        if key and value:
            values[key] = str(value).strip()
    return values


def _siblings(draft):
    """The other unposted drafts for the same listing: the group's, else the family's."""
    if draft.group_id:
        rows = ListingDraft.objects.filter(organization=draft.organization, group_id=draft.group_id)
    elif draft.family_id:
        rows = ListingDraft.objects.filter(organization=draft.organization, family_id=draft.family_id)
    else:
        return ListingDraft.objects.none()
    return rows.exclude(pk=draft.pk).exclude(status=ListingDraft.Status.PUBLISHED)


def variation_problem(draft, body, user_products):
    """Why this variation wouldn't show as a new variation of its listing, or ""."""
    if not user_products:
        return "Adding a variation as its own item needs Mercado Libre's user products, which this account doesn't use."
    group = draft.group if draft.group_id else None
    members = family_members(draft.organization, draft.family_id) if draft.family_id else []
    if group is not None:
        if group.category_id and draft.category_id != group.category_id:
            return f"Every item of this listing is in {group.category_id}: put it back, then Save and check."
    else:
        source = next((member for member in members if member.item_id == draft.source_item_id), members[0] if members else None)
        if source is not None and source.category_id and draft.category_id != source.category_id:
            return f"A variation stays in its listing's category ({source.category_id}): put it back, then Save and check."
    schema = draft.category_schema or []
    keys = [group.variation_attribute] if group is not None else variation_keys(members, schema)
    names = {item["id"]: item.get("name") or item["id"] for item in schema}
    if group is not None:
        names.setdefault(group.variation_attribute, group.variation_name)
    mine = _sent_values(body, schema)
    label = " or ".join(names.get(key, key) for key in keys)
    if not any(mine.get(key) for key in keys):
        return f"Set what makes this variation different ({label}) below, then Save and check."
    # An item Mercado Libre took down (under review) or closed doesn't sell: its copy may take its place.
    selling = [member for member in members if member.status in ("active", "paused") and member.item_id != draft.item_id]
    for member in selling:
        theirs = _values(member.payload)
        if all(mine.get(key, "").casefold() == theirs.get(key, "").casefold() for key in keys):
            same = ", ".join(f"{names.get(key, key)} {mine.get(key) or '—'}" for key in keys)
            # A straight copy of a selling item: either another value, or a listing of its own.
            way_out = " (or untick Keep in the same listing)" if member.item_id == draft.source_item_id else ""
            return f"{member.item_id} in this listing is already {same}. Change {label}{way_out}, then Save and check."
    for other in _siblings(draft):
        theirs = {key: str(value) for key, value in (other.attributes or {}).items() if value}
        if all(mine.get(key, "").casefold() == theirs.get(key, "").casefold() for key in keys):
            return f"Draft #{other.pk} for this listing is already {label} {mine.get(keys[0]) or '—'}. Change it, then Save and check."
    return ""


def family_state(draft):
    """After posting: ("joined" | "apart" | "waiting", the other items in its family)."""
    if not draft.family_id or not draft.item_id:
        return "", []
    row = MeliListing.objects.filter(organization=draft.organization, item_id=draft.item_id).first()
    if row is None or not (row.payload or {}).get("family_id"):
        return "waiting", []
    if str(row.payload["family_id"]) != draft.family_id:
        return "apart", []
    return "joined", [member for member in family_members(draft.organization, draft.family_id) if member.item_id != draft.item_id]


def source_family(organization, item_id):
    """(family_id, family_name) of a synced item, ("", "") when it has none."""
    row = MeliListing.objects.filter(organization=organization, item_id=item_id).only("payload").first() if item_id else None
    payload = row.payload if row else {}
    if not payload.get("family_id") or not payload.get("family_name"):
        return "", ""
    return str(payload["family_id"])[:32], str(payload["family_name"])[:255]


def draft_variation(draft):
    """What the draft page highlights: (keys, members) for a regular draft.

    keys are the attribute ids that make a variation in its family (or, without one, the category's usual ones);
    members the family's other items, empty without a family.
    """
    schema = draft.category_schema or []
    members = [
        member for member in family_members(draft.organization, draft.family_id)
        if member.item_id != draft.item_id
    ] if draft.family_id else []
    if draft.group_id:
        # The group's chosen attribute: COLOR holding a plant's name is the hack path's whole point.
        keys = [draft.group.variation_attribute]
    elif members:
        keys = variation_keys(members, schema)
    else:
        known = {item["id"] for item in schema}
        flagged = [item["id"] for item in schema if item.get("variation")]
        keys = flagged or [key for key in USUAL if key in known]
    return keys, members


def sibling_strip(draft, keys):
    """The family strip's entries for the other drafts of the same listing, before they're posted."""
    from .drafts import picture_urls

    strip = []
    for other in _siblings(draft).select_related("product__product_model", "combo"):
        if other.item_id:
            continue
        pictures = picture_urls(other) if other.regular() else []
        values = other.attributes or {}
        strip.append({
            "item_id": f"#{other.pk}",
            "picture": pictures[0] if pictures else "",
            "caption": " ".join(str(values[key]) for key in keys if values.get(key)) or "—",
            "status": "draft",
        })
    return strip


def strip_of(members, keys):
    """The family strip: [{item_id, picture, caption, status}] where caption is the item's variation values."""
    strip = []
    for member in members:
        values = _values(member.payload)
        picture = next(
            (str(item.get("secure_url") or item.get("url")) for item in (member.payload or {}).get("pictures") or []
             if isinstance(item, dict) and (item.get("secure_url") or item.get("url"))),
            member.thumbnail,
        )
        strip.append({
            "item_id": member.item_id,
            "picture": picture,
            "caption": " ".join(values[key] for key in keys if values.get(key)) or "—",
            "status": member.status,
        })
    return strip
