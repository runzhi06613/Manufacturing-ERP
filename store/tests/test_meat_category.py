from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import InventoryCategory, Order, OrderEvent, OrderLine, Product, ProductCustomerOffer, ProductGroup, StockMovement


class MeatCategoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("meat-factory")
        cls.warehouse = users.create_user("meat-warehouse")
        cls.buyer = users.create_user("meat-buyer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer)
        cls.meat = InventoryCategory.objects.get(name="肉类")

    def setUp(self):
        self.client.force_login(self.admin)
        self.product_data = {
            "name": "冷冻牛肉", "asin": "MEAT000001", "category": self.meat.pk, "sku": "BEEF-WEIGHT",
            "price": "6.25", "currency": "USD", "initial_stock": "10", "is_listed": "on", "weight_lb": "5.000",
        }

    def create_meat(self):
        response = self.client.post(reverse("factory:product_new"), self.product_data)
        self.assertEqual(response.status_code, 302)
        return Product.objects.get(sku=self.product_data["sku"])

    def test_category_settings_and_inline_selection(self):
        self.assertTrue(self.meat.is_meat)
        route = reverse("factory:category_new")
        response = self.client.post(route, {"name": "冷冻肉块", "is_meat": "on"}, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            self.client.post(route, {"name": "冷冻肉块"}, HTTP_ACCEPT="application/json").json(),
            response.json(),
        )
        created = InventoryCategory.objects.get(pk=response.json()["id"])
        self.assertTrue(response.json()["is_meat"])
        self.assertTrue(created.is_meat)
        response = self.client.get(reverse("factory:product_new"))
        self.assertIn(created.pk, response.context["meat_category_ids"])
        self.client.post(reverse("factory:category_edit", args=[created.pk]), {"name": created.name})
        created.refresh_from_db()
        self.assertFalse(created.is_meat)

    def test_requires_weight_and_creates_box_based_variants(self):
        route = reverse("factory:product_new")
        products = {**self.product_data, "weight_lb": ""}
        response = self.client.post(route, products)
        self.assertEqual(response.status_code, 200)
        self.assertIn("weight_lb", response.context["formset"].forms[0].errors)
        self.assertFalse(Product.objects.filter(sku=self.product_data["sku"]).exists())

        product = self.create_meat()
        self.assertTrue(product.price_per_pound)
        self.assertTrue(product.sold_by_case)
        self.assertEqual((product.price, product.weight_lb, product.stock), (Decimal("6.25"), Decimal("5.000"), 10))
        multi = {
            "name": "牛腱", "asin": "MEAT000002", "category": self.meat.pk, "listing_mode": "multiple",
            "option_name_1": "规格", "variants-TOTAL_FORMS": 2, "variants-INITIAL_FORMS": 0,
            "variants-0-sku": "CUT-A", "variants-0-price": "7.00", "variants-0-weight_lb": "3.400",
            "variants-0-option_value_1": "小箱", "variants-0-initial_stock": 2,
            "variants-1-sku": "CUT-B", "variants-1-price": "6.25", "variants-1-weight_lb": "6.900",
            "variants-1-option_value_1": "大箱", "variants-1-initial_stock": 3,
        }
        self.assertEqual(self.client.post(route, multi).status_code, 302)
        self.assertEqual(
            list(Product.objects.filter(sku__startswith="CUT-").values_list("stock", "weight_lb", "sold_by_case", "price_per_pound")),
            [(2, Decimal("3.400"), True, True), (3, Decimal("6.900"), True, True)],
        )

    def test_unit_conversion_preserves_piece_stock_and_open_shipments(self):
        group = ProductGroup.objects.create(name="现有零售商品", asin="MEAT000003", category=self.meat)
        product = Product.objects.create(group=group, name=group.name, sku="OLD-PCS", price="5.00", stock=8)
        edit = reverse("factory:product_edit", args=[product.pk])
        data = {"ordering_preferences": "1", "sku": product.sku, "price": "9.00", "weight_lb": "5.000"}
        first = self.client.post(edit, data)
        self.assertContains(first, "仍有按件库存或未完结订单")
        product.refresh_from_db()
        self.assertEqual((product.stock, product.sold_by_case, product.price), (8, False, Decimal("5.00")))
        Product.objects.filter(pk=product.pk).update(stock=0)
        order = Order.objects.create(customer=self.buyer, checkout_token=uuid4(), status=Order.Status.TRANSIT,
                                     total=Decimal("5.00"))
        OrderLine.objects.create(order=order, product=product, name=product.name, sku=product.sku,
                                 unit_price=product.price, quantity=1)
        self.assertContains(self.client.post(edit, data), "仍有按件库存或未完结订单")
        Order.objects.filter(pk=order.pk).update(status=Order.Status.CANCELLED)
        terms = ProductCustomerOffer.objects.create(customer=self.buyer, product=product, price=Decimal("4.25"))
        self.assertContains(self.client.post(edit, data), "切换后再按磅设置")
        self.assertEqual(ProductCustomerOffer.objects.get(pk=terms.pk).price, Decimal("4.25"))
        ProductCustomerOffer.objects.filter(pk=terms.pk).update(price=None)
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        product.refresh_from_db()
        self.assertEqual((product.stock, product.sold_by_case, product.price_per_pound), (0, True, True))
        self.assertFalse(order.lines.get().sold_by_case)

    def test_receiving_quick_add_tracks_cases_and_unpriced_meat_cannot_be_listed(self):
        group = ProductGroup.objects.create(name="散装牛肉", asin="MEAT000004", category=self.meat, option_names=["切法"])
        response = self.client.post(reverse("factory:incoming_variant_new"), {
            "group": group.pk, "asin": group.asin, "sku": "RECEIVING-BEEF", "option_value_1": "片",
            "price": "6.30", "currency": "USD",
        })
        self.assertEqual(response.status_code, 200)
        product = group.variants.get()
        self.assertTrue(product.sold_by_case)
        self.assertFalse(product.price_per_pound)

        list_route = reverse("factory:product_group_status", args=[group.pk, "list"])
        refused = self.client.post(list_route, follow=True)
        self.assertContains(refused, "填写肉类商品的每箱标称重量和每磅售价")
        product.refresh_from_db()
        self.assertFalse(product.is_listed)

        edit = reverse("factory:product_edit", args=[product.pk])
        self.assertEqual(self.client.post(edit, {
            "sku": product.sku, "price": "6.30", "currency": "USD", "weight_lb": "3.500",
        }).status_code, 302)
        self.assertEqual(self.client.post(list_route).status_code, 302)
        product.refresh_from_db()
        self.assertTrue(product.price_per_pound)
        self.assertTrue(product.is_listed)

    def test_pending_regular_order_weighs_each_case_and_updates_stock_only_on_dispatch(self):
        product = self.create_meat()
        buyer = Client()
        buyer.force_login(self.buyer)
        buyer.post(reverse("shop:catalog_cart_add"), {"product": product.pk, "quantity": 3})
        review = buyer.post(reverse("shop:checkout"), {"selected": [product.pk]})
        self.assertEqual(buyer.post(reverse("shop:checkout_confirm"), {"quote": review.context["quote"]}).status_code, 302)
        order = Order.objects.get(customer=self.buyer)
        line = order.lines.get()
        self.assertEqual((order.total, line.quantity, line.sold_by_case), (Decimal("93.75"), 3, True))

        self.client.force_login(self.warehouse)
        detail = reverse("factory:order_detail", args=[order.pk])
        weigh = reverse("factory:order_restock_weights", args=[order.pk])
        dispatch = reverse("factory:order_action", args=[order.pk, "transit"])
        self.assertContains(self.client.get(detail), weigh)
        self.assertContains(self.client.post(dispatch), "须完成逐箱称重后才能发货")
        weights = {"revision": order.warehouse_revision, f"weights_{line.pk}": "4.100, 6.000, 5.900"}
        self.assertEqual(buyer.post(weigh, weights).status_code, 403)
        self.assertRedirects(self.client.post(weigh, weights), detail)
        product.refresh_from_db()
        order.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual((product.stock, product.reserved, order.total), (10, 3, Decimal("100.01")))
        self.assertEqual(line.case_weights, ["4.100", "6.000", "5.900"])

        revision = self.client.get(detail).context["form"]["revision"].value()
        self.assertEqual(revision, order.warehouse_revision)
        self.assertRedirects(self.client.post(dispatch, {"revision": revision}), detail)
        product.refresh_from_db()
        self.assertEqual((product.stock, product.reserved), (7, 0))
        shipment = order.events.get(kind=OrderEvent.Kind.TRANSIT)
        undo = reverse("factory:order_cancel_shipment", args=[order.pk])
        confirmation = self.client.get(undo).context["form"]
        self.assertEqual(confirmation["revision"].value(), order.warehouse_revision)
        self.assertRedirects(self.client.post(undo, {
            "shipment_event": shipment.pk, "note": "调整装箱", "revision": confirmation["revision"].value(),
        }), detail)
        product.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual((product.stock, product.reserved, order.status), (10, 3, Order.Status.PENDING))
        self.assertEqual(
            list(order.stock_movements.order_by("pk").values_list("kind", "quantity_delta")),
            [(StockMovement.Kind.SHIPMENT, -3), (StockMovement.Kind.UNSHIP, 3)],
        )
        changed = {"revision": order.warehouse_revision, f"weights_{line.pk}": "5, 5, 5"}
        self.assertRedirects(self.client.post(weigh, changed), detail)
        order.refresh_from_db()
        self.assertEqual(order.total, Decimal("93.75"))
