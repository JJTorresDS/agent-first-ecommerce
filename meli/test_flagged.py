"""Flagged listings: why Mercado Libre moderated them, Copy listing, the AI proposal and Fix and relist."""

from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.test import TestCase, override_settings

from accounts.models import Membership
from catalog.test_suggest import FakeMistral
from catalog.test_views import member
from catalog.tests import product

from .listings import store_items
from .models import ListingDraft, MeliListing, MeliModeration
from .test_listings import item
from .tests import TokenResponse, shared_seller

SELLER = "468424240"
DESCRIPTION = "Antifaz con gel para terapia de frío: desinflama y alivia el dolor de cabeza."


def mask(item_id, color, sku="", status="under_review", sub_status=("forbidden",)):
    return item(
        item_id, sku=sku, status=status, price=5999, title=f"Mascarilla Gel Frío Antifaz Para Ojeras {color}",
        family_name="Mascarilla Gel Frío Antifaz Para Ojeras", sub_status=list(sub_status), category_id="MLA417715",
        pictures=[{"id": f"{item_id}-P1", "url": f"http://http2.mlstatic.com/{item_id}.jpg",
                   "secure_url": f"https://http2.mlstatic.com/{item_id}.jpg"}],
        attributes=[
            *([{"id": "SELLER_SKU", "value_name": sku}] if sku else []),
            {"id": "BRAND", "name": "Marca", "value_name": "naez"},
            {"id": "MODEL", "name": "Modelo", "value_name": "LOVE"},
            {"id": "COLOR", "name": "Color", "value_name": color},
            {"id": "MATERIAL", "name": "Material", "value_name": "Algodón"},
            {"id": "ITEM_CONDITION", "name": "Condición", "value_name": "Nuevo"},
            {"id": "VALUE_ADDED_TAX", "name": "IVA", "value_name": "21 %"},
            {"id": "SELLER_PACKAGE_HEIGHT", "value_name": "21 cm"},
            {"id": "SELLER_PACKAGE_WIDTH", "value_name": "30 cm"},
            {"id": "SELLER_PACKAGE_LENGTH", "value_name": "12 cm"},
            {"id": "SELLER_PACKAGE_WEIGHT", "value_name": "0.678 kg"},
        ],
    )


class FakeModeration:
    def __init__(self):
        self.calls = []

    def __call__(self, request, timeout=15):
        url = urlparse(request.full_url)
        self.calls.append(url.path)
        if url.path == f"/moderations/infractions/{SELLER}":
            related = parse_qs(url.query)["related_item_id"][0]
            return TokenResponse({"infractions": [{
                "id": f"I-{related}", "related_item_id": related, "element_id": related, "element_type": "ITM",
                "reason": "Publicación de productos con propiedades terapéuticas", "remedy": "Modificá la descripción",
                "filter_subgroup": "PROHIBITED", "date_created": "2026-11-28T13:36:00.000Z",
            }]})
        if url.path.startswith("/items/") and url.path.endswith("/description"):
            return TokenResponse({"plain_text": DESCRIPTION})
        raise AssertionError(request.full_url)


