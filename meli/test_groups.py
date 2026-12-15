"""Listing groups: a model's variants, or any products, posted as one Mercado Libre listing."""

import json
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import urlparse

from django.test import TestCase

from accounts.models import Membership
from catalog.models import MasterProduct
from catalog.test_views import member
from catalog.tests import product, product_model

from .drafts import GENERIC_BRAND_ID, build_item, defaults_for
from .models import ListingDraft, ListingGroup, SellerProfile
from .tests import TokenResponse, shared_seller

SELLER = "468424240"
FAMILY = 4181561484936315


def variant(organization, model, name, **fields):
    return MasterProduct.objects.create(product_model=model, variant=name, list_price=Decimal("9999"),
                                        weight_g=300, length_cm=20, width_cm=15, height_cm=10, **fields)


class FakePosting:
    """POST /items answers with a family_id; the item is read back as posted."""

    def __init__(self):
        self.posted = []

    def __call__(self, request, timeout=15):
        url = urlparse(request.full_url)
        if request.get_method() == "POST" and url.path == "/items":
            body = json.loads(request.data.decode())
            item_id = f"MLA{900 + len(self.posted)}"
            self.posted.append(body)
            return TokenResponse({"id": item_id, "family_id": FAMILY, "shipping": {}})
        if request.get_method() == "POST" and url.path.endswith("/description"):
            return TokenResponse({})
        if url.path == "/items":
            ids = url.query.split("ids=")[1].split("&")[0].split(",")
            return TokenResponse([{"code": 200, "body": {
                "id": item_id, "status": "active", "title": "x", "price": 9999, "category_id": "MLA378397",
                "family_id": FAMILY, "family_name": self.posted[-1].get("family_name"), "attributes": [],
            }} for item_id in ids])
        raise AssertionError(request.full_url)


