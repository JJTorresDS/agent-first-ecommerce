from django.core.exceptions import ValidationError
from django.test import TestCase

from accounts.models import Membership, Organization

from .models import Combo, ComboItem
from .test_views import member
from .tests import IMAGE, product


def combo(organization, code="885X2", title="Kit Perfume 885 x2", **fields):
    row = Combo(organization=organization, code=code, title=title, image_url=fields.pop("image_url", IMAGE), **fields)
    row.full_clean()
    row.save()
    return row


class ComboModelTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Test Seller")
        self.first = product(self.organization, variant="30ML")
        self.second = product(self.organization, variant="100ML")

    def test_the_sku_comes_from_the_code_and_never_changes(self):
        row = combo(self.organization, code="885x2")
        self.assertEqual(row.sku, "COMBO-885X2")
        row.code = "OTHER"
        with self.assertRaises(ValidationError):
            row.save()

    def test_kit_pack_or_combo_in_the_title_is_advised_not_required(self):
        self.assertFalse(combo(self.organization, title="Perfume 885 x2").title_says_combo)
        for title in ("Pack 3 perfumes", "COMBO verano", "kit regalo"):
            self.assertTrue(combo(self.organization, code=title.split()[0].upper()[:4] + "1", title=title).title_says_combo)

    def test_can_make_follows_the_scarcest_component(self):
        row = combo(self.organization)
        ComboItem.objects.create(combo=row, product=self.first, quantity=2)
        ComboItem.objects.create(combo=row, product=self.second, quantity=1)
        self.assertEqual(row.can_make({self.first.pk: 5, self.second.pk: 9}), 2)
        self.assertEqual(row.can_make({self.first.pk: 5}), 0)
        self.assertEqual(Combo.objects.get(pk=row.pk).items.first().organization, self.organization)

    def test_a_component_from_another_organization_is_refused(self):
        other = Organization.objects.create(name="Other")
        theirs = product(other, variant="30ML")
        with self.assertRaises(ValidationError):
            ComboItem.objects.create(combo=combo(self.organization), product=theirs, quantity=1)


class ComboPageTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Test Seller")
        self.client.force_login(member(self.organization))
        self.first = product(self.organization, variant="30ML")
        self.second = product(self.organization, variant="100ML")

    def post(self, url="/catalog/combos/new/", **fields):
        data = {
            "code": "885MIX", "title": "Kit 885 30 ml + 100 ml", "image_url": IMAGE, "status": "active",
            "currency": "ARS", "list_price": "45000",
            "combo_sku": [self.first.sku, self.second.sku], "combo_quantity": ["1", "1"],
        }
        data.update(fields)
        return self.client.post(url, data)

    def test_without_the_package_it_saves_but_the_page_warns_and_highlights(self):
        self.post()
        row = Combo.objects.get()
        page = self.client.get(f"/catalog/combos/{row.pk}/")
        self.assertContains(page, "so this can't be listed yet")
        self.assertContains(page, "fines, shipping overcharges and buyer claims")
        self.assertContains(page, '<div class="field needs-attention">', count=4, html=False)
        self.post(url=f"/catalog/combos/{row.pk}/", weight_g="400", length_cm="8", width_cm="12", height_cm="18")
        page = self.client.get(f"/catalog/combos/{row.pk}/")
        self.assertNotContains(page, '<div class="field needs-attention">', html=False)
        self.assertNotContains(page, "can't be listed yet")

    def test_a_combo_is_saved_with_its_lines(self):
        response = self.post()
        row = Combo.objects.get(organization=self.organization)
        self.assertRedirects(response, f"/catalog/combos/{row.pk}/?saved=1")
        self.assertEqual(
            sorted((item.product.sku, item.quantity) for item in row.items.all()),
            sorted([(self.first.sku, 1), (self.second.sku, 1)]),
        )
        self.post(url=f"/catalog/combos/{row.pk}/", combo_sku=[self.first.sku, self.first.sku], combo_quantity=["1", "2"])
        self.assertEqual([(item.product, item.quantity) for item in row.items.all()], [(self.first, 3)])
        self.assertContains(self.client.get("/catalog/combos/"), "COMBO-885MIX")

    def test_problems_are_shown_and_nothing_is_saved(self):
        self.assertContains(self.post(list_price=""), "This field is required.")
        self.assertContains(self.post(list_price="0"), "greater than or equal to 0.01")
        self.assertContains(self.post(combo_sku=[self.first.sku], combo_quantity=["1"]), "at least 2 units")
        self.assertContains(self.post(combo_sku=["NOPE-1", self.first.sku]), "NOPE-1: no product in the catalog has this SKU.")
        self.assertContains(self.post(combo_quantity=["0", "1"]), "the quantity must be 1 to 100")
        self.assertFalse(Combo.objects.exists())

    def test_a_title_without_kit_pack_or_combo_saves_with_a_warning(self):
        self.post(title="Set X 2 Perfumes 885")
        row = Combo.objects.get()
        self.assertEqual(row.title, "Set X 2 Perfumes 885")
        page = self.client.get(f"/catalog/combos/{row.pk}/")
        self.assertContains(page, 'id="combo-title-warning">The title')
        row.title = "Kit Perfumes 885"
        row.save()
        self.assertContains(self.client.get(f"/catalog/combos/{row.pk}/"), 'id="combo-title-warning" hidden>')

    def test_pictures_save_in_order_and_the_first_is_the_main_one(self):
        from .images import set_images

        set_images(self.first, ["https://cdn.example.com/30ml-a.jpg", "https://cdn.example.com/30ml-b.jpg"])
        own = "https://cdn.example.com/kit-front.jpg"
        response = self.post(pictures=f"{own}\nhttps://cdn.example.com/30ml-b.jpg\n{own}")
        row = Combo.objects.get()
        self.assertRedirects(response, f"/catalog/combos/{row.pk}/?saved=1")
        self.assertEqual(list(row.images.values_list("url", flat=True)), [own, "https://cdn.example.com/30ml-b.jpg"])
        self.assertEqual(row.image_url, own)
        page = self.client.get(f"/catalog/combos/{row.pk}/")
        # Its products' pictures, to see larger and tick into the list.
        self.assertContains(page, 'data-combo-picture value="https://cdn.example.com/30ml-a.jpg"')
        self.assertContains(page, f'data-combo-picture value="{IMAGE}"')
        self.assertContains(page, '<div class="combo-pictures" data-zoom-group>', html=False)
        self.assertContains(page, '<div class="picture-strip" data-zoom-group>', html=False)
        from meli.drafts import pictures_of

        self.assertEqual(pictures_of(row), [own, "https://cdn.example.com/30ml-b.jpg"])

    def test_bad_or_no_pictures_save_nothing(self):
        self.assertContains(self.post(pictures="not a url"), "Not a picture URL")
        self.assertContains(self.post(pictures=""), "Add at least one picture")
        many = "\n".join(f"https://cdn.example.com/{n}.jpg" for n in range(11))
        self.assertContains(self.post(pictures=many), "at most 10 pictures")
        self.assertFalse(Combo.objects.exists())
        self.post()
        row = Combo.objects.get()
        self.assertContains(self.post(url=f"/catalog/combos/{row.pk}/", pictures="", title="Kit changed"), "Add at least one picture")
        row.refresh_from_db()
        self.assertEqual((row.title, row.image_url), ("Kit 885 30 ml + 100 ml", IMAGE))

    def test_another_organizations_product_cant_be_a_component(self):
        other = Organization.objects.create(name="Other")
        theirs = product(other, variant="50ML", code="900")
        response = self.post(combo_sku=[self.first.sku, theirs.sku])
        self.assertContains(response, f"{theirs.sku}: no product in the catalog has this SKU.")
        self.assertFalse(Combo.objects.exists())

    def test_contributors_read_but_cannot_change_combos(self):
        self.post()
        row = Combo.objects.get()
        self.client.force_login(member(self.organization, role=Membership.Role.CONTRIBUTOR, username="bea"))
        self.assertEqual(self.client.get(f"/catalog/combos/{row.pk}/").status_code, 200)
        self.assertEqual(self.post(url=f"/catalog/combos/{row.pk}/").status_code, 403)
        self.assertEqual(self.post(code="NEW").status_code, 403)
        self.client.force_login(member(self.organization, apps=(), username="cid"))
        self.assertEqual(self.client.get("/catalog/combos/").status_code, 403)
