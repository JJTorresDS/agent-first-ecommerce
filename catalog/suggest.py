"""AI suggestions the user reviews before saving: SKU codes, descriptions, attributes, and a fix for a refused listing.

Every suggested code goes through the same validators as a typed one; an invalid one is dropped.
"""

from django.core.exceptions import ValidationError

from vimple import ai

from .models import Brand, Category, ProductModel, RootCategory
from .validators import (
    normalize_code,
    validate_brand_code,
    validate_category_code,
    validate_gtin,
    validate_model_code,
    validate_root_code,
    validate_variant,
)

ROOT_RULES = (
    "The root category is the umbrella over the category: the first step of Mercado Libre's category path "
    "(meli_category_path) when given, for example Belleza y Cuidado Personal (BEAUTY) over Alicates (ALICAT). "
    "Reuse an existing root category when one fits.\n"
)
CODES_PROMPT = (
    "You help a seller in Argentina add a product to their catalog. Its SKU is "
    "ROOT-CATEGORY-BRAND-MODEL-VARIANT, for example BEAUTY-PERF-ONLY-885-30ML.\n"
    "Codes use only capital letters A-Z and digits 0-9, no spaces or hyphens: root category 2-6, category 2-6, "
    "brand 2-8, model 1-10, variant 1-10 characters. The variant is what sets this version apart "
    "(30ML, ROJO, XL), or UNICO when there is only one.\n"
    + ROOT_RULES
    + "Reuse an existing category or brand code from the lists when one fits; otherwise propose a new "
    "short code and a name for it.\n"
    "Return ONLY a JSON object with: root_code, root_name, category_code, category_name, brand_code, brand_name, "
    "model_code, model_name (the product's name without the variant), variant."
)

DESCRIPTION_PROMPT = (
    "You write Mercado Libre product descriptions in Spanish (Argentina) for the seller's own store.\n"
    "Write 1 to 3 short plain-text paragraphs using only facts in the given data. Don't invent "
    "features, don't mention other sellers, stores, prices, shipping or warranties, no emojis, no "
    "ALL CAPS. Return ONLY a JSON object: {\"description\": \"...\"}."
)

SELLER_NOTES = (
    "\nseller_notes, when given, are the seller's wishes for tone or occasion (a holiday, a gift): follow "
    "them, but still invent no product facts, prices, discounts or shipping promises."
)
EXTRA_LIMIT = 500


def _notes(extra):
    """The seller's extra words for a description, trimmed; nothing when empty."""
    extra = " ".join(str(extra or "").split())[:EXTRA_LIMIT]
    return {"seller_notes": extra} if extra else {}


_CODES = {
    "root_code": validate_root_code,
    "category_code": validate_category_code,
    "brand_code": validate_brand_code,
    "model_code": validate_model_code,
    "variant": validate_variant,
}
_NAMES = {"root_name": 120, "category_name": 100, "brand_name": 100, "model_name": 200}


def _product(name, brand, attributes):
    return {"name": (name or "")[:300], "brand": (brand or "")[:100], "attributes": attributes or {}}


def _existing(organization):
    """This organization's own roots, categories (with their root) and brands, for the codes prompts."""
    return {
        "existing_root_categories": [
            {"code": row.code, "name": row.name} for row in RootCategory.objects.filter(organization=organization)
        ],
        "existing_categories": [
            {"code": row.code, "name": row.name, "root_code": row.root.code if row.root_id else ""}
            for row in Category.objects.filter(organization=organization).select_related("root")
        ],
        "existing_brands": [
            {"code": row.code, "name": row.name} for row in Brand.objects.filter(organization=organization)
        ],
    }


def suggest_codes(organization, name, brand="", attributes=None, category_path=""):
    """Valid codes (and names) for a new product, reusing the organization's own codes where they fit.

    category_path: Mercado Libre's "A > B > C", whose first step suggests the root category.
    """
    answer = ai.complete_json(
        CODES_PROMPT,
        {
            "product": _product(name, brand, attributes),
            **({"meli_category_path": category_path[:500]} if category_path else {}),
            **_existing(organization),
        },
    )
    values = {}
    for key, validate in _CODES.items():
        code = normalize_code(str(answer.get(key) or ""))
        try:
            validate(code)
        except ValidationError:
            continue
        values[key] = code
    for key, limit in _NAMES.items():
        text = " ".join(str(answer.get(key) or "").split())[:limit]
        if text:
            values[key] = text
    return values


