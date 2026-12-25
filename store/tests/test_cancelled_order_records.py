from datetime import datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from store.models import Order, OrderEvent, OrderLine, Product, ProductGroup
from store.report_dates import BEIJING


class CancelledOrderRecordTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.admin = users.objects.create_superuser("factory-cancellation-admin")
        cls.buyer = users.objects.create_user("factory-cancellation-buyer")
        cls.products = []
        for code in ("01", "02"):
            group = ProductGroup.objects.create(name=f"测试商品 {code}")
            cls.products.append(Product.objects.create(
                group=group, name=group.name, sku=f"CANCEL-{code}", asin=f"CANCEL00{code}",
                price=Decimal("10.00"), stock=20, is_listed=True,
            ))

    def setUp(self):
        self.client.force_login(self.admin)
        self.midnight = datetime.combine(timezone.localdate(timezone=BEIJING), time.min, BEIJING)

    def make_order(self, *, cancelled_at=None, status=Order.Status.CANCELLED):
        order = Order.objects.create(
            customer=self.buyer, status=status, checkout_token=uuid4(), total=Decimal("50.00"),
        )
        Order.objects.filter(pk=order.pk).update(created_at=self.midnight - timedelta(days=12))
        for item, quantity in zip(self.products, (2, 3), strict=True):
            OrderLine.objects.create(
                order=order, product=item, sku=item.sku, asin=item.asin,
                name=item.name, quantity=quantity, unit_price=item.price,
            )
        placed = OrderEvent.objects.create(order=order, actor=self.buyer, kind=OrderEvent.Kind.SUBMITTED)
        OrderEvent.objects.filter(pk=placed.pk).update(created_at=self.midnight - timedelta(days=12))
        if cancelled_at is not None:
            cancelled = OrderEvent.objects.create(order=order, actor=self.buyer, kind=OrderEvent.Kind.CANCELLED)
            OrderEvent.objects.filter(pk=cancelled.pk).update(created_at=cancelled_at)
        return order

    def list_cancelled(self, period):
        return self.client.get(reverse("factory:orders"), {"status": "cancelled", "period": period})

    def test_cancelled_orders_use_cancellation_time_and_preserve_amount_and_units(self):
        todays = self.make_order(cancelled_at=self.midnight)
        yesterdays = self.make_order(cancelled_at=self.midnight - timedelta(seconds=1))
        legacy = self.make_order()
        self.make_order(status=Order.Status.PENDING)

        today = self.list_cancelled("today")
        [row] = list(today.context["page"])
        self.assertEqual((row.pk, row.cancelled_at), (todays.pk, self.midnight))
        self.assertEqual((row.ordered_units, row.total), (5, Decimal("50.00")))
        self.assertContains(today, "按取消时间筛选（北京时间）")
        self.assertContains(today, self.midnight.strftime("%Y-%m-%d %H:%M"))
        self.assertEqual([row.pk for row in self.list_cancelled("yesterday").context["page"]], [yesterdays.pk])

        all_time = self.list_cancelled("all")
        self.assertEqual([row.pk for row in all_time.context["page"]], [todays.pk, yesterdays.pk, legacy.pk])
        self.assertIsNone(all_time.context["page"][2].cancelled_at)
        self.assertContains(all_time, "—")

    def test_cancelled_order_tab_and_detail_keep_customer_cancellation_audit(self):
        order = self.make_order(cancelled_at=self.midnight)
        listing = self.client.get(reverse("factory:orders"))
        self.assertContains(listing, 'href="/factory/orders/?status=cancelled"')
        cancelled = self.list_cancelled("all")
        self.assertContains(cancelled, 'href="/factory/orders/?status=cancelled" aria-current="page"')

        details = self.client.get(reverse("factory:order_detail", args=[order.pk]))
        self.assertContains(details, "取消订单")
        self.assertContains(details, self.buyer.username)
        self.assertContains(details, self.midnight.strftime("%Y-%m-%d %H:%M"))
        for item in self.products:
            self.assertContains(details, item.sku)
