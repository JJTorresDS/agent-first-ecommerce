import re

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.access import require_app
from accounts.models import AppAccess, can_edit_products, membership_for
from catalog.forms import attribute_rows, attributes_from
from catalog.validators import validate_attributes
from vimple.ai import enabled as ai_enabled

from .description import LIMIT, TEXT_LIMIT, blocks_for, compose, default_parts, parts_from, summary_of, with_scraped
from .description import warnings as description_warnings
from catalog.models import PACKAGE_FIELDS

from .drafts import (
    LOCKED_KEYS,
    PACKAGE,
    build_item,
    package_attributes,
    description_of,
    package_missing,
    available_for,
    brand_and_model,
    defaults_for,
    inventory_started,
    queue_for_posting,
    stock_by_product,
)
from .forms import CatalogDraftForm, DraftForm, ListingDefaultsForm
from .models import ListingDraft, ListingTemplate, MercadoLibreAccount, MeliListing, MeliListingProspect

READ_ONLY = "Only owners and admins can create Mercado Libre listings."
# Create listing → From a scraped listing posts these here (meli/prospect_views.py).
SCRAPED_ACTIONS = {"scraped_category", "scraped_link", "scraped_dismiss", "scraped_restore", "dismiss_selected", "restore_selected", "delete_selected"}


QUANTITY_ACTIONS = {"apply_quantities", "post", "post_all"}


def _apply_quantities(request, organization, stock):
    """The drafts list's quantity boxes (quantity-<pk>): all saved, or none when one doesn't fit.

    Returns ({pk: problem}, {pk: typed text} for every changed row, [saved drafts]). Only this organization's
    drafts that can still change; templates stay at 1. Saved without checking again: a ready draft stays ready.
    """
    from django.utils import timezone

    from .forms import _quantity_problem

    rows = (
        ListingDraft.objects.filter(organization=organization, template=False)
        .exclude(status__in=ListingDraft.LOCKED)
        .select_related("product", "combo")
        .prefetch_related("combo__items")
    )
    errors, typed, changed = {}, {}, []
    for draft in rows:
        raw = request.POST.get(f"quantity-{draft.pk}")
        if raw is None:
            continue
        raw = raw.strip()
        try:
            quantity = int(raw)
        except ValueError:
            quantity = 0
        if quantity == draft.quantity:
            continue
        typed[draft.pk] = raw[:10]
        problem = "At least 1." if quantity < 1 else _quantity_problem(quantity, available_for(draft, stock))
        if problem:
            errors[draft.pk] = problem
        else:
            draft.quantity = quantity
            changed.append(draft)
    if errors or not changed:
        return errors, typed, []
    now = timezone.now()
    for draft in changed:
        draft.updated_at = now
    ListingDraft.objects.bulk_update(changed, ["quantity", "updated_at"])
    return {}, {}, changed


def _saved_note(saved):
    if not saved:
        return "Nothing to apply: the quantities are as they were."
    if len(saved) == 1:
        return f"Quantity saved: draft #{saved[0].pk} → {saved[0].quantity}."
    return f"{len(saved)} quantities saved."


def _scope(request):
    membership = membership_for(request.user)
    return membership.organization, can_edit_products(membership)


@require_app(AppAccess.App.CATALOG)
def meli_drafts(request):
    """New Mercado Libre listings: the defaults, add from a catalog URL, and post the ready ones."""
    from .jobs import dispatch_drafts

    organization, can_edit = _scope(request)
    if request.method == "POST" and not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    defaults = defaults_for(organization)
    stock = stock_by_product(organization)
    started = inventory_started(organization)
    connected = MercadoLibreAccount.objects.filter(organization=organization).exists()
    defaults_form = ListingDefaultsForm(instance=defaults, prefix="defaults")
    add_form = CatalogDraftForm(organization=organization, stock=stock, prefix="add")
    action = request.POST.get("action") if request.method == "POST" else ""
    if action in SCRAPED_ACTIONS:
        from .prospect_views import scraped_post

        return scraped_post(request, organization)
    quantity_errors, typed = {}, {}
    if action in QUANTITY_ACTIONS:
        # Typed quantities count before anything is posted; one that doesn't fit stops the whole click.
        quantity_errors, typed, saved = _apply_quantities(request, organization, stock)
        if quantity_errors:
            action = ""
        elif action == "apply_quantities":
            messages.success(request, _saved_note(saved))
            return redirect("meli_drafts")
    if action == "defaults":
        defaults_form = ListingDefaultsForm(request.POST, instance=defaults, prefix="defaults")
        if defaults_form.is_valid():
            defaults_form.save()
            # Drafts that follow the defaults were checked with the old ones.
            _recheck(organization, ListingDraft.objects.filter(organization=organization, use_defaults=True))
            return redirect("meli_drafts")
    elif action == "add" and started and connected:
        add_form = CatalogDraftForm(request.POST, organization=organization, stock=stock, prefix="add")
        if add_form.is_valid():
            draft = ListingDraft.objects.create(
                organization=organization,
                kind=ListingDraft.Kind.CATALOG,
                product=add_form.cleaned_data["product"],
                catalog_url=add_form.cleaned_data["url"],
                catalog_product_id=add_form.catalog_product_id,
                price=add_form.cleaned_data["price"],
                quantity=add_form.cleaned_data["quantity"],
                status=ListingDraft.Status.CHECKING,
                created_by=request.user,
            )
            dispatch_drafts(organization, "check", [draft.pk])
            return redirect("meli_drafts")
    elif action == "delete":
        # Drafts a job is posting right now stay; a posted listing stays on Mercado Libre either way.
        rows = ListingDraft.objects.filter(organization=organization, pk__in=_ids(request.POST.getlist("draft"))).exclude(
            status__in=(ListingDraft.Status.QUEUED, ListingDraft.Status.PUBLISHING)
        )
        count, _ = rows.delete()
        messages.success(request, f"{count} draft{'s' if count != 1 else ''} deleted.")
        return redirect("meli_drafts")
    elif action in {"post", "post_all"}:
        rows = ListingDraft.objects.filter(organization=organization, status=ListingDraft.Status.READY)
        if action == "post":
            rows = rows.filter(pk__in=_ids(request.POST.getlist("draft")))
        queued = queue_for_posting(
            organization, list(rows.values_list("pk", flat=True)), pause=bool(request.POST.get("pause_after"))
        )
        dispatch_drafts(organization, "publish", queued)
        return redirect("meli_drafts")
    drafts = list(
        ListingDraft.objects.filter(organization=organization).select_related("product", "combo").prefetch_related(
            "combo__items"
        )
    )
    for draft in drafts:
        draft.stock = available_for(draft, stock)
        draft.quantity_error = quantity_errors.get(draft.pk, "")
        draft.typed = typed.get(draft.pk)
    context = {
        "drafts": drafts,
        "busy": any(draft.status in ListingDraft.BUSY for draft in drafts),
        "ready_count": sum(draft.status == ListingDraft.Status.READY for draft in drafts),
        "defaults_form": defaults_form,
        "add_form": add_form,
        "started": started,
        "connected": connected,
        "can_edit": can_edit,
        "templates": ListingTemplate.objects.filter(
            organization=organization, state=ListingTemplate.State.READY
        ).order_by("category_id"),
        "ai": ai_enabled(),
        # One way to start at a time: the other forms stay behind their tabs.
        "start": "link" if action == "add" else (
            request.GET.get("start") if request.GET.get("start") in {"product", "group", "template", "link", "scraped"} else "product"
        ),
        "active_tab": "meli_new",
    }
    if context["start"] == "group" and can_edit:
        from .group_views import group_start_context

        context.update(group_start_context(organization, request.GET.get("group")))
    if context["start"] == "scraped" and can_edit and connected and started:
        from .prospect_views import scraped_context

        context.update(scraped_context(request, organization, stock, connected, started))
    if request.GET.get("poll") == "drafts" and request.headers.get("HX-Request") == "true":
        return render(request, "meli/_drafts.html", context)
    return render(request, "meli/drafts.html", context)