CURRENT_DESCRIPTION = (
    "\ncurrent_description, when given, is the description as it stands: rewrite it, keeping its true facts "
    "and adding only facts from the data."
)


def write_description(name, brand="", attributes=None, extra="", current=""):
    current = str(current or "").strip()[:5000]
    answer = ai.complete_json(
        DESCRIPTION_PROMPT + SELLER_NOTES + CURRENT_DESCRIPTION,
        {
            "product": _product(name, brand, attributes),
            **_notes(extra),
            **({"current_description": current} if current else {}),
        },
    )
    text = str(answer.get("description") or "").strip()
    return text[:5000]


ATTRIBUTES_PROMPT = (
    "You fill Mercado Libre listing attributes for a product, in Spanish (Argentina).\n"
    "You get the product's data and the attributes to fill: id, name, value_type, allowed_values "
    "(Mercado Libre's own list for that attribute, read from its API) and, when there is one, the "
    "current value Mercado Libre refused. Use only facts from the product data.\n"
    "When allowed_values is not empty, answer with exactly one of them, copied as written; any other "
    "value is refused. Never repeat a refused current value. Skip any attribute you can't fill with "
    "confidence; never guess.\n"
    "Return ONLY a JSON object mapping attribute id to value, for example {\"PERFUME_TYPE\": \"Eau de parfum\"}."
)


def fill_attributes(name, brand, attributes, missing):
    """Values for missing or refused attributes ([{id, name, type, values, value?}]).

    Only values on Mercado Libre's list, in its spelling, when the attribute has one.
    """
    answer = ai.complete_json(
        ATTRIBUTES_PROMPT,
        {
            "product": _product(name, brand, attributes),
            "attributes_to_fill": [
                {
                    "id": item["id"],
                    "name": item.get("name", ""),
                    "value_type": item.get("type", ""),
                    "allowed_values": item.get("values") or [],
                    **({"current_value_refused": item["value"]} if item.get("value") else {}),
                }
                for item in missing
            ],
        },
    )
    filled = {}
    for item in missing:
        value = " ".join(str(answer.get(item["id"]) or "").split())[:100]
        if not value:
            continue
        allowed = item.get("values") or []
        if allowed:
            match = next((option for option in allowed if option.lower() == value.lower()), None)
            if match is None:
                continue
            value = match
        filled[item["id"]] = value
    return filled


COMBO_DESCRIPTION_PROMPT = (
    "You write Mercado Libre descriptions in Spanish (Argentina) for a kit the seller sells as one listing.\n"
    "You get the kit's title, each product in it (how many, its title, brand, its own description and "
    "attributes) and, when there is one, current_description: the kit's description as it stands. Rewrite "
    "it, keeping any true facts it has; facts come only from the products' descriptions and attributes, "
    "never invented.\n"
    "Plain text, no markdown, no emojis, no ALL CAPS. Use tú (\"Si buscás\"). Write exactly this shape:\n"
    "1. Four paragraphs of 2 to 4 sentences, separated by a blank line: (a) what the kit is (how many "
    "products, for whom, format and size, the brand or line) and its overall character; (b) what the "
    "products are made of or smell like: name the notes, ingredients or features from the data, and say "
    "which product has which when they differ; (c) how it performs and when to use it (concentration, "
    "duration, occasions), only as the data supports; (d) who it suits and a closing line.\n"
    "2. A blank line, then \"Características principales:\" and one bullet per line starting with \"• \": "
    "the kit (\"Set x N …\" with the total units), the size of each, the concentration or type, then one "
    "bullet per distinct product (\"Aroma 1: …\", \"Aroma 2: …\", as many as there are distinct "
    "products, using the products' own words for each; a product repeated in the kit gets one bullet), "
    "then occasions and presentation. For products that aren't fragrances, use \"Producto 1: …\".\n"
    "Don't mention prices, discounts, shipping, warranties, invoices, stock, other sellers or stores: the "
    "seller adds those separately.\n"
    "Return ONLY a JSON object: {\"description\": \"...\"}."
)


