from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from store.access import CUSTOMER_GROUP
from store.models import Order, OrderLine, Product, ProductGroup
from store.report_dates import BEIJING


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PurchaseSummaryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        customer_group = Group.objects.create(name=CUSTOMER_GROUP)
        cls.buyer = users.objects.create_user("summary-buyer")
        cls.other = users.objects.create_user("summary-other-buyer")
        cls.empty_buyer = users.objects.create_user("summary-empty-buyer")
        for buyer in (cls.buyer, cls.other, cls.empty_buyer):
            buyer.groups.add(customer_group)
        cls.factory = users.objects.create_superuser("summary-factory")

        dumplings = ProductGroup.objects.create(name="饺子", option_names=["口味"])
        cls.pork = Product.objects.create(
            group=dumplings, name=dumplings.name, option_values=["猪肉"],
            sku="DUMPLING-PORK", asin="B0000SUM01", price=Decimal("20.00"),
        )
        cls.chive = Product.objects.create(
            group=dumplings, name=dumplings.name, option_values=["韭菜"],
            sku="DUMPLING-CHIVE", asin="B0000SUM02", price=Decimal("30.00"),
        )
        bread = ProductGroup.objects.create(name="馒头")
        cls.bread = Product.objects.create(
            group=bread, name=bread.name, sku="BREAD", asin="B0000SUM03", price=Decimal("5.00"),
        )

    def make_order(self, buyer, status, *items, closed_at=None):
        order = Order.objects.create(
            customer=buyer, status=status, checkout_token=uuid4(),
            total=sum(Decimal(price) * quantity for product, quantity, price in items),
            closed_at=closed_at,
        )
        for product, quantity, price in items:
            OrderLine.objects.create(
                order=order, product=product, sku=product.sku, asin=product.asin,
                name=product.name, variant_label=product.variant_label,
                quantity=quantity, unit_price=Decimal(price),
            )
        return order

    def test_completed_purchases_summarize_snapshots_and_scope_to_signed_in_buyer(self):
        now = timezone.now()
        settled = self.make_order(
            self.buyer, Order.Status.CLOSED, (self.pork, 2, "10.15"), (self.chive, 3, "7.25"),
            closed_at=now,
        )
        earlier = self.make_order(
            self.buyer, Order.Status.CLOSED, (self.pork, 4, "12.40"), (self.bread, 1, "1.01"),
            closed_at=now - timedelta(days=730),
        )
        OrderLine.objects.filter(order=earlier, product=self.pork).update(
            name="旧饺子", sku="OLD-DUMPLING-PORK", variant_label="旧规格",
        )
        Product.objects.filter(pk=self.pork.pk).update(price=Decimal("999.99"), sku="NEW-DUMPLING-PORK")

        for status in (Order.Status.PENDING, Order.Status.DISPATCHED, Order.Status.TRANSIT, Order.Status.CANCELLED):
            self.make_order(self.buyer, status, (self.pork, 10, "100.00"))
        self.make_order(self.other, Order.Status.CLOSED, (self.pork, 90, "9.99"), closed_at=now)

        self.client.force_login(self.buyer)
        response = self.client.get(reverse("shop:purchase_summary"))
        self.assertContains(response, "92.66")
        self.assertContains(response, "口味: 猪肉")
        self.assertContains(response, "单规格")
        self.assertNotContains(response, self.pork.sku)
        self.assertNotContains(response, self.pork.asin)
        self.assertEqual(response.context["total_quantity"], 10)
        self.assertEqual(response.context["total_amount"], settled.total + earlier.total)
        self.assertEqual(response.context["total_amount"], Decimal("92.66"))
        self.assertContains(response, "US$92.66")
        self.assertContains(response, "US$91.65")
        self.assertContains(response, "US$69.90")

        products = {row["name"]: row for row in response.context["products"]}
        self.assertEqual(set(products), {"饺子", "馒头"})
        dumplings = products["饺子"]
        self.assertEqual((dumplings["quantity"], dumplings["amount"]), (9, Decimal("91.65")))
        variants = {row["sku"]: row for row in dumplings["variants"]}
        self.assertEqual(set(variants), {"DUMPLING-PORK", "DUMPLING-CHIVE"})
        pork = variants["DUMPLING-PORK"]
        self.assertEqual((pork["quantity"], pork["amount"], pork["variant_label"]), (6, Decimal("69.90"), "口味: 猪肉"))
        chive = variants["DUMPLING-CHIVE"]
        self.assertEqual((chive["quantity"], chive["amount"]), (3, Decimal("21.75")))
        bread = products["馒头"]
        self.assertEqual((bread["quantity"], bread["amount"], bread["variants"][0]["variant_label"]), (1, Decimal("1.01"), ""))

    def test_purchase_summary_navigation_empty_state_and_access(self):
        url = reverse("shop:purchase_summary")
        anonymous = Client().get(url)
        self.assertRedirects(anonymous, f"{reverse('shop_login')}?next={url}", fetch_redirect_response=False)

        self.client.force_login(self.factory)
        self.assertEqual(self.client.get(url).status_code, 403)

        self.client.force_login(self.empty_buyer)
        history_url = reverse("shop:orders")
        self.assertContains(self.client.get(history_url), f'href="{url}"')
        response = self.client.get(url)
        self.assertContains(response, "消费合集")
        self.assertContains(response, "还没有已完成的订单。")
        self.assertContains(response, f'href="{history_url}"')
        self.assertEqual(response.context["total_quantity"], 0)
        self.assertEqual(response.context["total_amount"], Decimal("0.00"))
        self.assertEqual(list(response.context["products"]), [])

    def test_excel_matches_the_buyer_summary_and_includes_both_beijing_dates(self):
        start = datetime(2024, 10, 1, tzinfo=BEIJING)
        end = start + timedelta(days=2)
        first = self.make_order(self.buyer, Order.Status.CLOSED, (self.pork, 2, "12.25"), closed_at=start)
        Order.objects.filter(pk=first.pk).update(created_at=start - timedelta(days=7))
        last = self.make_order(
            self.buyer, Order.Status.CLOSED, (self.pork, 3, "7.50"), (self.chive, 1, "4.00"),
            closed_at=end - timedelta(microseconds=1),
        )
        OrderLine.objects.filter(order=last, product=self.pork).update(sku="00037")
        OrderLine.objects.filter(order=last).update(name="=1+1")
        Product.objects.filter(pk=self.pork.pk).update(price=Decimal("999.99"))
        for closed_at in (start - timedelta(microseconds=1), end):
            self.make_order(self.buyer, Order.Status.CLOSED, (self.bread, 10, "5.00"), closed_at=closed_at)
        self.make_order(self.buyer, Order.Status.CANCELLED, (self.bread, 10, "5.00"))
        self.make_order(self.other, Order.Status.CLOSED, (self.pork, 90, "12.25"), closed_at=start)

        url = reverse("shop:purchase_summary")
        filters = {"start_date": "2024-10-01", "end_date": "2024-10-02", "customer": self.other.pk}
        self.client.force_login(self.buyer)
        page = self.client.get(url, filters)
        self.assertEqual((page.context["total_quantity"], page.context["total_amount"]), (6, Decimal("51.00")))

        export = self.client.get(url, {**filters, "export": "xlsx"})
        self.assertEqual(export.status_code, 200)
        self.assertIn("purchase-summary-2024-10-01_2024-10-02.xlsx", export["Content-Disposition"])
        self.assertIn("no-store", export["Cache-Control"])
        with BytesIO(b"".join(export.streaming_content)) as file:
            workbook = load_workbook(file)
            self.assertEqual(workbook.sheetnames, ["按商品汇总", "规格明细"])
            summary, variants = workbook.worksheets
            self.assertEqual(list(summary.values)[1:], [("=1+1", 6, 51), ("合计", 6, 51)])
            self.assertEqual(summary["A2"].data_type, "s")
            self.assertEqual(list(variants.values), [
                ("商品", "商品规格", "购买数量", "金额合计 (USD)"),
                ("=1+1", "口味: 猪肉", 5, 47),
                ("=1+1", "口味: 韭菜", 1, 4),
            ])
            self.assertEqual(variants["C2"].data_type, "n")
            workbook.close()

    def test_purchase_date_presets_and_invalid_export_ranges(self):
        today = datetime(2026, 12, 8, tzinfo=BEIJING)
        self.make_order(self.buyer, Order.Status.CLOSED, (self.pork, 2, "1.00"), closed_at=today - timedelta(days=6))
        self.make_order(self.buyer, Order.Status.CLOSED, (self.pork, 3, "1.00"), closed_at=today - timedelta(days=7))
        self.make_order(self.buyer, Order.Status.CLOSED, (self.pork, 4, "1.00"), closed_at=today - timedelta(days=30))
        self.make_order(self.buyer, Order.Status.CLOSED, (self.pork, 5, "1.00"), closed_at=today - timedelta(days=365))

        self.client.force_login(self.buyer)
        url = reverse("shop:purchase_summary")
        with patch("store.purchase_summary.timezone.now", return_value=today):
            for period, expected_quantity, days in (("7d", 2, 7), ("30d", 5, 30)):
                response = self.client.get(url, {"period": period})
                start = today.date() - timedelta(days=days - 1)
                self.assertEqual(response.context["selected_period"], period)
                self.assertEqual((response.context["report_start"], response.context["report_end"]), (start, today.date()))
                self.assertEqual(response.context["date_form"].initial, {"start_date": start, "end_date": today.date()})
                self.assertEqual(response.context["total_quantity"], expected_quantity)

            custom = self.client.get(url, {
                "period": "7d", "start_date": today.date() - timedelta(days=364), "end_date": today.date(),
            })
            self.assertEqual(custom.context["selected_period"], "custom")
            self.assertEqual(custom.context["total_quantity"], 9)
            for filters in (
                {}, {"start_date": "2026-12-08"}, {"start_date": "not-a-date", "end_date": "2026-12-08"},
                {"start_date": "2025-12-08", "end_date": "2026-12-08"},
                {"start_date": "2026-12-07", "end_date": "2026-12-09"},
                {"start_date": "2026-12-08", "end_date": "2026-12-07"},
            ):
                with self.subTest(filters=filters):
                    response = self.client.get(url, {**filters, "export": "xlsx"})
                    self.assertFalse(response.streaming)
                    self.assertTrue(response.context["date_form"].errors)
                    self.assertEqual(response.context["total_quantity"], 0)

        self.client.force_login(self.factory)
        self.assertEqual(self.client.get(url, {
            "export": "xlsx", "start_date": "2026-12-08", "end_date": "2026-12-08",
        }).status_code, 403)
