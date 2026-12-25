import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import Order, OrderEvent
from store.order_reporting import order_history_cutoff, visible_order_history
from store.report_dates import BEIJING


class OrderArchiveTests(TestCase):
    # In Beijing, it is already December 8 even though UTC remains December 7.
    now = datetime(2026, 12, 7, 16, 15, tzinfo=timezone.utc)
    cutoff = datetime(2025, 12, 9, tzinfo=BEIJING)

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.warehouse = users.create_user("archive-warehouse")
        cls.warehouse.groups.add(Group.objects.create(name=WAREHOUSE_GROUP))
        customers = Group.objects.create(name=CUSTOMER_GROUP)
        cls.buyer = users.create_user("archive-buyer")
        cls.buyer.groups.add(customers)
        cls.other = users.create_user("archive-other")
        cls.other.groups.add(customers)
        older = cls.cutoff - timedelta(seconds=1)
        before = cls.cutoff - timedelta(days=90)

        def add(status, *, owner=cls.buyer, created_at=before, finished_at=None):
            order = Order.objects.create(customer=owner, status=status, total="12.50", checkout_token=uuid4(),
                                         closed_at=finished_at if status == Order.Status.CLOSED else None)
            Order.objects.filter(pk=order.pk).update(created_at=created_at)
            if status == Order.Status.CANCELLED and finished_at is not None:
                event = OrderEvent.objects.create(order=order, actor=owner, kind=OrderEvent.Kind.CANCELLED)
                OrderEvent.objects.filter(pk=event.pk).update(created_at=finished_at)
            return order

        cls.archived_closed = add(Order.Status.CLOSED, finished_at=older)
        cls.archived_cancelled = add(Order.Status.CANCELLED, finished_at=older)
        cls.archived_legacy = add(Order.Status.CANCELLED)
        cls.visible_closed = add(Order.Status.CLOSED, finished_at=cls.cutoff)
        cls.visible_cancelled = add(Order.Status.CANCELLED, finished_at=cls.cutoff)
        cls.visible_legacy = add(Order.Status.CANCELLED, created_at=cls.cutoff)
        cls.pending = add(Order.Status.PENDING)
        cls.dispatched = add(Order.Status.DISPATCHED)
        cls.transit = add(Order.Status.TRANSIT)
        cls.other_visible = add(Order.Status.CLOSED, owner=cls.other, finished_at=cls.cutoff)

    def setUp(self):
        self.enterContext(patch("store.order_reporting.timezone.now", return_value=self.now))

    def listed(self, response):
        self.assertEqual(response.status_code, 200)
        return {order.pk for order in response.context["page"]}

    def csv_orders(self, response):
        self.assertEqual(response.status_code, 200)
        rows = list(csv.reader(StringIO(b"".join(response.streaming_content).decode("utf-8-sig"))))
        return {row[0] for row in rows[1:]}

    def test_beijing_cutoff_partitions_terminal_orders_without_hiding_unfinished(self):
        self.assertEqual(order_history_cutoff(), self.cutoff)
        orders = Order.objects.filter(customer=self.buyer)
        archive = set(visible_order_history(orders, archived=True).values_list("pk", flat=True))
        active = set(visible_order_history(orders).values_list("pk", flat=True))
        self.assertEqual(archive, {self.archived_closed.pk, self.archived_cancelled.pk, self.archived_legacy.pk})
        self.assertEqual(active, {self.visible_closed.pk, self.visible_cancelled.pk, self.visible_legacy.pk,
                                  self.pending.pk, self.dispatched.pk, self.transit.pk})
        self.assertEqual(orders.count(), len(archive | active))

    def test_factory_archive_filters_and_exports_and_preserves_warehouse_details(self):
        self.client.force_login(self.warehouse)
        history = reverse("factory:orders")
        self.assertNotIn(self.archived_closed.pk, self.listed(self.client.get(history)))
        scope = {"archive": "1", "status": Order.Status.CLOSED, "q": self.buyer.username, "period": "today"}
        response = self.client.get(history, scope)
        self.assertTrue(response.context["archived"])
        self.assertEqual(response.context["period"], "all")
        self.assertEqual(self.listed(response), {self.archived_closed.pk})
        self.assertEqual(self.csv_orders(self.client.get(history, {**scope, "export": "csv"})),
                         {self.archived_closed.number})
        detail = self.client.get(reverse("factory:order_detail", args=[self.archived_closed.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertTrue(detail.context["archived"])

    def test_customer_history_and_export_are_scoped_and_saved_own_links_still_work(self):
        self.client.force_login(self.buyer)
        history = reverse("shop:orders")
        response = self.client.get(history, {"archive": "1"})
        self.assertEqual(self.listed(response), {self.visible_closed.pk, self.visible_cancelled.pk, self.visible_legacy.pk,
                                                self.pending.pk, self.dispatched.pk, self.transit.pk})
        export = self.client.get(history, {"archive": "1", "export": "csv"})
        self.assertEqual(self.csv_orders(export), {self.visible_closed.number, self.visible_cancelled.number,
                                                  self.visible_legacy.number, self.pending.number,
                                                  self.dispatched.number, self.transit.number})
        self.assertEqual(self.client.get(reverse("shop:order_detail", args=[self.archived_closed.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("shop:order_detail", args=[self.other_visible.pk])).status_code, 404)
