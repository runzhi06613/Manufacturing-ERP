import csv
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from io import BytesIO, StringIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone as django_timezone
from django.utils.translation import override
from openpyxl import load_workbook

from ..access import CUSTOMER_GROUP
from ..models import Order, OrderEvent, OrderLine, Product, ProductGroup
from ..order_exports import export_orders
from ..report_dates import BEIJING


class OrderExportFormatTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = get_user_model().objects.create_user(username="@buyer")
        cls.other = get_user_model().objects.create_user(username="other")
        group = ProductGroup.objects.create(name="新版商品名称")
        product = Product.objects.create(group=group, name=group.name, sku="NEW-SKU", asin="EXPORT0001", price="30.00")
        cls.order = Order.objects.create(
            customer=cls.buyer, status=Order.Status.CANCELLED, total="34.80", checkout_token=uuid4(),
        )
        Order.objects.filter(pk=cls.order.pk).update(created_at=datetime(2026, 12, 1, 16, 30, tzinfo=timezone.utc))
        event = OrderEvent.objects.create(order=cls.order, actor=cls.buyer, kind=OrderEvent.Kind.CANCELLED)
        OrderEvent.objects.filter(pk=event.pk).update(created_at=datetime(2026, 12, 2, 1, 30, tzinfo=timezone.utc))
        OrderLine.objects.create(
            order=cls.order, product=product, sku="0007", asin=product.asin, name="=历史名称",
            variant_label="10 个装", quantity=2, unit_price="17.40",
        )
        Order.objects.create(customer=cls.other, total="8.00", checkout_token=uuid4())

    @override("zh-hans")
    def test_factory_detail_csv_escapes_text_and_uses_historical_values(self):
        response = export_orders(
            RequestFactory().get("/orders"), Order.objects.filter(customer=self.buyer),
            format_name="csv", detail=True, factory=True,
        )
        text = b"".join(response.streaming_content).decode("utf-8")
        self.assertTrue(text.startswith("\ufeff"))
        header, row = list(csv.reader(StringIO(text.removeprefix("\ufeff"))))
        self.assertEqual(header[1], "客户账号")
        self.assertEqual(row, [
            self.order.number, "'@buyer", "2026-12-02 00:30:00", "已取消", "", "2026-12-02 09:30:00",
            "'=历史名称", "10 个装", "0007", "EXPORT0001", "2", "17.40", "34.80", "",
        ])
        self.assertIn("no-store", response["Cache-Control"])

    @override("zh-hans")
    def test_customer_xlsx_preserves_text_cells_and_numeric_amounts(self):
        request = RequestFactory().get("/orders")
        orders = Order.objects.filter(customer=self.buyer)
        response = export_orders(request, orders, format_name="xlsx", detail=True, factory=False)
        with response.file_to_stream as source:
            workbook = load_workbook(source)
            sheet = workbook.active
            self.assertEqual(sheet.max_row, 2)
            self.assertEqual(sheet["B1"].value, "下单时间（北京时间）")
            self.assertEqual(sheet["F2"].value, "=历史名称")
            self.assertEqual(sheet["F2"].data_type, "s")
            self.assertNotIn("SKU", next(sheet.values))
            self.assertNotIn("ASIN", next(sheet.values))
            self.assertEqual(sheet["G2"].value, "10 个装")
            self.assertEqual(sheet["H2"].value, 2)
            self.assertEqual(sheet["I2"].value, 17.4)
            self.assertEqual(sheet["J2"].value, 34.8)
            self.assertEqual(sheet["J2"].number_format, "#,##0.00")
            self.assertEqual(sheet.title, "订单明细")
            self.assertEqual(sheet["B2"].value, datetime(2026, 12, 2, 0, 30))
            self.assertEqual(sheet["B2"].data_type, "d")
            self.assertEqual(sheet["E2"].value, datetime(2026, 12, 2, 9, 30))

        summary = export_orders(request, orders, format_name="xlsx", detail=False, factory=False)
        with summary.file_to_stream as source:
            workbook = load_workbook(source)
            sheet = workbook.active
            total = sheet["G2"].value
            self.assertEqual(sheet["F2"].value, 2)
            self.assertEqual(Decimal(str(total)), Decimal("34.80"))


class CustomerOrderExportFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        buyer_model = get_user_model()
        cls.buyer = buyer_model.objects.create_user(username="export-buyer")
        cls.other = buyer_model.objects.create_user(username="export-other")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer, cls.other)
        group = ProductGroup.objects.create(name="测试商品", option_names=["包装"])
        cls.first = Product.objects.create(
            group=group, name=group.name, option_values=["单个"], sku="CURRENT-SKU", asin="EXPORT0002", price="10.00",
        )
        cls.second = Product.objects.create(
            group=group, name=group.name, option_values=["双个"], sku="SECOND-SKU", asin="EXPORT0003", price="10.00",
        )
        cls.day = django_timezone.localdate(timezone=BEIJING) - timedelta(days=1)
        midnight = datetime.combine(cls.day, time.min, BEIJING)
        cls.in_range = cls.make_order(cls.buyer, midnight, [(cls.first, "0007", "20.00"), (cls.second, "PACK-2", "30.00")])
        cls.next_day = cls.make_order(cls.buyer, midnight + timedelta(days=1), [(cls.first, "0007", "60.00")])
        cls.other_order = cls.make_order(cls.other, midnight, [(cls.first, "0007", "80.00"), (cls.second, "PRIVATE-SKU", "90.00")])

    @classmethod
    def make_order(cls, buyer, placed_at, items):
        order = Order.objects.create(customer=buyer, total=sum(Decimal(price) for _, _, price in items), checkout_token=uuid4())
        Order.objects.filter(pk=order.pk).update(created_at=placed_at)
        for product, sku, price in items:
            OrderLine.objects.create(
                order=order, product=product, sku=sku, asin=product.asin, name=product.name,
                variant_label=product.variant_label, quantity=1, unit_price=price,
            )
        return order

    def setUp(self):
        self.enterContext(override("zh-hans"))
        self.client.force_login(self.buyer)
        self.url = reverse("shop:orders")

    def test_date_product_filters_combine_across_formats_without_cross_account_data(self):
        day = self.day.isoformat()
        filters = {"start_date": day, "end_date": day, "product": self.first.pk, "customer_id": self.other.pk}
        summary = self.client.get(self.url, {**filters, "export": "xlsx"})
        self.assertEqual(summary.status_code, 200)
        with BytesIO(b"".join(summary.streaming_content)) as source:
            workbook = load_workbook(source)
            self.assertEqual(list(workbook.active.values)[1:], [
                (self.in_range.number, datetime.combine(self.day, time.min), "待出库", None, None, 2, 50, None),
            ])
        detail = self.client.get(self.url, {**filters, "export": "csv", "detail": "lines"})
        rows = list(csv.reader(StringIO(b"".join(detail.streaming_content).decode("utf-8-sig"))))
        self.assertEqual([(row[0], row[6], row[-2]) for row in rows[1:]], [(self.in_range.number, "包装: 单个", "20.00")])
        for code in ("SKU", "ASIN", "0007", "EXPORT0002"):
            self.assertFalse(any(code in row for row in rows))
        print_page = self.client.get(self.url, {**filters, "export": "print", "detail": "lines"})
        self.assertContains(print_page, self.in_range.number)
        self.assertContains(print_page, "包装: 单个")
        for hidden in ("0007", "PACK-2", "EXPORT0002", "包装: 双个"):
            self.assertNotContains(print_page, hidden)
        self.assertNotContains(print_page, self.other_order.number)

    def test_each_filter_works_independently_and_invalid_filter_keeps_form_open(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'name="product"')
        self.assertContains(page, f'<option value="{self.first.pk}">测试商品 · 包装: 单个</option>', html=True)
        self.assertNotContains(page, 'value="0007"')
        self.assertNotContains(page, "PRIVATE-SKU")
        with_date = self.client.get(self.url, {"start_date": self.day, "end_date": self.day, "export": "print", "detail": "lines"})
        self.assertContains(with_date, "包装: 双个")
        self.assertNotContains(with_date, "PACK-2")
        self.assertNotContains(with_date, self.next_day.number)
        with_sku = self.client.get(self.url, {"sku": "0007", "export": "print", "detail": "lines"})
        self.assertContains(with_sku, self.next_day.number)
        self.assertContains(with_sku, "包装: 单个")
        self.assertNotContains(with_sku, "包装: 双个")
        self.assertNotContains(with_sku, "PACK-2")
        self.assertNotContains(with_sku, "0007")
        for filters in ({"start_date": self.day}, {"sku": "PRIVATE-SKU"}, {"product": self.second.pk + 1000},
                        {"start_date": self.day - timedelta(days=365), "end_date": self.day}):
            with self.subTest(filters=filters):
                invalid = self.client.get(self.url, {**filters, "export": "csv", "detail": "lines"})
                self.assertContains(invalid, 'class="panel order-export" open', status_code=400)
                self.assertTrue(invalid.context["customer_order_export_form"].errors)
                self.assertNotIn("Content-Disposition", invalid)
