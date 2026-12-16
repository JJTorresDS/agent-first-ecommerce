from django.template import Context, Template
from django.test import RequestFactory, SimpleTestCase

from .regions import partial_request


class SwapRegionTests(SimpleTestCase):
    def test_the_tag_points_htmx_at_the_card_and_the_notices(self):
        html = Template('<form method="post" {% swap_region "stock-card" also="product-media product-title" %}>').render(Context())
        self.assertIn('hx-boost="true" hx-push-url="false"', html)
        self.assertIn('hx-target="#stock-card" hx-select="#stock-card"', html)
        self.assertIn('hx-select-oob="#flash,#product-media,#product-title"', html)
        self.assertIn('hx-disinherit="*" data-region="stock-card"', html)

    def test_an_id_is_escaped(self):
        html = Template("{% swap_region name %}").render(Context({"name": 'x" onclick="evil'}))
        self.assertNotIn('" onclick="evil', html)

    def test_a_region_request_gets_the_whole_page(self):
        factory = RequestFactory()
        self.assertTrue(partial_request(factory.get("/", HTTP_HX_REQUEST="true")))
        self.assertFalse(partial_request(factory.get("/", HTTP_HX_REQUEST="true", HTTP_HX_BOOSTED="true")))
        self.assertFalse(partial_request(factory.get("/")))