def write_combo_description(title, lines, extra="", current=""):
    """A kit's description from its products' own data. lines: [(product, quantity)] of one organization.

    current is the description in the form, rewritten rather than ignored.
    """
    components = []
    for product, quantity in lines:
        model = product.product_model
        components.append(
            {
                "quantity": quantity,
                "title": product.title[:200],
                "brand": model.brand.name[:100],
                "description": (model.description or "")[:1500],
                "attributes": product.attributes or {},
            }
        )
    current = (current or "").strip()[:5000]
    answer = ai.complete_json(
        COMBO_DESCRIPTION_PROMPT + SELLER_NOTES,
        {
            "kit_title": (title or "")[:200],
            "products": components,
            **({"current_description": current} if current else {}),
            **_notes(extra),
        },
    )
    return str(answer.get("description") or "").strip()[:5000]


COMBO_SUMMARY_PROMPT = (
    "You write the product summary of a kit sold as one Mercado Libre listing, in Spanish (Argentina). It "
    "goes after the kit's description, so buyers see at a glance what each product in the box is.\n"
    "You get the kit's title and each product in it, in order: how many units, its title, brand, its own "
    "description and its attributes.\n"
    "Write the line \"Productos incluidos:\" and then exactly one bullet per product, in the order given, "
    "each on its own line starting with \"• \": \"<units> x <short product name>: <summary>\". The summary is "
    "one or two sentences (at most 280 characters) with what that product is and what sets it apart: for a "
    "fragrance its type and concentration, its main notes and when to wear it; for anything else its use, "
    "main features, materials or ingredients and size. Take every fact from that product's own description "
    "and attributes, never from another product's, and never invent one. A product with no description gets "
    "a short bullet from its title and attributes only.\n"
    "Plain text, no markdown, no emojis, no ALL CAPS, no paragraph before or after the bullets. Use tú when "
    "you address the buyer. Don't mention prices, discounts, shipping, warranties, invoices, stock, other "
    "sellers, stores, links or contact details.\n"
    "Return ONLY a JSON object: {\"summary\": \"...\"}."
)


def write_combo_summary(title, lines):
    """A kit's product summary: one bullet per product from its own data. lines: [(product, quantity)] of one
    organization. Only bullet lines (and the heading) are kept."""
    components = []
    for product, quantity in lines:
        model = product.product_model
        components.append(
            {
                "units": quantity,
                "title": product.title[:200],
                "brand": model.brand.name[:100],
                "description": (model.description or "")[:2500],
                "attributes": product.attributes or {},
            }
        )
    answer = ai.complete_json(COMBO_SUMMARY_PROMPT, {"kit_title": (title or "")[:200], "products": components})
    kept = []
    for line in str(answer.get("summary") or "").splitlines():
        line = line.strip()
        if line.startswith(("•", "-", "*")):
            kept.append("• " + line.lstrip("•-* ").strip())
        elif line.rstrip(":").casefold() == "productos incluidos":
            kept.append("Productos incluidos:")
    if kept and not kept[0].startswith("Productos"):
        kept.insert(0, "Productos incluidos:")
    return "\n".join(kept)[:5000] if len(kept) > 1 else ""


ADAPT_PROMPT = (
    "You prepare Mercado Libre listing attributes for a new product, in Spanish (Argentina), by adapting "
    "the attributes of one of the seller's own listings in the same category.\n"
    "You get source_listing (its title and attributes), target_product (title, brand, description, "
    "attributes) and, per attribute id, Mercado Libre's value_type and allowed_values.\n"
    "For each source attribute decide:\n"
    "- keep its value when it is true of the target too (gender, product type, concentration, country, "
    "age group, format);\n"
    "- rewrite it from the target's own data when it describes the source product itself (its name, line, "
    "model, volume, color, fragrance);\n"
    "- drop it when the target data can't support a value.\n"
    "When allowed_values is not empty, use exactly one of them, copied as written. A number_unit value "
    "is a number and a unit, like 30 mL. Never invent facts the target data doesn't give.\n"
    "Return ONLY a JSON object: {\"values\": {attribute id: value}, \"dropped\": {attribute id: short reason}}."
)