@require_app(AppAccess.App.CATALOG)
def meli_draft(request, pk):
    """One draft: price, quantity, and the defaults or its own settings. Saving checks it again."""
    from .jobs import dispatch_drafts

    organization, can_edit = _scope(request)
    draft = get_object_or_404(
        ListingDraft.objects.select_related("product__product_model__brand", "combo"), organization=organization, pk=pk
    )
    if request.method == "POST" and not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    if request.GET.get("poll") == "state" and draft.status in ListingDraft.BUSY:
        # #draft-state polls while the worker checks or posts; nothing to swap until it's done.
        return HttpResponse(status=204)
    if request.method == "POST" and request.POST.get("action") == "post":
        return _post_from_page(request, organization, draft)
    regular = draft.regular()
    attributes = dict(draft.attributes or {})
    attributes_error = ""
    available = available_for(draft, stock_by_product(organization))
    defaults = defaults_for(organization)
    initial = {}
    if draft.use_defaults:
        # Unticking "Use the defaults" starts from them.
        initial = {name: getattr(defaults, name) for name in ListingDraft.SETTING_FIELDS}
    scraped = MeliListingProspect.objects.filter(organization=organization, draft=draft).first()
    pictures = _picture_kwargs(draft, scraped)
    form = DraftForm(instance=draft, initial=initial, available=available, **pictures)
    parts = draft.description_parts or [{"product": True}]
    if request.method == "POST" and not draft.locked():
        if request.POST.get("action") == "delete":
            draft.delete()
            messages.success(request, f"Draft #{pk} deleted.")
            return redirect("meli_drafts")
        form = DraftForm(request.POST, instance=draft, available=available, **pictures)
        if regular:
            if request.POST.get("desc_present"):
                parts = parts_from(request.POST, organization)
            attributes = posted_attributes(request.POST)
            try:
                validate_attributes(attributes)
            except ValidationError as error:
                attributes_error = " ".join(error.messages)
        if form.is_valid() and not attributes_error:
            saved = form.save(commit=False)
            if regular and draft.source_item_id and request.POST.get("keep_family_present"):
                _keep_family(organization, saved, bool(request.POST.get("keep_family")))
            if regular:
                saved.attributes = attributes
                saved.description_parts = parts
                if draft.product_id and request.POST.get("save_to_product"):
                    _save_to_product(draft.product, attributes)
            saved.status = ListingDraft.Status.CHECKING
            saved.error = ""
            saved.error_details = {}
            saved.save()
            dispatch_drafts(organization, "check", [saved.pk])
            # The answer shows here: #draft-state polls until the check is done, then offers Post.
            return redirect("meli_draft", pk=saved.pk)
    return render(
        request,
        "meli/draft.html",
        {
            "draft": draft,
            "form": form,
            "defaults": defaults,
            "available": available,
            "can_edit": can_edit and not draft.locked(),
            # The scraped listing this draft started from: the competitor shown under the price.
            "scraped": scraped,
            **_family_context(draft),
            "source_family": _source_family_name(organization, draft),
            "link_choices": _link_choices(organization) if can_edit and draft.fast() and not draft.locked() else [],
            "picture_options": _picture_rows(draft, pictures),
            "ready_missing": _ready_missing(organization, draft) if can_edit and not draft.locked() else [],
            **(_fix_context(draft) if fix_offered(draft, can_edit and not draft.locked()) else {}),
            "fix_count": sum(
                len(value) if key == "attributes" and isinstance(value, dict) else 1
                for key, value in (draft.overrides or {}).items()
            ),
            **(_attributes_context(organization, draft, attributes, attributes_error, copy_pending=_copy_pending(request),
                                   prospect_pending=_copy_pending(request, "prospect"))
               if regular else {}),
            **(_description_context(organization, draft, parts) if regular else {}),
            "active_tab": "meli_new",
        },
    )


def _link_choices(organization):
    from .link_views import link_choices

    return link_choices(organization)


def _source_family_name(organization, draft):
    """The family name of the item a regular draft was copied from, for "Keep in the same listing"; "" otherwise."""
    if not (draft.source_item_id and draft.regular()) or draft.locked():
        return ""
    from .variations import source_family

    return draft.family_name or source_family(organization, draft.source_item_id)[1]


def _keep_family(organization, draft, keep):
    """Keep in the same listing: a copy joins its source item's family, or leaves it to be its own listing."""
    from .variations import source_family

    if keep and not draft.family_id:
        draft.family_id, draft.family_name = source_family(organization, draft.source_item_id)
        if draft.family_name:
            draft.title = draft.family_name.strip()
    elif not keep and draft.family_id:
        draft.family_id, draft.family_name = "", ""


def _family_context(draft):
    """A posted variation: whether Mercado Libre put it in its family's listing."""
    if not (draft.family_id and draft.item_id):
        return {}
    from .variations import family_state

    state, members = family_state(draft)
    return {"family_state": state, "family_members": members}


LISTING_SENT = "meli_listing_sent"


def _post_from_page(request, organization, draft):
    """Post on the draft page: queue it, then go back to its product or combo, where the listing shows up.

    The product page then offers the next scraped listing (LISTING_SENT in the session).
    """
    from .jobs import dispatch_drafts

    queued = queue_for_posting(organization, [draft.pk], pause=bool(request.POST.get("pause_after")))
    if not queued:
        messages.warning(request, "Only a ready draft can be posted. Save and check it first.")
        return redirect("meli_draft", pk=draft.pk)
    dispatch_drafts(organization, "publish", queued)
    messages.success(request, f"Listing sent to Mercado Libre{' (paused)' if request.POST.get('pause_after') else ''}.")
    if draft.kind == ListingDraft.Kind.FAST:
        return redirect("meli_drafts")
    if draft.product_id:
        request.session[LISTING_SENT] = str(draft.product_id)
    return redirect(draft.listed_url())


