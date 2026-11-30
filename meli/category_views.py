import hashlib
import logging

from django.core.cache import cache
from django.shortcuts import render
from django.views.decorators.http import require_GET

from accounts.access import require_app
from accounts.models import AppAccess, membership_for

from .client import describe_failure, predict_category
from .models import MercadoLibreAccount

logger = logging.getLogger(__name__)
TOP = 2
CACHE_SECONDS = 10 * 60


@require_app(AppAccess.App.CATALOG)
@require_GET
def meli_categories(request):
    """Mercado Libre's top categories for a title, as suggestions for a category field (codes only).

    The answer is a <datalist id="category-suggestions">: value MLA1271, label "Perfumes (…)".
    Cached per site and title for 10 minutes, so typing doesn't call Mercado Libre each time.
    """
    from .drafts import _site, _token

    from catalog.validators import clean_category_id

    organization = membership_for(request.user).organization
    # A model's form sends its Mercado Libre name (family_name), else its name.
    title = " ".join((
        request.GET.get("title") or request.GET.get("q") or request.GET.get("family_name") or request.GET.get("name") or ""
    ).split())[:200]
    # The field's own value, sent along (meli_category_id or category_id), so the page can say what it is.
    current = clean_category_id(request.GET.get("meli_category_id") or request.GET.get("category_id") or "")
    options, note = [], ""
    if not title:
        note = "Type the title to get Mercado Libre's categories."
    elif not MercadoLibreAccount.objects.filter(organization=organization).exists():
        note = "Connect Mercado Libre to get its category suggestions."
    else:
        site = _site(organization)
        key = "meli:categories:" + hashlib.sha1(f"{site}:{title.lower()}".encode()).hexdigest()
        options = cache.get(key)
        if options is None:
            try:
                options = top_categories(predict_category(_token(organization), site, title))
            except Exception as error:
                logger.warning("Category suggestions failed: %s", describe_failure(error))
                options, note = [], "Mercado Libre didn't answer; type the code yourself."
            else:
                cache.set(key, options, CACHE_SECONDS)
        if not options and not note:
            note = "Mercado Libre has no category for this title; try a clearer one."
    labels = {option["id"]: option["label"] for option in options}
    if current and current not in labels and MercadoLibreAccount.objects.filter(organization=organization).exists():
        labels[current] = category_label(organization, current)
    return render(
        request,
        "meli/_category_options.html",
        {
            "options": options,
            "note": note,
            "current": current,
            "current_label": labels.get(current, ""),
            # The datalist names the current code too, so picking or typing it shows its name.
            "known": [{"id": key, "label": label} for key, label in labels.items() if label],
        },
    )


LABEL_SECONDS = 24 * 60 * 60


def category_label(organization, category_id):
    """ "Belleza y Cuidado Personal › Perfumes" for a category code, cached a day; "" when unknown."""
    from .client import fetch_category
    from .drafts import _token

    key = f"meli:category-label:{category_id}"
    label = cache.get(key)
    if label is None:
        try:
            category = fetch_category(_token(organization), category_id)
        except Exception as error:
            logger.warning("Category %s not read: %s", category_id, describe_failure(error))
            return ""
        path = [str(step.get("name") or "") for step in category.get("path_from_root") or [] if isinstance(step, dict)]
        label = " › ".join(name for name in path if name) or str(category.get("name") or "")
        cache.set(key, label, LABEL_SECONDS)
    return label


def top_categories(guesses):
    """The first distinct categories: [{"id": "MLA1271", "label": "Perfumes (Belleza › Perfumes)"}]."""
    options, seen = [], set()
    for guess in guesses or []:
        if not isinstance(guess, dict) or not guess.get("category_id"):
            continue
        category = str(guess["category_id"])
        if category in seen:
            continue
        seen.add(category)
        name = str(guess.get("category_name") or "").strip()
        domain = str(guess.get("domain_name") or "").strip()
        label = name if not domain or domain == name else f"{name} ({domain})"
        options.append({"id": category, "label": label or category})
        if len(options) == TOP:
            break
    return options


ATTRIBUTES_SECONDS = 60 * 60
# What buyers usually pick a variation by, after the category's own variation attributes.
USUAL_VARIATIONS = ("COLOR", "MAIN_COLOR", "SIZE", "MODEL", "FLAVOR", "FRAGRANCE")
NEVER_VARIATION = {"BRAND", "GTIN", "EMPTY_GTIN_REASON", "SELLER_SKU", "ITEM_CONDITION", "VALUE_ADDED_TAX", "IMPORT_DUTY"}


def category_schema(organization, category_id):
    """A category's attributes as schema_of keeps them, cached an hour; [] when Mercado Libre doesn't answer."""
    from .client import fetch_category_attributes
    from .drafts import _token, schema_of

    key = f"meli:attributes:{category_id}"
    schema = cache.get(key)
    if schema is None:
        try:
            schema = schema_of(fetch_category_attributes(_token(organization), category_id))
        except Exception as error:
            logger.warning("Attributes of %s not read: %s", category_id, describe_failure(error))
            return []
        cache.set(key, schema, ATTRIBUTES_SECONDS)
    return schema


def variation_options(schema):
    """[(id, name, variation)] a group can vary by: the category's variation attributes, the usual ones, the rest."""
    rows = [item for item in schema if not item.get("hidden") and item["id"] not in NEVER_VARIATION
            and not item["id"].startswith(("SELLER_", "PACKAGE_"))]
    order = {key: position for position, key in enumerate(USUAL_VARIATIONS)}
    rows.sort(key=lambda item: (not item.get("variation"), order.get(item["id"], len(order)), item.get("name") or ""))
    return [(item["id"], item.get("name") or item["id"], bool(item.get("variation"))) for item in rows]


@require_app(AppAccess.App.CATALOG)
@require_GET
def meli_variation_options(request):
    """The select a listing group picks its variation attribute from, for one category."""
    from catalog.validators import clean_category_id

    organization = membership_for(request.user).organization
    category_id = clean_category_id(request.GET.get("category_id") or "")
    current = (request.GET.get("variation_attribute") or "COLOR")[:60]
    current_name = (request.GET.get("variation_name") or "Color")[:100]
    options = variation_options(category_schema(organization, category_id)) if category_id and \
        MercadoLibreAccount.objects.filter(organization=organization).exists() else []
    if current and current not in {option[0] for option in options}:
        options.insert(0, (current, current_name, False))
    return render(request, "meli/_variation_options.html", {"options": options, "current": current})
