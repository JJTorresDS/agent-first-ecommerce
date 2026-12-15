"""Create listing → As one listing: pick products, then the group page (family name, category, what buyers pick
by, one brand for all, each product's value), Create drafts and Post group. See meli/groups.py."""

from django.contrib import messages
from django.db.models import Count, Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.access import require_app
from accounts.models import AppAccess, can_edit_products, membership_for

from .groups import GENERIC, add_products, create_drafts, mixed, new_group, post_group, repeated_values, seller_nickname
from .models import ListingDraft, ListingGroup, MeliListing

READ_ONLY = "Only owners and admins can create Mercado Libre listings."
PICK_LIMIT = 60


def _scope(request):
    membership = membership_for(request.user)
    return membership.organization, can_edit_products(membership)


def _products(organization, ids):
    from catalog.models import MasterProduct

    found = {
        product.pk: product
        for product in MasterProduct.objects.filter(organization=organization, pk__in=ids).select_related(
            "product_model__brand"
        )
    }
    return [found[pk] for pk in ids if pk in found]


def _combos(organization, ids):
    from catalog.models import Combo

    found = {combo.pk: combo for combo in Combo.objects.filter(organization=organization, pk__in=ids)}
    return [found[pk] for pk in ids if pk in found]


def _ids(values):
    ids = []
    for value in values:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    return list(dict.fromkeys(ids))


def _keys(values, model):
    """Primary keys of model read from posted values (UUIDs for products); bad ones are skipped."""
    from django.core.exceptions import ValidationError

    field, keys = model._meta.pk, []
    for value in values:
        try:
            key = field.to_python(value)
        except (ValidationError, TypeError, ValueError):
            continue
        if key is not None:
            keys.append(key)
    return list(dict.fromkeys(keys))


def group_start_context(organization, adding=None):
    """What the As one listing tab shows: groups in progress and models with several variants."""
    from catalog.models import ProductModel

    return {
        "adding_to": ListingGroup.objects.filter(organization=organization, pk=_ids([adding])[:1] or [0]).first() if adding else None,
        "listing_groups": ListingGroup.objects.filter(organization=organization).annotate(size=Count("items"))[:20],
        "group_models": ProductModel.objects.filter(organization=organization)
        .annotate(variants=Count("products", filter=~Q(products__status="archived")))
        .filter(variants__gte=2).select_related("brand").order_by("name")[:300],
    }


@require_app(AppAccess.App.CATALOG)
def meli_group_pick(request):
    """The product and combo rows to tick, searched; ticked ones stay listed first while searching."""
    from catalog.models import Combo, MasterProduct

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    ticked = _products(organization, _keys(request.GET.getlist("product"), MasterProduct))
    ticked_combos = _combos(organization, _ids(request.GET.getlist("combo")))
    query = (request.GET.get("q") or "").strip()[:100]
    rows = MasterProduct.objects.filter(organization=organization).exclude(status="archived").select_related(
        "product_model__brand"
    )
    combos = Combo.objects.filter(organization=organization).exclude(status=Combo.Status.ARCHIVED)
    if query:
        rows = rows.filter(Q(title__icontains=query) | Q(sku__icontains=query) | Q(product_model__name__icontains=query))
        combos = combos.filter(Q(title__icontains=query) | Q(sku__icontains=query))
    rows = [row for row in rows.order_by("title")[:PICK_LIMIT] if row.pk not in {p.pk for p in ticked}]
    combos = [row for row in combos.order_by("title")[:PICK_LIMIT] if row.pk not in {c.pk for c in ticked_combos}]
    return render(request, "meli/_group_pick.html", {
        "ticked": ticked, "rows": rows, "ticked_combos": ticked_combos, "combos": combos, "query": query,
    })


@require_app(AppAccess.App.CATALOG)
@require_POST
def meli_group_new(request):
    """A new group from the ticked products and combos, or from every variant of a model; or more into a group."""
    from catalog.models import MasterProduct, ProductModel

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    if request.POST.get("model"):
        models = _keys([request.POST["model"]], ProductModel)
        ids = list(
            MasterProduct.objects.filter(organization=organization, product_model_id__in=models[:1])
            .exclude(status="archived").order_by("variant").values_list("pk", flat=True)
        )
        combos = []
    else:
        ids = _keys(request.POST.getlist("product"), MasterProduct)
        combos = _combos(organization, _ids(request.POST.getlist("combo")))
    products = _products(organization, ids) + combos
    if request.POST.get("group"):
        group = get_object_or_404(ListingGroup, organization=organization, pk=request.POST["group"])
        added = add_products(group, products)
        messages.success(request, f"{added} added.")
        return redirect("meli_group", pk=group.pk)
    if len(products) < 2:
        messages.warning(request, "Tick at least two products or combos to list them together.")
        return redirect(f"{reverse('meli_drafts')}?start=group")
    group = new_group(organization, products, request.user)
    return redirect("meli_group", pk=group.pk)