@patch("meli.drafts.check")
class GroupTests(TestCase):
    def setUp(self):
        self.organization = shared_seller("Molihaus", user_id=SELLER)
        SellerProfile.objects.create(organization=self.organization, nickname="MOLIHAUS",
                                     payload={"tags": ["user_product_seller"]})
        self.client.force_login(member(self.organization))
        self.model = product_model(self.organization, code="ANTI", brand="NAEZ", name="Antifaz con gel")
        self.model.description = "Antifaz de gel reutilizable."
        self.model.meli_category_id = "MLA417715"
        self.model.save()
        from django.utils import timezone

        from inventory.models import InventorySettings

        InventorySettings.objects.create(organization=self.organization, started_at=timezone.now())
        self.rosa = variant(self.organization, self.model, "ROSA")
        self.azul = variant(self.organization, self.model, "AZUL")

    def group(self):
        return ListingGroup.objects.get(organization=self.organization)

    def test_a_variant_takes_its_models_category_unless_it_has_its_own(self, check):
        self.assertEqual(self.rosa.listing_category_id, "MLA417715")
        self.rosa.meli_category_id = "MLA1"
        self.assertEqual(self.rosa.listing_category_id, "MLA1")

    def test_a_models_variants_become_one_listing_with_the_models_name_and_category(self, check):
        model_page = self.client.get(f"/catalog/models/{self.model.pk}/")
        self.assertContains(model_page, "List all variants as one Mercado Libre listing")
        self.assertContains(model_page, 'name="meli_category_id"', html=False)
        page = self.client.get("/catalog/meli/new/?start=group")
        self.assertContains(page, "Antifaz con gel · Brand NAEZ (2)")
        response = self.client.post("/catalog/meli/groups/new/", {"model": self.model.pk})
        group = self.group()
        self.assertRedirects(response, f"/catalog/meli/groups/{group.pk}/", fetch_redirect_response=False)
        self.assertEqual((group.family_name, group.category_id, group.brand_override), ("Antifaz con gel", "MLA417715", ""))
        self.assertEqual(sorted(item.value for item in group.items.all()), ["Azul", "Rosa"])
        self.client.post(f"/catalog/meli/groups/{group.pk}/", {"action": "drafts", "family_name": "Antifaz con gel",
                                                              "category_id": "MLA417715"})
        drafts = {draft.product_id: draft for draft in ListingDraft.objects.all()}
        rosa = drafts[self.rosa.pk]
        self.assertEqual((rosa.group_id, rosa.family_name, rosa.category_id, rosa.title),
                         (group.pk, "Antifaz con gel", "MLA417715", "Antifaz con gel Rosa"))
        self.assertEqual(rosa.attributes, {"COLOR": "Rosa"})
        body = build_item(rosa, defaults_for(self.organization), user_products=True)
        self.assertEqual(body["family_name"], "Antifaz con gel")
        self.assertIn({"id": "COLOR", "value_name": "Rosa"}, body["attributes"])

    def test_mixed_products_get_one_brand_and_a_typed_family_name(self, check):
        other = product_model(self.organization, code="LAV", brand="OTRA", name="Lavanda")
        lavanda = variant(self.organization, other, "LILA", gtin="")
        self.client.post("/catalog/meli/groups/new/", {"product": [self.rosa.pk, lavanda.pk]})
        group = self.group()
        self.assertEqual((group.family_name, group.brand_override), ("", "MOLIHAUS"))
        self.assertEqual(group.items.get(product=lavanda).value, "Lavanda Lila")
        page = self.client.get(f"/catalog/meli/groups/{group.pk}/")
        self.assertContains(page, "One brand for all")
        response = self.client.post(f"/catalog/meli/groups/{group.pk}/", {"action": "drafts", "category_id": "MLA378397"})
        self.assertFalse(ListingDraft.objects.exists(), "no family name yet")
        self.client.post(f"/catalog/meli/groups/{group.pk}/", {
            "action": "drafts", "family_name": "Planta Artificial Chica Con Maceta", "category_id": "MLA378397",
            "brand_override": "MOLIHAUS",
        })
        draft = ListingDraft.objects.get(product=lavanda)
        self.assertEqual(draft.attributes, {"COLOR": "Lavanda Lila", "BRAND": "MOLIHAUS", "EMPTY_GTIN_REASON": "Otra razón"})
        self.client.post(f"/catalog/meli/groups/{group.pk}/", {"action": "drafts", "brand_override": "Generic"})
        draft.refresh_from_db()
        draft.category_schema = []
        self.assertEqual(draft.attributes["BRAND"], "Generic")
        self.assertNotIn("EMPTY_GTIN_REASON", draft.attributes)
        body = build_item(draft, defaults_for(self.organization), user_products=True)
        self.assertIn({"id": "BRAND", "value_id": GENERIC_BRAND_ID}, body["attributes"])
        self.assertEqual(body["family_name"], "Planta Artificial Chica Con Maceta")

    def test_repeated_values_make_no_drafts(self, check):
        self.client.post("/catalog/meli/groups/new/", {"model": self.model.pk})
        group = self.group()
        items = list(group.items.all())
        response = self.client.post(f"/catalog/meli/groups/{group.pk}/", {
            "action": "drafts", "family_name": "Antifaz", "category_id": "MLA417715",
            f"value-{items[0].pk}": "Rosa", f"value-{items[1].pk}": "rosa",
        }, follow=True)
        self.assertContains(response, "Two products have the same color")
        self.assertFalse(ListingDraft.objects.exists())

    @patch("meli.drafts._stock_problem", return_value="")
    def test_posting_the_group_gives_the_first_items_family_to_the_rest(self, stock, check):
        self.client.post("/catalog/meli/groups/new/", {"model": self.model.pk})
        group = self.group()
        self.client.post(f"/catalog/meli/groups/{group.pk}/", {"action": "drafts"})
        ListingDraft.objects.update(status=ListingDraft.Status.READY)
        fake = FakePosting()
        with patch("meli.client.urlopen", side_effect=fake):
            self.client.post(f"/catalog/meli/groups/{group.pk}/", {"action": "post"})
        group.refresh_from_db()
        self.assertEqual(group.family_id, str(FAMILY))
        self.assertEqual([body["family_name"] for body in fake.posted], ["Antifaz con gel", "Antifaz con gel"])
        self.assertEqual(set(ListingDraft.objects.values_list("family_id", "status")), {(str(FAMILY), "published")})
        page = self.client.get(f"/catalog/meli/groups/{group.pk}/")
        self.assertContains(page, "In the listing")
        self.assertContains(page, 'name="family_name" id="id_family_name" value="Antifaz con gel" data-original="Antifaz con gel" maxlength="255" disabled', html=False)

    def test_the_group_draft_shows_its_attribute_first_with_the_other_drafts(self, check):
        self.client.post("/catalog/meli/groups/new/", {"model": self.model.pk})
        group = self.group()
        self.client.post(f"/catalog/meli/groups/{group.pk}/", {"action": "drafts"})
        rosa = ListingDraft.objects.get(product=self.rosa)
        rosa.category_schema = [{"id": "COLOR", "name": "Color", "type": "string", "values": [], "value_ids": []},
                                {"id": "MATERIAL", "name": "Material", "type": "string", "values": [], "value_ids": []}]
        rosa.save()
        page = self.client.get(f"/catalog/meli/new/{rosa.pk}/")
        body = page.content.decode()
        box = body[body.index("data-variation-box"):body.index("Required by Mercado Libre")]
        self.assertIn('id="ga-COLOR"', box)
        self.assertIn("<figcaption>Azul</figcaption>", box)

    def test_another_organizations_products_and_groups_stay_out_and_viewers_cant_group(self, check):
        other = shared_seller("Other", user_id="555")
        theirs = product(other, variant="VERDE")
        self.client.post("/catalog/meli/groups/new/", {"product": [self.rosa.pk, theirs.pk]})
        self.assertFalse(ListingGroup.objects.exists(), "one product of ours isn't a group")
        foreign = ListingGroup.objects.create(organization=other, family_name="Theirs")
        self.assertEqual(self.client.get(f"/catalog/meli/groups/{foreign.pk}/").status_code, 404)
        self.client.force_login(member(self.organization, role=Membership.Role.VIEWER, username="viewer"))
        self.assertEqual(self.client.post("/catalog/meli/groups/new/", {"model": self.model.pk}).status_code, 403)

    def combos(self):
        from catalog.test_combos import combo

        return (
            combo(self.organization, code="ANTIX2", title="Kit Antifaz x2", list_price=Decimal("15000"), meli_category_id="MLA417715"),
            combo(self.organization, code="ANTIX3", title="Kit Antifaz x3", list_price=Decimal("21000"), meli_category_id="MLA417715"),
        )

    def test_combos_are_picked_like_products_and_go_out_as_one_listing(self, check):
        two, three = self.combos()
        pick = self.client.get("/catalog/meli/groups/pick/", {"q": "Kit"})
        self.assertContains(pick, f'name="combo" value="{two.pk}"')
        self.assertContains(pick, "COMBO-ANTIX3")
        self.client.post("/catalog/meli/groups/new/", {"combo": [two.pk, three.pk]})
        group = self.group()
        self.assertEqual((group.category_id, group.brand_override), ("MLA417715", ""))
        self.assertEqual([item.value for item in group.items.all()], ["Kit Antifaz x2", "Kit Antifaz x3"])
        page = self.client.get(f"/catalog/meli/groups/{group.pk}/")
        self.assertContains(page, "COMBO-ANTIX2")
        self.client.post(f"/catalog/meli/groups/{group.pk}/", {
            "action": "drafts", "family_name": "Kit Antifaz con gel", "category_id": "MLA417715",
        })
        drafts = ListingDraft.objects.order_by("pk")
        self.assertEqual([(d.kind, d.combo_id, d.group_id) for d in drafts],
                         [("combo", two.pk, group.pk), ("combo", three.pk, group.pk)])
        self.assertEqual(drafts[0].family_name, "Kit Antifaz con gel")
        self.assertEqual(drafts[0].attributes, {"COLOR": "Kit Antifaz x2"})
        # Each combo goes out as a regular listing with the group's exact family name: Mercado Libre joins them.
        bodies = []
        for draft in drafts:
            draft.category_schema = []
            bodies.append(build_item(draft, defaults_for(self.organization), user_products=True))
        self.assertEqual({body["family_name"] for body in bodies}, {"Kit Antifaz con gel"})
        self.assertEqual({body["category_id"] for body in bodies}, {"MLA417715"})
        self.assertNotIn("title", bodies[0])
        self.assertNotIn("catalog_listing", bodies[0])
        values = [{a["id"]: a.get("value_name") or a.get("value_id") for a in body["attributes"]} for body in bodies]
        self.assertEqual([v["COLOR"] for v in values], ["Kit Antifaz x2", "Kit Antifaz x3"])
        self.assertEqual([v["SELLER_SKU"] for v in values], ["COMBO-ANTIX2", "COMBO-ANTIX3"])
        self.assertEqual({v["BRAND"] for v in values}, {GENERIC_BRAND_ID})

    def test_products_and_combos_mix_in_one_group(self, check):
        two, _three = self.combos()
        self.client.post("/catalog/meli/groups/new/", {"product": [self.rosa.pk], "combo": [two.pk]})
        group = self.group()
        self.assertEqual(group.brand_override, "MOLIHAUS")
        self.assertEqual({(i.product_id, i.combo_id) for i in group.items.all()}, {(self.rosa.pk, None), (None, two.pk)})
        self.client.post("/catalog/meli/groups/new/", {"group": group.pk, "combo": [two.pk]})
        self.assertEqual(group.items.count(), 2, "a combo already in the group isn't added twice")
        self.client.post(f"/catalog/meli/groups/{group.pk}/", {
            "action": "drafts", "family_name": "Antifaz", "category_id": "MLA417715", "brand_override": "MOLIHAUS",
        })
        self.assertEqual(ListingDraft.objects.get(combo=two).attributes["BRAND"], "MOLIHAUS")
        self.assertEqual(ListingDraft.objects.filter(group=group).count(), 2)

    def test_another_organizations_combos_stay_out(self, check):
        from catalog.test_combos import combo

        two, _three = self.combos()
        other = shared_seller("Other", user_id="556")
        theirs = combo(other, code="THEIRS", title="Kit Ajeno x2")
        self.assertNotContains(self.client.get("/catalog/meli/groups/pick/", {"q": "Kit"}), "Kit Ajeno")
        self.client.post("/catalog/meli/groups/new/", {"combo": [two.pk, theirs.pk]})
        self.assertFalse(ListingGroup.objects.exists(), "one combo of ours isn't a group")

    def test_variation_options_put_mercado_libres_variation_fields_first(self, check):
        schema = [
            {"id": "MATERIAL", "name": "Material"},
            {"id": "BRAND", "name": "Marca"},
            {"id": "MODEL", "name": "Modelo"},
            {"id": "SIZE", "name": "Talle", "variation": True},
            {"id": "COLOR", "name": "Color"},
        ]
        with patch("meli.category_views.category_schema", return_value=schema):
            page = self.client.get("/catalog/meli/variation-options/?category_id=MLA1&variation_attribute=COLOR")
        body = page.content.decode()
        self.assertLess(body.index('value="SIZE"'), body.index('value="COLOR"'))
        self.assertLess(body.index('value="COLOR"'), body.index('value="MODEL"'))
        self.assertNotIn('value="BRAND"', body)
