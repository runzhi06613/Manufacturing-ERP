"""Read-only change detection. The browser-side SLA is tested by scripts/live_qa.py."""
from datetime import timedelta

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from store.factory_live import live_version
from store.models import IncomingStock, Order, OrderEvent
from . import test_order_races_qa as orders


class LiveChangeTests(orders._OrderFixture):
    def setUp(self):
        super().setUp()
        self.reader = self.login(self.admin)
        self.notifications = reverse("factory:order_notifications")

    def watch(self):
        response = self.reader.get(self.notifications, {"watch": "1", "since": "0"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        data = response.json()
        self.assertEqual(set(data), {"count", "checked_at", "version", "viewer"})
        self.assertEqual(data["viewer"], str(self.admin.pk))
        self.assertRegex(data["version"], r"^[0-9a-f]{24}$")
        return data["version"]

    def test_no_customer_access_and_no_customer_fields(self):
        restricted = self.login(self.buyer).get(self.notifications, {"watch": "1"})
        self.assertEqual(restricted.status_code, 302)
        self.assertTrue(restricted.url.startswith(reverse("factory_login")))
        with self.settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False):
            self.client.force_login(self.buyer)
            self.assertEqual(self.client.get(self.notifications, {"watch": "1"}).status_code, 403)
        self.assertEqual(set(self.reader.get(self.notifications).json()), {"count", "checked_at"})
        self.watch()

    def test_initial_render_already_watches_the_correct_scope(self):
        for name in ("dashboard", "products", "warehouse_workbench", "incoming_list",
                     "orders", "receipt_drafts", "order_stock_report", "inventory_report"):
            with self.subTest(name=name):
                page = self.reader.get(reverse("factory:" + name))
                self.assertEqual(page.status_code, 200)
                self.assertRegex(page.content.decode(), r'data-live-version="[0-9a-f]{24}"')
        self.assertNotContains(self.reader.get(reverse("factory:orders"), {"archive": "1"}), "data-live-version=")
        self.assertNotContains(self.login(self.buyer).get(reverse("shop:catalog")), "data-live-version=")

    def test_visible_changes_for_reservations_shipping_cancellation_and_receipts(self):
        versions = [self.watch()]
        self.receive(9)
        versions.append(self.watch())
        cancelled = self.place(self.buyer, 1)
        versions.append(self.watch())
        self.cancel(cancelled)()
        versions.append(self.watch())
        order = self.place(self.buyer, 3)
        versions.append(self.watch())
        self.ship(order)()
        versions.append(self.watch())
        self.undo(order, order.events.get(kind=OrderEvent.Kind.TRANSIT))()
        versions.append(self.watch())
        self.assertEqual(len(versions), len(set(versions)))
        self.assert_stock(9, 3, 9, -3, 3)
        self.assertEqual(Order.objects.count(), 2)

    def test_detect_edit_that_does_not_move_stock_and_incoming_eta(self):
        self.receive(8)
        order = self.place(self.buyer, 2)
        before = self.watch()
        Order.objects.filter(pk=order.pk).update(warehouse_revision=1)
        edited = self.watch()
        arrival = IncomingStock.objects.create(product=self.product, quantity=1, expected_at=timezone.now(),
                                               created_by=self.admin)
        created = self.watch()
        arrival.expected_at += timedelta(days=1)
        arrival.save(update_fields=["expected_at"])
        self.assertEqual(len({before, edited, created, self.watch()}), 4)

    def test_one_probe_query_even_for_multiple_models(self):
        with self.assertNumQueries(1):
            live_version()

    def test_later_commit_of_earlier_id_is_visible(self):
        self.receive(8)
        self.place(self.buyer, 2)
        with transaction.atomic():
            high = OrderEvent.objects.order_by("-pk").first()
            OrderEvent.objects.filter(pk=high.pk).update(id=high.pk + 10)
            before = live_version()
            high.kind = OrderEvent.Kind.CANCELLED
            high.save(force_insert=True)
            self.assertNotEqual(before, live_version())
            transaction.set_rollback(True)

