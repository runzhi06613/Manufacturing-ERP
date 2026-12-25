from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import CartItem, Product, ProductGroup, StockMovement
from store.services import adjust_group_stock, change_stock, checkout, transition_order


BEIJING_MIDNIGHT = datetime(2026, 12, 7, tzinfo=ZoneInfo("Asia/Shanghai"))


@override_settings(TIME_ZONE="UTC")
class StockMovementReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.operator = users.create_user("report-warehouse")
        cls.customer = users.create_user("report-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.operator)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)

        cls.group = ProductGroup.objects.create(name="杂粮馒头", option_names=["包装"])
        cls.first = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="BUN-SMALL", asin="REPORT0001",
            option_values=["小包装"], price=Decimal("10.00"), is_listed=True,
        )
        cls.second = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="BUN-LARGE", asin="REPORT0002",
            option_values=["大包装"], price=Decimal("15.00"), is_listed=False,
        )

    def setUp(self):
        self.now = BEIJING_MIDNIGHT + timedelta(minutes=15)
        self.clock = patch("django.utils.timezone.now", return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.report_url = reverse("factory:order_stock_report")
        self.client.force_login(self.operator)

    def report(self, **filters):
        response = self.client.get(self.report_url, filters)
        self.assertEqual(response.status_code, 200)
        return response

    def place_order(self, quantity):
        CartItem.objects.create(customer=self.customer, product=self.first, quantity=quantity)
        return checkout(self.customer, {self.first.pk: (quantity, self.first.price)}, uuid4())

    def receipt_at(self, product, quantity, created_at):
        receipt = change_stock(self.operator, product.pk, StockMovement.Kind.RECEIPT, quantity)
        StockMovement.objects.filter(pk=receipt.pk).update(created_at=created_at)

    def test_report_uses_receipts_and_real_issues_with_counts_reported_separately(self):
        change_stock(self.operator, self.first.pk, StockMovement.Kind.RECEIPT, 30, note="建立商品期初库存")
        adjust_group_stock(
            self.operator, self.group.pk, [self.first.pk, self.second.pk],
            StockMovement.Kind.RECEIPT, 6, uuid4(),
        )
        change_stock(self.operator, self.first.pk, StockMovement.Kind.ISSUE, 5)
        order = self.place_order(7)
        for action in ("transit", "close"):
            transition_order(self.operator, order.pk, action)
        self.place_order(3)
        change_stock(self.operator, self.first.pk, StockMovement.Kind.COUNT, 26)
        change_stock(self.operator, self.first.pk, StockMovement.Kind.COUNT, 19)
        change_stock(self.operator, self.second.pk, StockMovement.Kind.COUNT, 8)

        response = self.report()
        self.assertEqual(response.context["period"], "today")
        keys = ("receipt", "outbound", "issue", "shipment", "count_delta")
        self.assertEqual(tuple(response.context["totals"][key] for key in keys), (42, 12, 5, 7, -3))
        self.assertEqual({
            row["sku"]: tuple(row[key] for key in keys) for row in response.context["page"]
        }, {self.first.sku: (36, 12, 5, 7, -5), self.second.sku: (6, 0, 0, 0, 2)})
        self.assertContains(response, reverse("factory:product_detail", args=[self.first.pk]))
        self.assertContains(response, "出入库统计")

    def test_search_and_periods_apply_to_rows_and_totals_at_beijing_midnight(self):
        midnight = BEIJING_MIDNIGHT
        self.receipt_at(self.first, 3, midnight)
        self.receipt_at(self.first, 5, midnight - timedelta(microseconds=1))
        self.receipt_at(self.first, 7, midnight - timedelta(days=6))
        self.receipt_at(self.first, 11, midnight - timedelta(days=29))
        self.receipt_at(self.first, 13, midnight - timedelta(days=30))
        self.receipt_at(self.first, 17, midnight + timedelta(days=1))
        self.receipt_at(self.second, 19, midnight)

        for period, quantity in (("today", 3), ("yesterday", 5), ("7d", 15), ("30d", 26), ("all", 39)):
            with self.subTest(period=period):
                response = self.report(q="bun-small", period=period)
                self.assertEqual(response.context["totals"]["receipt"], quantity)
                self.assertEqual([row["product_id"] for row in response.context["page"]], [self.first.pk])

        by_asin = self.report(q=self.second.asin, period="today")
        self.assertEqual(by_asin.context["totals"]["receipt"], 19)
        by_name = self.report(q=self.group.name, period="today")
        self.assertEqual(by_name.context["page"].paginator.count, 2)
        self.assertEqual(by_name.context["totals"]["receipt"], 22)
        empty = self.report(q="不存在的 SKU", period="today")
        self.assertEqual(list(empty.context["page"]), [])
        self.assertFalse(any(empty.context["totals"].values()))

    def test_daily_board_matches_the_filtered_day_detail_and_excludes_manual_stock_changes(self):
        self.receipt_at(self.first, 30, BEIJING_MIDNIGHT)
        self.receipt_at(self.first, 6, BEIJING_MIDNIGHT - timedelta(microseconds=1))
        self.receipt_at(self.second, 17, BEIJING_MIDNIGHT)
        order = self.place_order(7)
        transition_order(self.operator, order.pk, "transit")
        change_stock(self.operator, self.first.pk, StockMovement.Kind.ISSUE, 3)
        change_stock(self.operator, self.first.pk, StockMovement.Kind.COUNT, 24)

        report = self.report(q=self.first.sku, period="7d")
        daily = report.context["daily_rows"]
        self.assertEqual(len(daily), 7)
        self.assertEqual(daily[:3], [
            {"date": BEIJING_MIDNIGHT.date(), "receipt": 30, "shipment": 7},
            {"date": BEIJING_MIDNIGHT.date() - timedelta(days=1), "receipt": 6, "shipment": 0},
            {"date": BEIJING_MIDNIGHT.date() - timedelta(days=2), "receipt": 0, "shipment": 0},
        ])
        self.assertEqual(report.context["totals"]["outbound"], 10)

        detail = self.client.get(reverse("factory:order_stock_day"), {
            "date": BEIJING_MIDNIGHT.date().isoformat(), "q": self.first.sku, "fragment": "1",
        })
        self.assertTemplateUsed(detail, "factory/stock_day_detail.html")
        self.assertEqual({entry.kind: entry.quantity_delta for entry in detail.context["page"]}, {
            StockMovement.Kind.RECEIPT: daily[0]["receipt"],
            StockMovement.Kind.SHIPMENT: -daily[0]["shipment"],
        })

    def test_custom_report_window_includes_365_days_but_rejects_a_longer_range(self):
        today = BEIJING_MIDNIGHT.date()
        earliest = today - timedelta(days=364)
        self.receipt_at(self.first, 3, BEIJING_MIDNIGHT)
        self.receipt_at(self.first, 5, BEIJING_MIDNIGHT - timedelta(days=364))
        self.receipt_at(self.first, 11, BEIJING_MIDNIGHT - timedelta(days=364, microseconds=1))
        custom = self.report(start_date=earliest.isoformat(), end_date=today.isoformat())
        self.assertEqual(custom.context["period"], "custom")
        self.assertEqual(len(custom.context["daily_rows"]), 365)
        self.assertEqual(custom.context["daily_rows"][-1]["date"], earliest)
        self.assertEqual(custom.context["totals"]["receipt"], 8)

        invalid = self.report(start_date=(earliest - timedelta(days=1)).isoformat(), end_date=today.isoformat())
        self.assertFalse(invalid.context["date_form"].is_valid())
        self.assertEqual(invalid.context["period"], "today")
        self.assertEqual(invalid.context["totals"]["receipt"], 3)

        preset = self.report(preset="30d", start_date=earliest.isoformat(), end_date=today.isoformat())
        self.assertEqual(preset.context["period"], "30d")
        self.assertEqual(len(preset.context["daily_rows"]), 30)

    def test_daily_detail_is_read_only_and_rejects_invalid_dates_and_customer_access(self):
        detail_url = reverse("factory:order_stock_day")
        day = BEIJING_MIDNIGHT.date().isoformat()
        self.assertEqual(self.client.get(detail_url, {"date": day}).status_code, 200)
        self.assertEqual(self.client.get(detail_url, {"date": "2026-12-08"}).status_code, 404)
        self.assertEqual(self.client.get(detail_url, {"date": "2026-12-7"}).status_code, 404)
        self.assertEqual(self.client.post(detail_url, {"date": day}).status_code, 405)
        customer = Client()
        customer.force_login(self.customer)
        self.assertEqual(customer.get(detail_url, {"date": day}).status_code, 403)
        self.assertEqual(Client().get(detail_url, {"date": day}).status_code, 302)

    def test_totals_include_all_filtered_variants_across_pages(self):
        products = Product.objects.bulk_create([
            Product(
                group=self.group, name=self.group.name, sku=f"PAGE-{number:02}", asin=f"PG{number:08}",
                option_values=[f"包装 {number}"], price=Decimal("10.00"), stock=2,
            )
            for number in range(25)
        ])
        StockMovement.objects.bulk_create([
            StockMovement(
                product=product, actor=self.operator, kind=StockMovement.Kind.RECEIPT,
                quantity_delta=2, balance_after=2,
            )
            for product in products
        ])

        first_page = self.report(q=self.group.name, period="7d")
        second_page = self.report(q=self.group.name, period="7d", page=2)
        self.assertEqual(len(first_page.context["page"]), 24)
        self.assertEqual(len(second_page.context["page"]), 1)
        self.assertEqual(second_page.context["page"][0]["sku"], "PAGE-24")
        self.assertEqual(first_page.context["totals"]["receipt"], 50)
        self.assertEqual(second_page.context["totals"], first_page.context["totals"])
        self.assertContains(first_page, "period=7d&amp;page=2")
        day = BEIJING_MIDNIGHT.date().isoformat()
        detail_url = reverse("factory:order_stock_day")
        detail = self.client.get(detail_url, {"date": day, "fragment": "1"})
        self.assertContains(detail, f'href="{detail_url}?date={day}&amp;page=2"')
        next_detail = self.client.get(detail_url, {"date": day, "fragment": "1", "page": 2})
        self.assertEqual(len(next_detail.context["page"]), 1)

    def test_report_is_linked_from_orders_and_restricted_to_factory_accounts(self):
        orders = self.client.get(reverse("factory:orders"))
        self.assertContains(orders, f'href="{self.report_url}"')
        self.assertEqual(self.client.post(self.report_url).status_code, 405)

        customer = Client()
        customer.force_login(self.customer)
        self.assertEqual(customer.get(self.report_url).status_code, 403)
        guest = Client().get(self.report_url)
        self.assertRedirects(guest, f'{reverse("factory_login")}?next={self.report_url}')
