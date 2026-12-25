from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import Order, OrderEvent, OrderLine, Product, ProductGroup


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class CustomerOrderUpdateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        customers = Group.objects.create(name=CUSTOMER_GROUP)
        cls.factory = users.objects.create_superuser("order-update-factory")
        cls.buyer = users.objects.create_user("order-update-buyer")
        cls.other = users.objects.create_user("order-update-other")
        for user in (cls.buyer, cls.other):
            user.groups.add(customers)

        group = ProductGroup.objects.create(name="测试餐盒", asin="UPDATE0001")
        item = Product.objects.create(
            group=group, name=group.name, sku="ORDER-UPDATES-01", price=Decimal("10.00"),
            stock=8, reserved=3, is_listed=True,
        )
        cls.order = Order.objects.create(customer=cls.buyer, total=30, checkout_token=uuid4())
        cls.line = OrderLine.objects.create(
            order=cls.order, product=item, name=item.name, sku=item.sku, asin=group.asin,
            quantity=3, unit_price=item.price,
        )
        OrderEvent.objects.create(order=cls.order, actor=cls.buyer, kind=OrderEvent.Kind.SUBMITTED)
        cls.other_order = Order.objects.create(customer=cls.other, total=0, checkout_token=uuid4())

    def setUp(self):
        self.shop = Client()
        self.shop.force_login(self.buyer)
        self.admin = Client()
        self.admin.force_login(self.factory)
        self.history_updates = reverse("shop:order_history_updates")
        self.detail_updates = reverse("shop:order_detail_updates", args=[self.order.pk])

    def test_full_shipment_updates_detail_history_and_available_actions(self):
        detail = self.shop.get(reverse("shop:order_detail", args=[self.order.pk]))
        self.assertContains(detail, f'data-order-update-url="{self.detail_updates}"')
        history = self.shop.get(reverse("shop:orders"))
        self.assertContains(history, f'data-order-update-url="{self.history_updates}"')
        for url in (self.detail_updates, self.history_updates):
            self.assertContains(self.shop.get(url), "待出库")

        self.assertEqual(self.admin.post(reverse("factory:order_action", args=[self.order.pk, "transit"])).status_code, 302)
        for url in (self.detail_updates, self.history_updates):
            response = self.shop.get(url)
            self.assertContains(response, "已发货")
            self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertNotContains(self.shop.get(self.detail_updates), "取消订单")

    def test_order_contents_stay_private(self):
        for url in (self.detail_updates, self.history_updates):
            self.assertEqual(self.client.get(url).status_code, 302)
        other_detail = reverse("shop:order_detail_updates", args=[self.other_order.pk])
        self.assertEqual(self.shop.get(other_detail).status_code, 404)
        history = self.shop.get(self.history_updates)
        self.assertContains(history, self.order.number)
        self.assertNotContains(history, self.other_order.number)

    def test_split_shipment_updates_original_detail_and_adds_shipped_order_to_history(self):
        detail = self.admin.get(reverse("factory:order_detail", args=[self.order.pk]))
        result = self.admin.post(reverse("factory:order_ship_part", args=[self.order.pk]), {
            "token": detail.context["split_token"], "revision": detail.context["order"].warehouse_revision,
            f"ship_qty_{self.line.pk}": 1,
        })
        self.assertEqual(result.status_code, 302)
        shipment = self.order.shipment_splits.get().shipped_order
        for url in (self.detail_updates, self.history_updates):
            response = self.shop.get(url)
            self.assertContains(response, self.order.number)
            self.assertContains(response, shipment.number)
            self.assertContains(response, "待出库")
            self.assertContains(response, "已发货")

    def test_stale_split_page_cannot_ship_again_but_same_request_can_be_retried(self):
        detail_url = reverse("factory:order_detail", args=[self.order.pk])
        split = reverse("factory:order_ship_part", args=[self.order.pk])
        second_tab = Client()
        second_tab.force_login(self.factory)
        first = self.admin.get(detail_url)
        old = second_tab.get(detail_url)
        self.assertContains(first, 'name="revision" value="0"')
        fields = {f"ship_qty_{self.line.pk}": 1, "revision": 0}
        data = {**fields, "token": first.context["split_token"]}

        applied = self.admin.post(split, data)
        self.assertEqual(applied.status_code, 302)
        self.assertRedirects(self.admin.post(split, data), applied.url)
        rejected = second_tab.post(split, {**fields, "token": old.context["split_token"]})
        self.assertContains(rejected, "订单状态或内容已经变化")
        self.assertContains(rejected, 'name="revision" value="1"')
        self.assertEqual(self.order.shipment_splits.count(), 1)
        self.line.refresh_from_db()
        self.line.product.refresh_from_db()
        self.assertEqual((self.line.quantity, self.line.product.stock, self.line.product.reserved), (2, 7, 2))

        reviewed = second_tab.post(split, {
            **fields, "token": rejected.context["split_token"],
            "revision": rejected.context["order"].warehouse_revision,
        })
        self.assertEqual(reviewed.status_code, 302)
        self.assertEqual(self.order.shipment_splits.count(), 2)
