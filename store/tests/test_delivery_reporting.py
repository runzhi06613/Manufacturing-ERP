from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse
from openpyxl import load_workbook

from store.access import CUSTOMER_GROUP, FINANCE_GROUP
from store.ai_queries import run_tool
from store.delivery_reconciliation import reconcile_delivery
from store.models import OrderEvent, Product, ProductGroup
from store.services import checkout_direct, transition_order


class DeliveryReportingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.staff = users.create_superuser("delivery-report-manager")
        cls.buyer = users.create_user("delivery-report-buyer")
        cls.other = users.create_user("delivery-report-other")
        cls.finance_password = "Synthetic-Delivery-Report-29!"
        cls.finance = users.create_user("delivery-report-finance", password=cls.finance_password)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer, cls.other)
        Group.objects.create(name=FINANCE_GROUP).user_set.add(cls.finance)
        group = ProductGroup.objects.create(name="纸箱可乐", asin="DELREP0001")
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="DEL-REPORT-COLA", stock=10,
            price=Decimal("4.50"), currency="USD", sold_by_case=True, is_listed=True,
        )

    def setUp(self):
        self.finance_client = Client()
        self.assertRedirects(self.finance_client.post(reverse("finance_login"), {
            "username": self.finance.username, "password": self.finance_password,
        }), reverse("finance:dashboard"))
        self.client.force_login(self.buyer)

    def _ship_order(self):
        order = checkout_direct(
            self.buyer, self.product.pk, 4, self.product.price, uuid4(), currency=self.product.currency,
            sku=self.product.sku, asin=self.product.asin, variant_label=self.product.variant_label,
        )
        transition_order(self.staff, order.pk, "transit")
        order.refresh_from_db()
        return order

    def _reconcile(self, order, *, received, cancel=False, note):
        shipment = order.events.get(kind=OrderEvent.Kind.TRANSIT)
        return reconcile_delivery(
            self.staff, order.pk, shipment_id=shipment.pk, revision=order.warehouse_revision,
            quantities={order.lines.get().pk: received}, returned={}, received_boxes={}, cancel=cancel, note=note,
        )

    def test_customer_and_finance_invoices_use_received_amount_and_pacific_time(self):
        order = self._ship_order()
        shop_url = reverse("shop:invoice", args=[order.pk])
        self.assertContains(self.client.get(shop_url), "确认实收前，账单暂按出货数量列示。")

        receipt = self._reconcile(order, received=2, note="少到两箱")
        type(receipt).objects.filter(pk=receipt.pk).update(created_at=datetime(2026, 12, 17, 7, 30, tzinfo=timezone.utc))
        shop_invoice = self.client.get(shop_url)
        finance_invoice = self.finance_client.get(reverse("finance:invoice", args=[order.pk]))
        for invoice in (shop_invoice, finance_invoice):
            self.assertContains(invoice, "2026-12-16 23:30 PST")
            self.assertContains(invoice, "<small>Received</small>", html=True)
            self.assertContains(invoice, "US$9.00")
            self.assertNotContains(invoice, "US$18.00")
        self.assertNotContains(shop_invoice, self.product.sku)
        self.assertContains(finance_invoice, self.product.sku)
        shop_detail = self.client.get(reverse("shop:order_detail", args=[order.pk]))
        self.assertNotContains(shop_detail, self.product.sku)
        finance_detail = self.finance_client.get(reverse("finance:order_detail", args=[order.pk]))
        self.assertContains(finance_detail, "少到两箱")
        self.assertContains(finance_detail, self.product.sku)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(shop_url).status_code, 404)

    def test_received_value_agrees_in_print_and_both_statements(self):
        order = self._ship_order()
        self._reconcile(order, received=2, note="少到两箱")
        for client, route, params in (
            (self.client, "shop:statement", {}),
            (self.finance_client, "finance:statement", {"customer": self.buyer.pk}),
        ):
            response = client.get(reverse(route), params)
            self.assertContains(response, "US$9.00")
            self.assertNotContains(response, 'name="currency"')
            self.assertEqual(response.context["statement"]["closing"], Decimal("9.00"))
            invalid = client.get(reverse(route), {**params, "currency": "CNY", "export": "xlsx"})
            self.assertNotIn("Content-Disposition", invalid)
            self.assertContains(invalid, "仅支持美元（USD）。")
        for mode in ("summary", "lines"):
            view = self.client.get(reverse("shop:orders"), {"export": "print", "detail": mode})
            self.assertContains(view, "(USD)")
            self.assertContains(view, "US$9.00")
            self.assertNotContains(view, "US$18.00")
            if mode == "lines":
                self.assertContains(view, "US$4.50")

    def test_delivery_cancellation_is_zero_in_customer_export_and_outside_receivables(self):
        order = self._ship_order()
        self._reconcile(order, received=0, cancel=True, note="送达时洒出")

        detail = self.finance_client.get(reverse("finance:order_detail", args=[order.pk]))
        self.assertContains(detail, "US$0.00")
        self.assertNotContains(detail, "Invoice 单张账单")
        self.assertNotContains(self.finance_client.get(reverse("finance:dashboard")), order.number)
        self.assertEqual(self.finance_client.get(reverse("finance:invoice", args=[order.pk])).status_code, 404)
        for export_detail, expected in (("summary", (0, 0)), ("lines", (0, 4.5, 0))):
            response = self.client.get(reverse("shop:orders"), {"export": "xlsx", "detail": export_detail})
            self.assertEqual(response.status_code, 200)
            with BytesIO(b"".join(response.streaming_content)) as data:
                workbook = load_workbook(data, read_only=True, data_only=True)
                _, row = list(workbook.active.values)
                workbook.close()
            self.assertEqual(row[0], order.number)
            self.assertEqual(row[-len(expected) - 1:-1], expected)

    def test_ai_reports_effective_totals_and_customer_isolation_after_delivery_cancellation(self):
        cancelled = self._ship_order()
        receipt = self._reconcile(cancelled, received=0, cancel=True, note="送达时洒出")
        accepted = self._ship_order()
        self._reconcile(accepted, received=2, note="少到两箱")
        stamp = datetime(2026, 12, 17, 7, 30, tzinfo=timezone.utc)
        pacific = "2026-12-16T23:30:00-08:00"
        type(receipt).objects.filter(pk=receipt.pk).update(created_at=stamp)
        cancelled.events.filter(kind__in=(OrderEvent.Kind.DELIVERY, OrderEvent.Kind.CANCELLED)).update(created_at=stamp)
        args = {"order_number": cancelled.number}

        with patch("store.order_reporting.order_history_cutoff", return_value=stamp - timedelta(days=1)):
            own, links = run_tool(self.buyer, "order_history", args)
            factory, _ = run_tool(self.staff, "order_history", args)
            foreign, _ = run_tool(self.other, "order_history", args)
            listing, _ = run_tool(self.buyer, "order_history", {})
        details = own["order"]
        self.assertEqual((details["units"], details["order_total_usd"]), (0, "0.00"))
        self.assertEqual((details["lines"][0]["quantity"], details["lines"][0]["amount_usd"]), (0, "0.00"))
        self.assertEqual(details["delivery_reconciliation"], {
            "outcome": "cancelled", "recorded_at": pacific, "time_zone": "America/Los_Angeles",
        })
        self.assertEqual(details["cancelled_at"], pacific)
        self.assertEqual([event["time"] for event in details["events"] if event["event"] == "delivery"], [pacific])
        self.assertEqual(links[0]["url"], reverse("shop:order_detail", args=[cancelled.pk]))
        self.assertEqual(factory["order"]["delivery_reconciliation"]["shipment_audit"]["original_shipped_value_usd"], "18.00")
        self.assertFalse(foreign["found"])
        self.assertEqual((listing["total_units"], listing["total_amount_usd"]), (2, "9.00"))
        self.assertEqual({row["number"]: row["order_total_usd"] for row in listing["rows"]}, {
            cancelled.number: "0.00", accepted.number: "9.00",
        })

        finance, _ = run_tool(self.finance, "finance_order", args)
        self.assertEqual((finance["order_value"], finance["payment_deadline"]), ("0.00", None))
        self.assertEqual((finance["rows"][0]["quantity"], finance["rows"][0]["subtotal"]), (0, "0.00"))
        self.assertEqual(finance["delivery_reconciliation"]["recorded_at"], pacific)