def _save(request, group, items, posted):
    """The group's fields and each item's value from the form. Name and category stay once an item is posted."""
    from catalog.validators import clean_category_id

    if not posted:
        group.family_name = request.POST.get("family_name", group.family_name)[:255].strip("\n\r\t")
        group.category_id = clean_category_id(request.POST.get("category_id", group.category_id))
        group.variation_attribute = (request.POST.get("variation_attribute") or group.variation_attribute)[:60]
        group.variation_name = (request.POST.get("variation_name") or group.variation_name)[:100]
    group.brand_override = request.POST.get("brand_override", group.brand_override).strip()[:120]
    group.save()
    removed = set(_ids(request.POST.getlist("remove")))
    for item in items:
        if item.pk in removed and not (item.draft and item.draft.locked()):
            if item.draft and not item.draft.locked():
                item.draft.group = None
                item.draft.save(update_fields=["group", "updated_at"])
            item.delete()
            continue
        value = request.POST.get(f"value-{item.pk}")
        if value is not None and value.strip() != item.value:
            item.value = value.strip()[:255]
            item.save(update_fields=["value"])


@require_app(AppAccess.App.CATALOG)
def meli_group(request, pk):
    from .drafts import uses_user_products

    organization, can_edit = _scope(request)
    if not can_edit:
        return HttpResponseForbidden(READ_ONLY)
    group = get_object_or_404(ListingGroup.objects.select_related("product_model"), organization=organization, pk=pk)
    items = list(group.items.select_related("product__product_model__brand", "combo", "draft"))
    posted = group.posted()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "delete" and not posted:
            ListingDraft.objects.filter(group=group).exclude(status__in=ListingDraft.LOCKED).update(group=None)
            group.delete()
            messages.success(request, "Group deleted. Its drafts stay in Drafts in progress.")
            return redirect(f"{reverse('meli_drafts')}?start=group")
        _save(request, group, items, posted)
        items = list(group.items.select_related("product__product_model__brand", "combo", "draft"))
        if action in ("drafts", "post"):
            problem = _problem(group, items)
            if problem:
                messages.error(request, problem)
                return redirect("meli_group", pk=group.pk)
        if action == "drafts":
            made, rechecked = create_drafts(group, request.user)
            messages.success(request, f"{len(made)} new draft{'s' if len(made) != 1 else ''}, {len(rechecked)} checked again.")
        elif action == "post":
            queued = post_group(group, pause_after=bool(request.POST.get("pause_after")))
            if queued:
                messages.success(request, f"Posting {len(queued)} item{'s' if len(queued) != 1 else ''} as one listing.")
            else:
                messages.warning(request, "No draft is ready yet: create the drafts and wait for their check.")
        return redirect("meli_group", pk=group.pk)
    return render(request, "meli/group.html", _context(organization, group, items, posted, uses_user_products(organization)))


def _problem(group, items):
    if not group.family_name.strip():
        return "Type the listing's name first: it's the family name every item shares."
    if not group.category_id:
        return "Pick the listing's Mercado Libre category first."
    if any(not item.value.strip() for item in items):
        return f"Every product needs its own {group.variation_name.lower()}."
    if repeated_values(items):
        return f"Two products have the same {group.variation_name.lower()}: each needs its own."
    return ""


def _context(organization, group, items, posted, user_products):
    from .drafts import picture_urls
    from .variations import family_state

    repeated = repeated_values(items)
    links = {}
    if group.family_id:
        links = dict(
            MeliListing.objects.filter(organization=organization, item_id__in=[i.draft.item_id for i in items if i.draft and i.draft.item_id])
            .exclude(permalink="").values_list("item_id", "permalink")
        )
    for item in items:
        item.picture = item.listed.image_url
        item.repeated = item.value.strip().casefold() in repeated
        item.title_preview = f"{group.family_name.strip()} {item.value.strip()}".strip()
        draft = item.draft
        item.state, _members = (family_state(draft) if draft and draft.item_id else ("", []))
        if draft and draft.regular() and draft.pictures:
            item.picture = picture_urls(draft)[0]
    permalink = next((links[i.draft.item_id] for i in items if i.draft and i.draft.item_id in links), "")
    return {
        "group": group,
        "items": items,
        "posted": posted,
        "mixed": mixed(group, items),
        "nickname": seller_nickname(organization),
        "generic": GENERIC,
        "user_products": user_products,
        "ready": sum(1 for item in items if item.draft and item.draft.status == ListingDraft.Status.READY),
        "busy": any(item.draft and item.draft.status in ListingDraft.BUSY for item in items),
        "permalink": permalink,
        "active_tab": "meli_new",
    }
