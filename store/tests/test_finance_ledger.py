import csv
from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from store.access import CUSTOMER_GROUP, FINANCE_GROUP
from store.models import Currency, InventoryCategory, Order, OrderLine, Product, ProductGroup
from store.report_dates import BEIJING


class FinanceLedgerTests(TestCase):
    password = "Synthetic-ledger-password-37"

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.reader = users.create_user("test-ledger-reader", password=cls.password)
        cls.customer = users.create_user("test-ledger-buyer", password=cls.password)
        Group.objects.create(name=FINANCE_GROUP).user_set.add(cls.reader)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)

        cls.day = timezone.localdate(timezone=BEIJING) - timedelta(days=40)
        cls.start = datetime.combine(cls.day, time.min, BEIJING)
        cls.end = cls.start + timedelta(days=1)
        cls.matching = [
            cls.order(cls.start + timedelta(minutes=i), Currency.USD) for i in range(21)
        ]
        cls.last = cls.order(cls.end - timedelta(seconds=1), Currency.USD)
        cls.excluded = [
            cls.order(cls.start - timedelta(seconds=1), Currency.USD),
            cls.order(cls.end, Currency.USD),
            cls.order(None, Currency.USD, status=Order.Status.PENDING),
            cls.order(None, Currency.USD, status=Order.Status.TRANSIT),
        ]
        category = InventoryCategory.objects.create(name="速冻点心")
        group = ProductGroup.objects.create(name="现有商品", category=category)
        product = Product.objects.create(group=group, name=group.name, sku="LEDGER-3", asin="LEDGER0003", price=99)
        OrderLine.objects.create(order=cls.last, product=product, name="=历史商品", sku="LEDGER-OLD",
                                 asin="LEDGER0003", quantity=2, unit_price=Decimal("8.50"), variant_label="两袋")

    @classmethod
    def order(cls, when, currency, *, status=Order.Status.CLOSED):
        return Order.objects.create(customer=cls.customer, total=Decimal("17.00"), currency=currency,
                                    checkout_token=uuid4(), status=status, closed_at=when)

    def setUp(self):
        self.url = reverse("finance:ledger")
        self.filters = {"start_date": self.day.isoformat(), "end_date": self.day.isoformat(), "currency": "USD"}
        self.assertRedirects(self.client.post(reverse("finance_login"), {
            "username": self.reader.username, "password": self.password,
        }), reverse("finance:dashboard"))

    def test_workbench_lists_older_bills_and_detail_returns_to_filtered_ledger(self):
        self.assertNotContains(self.client.get(self.url), self.last.number)
        response = self.client.get(self.url, self.filters)
        self.assertEqual(response.context["flow_page"].paginator.count, 22)
        self.assertEqual(list(response.context["flow_totals"]), [{"currency": "USD", "amount": Decimal("374.00")}])
        self.assertContains(response, self.last.number)
        self.assertContains(response, "导出流水")
        self.assertContains(response, "US$374.00")
        self.assertNotContains(response, "全部币种")
        detail_url = reverse("finance:order_detail", args=[self.last.pk])
        detail = self.client.get(detail_url, {**self.filters, "origin": "ledger"})
        self.assertContains(detail, "速冻点心")
        self.assertContains(detail, "返回流水工作台")
        self.assertEqual(detail.context["back_url"], reverse("finance:ledger", query=self.filters, fragment="flow"))

    def test_excel_summary_exports_all_filtered_pages_with_numeric_amounts(self):
        response = self.client.get(self.url, {**self.filters, "flow_page": 2, "export": "xlsx"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("no-store", response["Cache-Control"])
        with BytesIO(b"".join(response.streaming_content)) as data:
            workbook = load_workbook(data, read_only=True, data_only=True)
            rows = list(workbook.active.values)
            workbook.close()
        self.assertEqual(rows[0], ("订单号", "客户账号", "结单时间（北京时间）", "币种", "订单货值 (USD)"))
        self.assertEqual({row[0] for row in rows[1:]}, {order.number for order in (*self.matching, self.last)})
        self.assertEqual(rows[1], (self.last.number, self.customer.username, datetime.combine(self.day, time(23, 59, 59)), "USD", 17))

    def test_csv_lines_keep_categories_and_escape_formula_text(self):
        response = self.client.get(self.url, {**self.filters, "export": "csv", "detail": "lines"})
        body = b"".join(response.streaming_content).decode("utf-8-sig")
        header, row = list(csv.reader(StringIO(body)))
        fields = dict(zip(header, row))
        self.assertEqual(fields["订单号"], self.last.number)
        self.assertEqual(fields["商品"], "'=历史商品")
        self.assertEqual(fields["当前库存分类"], "速冻点心")
        self.assertEqual(fields["SKU"], "LEDGER-OLD")
        self.assertEqual(fields["小计 (USD)"], "17.00")

    def test_invalid_filters_and_unauthorized_sessions_cannot_download(self):
        invalid_filters = (
            {"start_date": self.day.isoformat()},
            {"start_date": (self.day - timedelta(days=365)).isoformat(), "end_date": self.day.isoformat()},
            {"currency": "other"}, {"currency": "CNY"}, {"period": "all"},
        )
        for filters in invalid_filters:
            response = self.client.get(self.url, {**filters, "export": "xlsx"})
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("Content-Disposition", response)
        self.assertEqual(self.client.get(self.url, {"export": "other"}).status_code, 404)
        customer = Client()
        customer.force_login(self.customer)
        self.assertEqual(customer.get(self.url, {"export": "xlsx"}).status_code, 302)
        self.assertEqual(self.client.post(self.url).status_code, 405)
