import csv
import io
from datetime import datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store.models import InventoryExport, Order, OrderLine, Product, ProductGroup


BEIJING = ZoneInfo("Asia/Shanghai")


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class OrderDateAndStockReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("period-admin")
        cls.buyer = users.create_user("period-buyer")
        group = ProductGroup.objects.create(name="冷冻饺子")
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="DATE-SKU", asin="BDATE00001",
            price=Decimal("10.00"), stock=24, reserved=2, is_listed=True,
        )

    def setUp(self):
        self.client.force_login(self.admin)
        self.midnight = datetime.combine(timezone.localdate(timezone=BEIJING), time.min, BEIJING)

    def order(self, status, *, ordered_at=None, completed_at=None, quantity=1):
        order = Order.objects.create(
            customer=self.buyer, status=status, checkout_token=uuid4(),
            total=self.product.price * quantity, closed_at=completed_at,
        )
        if ordered_at:
            Order.objects.filter(pk=order.pk).update(created_at=ordered_at)
        OrderLine.objects.create(
            order=order, product=self.product, sku=self.product.sku, asin=self.product.asin,
            name=self.product.name, quantity=quantity, unit_price=self.product.price,
        )
        return order

    def listed_ids(self, status, period):
        response = self.client.get(reverse("factory:orders"), {"status": status, "period": period})
        return [order.pk for order in response.context["page"]]

    def test_pending_and_completed_use_different_shanghai_date_boundaries(self):
        pending_today = self.order(Order.Status.PENDING, ordered_at=self.midnight)
        pending_yesterday = self.order(Order.Status.PENDING, ordered_at=self.midnight - timedelta(seconds=1))
        completed_today = self.order(
            Order.Status.CLOSED, ordered_at=self.midnight - timedelta(days=4),
            completed_at=self.midnight,
        )
        completed_yesterday = self.order(
            Order.Status.CLOSED, ordered_at=self.midnight - timedelta(days=4),
            completed_at=self.midnight - timedelta(seconds=1),
        )
        completed_older = self.order(
            Order.Status.CLOSED, ordered_at=self.midnight - timedelta(days=12),
            completed_at=self.midnight - timedelta(days=10),
        )

        self.assertEqual(self.listed_ids("pending", "today"), [pending_today.pk])
        self.assertEqual(self.listed_ids("pending", "yesterday"), [pending_yesterday.pk])
        self.assertEqual(self.listed_ids("closed", "today"), [completed_today.pk])
        self.assertEqual(self.listed_ids("closed", "yesterday"), [completed_yesterday.pk])
        self.assertEqual(self.listed_ids("closed", "7d"), [completed_today.pk, completed_yesterday.pk])
        self.assertEqual(self.listed_ids("closed", "30d"), [completed_today.pk, completed_yesterday.pk, completed_older.pk])
        self.assertEqual(self.listed_ids("shortage", "today"), [pending_today.pk])
        response = self.client.get(reverse("factory:orders"), {"status": "closed", "period": "today", "q": "period-buyer"})
        self.assertContains(response, "完成时间")
        self.assertContains(response, "今日")
        self.assertContains(response, "昨日")
        self.assertContains(response, 'value="closed" selected')
        self.assertNotContains(response, "待补货")
        self.assertContains(self.client.get(reverse("factory:orders"), {"status": "pending"}), "下单时间")
        dashboard = self.client.get(reverse("factory:dashboard"))
        self.assertContains(dashboard, "?status=closed")
        self.assertContains(dashboard, "已完成订单")
        self.assertNotContains(dashboard, "待补货订单")

    def test_inventory_shows_reservations_with_separate_order_buckets(self):
        self.order(Order.Status.PENDING, quantity=2)
        self.order(Order.Status.DISPATCHED, quantity=2)
        self.order(Order.Status.TRANSIT, quantity=3)
        self.order(Order.Status.CLOSED, completed_at=self.midnight, quantity=7)
        self.order(Order.Status.CANCELLED, quantity=6)
        sibling = Product.objects.create(
            group=ProductGroup.objects.create(name="包子"), name="包子", sku="OTHER-SKU",
            asin="BDATE00002", price=Decimal("8.00"), stock=12, is_listed=True,
        )
        other_order = Order.objects.create(
            customer=self.buyer, status=Order.Status.CLOSED, checkout_token=uuid4(),
            total=Decimal("40.00"), closed_at=self.midnight,
        )
        OrderLine.objects.create(
            order=other_order, product=sibling, sku=sibling.sku, asin=sibling.asin,
            name=sibling.name, quantity=5, unit_price=sibling.price,
        )
        legacy = InventoryExport.objects.create(
            created_by=self.admin, file_name="earlier.csv", row_count=1,
            csv_bytes=b"\xef\xbb\xbfSKU,physical,held\r\nDATE-SKU,24,2\r\n",
        )
        scope = {"q": self.product.sku}
        report = self.client.get(reverse("factory:inventory_report"), scope)
        print_view = self.client.get(reverse("factory:inventory_report"), {**scope, "print": "1"})
        for page in (report, print_view):
            for label in ("在库", "出库", "完成", "可下单"):
                self.assertContains(page, label)
            self.assertContains(page, ">已占用</th>", html=False)
        response = self.client.post(reverse("factory:inventory_export"), scope)
        source = b"".join(response.streaming_content) if response.streaming else response.content
        header, row = list(csv.reader(io.StringIO(source.decode("utf-8-sig"))))
        self.assertEqual(header, ["商品", "规格", "SKU", "ASIN", "在库", "出库", "完成", "可下单", "已占用"])
        self.assertEqual(row[-5:], ["24", "5", "7", "22", "2"])
        prior = self.client.get(reverse("factory:inventory_export_download", args=[legacy.pk]))
        self.assertEqual(prior.content, bytes(legacy.csv_bytes))
