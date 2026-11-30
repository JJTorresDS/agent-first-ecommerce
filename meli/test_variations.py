"""Add variation: a new item in an existing listing's family, as another color or size."""

from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from catalog.test_views import member
from catalog.tests import product

from .drafts import build_item, defaults_for
from .listings import store_items
from .models import ListingDraft, MeliListing, SellerProfile
from .test_flagged import SELLER, FakeModeration, mask
from .tests import shared_seller
from .variations import family_state, variation_problem

FAMILY = 2720004486279120
NAME = "Mascarilla Gel Frío Antifaz Para Ojeras "  # Mercado Libre keeps a trailing space; so must we.
SCHEMA = [
    {"id": "COLOR", "name": "Color", "type": "string", "values": [], "value_ids": [], "variation": True},
    {"id": "MATERIAL", "name": "Material", "type": "string", "values": [], "value_ids": []},
]


def family_item(item_id, color, family_id=FAMILY, **fields):
    body = mask(item_id, color, status="active", sub_status=(), **fields)
    body.update(family_id=family_id, family_name=NAME)
    return body


@patch("meli.drafts.check")
class VariationTests(TestCase):
    def setUp(self):
        self.organization = shared_seller("Molihaus", user_id=SELLER)
        SellerProfile.objects.create(organization=self.organization, payload={"tags": ["normal", "user_product_seller"]})
        self.client.force_login(member(self.organization))
        patcher = patch("meli.client.urlopen", side_effect=FakeModeration())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.rosa = product(self.organization, variant="ROSA", list_price=Decimal("6500"),
                            attributes={"COLOR": "Rosa"})
        store_items(self.organization, {body["id"]: body for body in (
            family_item("MLA1", "Multicolor"), family_item("MLA2", "Azul"), family_item("MLA8", "Negro", family_id=1),
        )})
        self.source = MeliListing.objects.get(item_id="MLA1")

    def url(self, listing=None):
        return f"/catalog/meli/listings/{(listing or self.source).pk}/variation/"

    def test_the_page_lists_the_listings_variations_by_color(self, check):
        page = self.client.get(self.url())
        self.assertContains(page, "<strong>Multicolor</strong>", html=False)
        self.assertContains(page, "<strong>Azul</strong>", html=False)
        self.assertNotContains(page, "Negro", msg_prefix="another family")
        self.assertContains(page, "Add another color")
        self.assertContains(page, f'<option value="{self.rosa.sku}">', html=False)

    def test_a_variation_draft_keeps_the_exact_family_name_and_category_and_drops_the_color(self, check):
        response = self.client.post(self.url(), {"sku": self.rosa.sku.lower()})
        draft = ListingDraft.objects.get()
        self.assertRedirects(response, f"/catalog/meli/new/{draft.pk}/", fetch_redirect_response=False)
        self.assertEqual((draft.kind, draft.product_id, draft.family_id, draft.family_name, draft.category_id),
                         ("product", self.rosa.pk, str(FAMILY), NAME, "MLA417715"))
        self.assertNotIn("COLOR", draft.attributes)
        self.assertNotIn("BRAND", draft.attributes)
        self.assertEqual(draft.attributes["MATERIAL"], "Algodón")
        self.assertEqual(draft.price, Decimal("6500"))
        draft.category_schema = SCHEMA
        body = build_item(draft, defaults_for(self.organization), user_products=True)
        self.assertEqual(body["family_name"], NAME)
        self.assertIn({"id": "COLOR", "value_name": "Rosa"}, body["attributes"], "the product's own color")
        self.assertEqual(variation_problem(draft, body, True), "")
        page = self.client.get(f"/catalog/meli/new/{draft.pk}/")
        self.assertContains(page, "Variation of")
        self.assertContains(page, 'name="category_id" value="MLA417715"', html=False)

    def test_the_check_stops_a_variation_the_listing_already_has_or_one_without_its_color(self, check):
        self.client.post(self.url(), {"sku": ""})
        draft = ListingDraft.objects.get()
        self.assertEqual(draft.kind, "fast")
        draft.category_schema = SCHEMA
        body = build_item(draft, defaults_for(self.organization), user_products=True)
        self.assertEqual(variation_problem(draft, body, True),
                         "Set what makes this variation different (Color) below, then Save and check.")
        draft.attributes = {**draft.attributes, "COLOR": "azul"}
        body = build_item(draft, defaults_for(self.organization), user_products=True)
        self.assertEqual(variation_problem(draft, body, True),
                         "MLA2 in this listing is already Color azul. Change Color, then Save and check.")
        draft.category_id = "MLA1271"
        self.assertIn("stays in its listing's category", variation_problem(draft, body, True))
        self.assertIn("user products", variation_problem(draft, body, False))

    def test_once_posted_the_draft_says_whether_it_joined_the_listing(self, check):
        self.client.post(self.url(), {"sku": self.rosa.sku})
        draft = ListingDraft.objects.get()
        draft.item_id = "MLA5"
        draft.save()
        self.assertEqual(family_state(draft)[0], "waiting")
        store_items(self.organization, {"MLA5": family_item("MLA5", "Rosa")})
        state, members = family_state(draft)
        self.assertEqual((state, [row.item_id for row in members]), ("joined", ["MLA1", "MLA2"]))
        self.assertContains(self.client.get(f"/catalog/meli/new/{draft.pk}/"), "In the same listing")
        store_items(self.organization, {"MLA5": family_item("MLA5", "Rosa", family_id=99)})
        self.assertEqual(family_state(draft)[0], "apart")

    def test_an_unknown_or_another_organizations_sku_makes_no_draft(self, check):
        other = shared_seller("Other", user_id="555")
        theirs = product(other, variant="VERDE")
        page = self.client.post(self.url(), {"sku": theirs.sku})
        self.assertContains(page, f"No product with SKU {theirs.sku}")
        self.assertFalse(ListingDraft.objects.exists())
        store_items(other, {"MLA9": family_item("MLA9", "Rosa")})
        self.assertEqual(self.client.get(self.url(MeliListing.objects.get(item_id="MLA9"))).status_code, 404)

    def test_without_user_products_no_variation_is_made(self, check):
        SellerProfile.objects.filter(organization=self.organization).update(payload={"tags": ["normal"]})
        self.assertContains(self.client.get(self.url()), "doesn't use user products")
        self.client.post(self.url(), {"sku": self.rosa.sku})
        self.assertFalse(ListingDraft.objects.exists())

    def test_the_listings_row_offers_add_variation(self, check):
        self.assertContains(self.client.get("/catalog/meli/"), self.url())