def _ready_missing(organization, draft):
    """What the draft's product still lacks before it can post, in words, for the Fill in notice.

    Product drafts only: a combo's stock is its components', and a fast draft has its own fields.
    A catalog draft whose catalog product gave the whole package doesn't need the product's.
    """
    from .ready_views import gaps

    if not draft.product_id or draft.kind == ListingDraft.Kind.FAST:
        return []
    found = gaps(organization, draft.product)
    package = found["package"]
    if draft.kind == ListingDraft.Kind.CATALOG and all(key in (draft.catalog_package or {}) for key, _f, _u in PACKAGE):
        package = []
    missing = []
    if package:
        missing.append("the package weight and size")
    if found["first_count"]:
        missing.append("a first stock count")
    elif found["stock"]:
        missing.append("stock in the Depósito")
    return missing


def _description_context(organization, draft, parts):
    """The composer: the copy on offer, the pieces in order, and the text they make."""
    from catalog.models import CopyBlock

    listed = draft.listed()
    offered = blocks_for(organization, listed)
    by_id = {row.pk: row for row in offered}
    missing = [part["block"] for part in parts if "block" in part and part["block"] not in by_id]
    # A block placed earlier that no longer fits the category still shows; it's this organization's.
    for row in CopyBlock.objects.filter(organization=organization, pk__in=missing):
        by_id[row.pk] = row
    pieces = []
    for part in parts:
        if part.get("product"):
            pieces.append({"type": "product"})
        elif part.get("summary"):
            pieces.append({"type": "summary"})
        elif "block" in part and part["block"] in by_id:
            pieces.append({"type": "block", "block": by_id[part["block"]]})
        elif "text" in part:
            pieces.append({"type": "text", "text": part["text"]})
    preview = compose(ListingDraft(organization=organization, kind=draft.kind, product=draft.product, combo=draft.combo,
                                   title=draft.title, description_parts=parts or [{"product": True}]), by_id)
    return {
        "copy_blocks": offered,
        "copy_kinds": CopyBlock.Kind.choices,
        "pieces": pieces,
        "product_text": description_of(listed),
        "summary_text": summary_of(listed),
        "is_combo": draft.combo_id is not None,
        "copy_bodies": {str(row.pk): row.body for row in by_id.values()}
        | {"product": description_of(listed), "summary": summary_of(listed)},
        "preview": preview,
        "description_warnings": description_warnings(preview),
        "description_limit": LIMIT,
        "text_limit": TEXT_LIMIT,
    }


# Sent from the product (brand, model, GTIN) or from their own fields: not asked in the guided form.
NOT_GUIDED = {"BRAND", "MODEL", "GTIN", "EMPTY_GTIN_REASON"}
NUMBER_AND_UNIT = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(.*?)\s*$")


def posted_attributes(post):
    """A draft's attributes from its form: the guided fields and the free rows, empty ones left out.

    A number_unit field posts its number as attr_value and its unit as unit_<ID>: "30" + "mL" is "30 mL".
    """
    attributes = {}
    for key, value in attributes_from(post).items():
        if isinstance(value, str) and not value:
            continue
        unit = (post.get(f"unit_{key}") or "").strip()
        if unit and not isinstance(value, (bool, list)):
            value = f"{value} {unit}"
        attributes[key] = value
    for key in post.getlist("attr_omit"):
        # Left out: stored as null, so the product's value isn't sent either.
        if isinstance(key, str) and key.strip():
            attributes[key.strip()[:64]] = None
    return attributes


def not_guided(draft):
    """Attributes the guided form doesn't ask for: a product's brand, model and GTIN come from the product.

    A fast listing has no product, so it asks for them too.
    """
    return set() if draft.fast() else NOT_GUIDED


def guided_fields(draft, attributes):
    """The category's attributes as form fields: (required, recommended, free rows).

    Each field: the schema item plus its value (the draft's, else the product's), and for number_unit its
    number and unit. Free rows are the draft's attributes the guided fields don't cover.
    """
    from .drafts import OWN_ATTRIBUTES, TAX_DEFAULTS

    listed = draft.listed()
    # IVA 21 % and Impuesto interno 0 % unless the product says otherwise: what build_item sends.
    product_values = {**TAX_DEFAULTS, **dict(getattr(listed, "attributes", None) or {})}
    skipped = not_guided(draft)
    required, recommended, guided = [], [], set()
    for item in draft.category_schema or []:
        if item.get("hidden") or item["id"] in OWN_ATTRIBUTES or item["id"] in skipped:
            continue
        guided.add(item["id"])
        omitted = item["id"] in attributes and attributes[item["id"]] is None
        value = "" if omitted else attributes.get(item["id"], product_values.get(item["id"], ""))
        text = attribute_rows({"value": value})[0][1]
        field = {**item, "value": text, "number": "", "unit": "", "omitted": omitted}
        if item.get("type") == "number_unit" and item.get("units"):
            match = NUMBER_AND_UNIT.match(text)
            if match:
                field["number"] = match.group(1)
                field["unit"] = next((unit for unit in item["units"] if unit.lower() == match.group(2).lower()), "")
            field["unit"] = field["unit"] or item.get("default_unit") or item["units"][0]
        if item.get("values"):
            field["choice"] = next((option for option in item["values"] if option.lower() == text.lower()), "")
        (required if item.get("required") else recommended).append(field)
    free = {key: value for key, value in attributes.items() if key not in guided and value is not None}
    return required, recommended, attribute_rows(free)


def copy_sources(organization, draft):
    """This organization's listings in the draft's category to copy from: the template first, then newest."""

    if not draft.category_id or not draft.category_schema:
        return []
    template = (
        ListingTemplate.objects.filter(organization=organization, category_id=draft.category_id)
        .exclude(state=ListingTemplate.State.FAILED)
        .values_list("item_id", flat=True)
        .first()
    )
    rows = (
        MeliListing.objects.filter(organization=organization, category_id=draft.category_id)
        .exclude(item_id=draft.item_id or "-")
        .only("pk", "item_id", "title", "seller_sku", "status", "thumbnail", "meli_updated_at")
        .order_by("-meli_updated_at", "item_id")[:60]
    )
    sources, seen = [], set()
    for row in rows:
        if row.item_id in seen:
            continue
        seen.add(row.item_id)
        row.is_template = row.item_id == template
        sources.append(row)
    sources.sort(key=lambda row: not row.is_template)
    return sources[:30]


def _copy_pending(request, name="copy"):
    """What a new draft copies once its attributes load: a template's listing (?copy=<pk>) or a prospect (?prospect=<pk>)."""
    value = request.GET.get(name) if request.method == "GET" else ""
    return int(value) if value and value.isdigit() else None


