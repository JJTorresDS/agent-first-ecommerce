"""Link product: a fast draft or a posted listing tied to a Vimple product by SKU, optional and in one step."""

import json
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from accounts.models import Membership
from catalog.test_views import member
from catalog.tests import product

from .listings import store_items
from .models import ListingDraft, MeliListing
from .test_flagged import SELLER, FakeModeration, mask
from .tests import shared_seller


@patch("meli.drafts.check")
class LinkTests(TestCase):
    def setUp(self):
        self.organization = shared_seller("Molihaus", user_id=SELLER)
        self.client.force_login(member(self.organization))
        self.meli = FakeModeration()
        patcher = patch("meli.client.urlopen", side_effect=self.meli)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.product = product(self.organization, variant="ROSA", list_price=Decimal("6500"))
        store_items(self.organization, {"MLA1": mask("MLA1", "Rosa", status="active", sub_status=())})
        self.listing = MeliListing.objects.get(item_id="MLA1")

    def fast_copy(self):
        self.client.post(f"/catalog/meli/listings/{self.listing.pk}/copy/")
        return ListingDraft.objects.get()

    def test_a_fast_draft_links_to_a_product_and_keeps_its_own_title_and_pictures(self, check):
        draft = self.fast_copy()
        page = self.client.get(f"/catalog/meli/new/{draft.pk}/")
        self.assertContains(page, "Link a Vimple product")
        self.assertContains(page, f'<option value="{self.product.sku}">', html=False)
        response = self.client.post(f"/catalog/meli/new/{draft.pk}/link/", {"sku": self.product.sku.lower(), "save_package": "on"})
        self.assertRedirects(response, f"/catalog/meli/new/{draft.pk}/", fetch_redirect_response=False)
        draft.refresh_from_db()
        self.assertEqual((draft.kind, draft.product_id, draft.status), ("product", self.product.pk, "checking"))
        self.assertEqual(draft.title, "Mascarilla Gel Frío Antifaz Para Ojeras")
        self.assertEqual(draft.pictures, ["https://http2.mlstatic.com/MLA1.jpg"])
        self.product.refresh_from_db()
        self.assertEqual((self.product.weight_g, self.product.height_cm), (678, Decimal("21.0")), "the draft's package")
        self.client.post(f"/catalog/meli/new/{draft.pk}/link/", {"action": "unlink"})
        draft.refresh_from_db()
        self.assertEqual((draft.kind, draft.product_id), ("fast", None))

    def test_another_organizations_sku_and_a_posted_draft_are_refused(self, check):
        draft = self.fast_copy()
        theirs = product(shared_seller("Other", user_id="555"), variant="VERDE")
        self.client.post(f"/catalog/meli/new/{draft.pk}/link/", {"sku": theirs.sku})
        draft.refresh_from_db()
        self.assertEqual(draft.kind, "fast")
        ListingDraft.objects.filter(pk=draft.pk).update(status=ListingDraft.Status.PUBLISHED)
        self.client.post(f"/catalog/meli/new/{draft.pk}/link/", {"sku": self.product.sku})
        draft.refresh_from_db()
        self.assertEqual(draft.kind, "fast")

    def test_viewers_cant_link(self, check):
        draft = self.fast_copy()
        self.client.force_login(member(self.organization, role=Membership.Role.VIEWER, username="viewer"))
        self.assertEqual(self.client.post(f"/catalog/meli/new/{draft.pk}/link/", {"sku": self.product.sku}).status_code, 403)
        self.assertEqual(self.client.post(f"/catalog/meli/listings/{self.listing.pk}/link/", {"sku": self.product.sku}).status_code, 403)

    def test_a_posted_listing_gets_the_sku_on_mercado_libre_and_links(self, check):
        page = self.client.get("/catalog/meli/")
        self.assertContains(page, f'action="/catalog/meli/listings/{self.listing.pk}/link/"', html=False)
        sent = []

        def answer(request, timeout=15):
            if request.get_method() == "PUT":
                sent.append(json.loads(request.data.decode()))
                from .tests import TokenResponse

                return TokenResponse({"id": "MLA1"})
            if request.full_url.startswith("https://api.mercadolibre.com/items?"):
                from .tests import TokenResponse

                body = mask("MLA1", "Rosa", sku=self.product.sku, status="active", sub_status=())
                return TokenResponse([{"code": 200, "body": body}])
            return self.meli(request, timeout)

        with patch("meli.client.urlopen", side_effect=answer):
            self.client.post(f"/catalog/meli/listings/{self.listing.pk}/link/", {"sku": self.product.sku, "next": "/catalog/meli/"})
        self.assertEqual(sent, [{"attributes": [{"id": "SELLER_SKU", "value_name": self.product.sku}]}])
        self.assertEqual(MeliListing.objects.get(item_id="MLA1").product_id, self.product.pk)