def adapt_attributes(source_title, source, target, schema):
    """Values for a new listing from another listing's attributes: ({id: value}, {id: reason dropped}).

    source: [{id, name, value}] from one of the seller's listings; target: the new product's own data;
    schema: {id: {type, values}} from Mercado Libre. Only values on its list (in its spelling) are kept.
    """
    answer = ai.complete_json(
        ADAPT_PROMPT,
        {
            "source_listing": {"title": (source_title or "")[:300], "attributes": source},
            "target_product": target,
            "attribute_rules": {
                item["id"]: {"value_type": schema.get(item["id"], {}).get("type", ""),
                             "allowed_values": schema.get(item["id"], {}).get("values") or []}
                for item in source
            },
        },
    )
    values, dropped = _allowed(answer, {item["id"] for item in source}, schema)
    reasons = answer.get("dropped") if isinstance(answer.get("dropped"), dict) else {}
    for key in {item["id"] for item in source} - set(values) - set(dropped):
        dropped[key] = " ".join(str(reasons.get(key) or "describes the other product").split())[:120]
    return values, dropped


def _allowed(answer, asked, schema):
    """The answer's values Mercado Libre takes: ({id: value}, {id: why one was refused})."""
    from meli.drafts import NUMBER_UNIT

    values, dropped = {}, {}
    answered = answer.get("values") if isinstance(answer.get("values"), dict) else {}
    for key, raw in answered.items():
        value = " ".join(str(raw or "").split())[:100]
        if key not in asked or not value:
            continue
        rules = schema.get(key, {})
        allowed = rules.get("values") or []
        if allowed:
            value = next((option for option in allowed if option.lower() == value.lower()), None)
            if value is None:
                dropped[key] = "not one of Mercado Libre's values"
                continue
        elif rules.get("type") == "number_unit" and not NUMBER_UNIT.match(value):
            dropped[key] = "needs a number and a unit"
            continue
        values[key] = value
    return values, dropped


SCRAPED_PROMPT = (
    "You fill Mercado Libre listing attributes, in Spanish (Argentina), for a seller's product from a listing "
    "of the same product that another seller has on Mercado Libre.\n"
    "You get scraped_listing (its title and characteristics, as the page shows them: name and value), "
    "target_product (the seller's own title, brand, description and attributes) and attributes (the empty "
    "fields of the category: id, name, value_type, allowed_values).\n"
    "Fill every attribute the scraped listing states, by its characteristics or its title: match by meaning, "
    "not only by name (\"Es un producto hipoalergénico: Sí\" fills an attribute about being hypoallergenic). "
    "Where the target product's own data differs, it wins. Never invent facts neither gives.\n"
    "When allowed_values is not empty, use exactly one of them, copied as written. A number_unit value is a "
    "number and a unit, like 30 mL. A boolean is Sí or No.\n"
    "Return ONLY a JSON object: {\"values\": {attribute id: value}}."
)


def fill_from_scraped(scraped, target, attributes, schema):
    """Values for the empty attributes from a scraped listing: ({id: value}, {id: why a value was refused}).

    scraped: {title, characteristics}; attributes: [{id, name, value_type, allowed_values}] still empty;
    schema: {id: {type, values}} from Mercado Libre. Only values on its list (in its spelling) are kept.
    """
    answer = ai.complete_json(
        SCRAPED_PROMPT, {"scraped_listing": scraped, "target_product": target, "attributes": attributes}
    )
    return _allowed(answer, {item["id"] for item in attributes}, schema)