def _attributes_context(organization, draft, attributes, error, **extra):
    """The regular draft's attributes: Mercado Libre's own fields for its category, then free rows."""
    from vimple.ai import enabled

    from .drafts import listed_as_generic

    if "missing" in extra:
        missing, wrong = extra.pop("missing"), extra.pop("wrong")
    else:
        missing, wrong = _problems(organization, draft)
    copied = extra.pop("copied", {})
    required, recommended, free = guided_fields(draft, attributes)
    for field in required + recommended:
        if field["id"] in copied:
            field["copied"] = copied[field["id"]]
    variation = _variation_context(draft, required, recommended)
    ai = enabled()
    return {
        "copy_sources": copy_sources(organization, draft) if ai and not draft.template else [],
        # A draft started from a prospect can copy it again, e.g. after its category changed.
        "copy_prospect": MeliListingProspect.objects.filter(organization=organization, draft=draft)
        .only("pk", "title", "external_id", "category_id", "category_path").first() if ai and not draft.template else None,
        "attributes": free,
        "guided_required": [field for field in required if not field.get("variation_key")],
        "guided_recommended": [field for field in recommended if not field.get("variation_key")],
        **variation,
        "missing": missing,
        "wrong": wrong,
        "generic": listed_as_generic(draft),
        "attributes_error": error,
        "ai": ai,
        **extra,
    }


def _variation_context(draft, required, recommended):
    """The fields that make a variation, shown first in their own box, and the family strip under them."""
    from .drafts import picture_urls
    from .variations import draft_variation, sibling_strip, strip_of

    if not draft.category_schema:
        return {}
    keys, members = draft_variation(draft)
    by_id = {field["id"]: field for field in required + recommended}
    fields = [by_id[key] for key in keys if key in by_id]
    for field in fields:
        field["variation_key"] = True
    if not fields:
        return {}
    pictures = picture_urls(draft) if draft.regular() else []
    return {
        "guided_variation": fields,
        "family_strip": strip_of(members, [field["id"] for field in fields])
        + sibling_strip(draft, [field["id"] for field in fields]),
        "variation_family_name": draft.family_name.strip(),
        "variation_picture": pictures[0] if pictures else "",
    }


def _recheck(organization, rows):
    from .jobs import dispatch_drafts

    rows = rows.exclude(status__in=ListingDraft.LOCKED).exclude(status=ListingDraft.Status.CHECKING)
    ids = list(rows.values_list("pk", flat=True))
    ListingDraft.objects.filter(pk__in=ids).update(status=ListingDraft.Status.CHECKING, error="", error_details={})
    dispatch_drafts(organization, "check", ids)


def _ids(values):
    ids = []
    for value in values:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    return ids


PACKAGE_FIRST = "Fill in the package weight and size first."
CONNECT_FIRST = "Connect Mercado Libre to list it."


def _actions_context(organization, listed, can_edit, **objects):
    reason = _listable(organization, listed)
    template = None
    if not reason and listed.listing_category_id:
        template = ListingTemplate.objects.filter(
            organization=organization, category_id=listed.listing_category_id, state=ListingTemplate.State.READY
        ).first()
    from catalog.models import Combo

    from .listing_views import listing_counts, listing_summary

    is_combo = isinstance(listed, Combo)
    counts = listing_counts(organization, combos=[listed]) if is_combo else listing_counts(organization, [listed])
    return {**objects, "can_edit": can_edit, "reason": reason, "package_first": reason == PACKAGE_FIRST,
            "template": template, "listed": listed, "is_combo": is_combo,
            "listing_summary": listing_summary(counts.get(("combo" if is_combo else "product", listed.pk), {}))}


def _listable(organization, listed, stock=None, connected=None, started=None):
    """Why this product or combo can't get a listing yet, or "" when it can.

    A list of rows passes stock, connected and started, read once for all of them.
    """
    from catalog.models import Combo

    if connected is None:
        connected = MercadoLibreAccount.objects.filter(organization=organization).exists()
    if not connected:
        return CONNECT_FIRST
    if not (inventory_started(organization) if started is None else started):
        return "Count your stock first to list it."
    if not listed.list_price:
        return "Set a price first."
    if package_missing(listed):
        return PACKAGE_FIRST
    if stock is None:
        stock = stock_by_product(organization)
    if isinstance(listed, Combo):
        if listed.can_make(stock) < 1:
            return "Not enough stock in the Depósito to make one."
    elif stock.get(listed.pk, 0) < 1:
        return "No stock in the Depósito to list."
    return ""


PICK_LIMIT = 20


@require_app(AppAccess.App.CATALOG)
def meli_listing_pick(request):
    """Create listing's search: this organization's products and combos, each with its button or why not yet."""
    from django.db.models import Q

    from catalog.models import Combo, MasterProduct

    organization, can_edit = _scope(request)
    query = (request.GET.get("q") or "").strip()[:100]
    template = None
    if request.GET.get("template"):
        template = get_object_or_404(
            ListingTemplate, organization=organization, pk=request.GET["template"], state=ListingTemplate.State.READY
        )
    products = (
        MasterProduct.objects.filter(organization=organization)
        .exclude(status=MasterProduct.Status.ARCHIVED)
        .select_related("product_model")
    )
    combos = Combo.objects.filter(organization=organization).exclude(status=Combo.Status.ARCHIVED).prefetch_related(
        "items"
    )
    if query:
        products = products.filter(Q(title__icontains=query) | Q(sku__icontains=query))
        combos = combos.filter(Q(title__icontains=query) | Q(sku__icontains=query))
    rows = list(products.order_by("title")[:PICK_LIMIT]) + list(combos.order_by("title")[:PICK_LIMIT])
    if template is not None:
        # The template's own category first: its attributes fit them best.
        rows.sort(key=lambda row: row.listing_category_id != template.category_id)
    rows = rows[:PICK_LIMIT]
    stock = stock_by_product(organization)
    connected = MercadoLibreAccount.objects.filter(organization=organization).exists()
    started = inventory_started(organization)
    from .listing_views import listing_counts, listing_summary

    counts = listing_counts(
        organization,
        [row for row in rows if not isinstance(row, Combo)],
        [row for row in rows if isinstance(row, Combo)],
    )
    for row in rows:
        row.is_combo = isinstance(row, Combo)
        row.listing_summary = listing_summary(counts.get(("combo" if row.is_combo else "product", row.pk), {}))
        row.reason = _listable(organization, row, stock, connected, started)
        row.stock = row.can_make(stock) if row.is_combo else stock.get(row.pk, 0)
    return render(
        request,
        "meli/_pick.html",
        {"rows": rows, "query": query, "template": template, "can_edit": can_edit, "package_first": PACKAGE_FIRST},
    )


LISTED_LIMIT = 50
LISTED_ORDER = {"active": 0, "paused": 1}


