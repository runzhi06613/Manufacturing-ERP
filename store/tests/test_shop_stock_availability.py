from urllib.parse import parse_qs, urlsplit
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import CartItem, InventoryCategory, Product, ProductCustomerOffer, ProductGroup, RestockRequest


class ShopStockAvailabilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = get_user_model().objects.create_user("available-buyer")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer)
        cls.category = InventoryCategory.objects.create(name="补货测试分类")
        cls.group = ProductGroup.objects.create(
            name="测试商品多规格", category=cls.category, asin="TESTAV001", option_names=["包装"],
        )
        cls.stocked = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="AVAILABLE-STANDARD", option_values=["标准箱"],
            stock=13, reserved=11, max_order_quantity=7, price="25.50", sold_by_case=True, is_listed=True,
        )
        cls.empty = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="AVAILABLE-LARGE", option_values=["大箱"],
            stock=1, reserved=1, price="40.00", sold_by_case=True, is_listed=True,
        )
        cls.internal = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="AVAILABLE-INTERNAL", option_values=["隐藏规格"],
            stock=70, price="41.00", sold_by_case=True, is_listed=True,
        )
        ProductCustomerOffer.objects.create(
            customer=cls.buyer, product=cls.internal, visibility=ProductCustomerOffer.Visibility.HIDDEN,
        )
        cls.other_group = ProductGroup.objects.create(name="测试商品单规格", category=cls.category, asin="TESTAV002")
        cls.limit = Product.objects.create(
            group=cls.other_group, name=cls.other_group.name, sku="AVAILABLE-LIMIT", stock=30, reserved=5,
            max_order_quantity=6, price="9.00", is_listed=True,
        )

    def setUp(self):
        self.client.force_login(self.buyer)
        self.catalog = reverse("shop:catalog")
        self.detail = reverse("shop:product_detail", args=[self.group.pk])

    def test_catalog_and_detail_show_status_and_limits_without_inventory_quantities(self):
        catalog = self.client.get(self.catalog)
        standard = self.client.get(self.detail, {"variant": self.stocked.pk})
        empty = self.client.get(self.detail, {"variant": self.empty.pk})
        self.assertContains(catalog, "每单限购 6 件")
        self.assertContains(standard, "每单限购 7 箱")
        self.assertContains(empty, 'data-purchase-unavailable role="status">暂不可下单')
        variants = {row["id"]: row for row in standard.context["variant_data"]["variants"]}
        self.assertEqual(set(variants), {str(self.stocked.pk), str(self.empty.pk)})
        self.assertTrue(variants[str(self.stocked.pk)]["available"])
        self.assertFalse(variants[str(self.empty.pk)]["available"])
        self.assertEqual(variants[str(self.stocked.pk)]["maxOrderQuantity"], 7)
        for response in (catalog, standard, empty):
            for marker in ('"stock":', "purchaseQuantity", "data-purchase-quantity", "可购买 ", "/restock/new/"):
                self.assertNotContains(response, marker)
            self.assertNotContains(response, "隐藏规格")
            self.assertNotContains(response, self.stocked.sku)
            self.assertNotContains(response, self.empty.sku)
            self.assertNotContains(response, self.internal.sku)
            self.assertNotContains(response, self.group.asin)

    def test_catalog_insufficient_stock_stays_at_affected_product_under_current_filter(self):
        response = self.client.post(reverse("shop:catalog_cart_add"), {
            "source": "catalog", "product": self.stocked.pk, "quantity": 4,
            "catalog_q": "测试商品", "catalog_category": self.category.pk, "catalog_page": 1,
        })
        self.assertEqual(response.status_code, 302)
        target = urlsplit(response.url)
        query = parse_qs(target.query)
        self.assertEqual(target.path, self.catalog)
        self.assertEqual(target.fragment, f"shop-product-{self.group.pk}")
        self.assertEqual(query["q"], ["测试商品"])
        self.assertEqual(query["category"], [str(self.category.pk)])
        page = self.client.get(response.url)
        rows = {row["group"].pk: row for row in page.context["rows"]}
        affected = rows[self.group.pk]
        self.assertTrue(affected["cart_error"])
        self.assertEqual(str(affected["cart_variant_id"]), str(self.stocked.pk))
        self.assertEqual(str(affected["cart_quantity"]), "4")
        self.assertFalse(rows[self.other_group.pk].get("cart_error"))
        self.assertContains(page, "当前无法按所选数量下单，请调低数量。", count=1)
        self.assertContains(page, "aria-invalid=\"true\"", count=1)
        self.assertNotContains(page, "/restock/new/")
        self.assertFalse(list(page.context["messages"]))
        self.assertFalse(CartItem.objects.exists())
        self.assertFalse(RestockRequest.objects.exists())

    def test_product_detail_insufficient_stock_keeps_variant_and_amount_on_same_page(self):
        response = self.client.post(reverse("shop:cart_add", args=[self.stocked.pk]), {
            "source": "detail", "quantity": 5,
        })
        self.assertEqual(response.status_code, 302)
        target = urlsplit(response.url)
        self.assertEqual(target.path, self.detail)
        self.assertEqual(target.fragment, "shop-variant-purchase")
        self.assertEqual(parse_qs(target.query)["variant"], [str(self.stocked.pk)])
        detail = self.client.get(response.url)
        self.assertEqual(detail.context["selected"], self.stocked)
        self.assertContains(detail, "data-purchase-error")
        self.assertContains(detail, "value=\"5\"")
        self.assertFalse(list(detail.context["messages"]))
        self.assertFalse(CartItem.objects.exists())
        self.assertFalse(RestockRequest.objects.exists())

    def test_additional_quantity_shortage_keeps_cart_quantity_and_hides_remaining_stock(self):
        CartItem.objects.create(customer=self.buyer, product=self.stocked, quantity=2)
        response = self.client.post(reverse("shop:cart_add", args=[self.stocked.pk]), {
            "source": "detail", "quantity": 1,
        })
        self.assertEqual(response.status_code, 302)
        detail = self.client.get(response.url)
        self.assertContains(detail, "当前无法按所选数量下单，请调低数量。", count=1)
        self.assertNotContains(detail, "还可加购")
        self.assertNotContains(detail, "/restock/new/")
        cart = self.client.get(reverse("shop:cart"))
        self.assertNotContains(cart, "可购买")
        self.assertNotContains(cart, "/restock/new/")
        self.assertEqual(CartItem.objects.get().quantity, 2)
        self.assertFalse(RestockRequest.objects.exists())

    def test_per_order_limit_is_reported_without_a_false_stock_shortage(self):
        response = self.client.post(reverse("shop:catalog_cart_add"), {
            "source": "catalog", "product": self.limit.pk, "quantity": 7,
        })
        self.assertEqual(response.status_code, 302)
        page = self.client.get(response.url)
        self.assertContains(page, ">所填数量超过每单限购，请调整数量。</p>", count=1)
        self.assertNotContains(page, "库存不足")
        self.assertFalse(CartItem.objects.exists())
        self.assertFalse(RestockRequest.objects.exists())