IMPORT_SCRAPED_PROMPT = (
    "You help a seller in Argentina add a product to their catalog from a Mercado Libre listing someone else "
    "sells, as a scraper read it.\n"
    "You get scraped_listing (title, characteristics as the page shows them, description and other fields), "
    "read_values (what Mercado Libre's API or the scrape already gave), meli_category_path, the seller's "
    "existing root categories, categories, brands and models, and attributes (the empty fields of its Mercado "
    "Libre category: id, name, value_type, allowed_values).\n"
    "The SKU is ROOT-CATEGORY-BRAND-MODEL-VARIANT, for example BEAUTY-PERF-ONLY-885-30ML. Codes use only capital "
    "letters A-Z and digits 0-9: root category 2-6, category 2-6, brand 2-8, model 1-10, variant 1-10 "
    "characters. The model is the "
    "product family without the variant (model_name: its name without size or color); the variant is what "
    "sets this version apart (30ML, ROJO, XL), or UNICO when there is only one. Reuse an existing category, "
    "brand or model code when one fits; otherwise propose a new short code and a name.\n"
    + ROOT_RULES
    + "title: a clean product title in Spanish, without the other seller's words (envío, oferta, original). "
    "gtin: the barcode (8, 12, 13 or 14 digits) only when the listing states it.\n"
    "Fill every attribute the listing states, by its characteristics, title or description: match by "
    "meaning, not only by name. When allowed_values is not empty, use exactly one of them, copied as "
    "written. A number_unit value is a number and a unit, like 30 mL. A boolean is Sí or No. Never invent "
    "facts the listing doesn't give; leave out what you can't fill with confidence.\n"
    "Return ONLY a JSON object with: root_code, root_name, category_code, category_name, brand_code, "
    "brand_name, model_code, model_name, variant, title, gtin, attributes (an object of attribute id to value)."
)
IMPORT_RETRIES = 2


def map_scraped(organization, scraped, read_values, attributes, schema, category_path=""):
    """A new product's fields from a scraped listing: codes, names, title, GTIN and {id: value} attributes.

    scraped: the scraper's data (never another organization's); read_values: what was already read;
    attributes: [{id, name, value_type, allowed_values}] still empty; schema: {id: {type, values}};
    category_path: Mercado Libre's "A > B > C", whose first step suggests the root category.
    Codes go through the same validators as typed ones and attributes must be on Mercado Libre's list,
    else they are dropped. Raises ai.SuggestionFailed after IMPORT_RETRIES more tries.
    """
    answer = ai.complete_json(
        IMPORT_SCRAPED_PROMPT,
        {
            "scraped_listing": scraped,
            "read_values": read_values,
            "meli_category_path": category_path[:500],
            **_existing(organization),
            "existing_models": [
                {"brand_code": row.brand.code, "code": row.code, "name": row.name}
                for row in ProductModel.objects.filter(organization=organization).select_related("brand")[:200]
            ],
            "attributes": attributes,
        },
        retries=IMPORT_RETRIES,
    )
    values = {}
    for key, validate in _CODES.items():
        code = normalize_code(str(answer.get(key) or ""))
        try:
            validate(code)
        except ValidationError:
            continue
        values[key] = code
    for key, limit in {**_NAMES, "title": 200}.items():
        text = " ".join(str(answer.get(key) or "").split())[:limit]
        if text:
            values[key] = text
    gtin = "".join(str(answer.get("gtin") or "").split())
    try:
        validate_gtin(gtin)
    except ValidationError:
        gtin = ""
    if gtin:
        values["gtin"] = gtin
    answered = answer.get("attributes") if isinstance(answer.get("attributes"), dict) else {}
    values["attributes"], _dropped = _allowed({"values": answered}, {item["id"] for item in attributes}, schema)
    return values