@require_app(AppAccess.App.CATALOG)
def meli_listed(request):
    """One product's or combo's Mercado Libre listings, for the dialog behind its "2 active, 1 paused"."""
    from django.db.models import Case, Value, When

    from catalog.models import Combo, MasterProduct

    organization, _can_edit = _scope(request)
    if request.GET.get("combo"):
        listed = get_object_or_404(Combo, organization=organization, pk=request.GET["combo"])
        rows = MeliListing.objects.filter(organization=organization, combo=listed)
    else:
        listed = get_object_or_404(MasterProduct, organization=organization, pk=request.GET.get("product"))
        rows = MeliListing.objects.filter(organization=organization, product=listed)
    # Active first, then paused, then the rest.
    rank = Case(*(When(status=status, then=Value(order)) for status, order in LISTED_ORDER.items()), default=Value(2))
    rows = list(rows.order_by(rank, "-synced_at", "item_id", "variation_id")[: LISTED_LIMIT + 1])
    templates = set(
        ListingTemplate.objects.filter(
            organization=organization, item_id__in={row.item_id for row in rows}
        ).values_list("item_id", flat=True)
    )
    for row in rows:
        row.is_template = row.item_id in templates
    return render(
        request,
        "meli/_listed.html",
        {"listed": listed, "rows": rows[:LISTED_LIMIT], "more": len(rows) > LISTED_LIMIT},
    )


def _chosen_template(organization, request):
    """The template a draft starts from (Create listing → From a template), or None."""
    if not request.POST.get("template"):
        return None
    return get_object_or_404(
        ListingTemplate, organization=organization, pk=request.POST["template"], state=ListingTemplate.State.READY
    )


def _open_draft(organization, draft, template):
    """The new draft's page; from a template, it copies the template's attributes once they load."""
    url = reverse("meli_draft", args=[draft.pk])
    source = template and MeliListing.objects.filter(organization=organization, item_id=template.item_id).first()
    if source:
        url += f"?copy={source.pk}"
    return redirect(url)


@require_app(AppAccess.App.CATALOG)
def meli_product_actions(request, pk):
    """The product page's Mercado Libre buttons, loaded by htmx so catalog never imports meli."""
    from catalog.models import MasterProduct

    organization, can_edit = _scope(request)
    product = get_object_or_404(MasterProduct, organization=organization, pk=pk)
    competitors = list(
        MeliListingProspect.objects.filter(organization=organization, product=product)
        .exclude(status=MeliListingProspect.Status.DISMISSED)
        .order_by("-updated_at")
        .only("title", "external_id", "url", "seller", "price", "category_id", "category_path")[:10]
    )
    context = _actions_context(organization, product, can_edit, product=product)
    # Create listing starts from the newest linked scraped listing: its category and characteristics.
    context["from_scraped"] = next((row for row in competitors if row.category_id), None)
    context["fixable"] = can_edit and bool(context["reason"]) and context["reason"] != CONNECT_FIRST
    context["progress"] = _draft_progress(organization, product)
    if can_edit and request.session.get(LISTING_SENT) == str(product.pk):
        from .import_views import _unlinked

        waiting = _unlinked(organization)
        context["next_scraped"] = waiting.order_by("-updated_at").first()
        context["scraped_left"] = waiting.count() if context["next_scraped"] else 0
    return render(request, "meli/_product_actions.html", {**context, "competitors": competitors})


PROGRESS_SHOWN = (
    ListingDraft.Status.CHECKING, ListingDraft.Status.READY, ListingDraft.Status.NEEDS_FIX,
    ListingDraft.Status.QUEUED, ListingDraft.Status.PUBLISHING, ListingDraft.Status.FAILED,
)


def _draft_progress(organization, product):
    """The product's newest draft while it isn't published yet: posting, refused or waiting to post."""
    return (
        ListingDraft.objects.filter(organization=organization, product=product, status__in=PROGRESS_SHOWN)
        .order_by("-updated_at")
        .only("pk", "status", "error", "updated_at")
        .first()
    )


@require_app(AppAccess.App.CATALOG)
def meli_product_progress(request, pk):
    """The product card's draft line, polled while a draft is checked or posted (204 until it changes)."""
    from catalog.models import MasterProduct

    organization, _can_edit = _scope(request)
    product = get_object_or_404(MasterProduct, organization=organization, pk=pk)
    progress = _draft_progress(organization, product)
    if progress is not None and progress.status == request.GET.get("status"):
        return HttpResponse(status=204)
    if progress is None or progress.status == ListingDraft.Status.PUBLISHED:
        # Posted: the card reads its listings again.
        response = HttpResponse(status=204)
        response["HX-Refresh"] = "true"
        return response
    return render(request, "meli/_product_progress.html", {"product": product, "progress": progress})


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_draft_from_product(request, pk):
    """A draft for one product: a regular listing, or in its catalog when it came from one."""
    from catalog.models import MasterProduct

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    product = get_object_or_404(MasterProduct, organization=organization, pk=pk)
    reason = _listable(organization, product)
    if reason:
        return HttpResponseBadRequest(reason)
    template = _chosen_template(organization, request)
    in_catalog = request.POST.get("kind") == "catalog" and product.meli_catalog_product_id and template is None
    # A scraped listing linked to this product gives the draft its category, then its characteristics.
    prospect = None
    chosen = _ids([request.POST.get("prospect")])
    if chosen and template is None and not in_catalog:
        # Only this organization's scraped listings linked to this product; any other id is ignored.
        prospect = (
            MeliListingProspect.objects.filter(organization=organization, product=product, pk=chosen[0])
            .exclude(status=MeliListingProspect.Status.DISMISSED)
            .first()
        )
    draft = product_draft(
        organization, product, request.user, template, in_catalog,
        category_id=prospect.category_id if prospect else "", prospect=prospect,
    )
    if prospect is not None:
        prospect.draft = draft
        prospect.status = MeliListingProspect.Status.DRAFTED
        prospect.save(update_fields=["draft", "status", "updated_at"])
        return redirect(f"{reverse('meli_draft', args=[draft.pk])}?prospect={prospect.pk}")
    return _open_draft(organization, draft, template)


