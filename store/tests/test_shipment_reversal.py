from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP
from store.models import Order, OrderEvent, Product, ProductGroup, StockMovement
from store.services import cancel_customer_order, cancel_order_shipment, checkout_direct, ship_order_part, transition_order
from store.settlements import with_shipped_at
from store.stock_report import _movement_totals


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False, SHOP_CANCELLATION_PHONE="+1-202-555-0106")
class ShipmentReversalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("reversal-admin")
        cls.buyer = get_user_model().objects.create_user("reversal-buyer")
        cls.buyer.groups.add(Group.objects.create(name=CUSTOMER_GROUP))
        group = ProductGroup.objects.create(name="撤回测试商品", asin="REVERSE001")
        cls.item = Product.objects.create(
            group=group, name=group.name, sku="REVERSE-TEST", stock=8, price=Decimal("12.50"), is_listed=True,
        )

    def submit(self, quantity=3):
        return checkout_direct(self.buyer, self.item.pk, quantity, self.item.price, uuid4(),
                               sku=self.item.sku, asin=self.item.asin, variant_label=self.item.variant_label)

    def ship(self, order):
        order.refresh_from_db(fields=["warehouse_revision"])
        transition_order(self.admin, order.pk, "transit", revision=order.warehouse_revision)
        return order.events.filter(kind=OrderEvent.Kind.TRANSIT).latest("pk")

    def assert_inventory(self, stock, reserved):
        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.reserved), (stock, reserved))

    def test_cancel_shipment_confirmation_and_client_phone_notice(self):
        order = self.submit()
        shipment = self.ship(order)
        factory = Client(enforce_csrf_checks=True)
        factory.force_login(self.admin)
        shop = Client()
        shop.force_login(self.buyer)
        detail = reverse("shop:order_detail_updates", args=[order.pk])
        cancellation = reverse("shop:order_cancel", args=[order.pk])
        undo = reverse("factory:order_cancel_shipment", args=[order.pk])
        self.assert_inventory(5, 0)
        self.assertContains(shop.get(detail), 'href="tel:+1-202-555-0106"')
        self.assertNotContains(shop.get(detail), f'href="{cancellation}"')
        self.assertRedirects(shop.post(cancellation), reverse("shop:order_detail", args=[order.pk]))
        self.assertEqual(shop.get(undo).status_code, 403)

        confirmation = factory.get(undo)
        self.assertContains(confirmation, "确认取消发货")
        self.assertContains(confirmation, f'name="shipment_event" value="{shipment.pk}"')
        self.assert_inventory(5, 0)
        self.assertEqual(factory.post(undo, {"shipment_event": shipment.pk}).status_code, 403)
        csrf = factory.cookies[settings.CSRF_COOKIE_NAME].value
        post = {"shipment_event": shipment.pk, "note": "测试撤回"}
        for _ in range(2):
            self.assertRedirects(factory.post(undo, post, HTTP_X_CSRFTOKEN=csrf),
                                 reverse("factory:order_detail", args=[order.pk]))
        self.assert_inventory(8, 3)
        self.assertContains(shop.get(detail), f'href="{cancellation}"')
        self.assertNotContains(shop.get(detail), 'href="tel:')
        self.assertContains(shop.get(reverse("shop:order_history_updates")), "待出库")
        self.assertEqual(list(order.stock_movements.order_by("pk").values_list("kind", "quantity_delta")),
                         [(StockMovement.Kind.SHIPMENT, -3), (StockMovement.Kind.UNSHIP, 3)])
        self.assertEqual(order.stock_movements.aggregate(**_movement_totals())["shipment"], 0)

    def test_reship_keeps_history_and_rejects_confirmations_for_previous_shipment(self):
        order = self.submit()
        first = self.ship(order)
        OrderEvent.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(days=16))
        cancel_order_shipment(self.admin, order.pk, first.pk)
        second = self.ship(order)
        self.assertEqual(with_shipped_at(Order.objects.filter(pk=order.pk)).get().shipped_at, second.created_at)
        with self.assertRaisesMessage(ValidationError, "发货记录已变化"):
            cancel_order_shipment(self.admin, order.pk, first.pk)
        self.assert_inventory(5, 0)
        cancel_order_shipment(self.admin, order.pk, second.pk)
        cancel_customer_order(self.buyer, order.pk)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assert_inventory(8, 0)

    def test_shipment_alert_is_private_and_clears_after_reshipping(self):
        order = self.submit()
        other_pending = self.submit(1)
        shipment = self.ship(order)
        shop = Client()
        shop.force_login(self.buyer)
        detail = reverse("shop:order_detail_updates", args=[order.pk])
        history = reverse("shop:order_history_updates")
        alerts = reverse("shop:orders", query={"shipment": "reversed"})
        alerts_update = reverse("shop:order_history_updates", query={"shipment": "reversed"})
        counts = reverse("shop:message_counts")
        notice = "data-shipment-reversal-alert"
        self.assertNotContains(shop.get(detail), notice)
        self.assertEqual(shop.get(counts).json()["customer_shipment_reversal"], 0)

        cancel_order_shipment(self.admin, order.pk, shipment.pk)
        self.assertContains(shop.get(detail), "本次发货已撤回，订单仍保留，等待工厂重新发货。")
        self.assertContains(shop.get(history), notice, count=1)
        self.assertContains(shop.get(history), other_pending.number)
        for url in (alerts, alerts_update):
            self.assertContains(shop.get(url), order.number)
            self.assertNotContains(shop.get(url), other_pending.number)
        self.assertEqual(shop.get(counts).json()["customer_shipment_reversal"], 1)

        other = get_user_model().objects.create_user("reversal-other-buyer")
        other.groups.add(Group.objects.get(name=CUSTOMER_GROUP))
        self.client.force_login(other)
        self.assertEqual(self.client.get(counts).json()["customer_shipment_reversal"], 0)
        self.assertNotContains(self.client.get(alerts), order.number)
        self.assertEqual(self.client.get(detail).status_code, 404)

        self.ship(order)
        self.assertNotContains(shop.get(detail), notice)
        self.assertContains(shop.get(history), order.number)
        self.assertNotContains(shop.get(history), notice)
        self.assertNotContains(shop.get(alerts_update), order.number)
        self.assertEqual(shop.get(counts).json()["customer_shipment_reversal"], 0)

    def test_legacy_dispatched_movement_can_be_reversed_after_shipping(self):
        order = self.submit()
        first = self.ship(order)
        order.stock_movements.update(shipment_event=None)
        OrderEvent.objects.filter(pk=first.pk).update(kind=OrderEvent.Kind.DISPATCHED)
        Order.objects.filter(pk=order.pk).update(status=Order.Status.DISPATCHED)
        shipment = self.ship(order)
        self.assertEqual(order.stock_movements.count(), 1)
        cancel_order_shipment(self.admin, order.pk, shipment.pk)
        self.assert_inventory(8, 3)

    def test_split_reversal_preserves_source_and_only_restores_this_batch(self):
        order = self.submit(4)
        child = ship_order_part(
            self.admin, order.pk, {order.lines.get().pk: 2}, uuid4(), revision=order.warehouse_revision,
        )
        self.assert_inventory(6, 2)
        shipment = child.events.get(kind=OrderEvent.Kind.TRANSIT)
        cancel_order_shipment(self.admin, child.pk, shipment.pk)
        self.assert_inventory(8, 4)
        self.assertEqual(child.shipment_split.source_id, order.pk)
        self.assertEqual((order.lines.get().quantity, child.lines.get().quantity), (2, 2))
        self.ship(child)
        self.assert_inventory(6, 2)

    def test_notifications_and_order_fragment_keep_the_current_filter(self):
        factory = Client()
        factory.force_login(self.admin)
        since = int((timezone.now() - timedelta(seconds=10)).timestamp() * 1000)
        notification_url = reverse("factory:order_notifications", query={"since": since})
        order = self.submit()
        OrderEvent.objects.filter(order=order).update(created_at=timezone.now() - timedelta(seconds=1))
        path = reverse("factory:orders", query={"status": "pending", "q": order.number})
        result = factory.get(path, HTTP_X_ERP_FRAGMENT="orders")
        self.assertContains(result, order.number)
        self.assertNotContains(result, "<!doctype html>")
        self.assertIn("no-store", result.headers["Cache-Control"])
        self.assertEqual(factory.get(notification_url).json()["count"], 1)
        shipment = self.ship(order)
        self.assertNotContains(factory.get(path, HTTP_X_ERP_FRAGMENT="orders"), order.number)
        cancel_order_shipment(self.admin, order.pk, shipment.pk)
        self.assertContains(factory.get(path, HTTP_X_ERP_FRAGMENT="orders"), order.number)
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(notification_url).status_code, 403)