FIX_PROMPT = (
    "You fix a Mercado Libre Argentina listing body that Mercado Libre refused.\n"
    "You get: sent (the body sent to POST /items/validate), response (Mercado Libre's answer, with every "
    "cause), schema (the category's attributes: id, name, required, value_type, allowed_values, units), "
    "user_product_seller (the seller's tag), catalog_listing, and the product's own data.\n"
    "Return the corrected body: the same JSON as sent, with only the changes needed to clear every cause of "
    "type error. Keep everything else exactly as sent. Never change price, available_quantity, currency_id, "
    "category_id, catalog_product_id, catalog_listing, listing_type_id, buying_mode, pictures or SELLER_SKU.\n"
    "Attributes are {\"id\", \"value_name\"} or {\"id\", \"value_id\"}. When an attribute has allowed_values, "
    "use one of them as value_name, copied as written. Measures are a number and a unit: \"12 cm\", \"320 g\", "
    "\"75 mL\".\n"
    "A user_product_seller sends family_name instead of title on a regular listing, and neither on a "
    "catalog listing.\n"
    "When a cause needs a fact you can't read from the data (package size or weight, GTIN, a measure), give "
    "your best realistic estimate for this product as it ships, boxed, and mark that change estimated. "
    "Package dimensions in Mercado Libre's answer are too small when they are below the product's own.\n"
    "sent_readable lists every attribute sent with its name and its value as words: sent uses Mercado "
    "Libre's value ids, so read values there. Causes name attributes by their name (\"Cantidad de "
    "envases\"): find the id in schema by that name.\n"
    "Read every cause, warnings too: a warning such as \"Attribute [UNITS_PER_PACK] to be added with values "
    "[(null,1)]\" gives the value Mercado Libre expects. Attributes can depend on each other: fix them "
    "together so the combination is valid (Formato de venta Unidad needs Cantidad de envases 1; Pack needs "
    "the number of units in the pack, above 1). You may add an attribute a cause asks for, change one, or "
    "remove one that isn't required.\n"
    "reference_listing, when given, is the same product listed by another seller and accepted by Mercado "
    "Libre: its characteristics show values that work, as the page names them.\n"
    "seller_note, when given, is the seller's own instruction or fact (a real measure, a value to use): it wins "
    "over your estimates, and a value it gives is not estimated.\n"
    "Return ONLY a JSON object: {\"body\": {…the whole corrected body…}, \"changes\": [{\"field\": "
    "\"SELLER_PACKAGE_WEIGHT\", \"why\": \"one short sentence in English\", \"estimated\": true}]}. "
    "field is the top-level key or the attribute id."
)


def readable_attributes(sent, schema):
    """The attributes sent, as words: [{id, name, value}]. A value_id becomes its name from the schema."""
    by_id = {item.get("id"): item for item in schema or []}
    rows = []
    for attribute in sent.get("attributes") or []:
        if not isinstance(attribute, dict):
            continue
        item = by_id.get(attribute.get("id")) or {}
        names = dict(zip(item.get("value_ids") or [], item.get("values") or []))
        value = attribute.get("value_name") or names.get(str(attribute.get("value_id") or "")) or attribute.get("value_id") or ""
        rows.append({"id": attribute.get("id"), "name": item.get("name", ""), "value": str(value)})
    return rows


def fix_listing(sent, response, schema, user_product_seller, name, brand, attributes, package, reference=None,
                note=""):
    """Mistral's corrected body for a refused listing and its reasons: ({body}, [{field, why, estimated}]).

    Gets the listing data only: never tokens or costs. The caller keeps the fields Vimple owns.
    reference: a scraped listing of the same product ({title, characteristics}), when the draft came from one.
    note: what the seller typed for the AI (a fact it can't read, such as the boxed weight), up to 500 characters.
    """
    note = (note or "").strip()[:500]
    answer = ai.complete_json(
        FIX_PROMPT,
        {
            "sent": sent,
            "sent_readable": readable_attributes(sent, schema),
            **({"reference_listing": reference} if reference else {}),
            **({"seller_note": note} if note else {}),
            "response": response,
            "schema": [
                {
                    "id": item.get("id"),
                    "name": item.get("name", ""),
                    "required": bool(item.get("required")),
                    "value_type": item.get("type", ""),
                    "allowed_values": (item.get("values") or [])[:60],
                    "units": item.get("units") or [],
                }
                for item in schema or []
                if not item.get("hidden")
            ],
            "user_product_seller": bool(user_product_seller),
            "catalog_listing": bool(sent.get("catalog_listing")),
            "product": {**_product(name, brand, attributes), "package": package or {}},
        },
    )
    body = answer.get("body")
    if not isinstance(body, dict):
        raise ai.SuggestionFailed("no body")
    changes = [item for item in answer.get("changes") or [] if isinstance(item, dict)][:40]
    return body, changes


