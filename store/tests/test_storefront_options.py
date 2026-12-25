"""Model families are a presentation choice, not a catalog or inventory migration."""
from html.parser import HTMLParser
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import CartItem, InventoryCategory, Product, ProductCustomerOffer, ProductGroup


class PurchaseHTML(HTMLParser):
    """Read the actual default form values and links, regardless of attribute order."""

    def __init__(self, response):
        super().__init__()
        self.links = []
        self.products = []
        self.disabled = []
        self.product_select = False
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        classes = fields.get("class", "").split()
        if tag == "a" and "shop-product-name" in classes:
            self.links.append(fields["href"])
        if tag == "select":
            self.product_select = fields.get("name") == "product"
        if tag == "option" and self.product_select and "selected" in fields:
            self.products.append(fields["value"])
        if tag == "input" and fields.get("name") == "product":
            self.products.append(fields["value"])
        if tag == "button" and "shop-add-button" in classes:
            self.disabled.append("disabled" in fields)

    def handle_endtag(self, tag):
        if tag == "select":
            self.product_select = False


class StorefrontOptionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer = users.create_user("series-buyer")
        cls.other = users.create_user("series-other")
        Group.objects.get_or_create(name=CUSTOMER_GROUP)[0].user_set.add(cls.buyer, cls.other)
        cls.category = InventoryCategory.objects.create(name="Tableware")
        cls.catalog = reverse("shop:catalog")

    def setUp(self):
        self.client.force_login(self.buyer)

    def make(self, code, name, *, category=None, price="21.35", **fields):
        group = ProductGroup.objects.create(name=name, asin=f"B{code:09d}", category=category or self.category)
        return Product.objects.create(
            group=group, name=name, sku=f"PRIVATE-SKU-{code}", price=price,
            stock=fields.pop("stock", 83), is_listed=True, **fields,
        )

    def choices(self, page):
        return [
            {choice["product"].pk for choice in row["choices"]}
            for row in page.context["rows"]
        ]

    def assert_purchase(self, page, product, *, disabled=False):
        self.assertEqual(page.status_code, 200)
        html = PurchaseHTML(page)
        self.assertEqual(html.products, [str(product.pk)])
        self.assertEqual(html.disabled, [disabled])
        return html

    def test_one_card_defaults_to_first_available_and_links_to_real_models(self):
        sold = self.make(200, "#200 船形纸碗 1000只", reserved=83)
        first = self.make(300, "#300 船形纸碗 500只")
        last = self.make(500, "#500 船形纸碗 250只")
        page = self.client.get(self.catalog)
        family = {sold.pk, first.pk, last.pk}
        self.assertEqual(self.choices(page), [family])
        self.assertEqual(page.context["rows"][0]["cart_variant_id"], first.pk)
        html = self.assert_purchase(page, first)
        self.assertEqual(len(html.links), 1)
        detail = self.client.get(html.links[0])
        self.assert_purchase(detail, first)
        self.assertEqual(detail.context["selected"].pk, first.pk)
        variants = detail.context["variant_data"]["variants"]
        self.assertEqual({int(v["id"]) for v in variants}, family)
        self.assertEqual(len({tuple(v["values"]) for v in variants}), 3)
        for model in ("#200", "#300", "#500"):
            self.assertContains(page, model)
            self.assertContains(detail, model)

    def test_native_variants_preselect_available_but_respect_explicit_sold_out_choice(self):
        group = ProductGroup.objects.create(name="Tea", category=self.category, option_names=["包装"])
        small, large = [
            Product.objects.create(group=group, name=group.name, sku=sku, stock=stock,
                                   option_values=[label], price="9.80", is_listed=True)
            for sku, stock, label in (("PACK-A", 0, "小份"), ("PACK-B", 10, "大份"))
        ]
        self.assert_purchase(self.client.get(self.catalog), large)
        detail = reverse("shop:product_detail", args=[group.pk])
        self.assert_purchase(self.client.get(detail), large)
        self.assert_purchase(self.client.get(detail, {"option_0": "小份"}), small, disabled=True)
        page = self.client.get(self.catalog, {"q": small.sku})
        self.assertEqual(self.choices(page), [{small.pk, large.pk}])
        self.assert_purchase(page, small, disabled=True)

    def test_exact_unavailable_sku_and_explicit_variant_are_not_substituted(self):
        self.make(10121, "Crystal Wine Decanter #10121")
        sold = self.make(10142, "Crystal Wine Decanter #10142", stock=0)
        page = self.client.get(self.catalog, {"q": sold.sku})
        self.assertEqual(page.context["rows"][0]["cart_variant_id"], sold.pk)
        html = self.assert_purchase(page, sold, disabled=True)
        self.assertEqual(len(html.links), 1)
        direct = reverse("shop:product_detail", args=[sold.group_id], query={"variant": sold.pk})
        for url in (html.links[0], direct):
            detail = self.client.get(url)
            self.assert_purchase(detail, sold, disabled=True)
            self.assertEqual(detail.context["selected"].pk, sold.pk)
        response = self.client.post(reverse("shop:live_cart"), {"product": sold.pk, "delta": 1},
                                    headers={"Idempotency-Key": str(uuid4())})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(CartItem.objects.exists())

    def test_visibility_and_customer_prices_apply_before_grouping_and_search(self):
        visible = self.make(10121, "Crystal Wine Decanter #10121", stock=87654321, reserved=12345678)
        second = self.make(10142, "Crystal Wine Decanter #10142")
        private = self.make(90917, "Crystal Wine Decanter #90917", price="986.52")
        ProductCustomerOffer.objects.create(
            customer=self.buyer, product=private, visibility=ProductCustomerOffer.Visibility.HIDDEN,
        )
        ProductCustomerOffer.objects.create(customer=self.other, product=visible, price="13.83")
        ProductCustomerOffer.objects.create(customer=self.buyer, product=visible, price="17.37")
        page = self.client.get(self.catalog)
        self.assertEqual(self.choices(page), [{visible.pk, second.pk}])
        detail = self.client.get(PurchaseHTML(page).links[0])
        self.assertEqual({int(v["id"]) for v in detail.context["variant_data"]["variants"]},
                         {visible.pk, second.pk})
        for response in (page, detail):
            self.assertContains(response, "17.37")
            for text in ("#90917", "986.52", "13.83", visible.sku, visible.asin,
                         "87654321", "12345678", "75308643", "87,654,321", "75,308,643"):
                self.assertNotContains(response, text)
        self.assertFalse(self.client.get(self.catalog, {"q": private.sku}).context["rows"])
        self.assertEqual(self.client.get(reverse("shop:product_detail", args=[private.group_id])).status_code, 404)
        self.client.force_login(self.other)
        other = self.client.get(self.catalog)
        self.assertEqual(self.choices(other), [{visible.pk, second.pk, private.pk}])
        self.assertContains(other, "13.83")
        self.assertNotContains(other, "17.37")

    def test_separate_categories_and_accessories_stay_separate(self):
        cup = self.make(1, "#200 透明塑料杯 1000只")
        lid = self.make(2, "#300 透明塑料杯盖 500只")
        other = InventoryCategory.objects.create(name="Takeaway")
        twin = self.make(3, cup.name, category=other)
        self.assertCountEqual(self.choices(self.client.get(self.catalog)), [{cup.pk}, {lid.pk}, {twin.pk}])
        self.assertEqual(self.choices(self.client.get(self.catalog, {"category": other.pk})), [{twin.pk}])

    def test_pagination_counts_cards_after_grouping(self):
        for code in range(23):
            self.make(code, f"Accessory {code:02d}")
        a = self.make(10121, "Crystal Wine Decanter #10121")
        b = self.make(10142, "Crystal Wine Decanter #10142")
        page = self.client.get(self.catalog)
        self.assertEqual(len(PurchaseHTML(page).links), 24)
        self.assertIn({a.pk, b.pk}, self.choices(page))
        self.assertFalse(page.context["page"].has_next())

    def test_selecting_two_original_skus_keeps_separate_cart_lines_and_unchanged_catalog(self):
        a = self.make(10121, "Crystal Wine Decanter #10121")
        b = self.make(10142, "Crystal Wine Decanter #10142")

        def snapshot():
            return (list(ProductGroup.objects.order_by("pk").values()),
                    list(Product.objects.order_by("pk").values()))

        before = snapshot()
        page = self.client.get(self.catalog)
        self.assertEqual(self.choices(page), [{a.pk, b.pk}])
        for product, quantity in ((a, 3), (b, 2)):
            match = self.client.get(self.catalog, {"q": product.sku})
            html = self.assert_purchase(match, product)
            detail = self.client.get(html.links[0])
            target = self.assert_purchase(detail, product).products[0]
            result = self.client.post(reverse("shop:live_cart"), {"product": target, "delta": quantity},
                                      headers={"Idempotency-Key": str(uuid4())})
            self.assertEqual(result.status_code, 200)
        self.assertEqual(dict(CartItem.objects.filter(customer=self.buyer).values_list("product_id", "quantity")),
                         {a.pk: 3, b.pk: 2})
        self.assertEqual(snapshot(), before)
