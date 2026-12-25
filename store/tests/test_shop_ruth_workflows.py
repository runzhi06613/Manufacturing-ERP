import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.ai_queries import run_tool
from store.models import CartItem, Currency, Order, Product, ProductCustomerOffer, ProductGroup


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class ShopRuthWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer, cls.other = [users.create_user(name) for name in ("shop-ruth", "shop-other")]
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer, cls.other)
        group = ProductGroup.objects.create(name="定向牛肉", asin="WGN0000001", image="unavailable.jpg")
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="QA-WEIGHT-RUTH", price="9.25", currency=Currency.USD, stock=49,
            is_listed=True, customers_only=True, sold_by_case=True, price_per_pound=True,
            weight_lb="4.500", max_order_quantity=3,
        )
        ProductCustomerOffer.objects.create(customer=cls.buyer, product=cls.product, price="6.25")

    def setUp(self):
        self.client.force_login(self.buyer)
        self.other_client = Client()
        self.other_client.force_login(self.other)
        self.catalog = reverse("shop:catalog")
        self.add_url = reverse("shop:catalog_cart_add")
        self.cart = reverse("shop:cart")
        self.detail = reverse("shop:product_detail", args=[self.product.group_id])

    def test_catalog_quick_add_displays_the_limit_without_exposing_internal_stock(self):
        catalog = self.client.get(self.catalog)
        self.assertContains(catalog, "加入购物车")
        self.assertContains(catalog, "US$6.25")
        detail = self.client.get(self.detail)
        self.assertNotContains(detail, '"stock":')
        self.assertNotContains(detail, "可下单 49 件")
        self.assertNotContains(detail, "可购买 3 箱")
        self.assertContains(detail, "每单限购 3 箱")
        self.assertNotContains(detail, "直接下单")
        for response in (catalog, detail):
            self.assertContains(response, self.product.name)
            self.assertNotContains(response, self.product.sku)
            self.assertNotContains(response, self.product.asin)
        self.client.post(self.add_url, {"product": self.product.pk, "quantity": 4})
        self.assertFalse(CartItem.objects.filter(customer=self.buyer).exists())
        self.client.post(self.add_url, {"product": self.product.pk, "quantity": 2})
        cart = self.client.get(self.cart)
        review = self.client.post(reverse("shop:checkout"), {"selected": [self.product.pk]})
        for response in (cart, review):
            self.assertContains(response, "US$56.26")
            self.assertNotContains(response, self.product.sku)
            self.assertNotContains(response, self.product.asin)
        confirm = self.client.post(reverse("shop:checkout_confirm"), {"quote": review.context["quote"]})
        order = Order.objects.get(customer=self.buyer)
        self.assertRedirects(confirm, reverse("shop:order_detail", args=[order.pk]))
        detail = self.client.get(reverse("shop:order_detail", args=[order.pk]))
        self.assertContains(detail, self.product.name)
        self.assertNotContains(detail, self.product.sku)
        self.assertNotContains(detail, self.product.asin)
        line = order.lines.get()
        self.assertTrue(line.price_per_pound)
        self.assertEqual((order.total, line.unit_price, line.quantity), (Decimal("56.26"), Decimal("6.25"), 2))

    def test_unapproved_customer_does_not_see_restricted_product_in_any_purchase_entry(self):
        self.assertNotContains(self.other_client.get(self.catalog, {"q": self.product.sku}), self.product.name)
        self.assertEqual(self.other_client.get(self.detail).status_code, 404)
        self.assertEqual(self.other_client.post(self.add_url, {"product": self.product.pk, "quantity": 1}).status_code, 404)
        batch = self.other_client.post(reverse("shop:cart_batch"), {"batch_text": f"{self.product.sku} 1"})
        self.assertEqual(batch.status_code, 400)
        self.assertIsNone(batch.context["draft"])
        CartItem.objects.create(customer=self.other, product=self.product, quantity=1)
        self.assertNotContains(self.other_client.get(self.cart), self.product.sku)
        catalog_result, _ = run_tool(self.other, "catalog_lookup", {"q": self.product.sku})
        self.assertEqual(catalog_result["rows"], [])
        cart_result, _ = run_tool(self.other, "cart_status", {})
        self.assertNotIn(self.product.sku, json.dumps(cart_result, ensure_ascii=False))
        self.assertEqual(cart_result["eligible_lines"], 0)

    def test_customer_ai_uses_contract_price_and_estimate_without_stock_count(self):
        CartItem.objects.create(customer=self.buyer, product=self.product, quantity=2)
        catalog_result, _ = run_tool(self.buyer, "catalog_lookup", {"q": self.product.sku})
        self.assertEqual(catalog_result["rows"][0]["price_usd"], "6.25")
        self.assertNotIn("available_to_order", catalog_result["rows"][0])
        cart_result, _ = run_tool(self.buyer, "cart_status", {})
        self.assertEqual(cart_result["eligible_total_usd"], "56.26")
        self.assertNotIn("available_to_order", cart_result["rows"][0])
