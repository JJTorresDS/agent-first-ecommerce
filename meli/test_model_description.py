import json
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from accounts.models import Membership, Organization
from catalog.test_views import member
from catalog.tests import product

from .models import MeliListing
from .tests import TokenResponse, shared_seller


class ModelDescriptionTests(TestCase):
    """The model page takes a linked listing's description from Mercado Libre, to edit before saving."""

    def setUp(self):
        self.organization = shared_seller("Molihaus")
        self.item = product(self.organization, variant="30ML")
        self.model = self.item.product_model
        MeliListing.objects.create(organization=self.organization, item_id="MLA111", product=self.item, title="Perfume 885", status="active", synced_at=timezone.now())
        other = shared_seller("Other", user_id="555")
        theirs = product(other, variant="30ML")
        MeliListing.objects.create(organization=other, item_id="MLA999", product=theirs, title="Theirs", status="active", synced_at=timezone.now())
        self.client.force_login(member(self.organization))
        self.asked = []

        def answer(request, timeout=15):
            self.asked.append(request.full_url)
            return TokenResponse({"plain_text": "Descripción de la publicación."})

        patcher = patch("meli.client.urlopen", side_effect=answer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def url(self):
        return f"/catalog/meli/models/{self.model.pk}/description/"

    def test_the_linked_listing_is_offered_and_its_description_filled_in(self):
        self.assertContains(self.client.get(f"/catalog/models/{self.model.pk}/"), self.url())
        offer = self.client.get(self.url())
        self.assertContains(offer, "MLA111")
        self.assertNotContains(offer, "MLA999")
        response = self.client.post(self.url(), {"item_id": "MLA111"})
        suggested = json.loads(response["HX-Trigger"])["ai-suggested"]
        self.assertEqual(suggested["values"], {"description": "Descripción de la publicación."})
        self.assertEqual(self.asked, ["https://api.mercadolibre.com/items/MLA111/description"])
        self.model.refresh_from_db()
        self.assertEqual(self.model.description, "")

    def test_another_organizations_listing_is_never_read(self):
        response = self.client.post(self.url(), {"item_id": "MLA999"})
        self.assertEqual(json.loads(response["HX-Trigger"])["ai-suggested"]["values"], {})
        self.assertEqual(self.asked, [])

    def test_nothing_shows_without_linked_listings_and_contributors_cant_read(self):
        MeliListing.objects.filter(organization=self.organization).delete()
        self.assertEqual(self.client.get(self.url()).content, b"")
        self.client.force_login(member(self.organization, role=Membership.Role.CONTRIBUTOR, username="bea"))
        self.assertEqual(self.client.post(self.url(), {"item_id": "MLA111"}).status_code, 403)