def product_draft(organization, product, user, template=None, in_catalog=False, category_id="", price=None, prospect=None,
                  catalog_product_id="", fields=None):
    """A new draft for one product, saved and sent to be checked: a regular listing, or in its catalog.

    category_id and price (a scraped listing's) win over the product's; so does catalog_product_id
    (a scraped catalog page's) over the product's own catalog product.
    """
    from .jobs import dispatch_drafts

    draft = ListingDraft(
        organization=organization,
        kind=ListingDraft.Kind.CATALOG if in_catalog else ListingDraft.Kind.PRODUCT,
        product=product,
        price=price or product.list_price,
        quantity=1,
        category_id=product.listing_category_id,
        created_by=user,
    )
    if in_catalog:
        draft.catalog_product_id = catalog_product_id or product.meli_catalog_product_id
        draft.catalog_url = f"https://www.mercadolibre.com.ar/p/{draft.catalog_product_id}"
    if template is not None:
        draft.category_id = template.category_id
    elif category_id and not in_catalog:
        draft.category_id = category_id
    if not in_catalog:
        # A product with no description of its own starts from the scraped listing's, when there is one.
        draft.description_parts = with_scraped(default_parts(organization, product), prospect, product)
    # A group's settings (family name, category, the variation value), set before the first check.
    for name, value in (fields or {}).items():
        setattr(draft, name, value)
    draft.status = ListingDraft.Status.CHECKING
    draft.save()
    dispatch_drafts(organization, "check", [draft.pk])
    return draft


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_draft_ai(request, pk):
    """AI values for the attributes a regular draft is missing, shown in its editor. Nothing is saved."""
    from catalog.suggest import fill_attributes
    from vimple import ai

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    draft = get_object_or_404(
        ListingDraft.objects.select_related("product__product_model__brand", "combo"), organization=organization, pk=pk
    )
    if draft.locked():
        return HttpResponseForbidden("Posted drafts can't change.")
    attributes = posted_attributes(request.POST)
    draft.attributes = attributes
    missing, wrong = _problems(organization, draft)
    asked = _to_fill(organization, draft)
    note = ""
    try:
        listed = draft.listed()
        brand, _model = brand_and_model(listed)
        filled = fill_attributes(listed.title, brand, {**listed.attributes, **attributes}, asked)
    except ai.SuggestionFailed:
        filled, note = {}, "The suggestion didn't come through; fill them in yourself."
    if asked and not filled and not note:
        note = "No confident values: fill them in yourself."
    rows = {**attributes, **{item["id"]: filled[item["id"]] for item in asked if item["id"] in filled}}
    return render(
        request,
        "meli/_draft_attributes.html",
        {"draft": draft, "can_edit": True,
         **_attributes_context(organization, draft, rows, "", ai_note=note, missing=missing, wrong=wrong)},
    )


def _to_fill(organization, draft):
    from .drafts import attributes_to_fill, build_item, settings_of

    if not draft.regular():
        return []
    omitted = {key for key, value in (draft.attributes or {}).items() if value is None}
    asked = attributes_to_fill(draft, build_item(draft, settings_of(draft, defaults_for(organization))))
    return [item for item in asked if item["id"] not in omitted]


def _problems(organization, draft):
    """(missing, wrong) attributes of a regular draft: what Mercado Libre needs, and values not on its list."""
    from .drafts import build_item, invalid_values, missing_attributes, settings_of

    if not draft.regular():
        return [], []
    body = build_item(draft, settings_of(draft, defaults_for(organization)))
    return missing_attributes(draft, body), invalid_values(draft, body)


@require_app(AppAccess.App.CATALOG)
def meli_combo_actions(request, pk):
    """The combo page's Mercado Libre button, loaded by htmx so catalog never imports meli."""
    from catalog.models import Combo

    organization, can_edit = _scope(request)
    combo = get_object_or_404(Combo, organization=organization, pk=pk)
    return render(
        request,
        "meli/_combo_actions.html",
        _actions_context(organization, combo, can_edit, combo=combo),
    )


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_draft_from_combo(request, pk):
    """A regular listing draft for one combo, with SELLER_SKU = the combo's SKU."""
    from catalog.models import Combo

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    combo = get_object_or_404(Combo, organization=organization, pk=pk)
    reason = _listable(organization, combo)
    if reason:
        return HttpResponseBadRequest(reason)
    template = _chosen_template(organization, request)
    draft = combo_draft(organization, combo, request.user, template=template)
    return _open_draft(organization, draft, template)


def combo_draft(organization, combo, user, template=None, fields=None):
    """A new regular draft for one combo, saved and sent to be checked. fields: a group's settings."""
    from .jobs import dispatch_drafts

    draft = ListingDraft(
        organization=organization,
        kind=ListingDraft.Kind.COMBO,
        combo=combo,
        price=combo.list_price,
        quantity=1,
        category_id=template.category_id if template else combo.meli_category_id,
        description_parts=default_parts(organization, combo),
        created_by=user,
    )
    for name, value in (fields or {}).items():
        setattr(draft, name, value)
    draft.status = ListingDraft.Status.CHECKING
    draft.save()
    dispatch_drafts(organization, "check", [draft.pk])
    return draft


def _save_to_product(product, attributes):
    """The draft's attributes become the product's too, so its next listing starts complete.

    Listing-only values (brand Generic, the GTIN reason, SKU, package) stay on the draft.
    """
    from .drafts import OWN_ATTRIBUTES

    kept = {key: value for key, value in attributes.items() if key not in OWN_ATTRIBUTES and key not in NOT_GUIDED}
    # A value left out on the draft leaves the product too.
    merged = {key: value for key, value in {**(product.attributes or {}), **kept}.items() if value is not None}
    if merged == product.attributes:
        return
    validate_attributes(merged)
    product.attributes = merged
    product.save(update_fields=["attributes", "updated_at"])


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_draft_copy(request, pk):
    """Values for the draft's empty attributes, by AI from one of this organization's listings or a scraped listing.

    Reads the listing as stored by the sync, or the scraped JSON: no Mercado Libre call. Nothing is saved.
    """
    from catalog.suggest import adapt_attributes
    from vimple import ai

    from .drafts import OWN_ATTRIBUTES

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    draft = get_object_or_404(
        ListingDraft.objects.select_related("product__product_model__brand", "combo"), organization=organization, pk=pk
    )
    if draft.locked() or not draft.regular():
        return HttpResponseForbidden("Posted drafts can't change.")
    attributes = posted_attributes(request.POST)
    draft.attributes = attributes
    schema = {item["id"]: item for item in draft.category_schema or []}
    listed = draft.listed()
    current = {**(getattr(listed, "attributes", None) or {}), **attributes}
    brand, _model = brand_and_model(listed)
    model = getattr(listed, "product_model", None)
    target = {
        "title": listed.title[:300],
        "brand": brand,
        "description": ((model.description if model else listed.description) or "")[:1500],
        "attributes": current,
    }

    def empty(key):
        # Only what this category asks for and the draft doesn't have yet; never the other item's identity.
        return (key in schema and key not in OWN_ATTRIBUTES and key not in not_guided(draft)
                and not schema[key].get("hidden") and current.get(key) in (None, "") and key not in attributes)

    copied, dropped, note = {}, {}, ""
    if request.POST.get("prospect"):
        # A scraped listing: AI fills every empty field its title and characteristics state.
        from catalog.suggest import fill_from_scraped

        source = get_object_or_404(MeliListingProspect, organization=organization, pk=request.POST["prospect"])
        offered = [
            {"id": key, "name": item["name"], "value_type": item.get("type", ""), "allowed_values": (item.get("values") or [])[:150]}
            for key, item in schema.items() if empty(key)
        ]
        characteristics = source.characteristics()
        if not offered:
            note = "Every field here already has a value."
        elif not characteristics and not source.title:
            note = f"Nothing to copy from “{source.external_id}”: it has no title or characteristics."
        else:
            try:
                copied, dropped = fill_from_scraped(
                    {"title": source.title[:300], "characteristics": characteristics}, target, offered, schema
                )
            except ai.SuggestionFailed:
                note = "The copy didn't come through; try again or fill them in yourself."
            if not note and not copied and not dropped:
                note = f"Nothing to copy from “{source.title}”: it doesn't state any of the fields still empty here."
    else:
        source = get_object_or_404(MeliListing, organization=organization, pk=request.POST.get("listing"))
        offered = []
        for attribute in source.payload.get("attributes") or []:
            key = str(attribute.get("id") or "") if isinstance(attribute, dict) else ""
            value = " ".join(str(attribute.get("value_name") or "").split())[:200] if key else ""
            if value and empty(key):
                offered.append({"id": key, "name": str(attribute.get("name") or schema[key]["name"])[:100], "value": value})
        if not offered:
            note = f"Nothing to copy from “{source.title}”: it has no values for the fields still empty here."
        else:
            try:
                copied, dropped = adapt_attributes(source.title, offered, target, schema)
            except ai.SuggestionFailed:
                note = "The copy didn't come through; try again or fill them in yourself."
    names = {item["id"]: item["name"] for item in offered}
    rows = {**attributes, **copied}
    return render(
        request,
        "meli/_draft_attributes.html",
        {
            "draft": draft,
            "can_edit": True,
            "copy_note": note,
            "copy_dropped": [(names[key], reason) for key, reason in dropped.items() if key in names],
            "copy_count": len(copied),
            "copy_source": source.title,
            **_attributes_context(organization, draft, rows, "", copied={key: source.title for key in copied}),
        },
    )


