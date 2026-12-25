from datetime import datetime, timedelta, timezone as utc
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import Order, OrderEvent, OrderLine, Product, ProductGroup
from store.settlements import SETTLEMENT_WINDOW


class SettlementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.worker = users.create_user("settlement-worker")
        cls.customer = users.create_user("settlement-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        cls.shipped_at = datetime(2026, 12, 9, 6, 30, tzinfo=utc.utc)

    def setUp(self):
        self.client.force_login(self.worker)

    def _pending_order(self):
        group = ProductGroup.objects.create(name="Settlement item")
        product = Product.objects.create(group=group, name=group.name, sku="SETTLE-1",
                                         asin="SETTLE0001", stock=6, reserved=4, price=8)
        order = Order.objects.create(customer=self.customer, checkout_token=uuid4(), total=32)
        line = OrderLine.objects.create(order=order, product=product, sku=product.sku,
                                        asin=product.asin, name=product.name, quantity=4, unit_price=8)
        Order.objects.filter(pk=order.pk).update(created_at=self.shipped_at - timedelta(days=20))
        return order, line

    def test_full_shipment_due_at_boundary_and_removed_after_manual_close(self):
        order, _line = self._pending_order()
        detail = reverse("factory:order_detail", args=[order.pk])
        ship = reverse("factory:order_action", args=[order.pk, "transit"])
        close = reverse("factory:order_action", args=[order.pk, "close"])
        alerts = reverse("factory:order_settlement_reminders")
        board = reverse("factory:order_settlements")
        due_at = self.shipped_at + SETTLEMENT_WINDOW
        self.assertNotContains(self.client.get(detail), "order-settlement-title")

        with patch("django.utils.timezone.now", return_value=self.shipped_at):
            self.client.force_login(self.worker)
            self.assertRedirects(self.client.post(ship), detail)
            self.assertContains(self.client.get(detail), "15 天 00:00:00")
            self.assertContains(self.client.get(detail), "2026-12-23 22:30:00 PST")

        with patch("django.utils.timezone.now", return_value=due_at - timedelta(seconds=1)):
            self.client.force_login(self.worker)
            self.assertRedirects(self.client.post(ship), detail)
            alert = self.client.get(alerts).json()
            self.assertEqual(alert["due_count"], 0)
            self.assertIsNone(alert["latest_due_at"])
            self.assertEqual(alert["next_at"], due_at.isoformat())
            self.assertContains(self.client.get(detail), "00:00:01")
            self.assertNotContains(self.client.get(board, {"due": 1}), order.number)

        with patch("django.utils.timezone.now", return_value=due_at):
            self.client.force_login(self.worker)
            alert = self.client.get(alerts, {"watch": f"{order.pk},0,invalid"}).json()
            self.assertEqual(alert["due_count"], 1)
            self.assertEqual(alert["latest_due_at"], due_at.isoformat())
            self.assertEqual(alert["watched"], {str(order.pk): {"active": True}})
            self.assertEqual(self.client.get(reverse("factory:dashboard")).context["overdue_settlements"], 1)
            self.assertContains(self.client.get(detail), "已到期，待结单收款")
            due_board = self.client.get(board, {"due": 1})
            self.assertContains(due_board, order.number)
            self.assertContains(due_board, "data-settlement-badge hidden", count=2)
            self.assertContains(due_board, "收起提醒")
            order.refresh_from_db()
            self.assertEqual(order.status, Order.Status.TRANSIT)
            self.assertIsNone(order.closed_at)
            self.assertRedirects(self.client.post(close), detail)
            alert = self.client.get(alerts, {"watch": str(order.pk)}).json()
            self.assertEqual(alert["due_count"], 0)
            self.assertIsNone(alert["latest_due_at"])
            self.assertEqual(alert["watched"], {str(order.pk): {"active": False}})
            self.assertNotContains(self.client.get(board), order.number)
            self.assertNotContains(self.client.get(detail), "order-settlement-title")

    def test_partial_shipment_gets_own_deadline_and_queue_is_factory_only(self):
        order, line = self._pending_order()
        board = reverse("factory:order_settlements")
        alerts = reverse("factory:order_settlement_reminders")
        detail = reverse("factory:order_detail", args=[order.pk])
        split = reverse("factory:order_ship_part", args=[order.pk])
        with patch("django.utils.timezone.now", return_value=self.shipped_at):
            self.client.force_login(self.worker)
            response = self.client.post(split, {
                f"ship_qty_{line.pk}": "2", "token": str(uuid4()), "revision": order.warehouse_revision,
            })
            child = order.shipment_splits.get().shipped_order
            self.assertRedirects(response, reverse("factory:order_detail", args=[child.pk]))
            self.assertContains(self.client.get(response.url), "15 天 00:00:00")
            self.assertNotContains(self.client.get(detail), "order-settlement-title")
            self.assertContains(self.client.get(board), child.number)

        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(board).status_code, 403)
        self.assertEqual(self.client.get(alerts).status_code, 403)

    def test_legacy_shipped_order_without_a_shipment_log_is_visible_for_review(self):
        order = Order.objects.create(customer=self.customer, checkout_token=uuid4(), total=8,
                                     status=Order.Status.TRANSIT)
        OrderEvent.objects.create(order=order, actor=self.worker, kind=OrderEvent.Kind.DISPATCHED)
        self.assertContains(self.client.get(reverse("factory:order_settlements")), "缺少发货时间，待核对")
        self.assertEqual(self.client.get(reverse("factory:order_settlement_reminders")).json()["due_count"], 0)