FLAGGED_PROMPT = (
    "You review Mercado Libre Argentina listings that Mercado Libre moderated (status under_review; forbidden "
    "means it took the listing down for good). listings are one product family: the same product in several "
    "variations, each a separate item with its title and characteristics. description is the posted "
    "description. infractions are Mercado Libre's own reasons, when it gave them; when it gave none, infer the "
    "most likely policy problem from the title, description, characteristics and category (for example health "
    "or medical claims without an ANMAT registration, another brand's name, contact details or links, a "
    "product in a category that doesn't fit it, a prohibited product).\n"
    "Decide the verdict: \"fixable\" when a corrected new listing can comply, \"not_allowed\" when the product "
    "itself can't be sold on Mercado Libre (or only with a registration the seller hasn't shown).\n"
    "When fixable, write the corrected listing in Spanish (Argentina): a title per item (max 60 characters, "
    "keeping each item's own variation words such as its color), one description for all of them (plain "
    "text, no contact details, no links, no medical or therapeutic claims), one family_name shared by all of "
    "them (the product's name without the variation words, max 60 characters), and the characteristics to change: "
    "only ids that appear in the listings, a new value as text, or null to leave one out. Never change "
    "SELLER_SKU, prices, pictures, package or the category.\n"
    "Return ONLY a JSON object: {\"verdict\": \"fixable\" or \"not_allowed\", \"reason\": \"why it was "
    "moderated, one or two sentences in English\", \"family_name\": \"…\", \"titles\": {\"<item id>\": \"…\"}, "
    "\"description\": \"…\", "
    "\"attributes\": {\"<id>\": \"value or null\"}, \"changes\": [{\"field\": \"title, description or the "
    "attribute id\", \"why\": \"one short sentence in English\"}]}."
)


def fix_flagged(listings, description, infractions):
    """Mistral's proposal for a moderated family of listings: a verdict, the likely reason, and a corrected copy.

    listings: [{item_id, title, category_id, status, sub_status, characteristics: [{id, name, value}]}].
    Gets listing data only: never tokens or costs. Unknown ids, and fields Vimple owns, are dropped.
    """
    answer = ai.complete_json(
        FLAGGED_PROMPT,
        {"listings": listings, "description": (description or "")[:8000], "infractions": infractions[:20]},
        retries=1,
    )
    item_ids = {str(row["item_id"]) for row in listings}
    known = {str(item["id"]) for row in listings for item in row.get("characteristics") or []}
    locked = {"SELLER_SKU", "SELLER_PACKAGE_HEIGHT", "SELLER_PACKAGE_WIDTH", "SELLER_PACKAGE_LENGTH",
              "SELLER_PACKAGE_WEIGHT", "ITEM_CONDITION"}
    verdict = "not_allowed" if answer.get("verdict") == "not_allowed" else "fixable"
    titles = {
        str(key): str(value).strip()[:60]
        for key, value in (answer.get("titles") or {}).items()
        if str(key) in item_ids and isinstance(value, str) and value.strip()
    } if isinstance(answer.get("titles"), dict) else {}
    attributes = {}
    if isinstance(answer.get("attributes"), dict):
        for key, value in answer["attributes"].items():
            if str(key) in known and str(key) not in locked and (value is None or isinstance(value, (str, int, float))):
                attributes[str(key)] = None if value in (None, "", "null") else str(value).strip()[:255]
    changes = [
        {"field": str(item.get("field") or "")[:64], "why": str(item.get("why") or "")[:300]}
        for item in answer.get("changes") or [] if isinstance(item, dict)
    ][:30]
    return {
        "verdict": verdict,
        "reason": str(answer.get("reason") or "")[:600],
        "titles": titles,
        "family_name": str(answer.get("family_name") or "").strip()[:60] if verdict == "fixable" else "",
        "description": str(answer.get("description") or "").strip()[:50000] if verdict == "fixable" else "",
        "attributes": attributes if verdict == "fixable" else {},
        "changes": changes,
    }