FIXABLE = (ListingDraft.Status.NEEDS_FIX, ListingDraft.Status.FAILED)


def fix_offered(draft, can_edit):
    """Whether a draft's page offers a fix (edit the body by hand; with the AI key, a suggestion too):
    Mercado Libre refused it, and the body and answer were kept."""
    details = draft.error_details or {}
    return bool(
        can_edit
        and draft.status in FIXABLE
        and isinstance(details.get("sent"), dict)
        and isinstance(details.get("response"), dict)
    )


def _fix_context(draft, fix=None, note="", text=None):
    """The AI fix card: the stored suggestion while it's for the error on screen."""
    import json

    if fix is None:
        stored = draft.ai_fix or {}
        fix = stored if stored.get("error") == draft.error and stored.get("body") else {}
    if text is None:
        text = json.dumps(fix["body"], indent=2, ensure_ascii=False) if fix else ""
    sent = (draft.error_details or {}).get("sent") or {}
    return {
        "draft": draft,
        "fix": fix,
        "fix_note": note,
        "fix_text": text,
        "fix_offered": True,
        "fix_ai": ai_enabled(),
        # Edit by hand starts from what was sent.
        "sent_text": "" if text else json.dumps(sent, indent=2, ensure_ascii=False),
        "package_fix": package_refused(draft),
    }


def package_refused(draft):
    """Whether Mercado Libre's refusal is about the package (size or weight), on a draft whose package lives
    on its product or combo: the page then offers Change package. A fast draft has the fields on the page."""
    if draft.fast() or draft.listed() is None:
        return False
    import json

    details = draft.error_details or {}
    text = f"{draft.error} {json.dumps(details.get('response') or {})}".lower()
    # "The packaging attributes [seller_package_weight] are too small…", "package dimensions…"
    return "packag" in text


def _package_to_listed(draft, values, overrides):
    """Save package values to what the draft sells (a fast draft: itself) and drop the overrides they replace.

    A catalog product's own measures win over the product's in build_item, so there the value stays an
    override, written as the product's ("450 g"). overrides is changed in place. Returns what was saved to.
    """
    listed = draft if draft.fast() else draft.listed()
    for field, value in values.items():
        setattr(listed, field, value)
    listed.save(update_fields=[*values, "updated_at"])
    kept = draft.catalog_package or {}
    saved = {attribute["id"]: attribute for attribute in package_attributes(listed)}
    attributes = overrides.get("attributes") or {}
    for attribute_id, field, _unit in PACKAGE:
        if field not in values:
            continue
        if attribute_id in kept:
            attributes[attribute_id] = {"value_name": saved[attribute_id]["value_name"]}
        else:
            attributes.pop(attribute_id, None)
    if attributes:
        overrides["attributes"] = attributes
    else:
        overrides.pop("attributes", None)
    return listed


def _fixable(request, pk):
    organization, can_edit = _scope(request)
    if not can_edit:
        return organization, None, HttpResponseForbidden(READ_ONLY)
    draft = get_object_or_404(
        ListingDraft.objects.select_related("product__product_model__brand", "combo"), organization=organization, pk=pk
    )
    if draft.locked():
        return organization, draft, HttpResponseForbidden("Posted drafts can't change.")
    return organization, draft, None


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_draft_fix(request, pk):
    """Ask the AI for a corrected body after a refusal. Shown to review and edit; nothing is applied."""
    from django.utils import timezone

    from catalog.suggest import fix_listing
    from vimple import ai

    from .drafts import FixRefused, fix_changes, uses_user_products

    organization, draft, refused = _fixable(request, pk)
    if refused:
        return refused
    if not fix_offered(draft, True):
        return HttpResponseBadRequest("Mercado Libre hasn't refused this draft.")
    if not ai_enabled():
        return HttpResponseBadRequest("The AI isn't set up.")
    sent = draft.error_details["sent"]
    listed = draft.listed()
    brand, _model = brand_and_model(listed)
    try:
        body, notes = fix_listing(
            sent,
            draft.error_details["response"],
            draft.category_schema,
            uses_user_products(organization),
            listed.title,
            brand,
            listed.attributes,
            {name: str(getattr(listed, name)) for name in PACKAGE_FIELDS if getattr(listed, name) is not None},
            reference=_scraped_reference(organization, draft),
            note=request.POST.get("ai_note", ""),
        )
        # The fields Vimple owns stay as sent, whatever the AI wrote.
        body = {**{key: value for key, value in body.items() if key not in LOCKED_KEYS},
                **{key: sent[key] for key in LOCKED_KEYS if key in sent}}
        sku = next((a for a in sent.get("attributes") or [] if a.get("id") == "SELLER_SKU"), None)
        attributes = [a for a in body.get("attributes") or [] if not (isinstance(a, dict) and a.get("id") == "SELLER_SKU")]
        body["attributes"] = ([sku] if sku else []) + attributes
        changes = fix_changes(sent, body, notes)
    except ai.SuggestionFailed:
        return render(request, "meli/_ai_fix.html", _fix_context(draft, {}, "The suggestion didn't come through. Try again."))
    except FixRefused:
        return render(request, "meli/_ai_fix.html", _fix_context(draft, {}, "The AI answered with something that isn't a listing. Try again."))
    if not changes:
        return render(request, "meli/_ai_fix.html", _fix_context(draft, {}, "The AI found nothing to change. Fix it by hand, or report the error."))
    fix = {
        "error": draft.error,
        "body": body,
        "changes": changes,
        "package": any(change["field"].startswith("SELLER_PACKAGE_") for change in changes),
        "made_at": timezone.now().isoformat(),
    }
    draft.ai_fix = fix
    draft.save(update_fields=["ai_fix", "updated_at"])
    return render(request, "meli/_ai_fix.html", _fix_context(draft, fix))