SCHEMA_PLAIN = [
    {"id": "COLOR", "name": "Color", "type": "string", "values": [], "value_ids": []},
    {"id": "MAIN_COLOR", "name": "Color principal", "type": "string", "values": [], "value_ids": []},
    {"id": "MATERIAL", "name": "Material", "type": "string", "values": [], "value_ids": []},
]


@patch("meli.drafts.check")
class VariationBoxTests(TestCase):
    """Draft 35's shape: a fast copy of an item in a family of three, Color among the recommended fields."""

    def setUp(self):
        self.organization = shared_seller("Molihaus", user_id=SELLER)
        SellerProfile.objects.create(organization=self.organization, payload={"tags": ["user_product_seller"]})
        self.client.force_login(member(self.organization))
        patcher = patch("meli.client.urlopen", side_effect=FakeModeration())
        patcher.start()
        self.addCleanup(patcher.stop)
        store_items(self.organization, {body["id"]: body for body in (
            family_item("MLA1", "Multicolor"), family_item("MLA2", "Azul"), family_item("MLA3", "Rosa"),
        )})

    def copy(self, item_id="MLA3"):
        self.client.post(f"/catalog/meli/listings/{MeliListing.objects.get(item_id=item_id).pk}/copy/")
        draft = ListingDraft.objects.latest("pk")
        draft.category_schema = SCHEMA_PLAIN
        draft.save()
        return draft

    def test_a_copy_stays_in_its_listing_and_color_comes_first_with_the_family(self, check):
        draft = self.copy()
        self.assertEqual((draft.family_id, draft.family_name), (str(FAMILY), NAME))
        page = self.client.get(f"/catalog/meli/new/{draft.pk}/")
        body = page.content.decode()
        self.assertContains(page, "Makes the variation")
        self.assertContains(page, "Keep in the same listing (Mascarilla Gel Frío Antifaz Para Ojeras )")
        box = body[body.index("data-variation-box"):body.index("Required by Mercado Libre")]
        self.assertIn('id="ga-COLOR"', box)
        self.assertNotIn('id="ga-MATERIAL"', box)
        self.assertIn("<figcaption>Multicolor</figcaption>", box)
        self.assertIn("<figcaption>Azul</figcaption>", box)
        self.assertEqual(body.count('id="ga-COLOR"'), 1)

    def test_the_copy_of_a_selling_item_must_change_its_color_or_leave_the_listing(self, check):
        from .draft_views import _keep_family

        draft = self.copy()
        draft.attributes = {**draft.attributes, "COLOR": "Rosa"}
        body = build_item(draft, defaults_for(self.organization), user_products=True)
        self.assertIn("(or untick Keep in the same listing)", variation_problem(draft, body, True))
        _keep_family(self.organization, draft, False)
        self.assertEqual((draft.family_id, draft.family_name), ("", ""))
        _keep_family(self.organization, draft, True)
        self.assertEqual(draft.family_name, NAME)

    def test_a_taken_down_item_can_be_replaced_by_its_copy(self, check):
        store_items(self.organization, {"MLA3": {**family_item("MLA3", "Rosa"), "status": "under_review"}})
        draft = self.copy()
        draft.attributes = {**draft.attributes, "COLOR": "Rosa"}
        body = build_item(draft, defaults_for(self.organization), user_products=True)
        self.assertEqual(variation_problem(draft, body, True), "")

    def test_a_draft_without_a_family_still_puts_color_first_without_the_strip(self, check):
        draft = self.copy()
        draft.family_id = draft.family_name = ""
        draft.source_item_id = ""
        draft.save()
        page = self.client.get(f"/catalog/meli/new/{draft.pk}/")
        self.assertContains(page, "Makes the variation")
        self.assertNotContains(page, "wide family-strip")
        self.assertNotContains(page, "Keep in the same listing")