@patch("meli.drafts.check")
class FlaggedTests(TestCase):
    def setUp(self):
        self.organization = shared_seller("Molihaus", user_id=SELLER)
        self.user = member(self.organization)
        self.client.force_login(self.user)
        self.meli = FakeModeration()
        patcher = patch("meli.client.urlopen", side_effect=self.meli)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.product = product(self.organization, list_price=Decimal("3500"))

    def store(self, *items, organization=None):
        # Why is read once the write commits.
        with self.captureOnCommitCallbacks(execute=True):
            store_items(organization or self.organization, {body["id"]: body for body in items})

    def test_an_item_that_turns_under_review_has_its_reason_and_description_read_once(self, check):
        self.store(mask("MLA1", "Rosa", status="active", sub_status=()))
        self.assertFalse(MeliModeration.objects.exists())
        self.store(mask("MLA1", "Rosa"))
        row = MeliModeration.objects.get(organization=self.organization, item_id="MLA1")
        self.assertEqual(row.state, "ok")
        self.assertEqual(row.infractions[0]["reason"], "Publicación de productos con propiedades terapéuticas")
        self.assertEqual(row.description, DESCRIPTION)
        calls = len(self.meli.calls)
        self.store(mask("MLA1", "Rosa"))
        self.assertEqual(len(self.meli.calls), calls, "Still under review: not read again")

    def test_the_tab_shows_this_organizations_flagged_family_with_its_reason(self, check):
        self.store(mask("MLA1", "Rosa"), mask("MLA2", "Azul"), mask("MLA3", "Negro", status="active", sub_status=()))
        other = shared_seller("Other", user_id="555")
        MeliListing.objects.create(organization=other, item_id="MLA9", title="Not ours", status="under_review",
                                   synced_at=MeliListing.objects.first().synced_at)
        page = self.client.get("/catalog/meli/flagged/")
        self.assertContains(page, "Mascarilla Gel Frío Antifaz Para Ojeras</h2>", count=1, html=False)
        self.assertContains(page, "Publicación de productos con propiedades terapéuticas", count=2)
        self.assertContains(page, "Removed by Mercado Libre")
        self.assertNotContains(page, "Not ours")
        self.assertNotContains(page, "MLA3")
        self.assertContains(self.client.get("/catalog/"), 'title="Listings Mercado Libre moderated">2</span>', html=False)

    def test_a_first_visit_reads_items_flagged_before_vimple_read_reasons(self, check):
        self.store(mask("MLA1", "Rosa"))
        MeliModeration.objects.all().delete()
        self.client.get("/catalog/meli/flagged/")
        self.assertEqual(MeliModeration.objects.get().state, "ok")

    def test_copy_keeps_the_listings_values_and_its_description(self, check):
        self.store(mask("MLA1", "Rosa"))
        listing = MeliListing.objects.get(item_id="MLA1")
        response = self.client.post(f"/catalog/meli/listings/{listing.pk}/copy/")
        draft = ListingDraft.objects.get()
        self.assertRedirects(response, f"/catalog/meli/new/{draft.pk}/", fetch_redirect_response=False)
        self.assertEqual((draft.kind, draft.source_item_id, draft.title), ("fast", "MLA1", "Mascarilla Gel Frío Antifaz Para Ojeras"))
        self.assertEqual(draft.price, Decimal("5999"))
        self.assertEqual(draft.pictures, ["https://http2.mlstatic.com/MLA1.jpg"])
        self.assertEqual(draft.picture_ids, {"https://http2.mlstatic.com/MLA1.jpg": "MLA1-P1"})
        self.assertEqual(draft.attributes, {"BRAND": "naez", "MODEL": "LOVE", "COLOR": "Rosa", "MATERIAL": "Algodón"})
        self.assertEqual((draft.weight_g, draft.height_cm, draft.width_cm, draft.length_cm),
                         (678, Decimal("21.0"), Decimal("30.0"), Decimal("12.0")))
        self.assertEqual(draft.description_parts, [{"text": DESCRIPTION}])
        check.assert_called_once_with(self.organization, [draft.pk])

    def test_a_linked_listing_is_copied_as_its_products_draft_with_its_own_title(self, check):
        from .drafts import build_item, defaults_for

        self.store(mask("MLA1", "Multicolor", sku=self.product.sku))
        listing = MeliListing.objects.get(item_id="MLA1")
        self.assertEqual(listing.product_id, self.product.pk)
        self.client.post(f"/catalog/meli/listings/{listing.pk}/copy/")
        draft = ListingDraft.objects.get()
        self.assertEqual((draft.kind, draft.product_id), ("product", self.product.pk))
        self.assertNotIn("BRAND", draft.attributes)
        body = build_item(draft, defaults_for(self.organization))
        self.assertEqual(body["title"], "Mascarilla Gel Frío Antifaz Para Ojeras")
        self.assertIn({"id": "SELLER_SKU", "value_name": self.product.sku}, body["attributes"])
        self.assertEqual(body["pictures"], [{"id": "MLA1-P1"}])
        page = self.client.get(f"/catalog/meli/new/{draft.pk}/")
        self.assertContains(page, "Copied from")
        self.assertContains(page, 'name="title" value="Mascarilla Gel Frío Antifaz Para Ojeras"', html=False)
        self.assertContains(page, "Copied</span>")

    def test_another_organizations_listing_cant_be_copied_and_viewers_cant_copy(self, check):
        other = shared_seller("Other", user_id="555")
        self.store(mask("MLA9", "Rosa"), organization=other)
        theirs = MeliListing.objects.get(item_id="MLA9")
        self.assertEqual(self.client.post(f"/catalog/meli/listings/{theirs.pk}/copy/").status_code, 404)
        self.store(mask("MLA1", "Rosa"))
        viewer = member(self.organization, role=Membership.Role.VIEWER, username="viewer")
        self.client.force_login(viewer)
        ours = MeliListing.objects.get(item_id="MLA1")
        self.assertEqual(self.client.post(f"/catalog/meli/listings/{ours.pk}/copy/").status_code, 403)
        self.assertFalse(ListingDraft.objects.exists())

    @override_settings(MISTRAL_API_KEY="test-key")
    def test_suggest_and_fix_and_relist_make_one_corrected_draft_per_item(self, check):
        self.store(mask("MLA1", "Rosa"), mask("MLA2", "Azul"))
        fake = FakeMistral({
            "verdict": "fixable",
            "reason": "The description makes therapeutic claims.",
            "titles": {"MLA1": "Antifaz Gel Para Dormir Rosa", "MLA2": "Antifaz Gel Para Dormir Azul", "MLA7": "x"},
            "description": "Antifaz de gel reutilizable, para usar frío o tibio.",
            "attributes": {"MATERIAL": "Gel y tela", "SELLER_SKU": "HACK", "INVENTED": "x", "COLOR": None},
            "changes": [{"field": "description", "why": "Removes the medical claims."}],
        })
        with patch("vimple.ai.urlopen", side_effect=fake):
            self.client.post("/catalog/meli/flagged/", {"action": "suggest", "items": "MLA1,MLA2"})
        asked = fake.asked[0]["messages"][1]["content"]
        self.assertIn("propiedades terapéuticas", asked)
        self.assertIn("desinflama", asked)
        fix = MeliModeration.objects.get(item_id="MLA1").ai_fix
        self.assertEqual(fix["attributes"], {"MATERIAL": "Gel y tela", "COLOR": None})
        self.assertNotIn("MLA7", fix["titles"])
        page = self.client.get("/catalog/meli/flagged/")
        self.assertContains(page, "AI: can be fixed")
        self.assertContains(page, "Fix and relist (2)")
        self.client.post("/catalog/meli/flagged/", {"action": "relist", "items": "MLA1,MLA2"})
        drafts = {draft.source_item_id: draft for draft in ListingDraft.objects.all()}
        self.assertEqual(drafts["MLA1"].title, "Antifaz Gel Para Dormir Rosa")
        self.assertEqual(drafts["MLA2"].attributes["MATERIAL"], "Gel y tela")
        self.assertIsNone(drafts["MLA2"].attributes["COLOR"])
        self.assertEqual(drafts["MLA1"].description_parts, [{"text": "Antifaz de gel reutilizable, para usar frío o tibio."}])

    @override_settings(MISTRAL_API_KEY="test-key")
    def test_a_product_the_ai_finds_not_allowed_is_not_relisted(self, check):
        self.store(mask("MLA1", "Rosa"))
        fake = FakeMistral({"verdict": "not_allowed", "reason": "Needs an ANMAT registration.", "description": "x"})
        with patch("vimple.ai.urlopen", side_effect=fake):
            self.client.post("/catalog/meli/flagged/", {"action": "suggest", "items": "MLA1"})
        page = self.client.get("/catalog/meli/flagged/")
        self.assertContains(page, "AI: not allowed on Mercado Libre")
        self.assertNotContains(page, "Fix and relist")
        self.client.post("/catalog/meli/flagged/", {"action": "relist", "items": "MLA1"})
        self.assertFalse(ListingDraft.objects.exists())

    def test_another_organizations_items_cant_be_relisted(self, check):
        other = shared_seller("Other", user_id="555")
        self.store(mask("MLA9", "Rosa"), organization=other)
        MeliModeration.objects.filter(item_id="MLA9").update(ai_fix={"verdict": "fixable", "items": ["MLA9"]})
        self.client.post("/catalog/meli/flagged/", {"action": "relist", "items": "MLA9"})
        self.assertFalse(ListingDraft.objects.exists())