def _picture_kwargs(draft, scraped):
    """The picture picker for a fast draft or one from a scraped listing: (url, source) in order, the draft's
    current pictures first, then the product's, then the scraped gallery. {} for any other draft."""
    from .drafts import pictures_of

    if not draft.regular() or not (draft.fast() or scraped or draft.source_item_id):
        return {}
    product = [] if draft.fast() else [url for url in pictures_of(draft.listed()) if url]
    gallery = scraped.gallery() if scraped else []
    current = list(draft.pictures or product)
    options, seen = [], set()
    for url in [*current, *product, *gallery]:
        if url and url not in seen:
            seen.add(url)
            source = "Product" if url in product else "Scraped" if url in gallery else "Copied" if url in (draft.pictures or []) and draft.source_item_id else "Added"
            options.append((url, source))
    return {"picture_options": options, "product_pictures": product}


def _picture_rows(draft, pictures):
    """The picker's rows for the page: url, source, ticked."""
    current = set(draft.pictures or pictures.get("product_pictures") or [])
    return [{"url": url, "source": source, "checked": url in current} for url, source in pictures.get("picture_options", [])]


def _scraped_reference(organization, draft):
    """The scraped listing this draft came from, as the AI fix reads it: its title and characteristics."""
    scraped = MeliListingProspect.objects.filter(organization=organization, draft=draft).first()
    if scraped is None:
        return None
    return {"title": scraped.title[:300], "characteristics": scraped.characteristics()}


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_draft_fix_apply(request, pk):
    """Keep the reviewed fix on the draft and check it again. Package values can also go to the product."""
    import json

    from .drafts import FixRefused, clean_fix, package_from_fix, settings_of, uses_user_products
    from .jobs import dispatch_drafts

    organization, draft, refused = _fixable(request, pk)
    if refused:
        return refused
    text = request.POST.get("fix_body") or ""
    try:
        edited = json.loads(text)
        base = build_item(
            draft, settings_of(draft, defaults_for(organization)), uses_user_products(organization), overrides=False
        )
        overrides = clean_fix(edited, base)
    except ValueError as error:
        note = str(error) if isinstance(error, FixRefused) else f"That isn't valid JSON: {error}"
        # Re-rendered in place (htmx), keeping what was typed.
        return render(request, "meli/_ai_fix.html", _fix_context(draft, None, note, text))
    notes = []
    if request.POST.get("save_package"):
        values, unread = package_from_fix(overrides)
        if values:
            listed = _package_to_listed(draft, values, overrides)
            notes.append("Package saved to this draft." if draft.fast() else f"Package saved to {listed.sku}.")
        if unread:
            notes.append(f"Not saved to the product (no number and unit): {', '.join(unread)}.")
    draft.overrides = overrides
    draft.status = ListingDraft.Status.CHECKING
    draft.error = ""
    draft.error_details = {}
    draft.save(update_fields=["overrides", "status", "error", "error_details", "updated_at"])
    dispatch_drafts(organization, "check", [draft.pk])
    messages.success(request, " ".join(["Checking with the AI fix.", *notes]))
    response = HttpResponse(status=204)
    response["HX-Redirect"] = reverse("meli_draft", args=[draft.pk])
    return response


def _package_form(draft, data=None):
    """The four package fields of what the draft sells, all required. Starts from the AI's guess for this
    error when there is one, else the saved values; each field says what was sent."""
    from django.forms import modelform_factory

    from .drafts import package_from_fix

    listed = draft.listed()
    form = modelform_factory(type(listed), fields=PACKAGE_FIELDS)(data, instance=listed)
    sent = {
        attribute.get("id"): attribute.get("value_name")
        for attribute in ((draft.error_details or {}).get("sent") or {}).get("attributes") or []
        if isinstance(attribute, dict)
    }
    stored = draft.ai_fix or {}
    guessed = {}
    if stored.get("error") == draft.error and isinstance(stored.get("body"), dict):
        attributes = {
            attribute.get("id"): {"value_name": attribute.get("value_name")}
            for attribute in stored["body"].get("attributes") or []
            if isinstance(attribute, dict)
        }
        guessed, _unread = package_from_fix({"attributes": attributes})
    for attribute_id, field, _unit in PACKAGE:
        box = form.fields[field]
        box.required = True
        step = "1" if field == "weight_g" else "0.1"
        box.widget.attrs.update({"min": step, "step": step})
        notes = [f"Sent: {sent[attribute_id]}" if sent.get(attribute_id) else "Not sent"]
        if field in guessed:
            notes.append("AI guess")
            if data is None:
                form.initial[field] = guessed[field]
        box.help_text = " · ".join(notes)
    return form


@require_app(AppAccess.App.CATALOG)
def meli_draft_package(request, pk):
    """Change package from a refused draft: saved to its product or combo, then the draft is checked again.
    GET answers the dialog's form; errors come back as the form (200)."""
    from .jobs import dispatch_drafts

    organization, draft, refused = _fixable(request, pk)
    if refused:
        return refused
    if not package_refused(draft):
        return HttpResponseBadRequest("Mercado Libre didn't refuse this draft's package.")
    form = _package_form(draft, request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        values = {field: form.cleaned_data[field] for field in PACKAGE_FIELDS}
        overrides = dict(draft.overrides or {})
        listed = _package_to_listed(draft, values, overrides)
        draft.overrides = overrides
        draft.status = ListingDraft.Status.CHECKING
        draft.error = ""
        draft.error_details = {}
        draft.save(update_fields=["overrides", "status", "error", "error_details", "updated_at"])
        dispatch_drafts(organization, "check", [draft.pk])
        messages.success(request, f"Package saved to {listed.sku}. Checking again.")
        response = HttpResponse(status=204)
        response["HX-Redirect"] = reverse("meli_draft", args=[draft.pk])
        return response
    return render(request, "meli/_package_form.html", {"draft": draft, "form": form, "listed": draft.listed()})


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_draft_fix_remove(request, pk):
    """Stop sending the applied fix and check the draft again."""
    from .jobs import dispatch_drafts

    organization, draft, refused = _fixable(request, pk)
    if refused:
        return refused
    draft.overrides = {}
    draft.status = ListingDraft.Status.CHECKING
    draft.error = ""
    draft.error_details = {}
    draft.save(update_fields=["overrides", "status", "error", "error_details", "updated_at"])
    dispatch_drafts(organization, "check", [draft.pk])
    messages.success(request, "AI fix removed. Checking again.")
    return redirect("meli_draft", pk=draft.pk)
