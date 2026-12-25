from datetime import datetime, timedelta
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import IncomingStock, Order, Product, ProductGroup, StockMovement
from store.report_dates import BEIJING


_MIDNIGHT = datetime(2026, 12, 8, tzinfo=BEIJING)


@override_settings(TIME_ZONE="UTC", LANGUAGE_CODE="zh-hans")
class StockExportFormatTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.operator = users.create_user("stock-warehouse")
        cls.customer = users.create_user("stock-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.operator)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        group = ProductGroup.objects.create(name="测试商品", option_names=["包装"])
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="0007", asin="REPORT0001", option_values=["小包装"], price=0,
        )
        cls.other = Product.objects.create(
            group=group, name=group.name, sku="0010", asin="REPORT0002", option_values=["大包装"], price=0,
        )

    def setUp(self):
        clock = patch("django.utils.timezone.now", return_value=_MIDNIGHT + timedelta(hours=1))
        clock.start()
        self.addCleanup(clock.stop)
        self.report_url = reverse("factory:order_stock_report")
        self.export_url = reverse("factory:order_stock_export")
        self.client.force_login(self.operator)

    def movement_at(self, time, kind, quantity, **values):
        fields = {"product": self.product, "balance_after": 120, **values}
        movement = StockMovement.objects.create(
            actor=self.operator, kind=kind, quantity_delta=quantity, **fields,
        )
        StockMovement.objects.filter(pk=movement.pk).update(created_at=time)

    def sheet_for(self, url, export_kind, dates, **filters):
        response = self.client.get(url, filters)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.assertEqual(response["Content-Disposition"], f'attachment; filename="stock-{export_kind}-{dates}.xlsx"')
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])
        workbook = load_workbook(BytesIO(b"".join(response.streaming_content)))
        self.addCleanup(workbook.close)
        return workbook.active

    def test_daily_export_uses_applied_custom_dates_and_sku_filter(self):
        kind = StockMovement.Kind
        first_day = _MIDNIGHT - timedelta(days=2)
        self.movement_at(first_day, kind.RECEIPT, 20)
        self.movement_at(first_day - timedelta(microseconds=1), kind.RECEIPT, 47)
        self.movement_at(_MIDNIGHT, kind.RECEIPT, 12)
        self.movement_at(_MIDNIGHT, kind.SHIPMENT, -7)
        self.movement_at(_MIDNIGHT, kind.ISSUE, -4)
        self.movement_at(_MIDNIGHT, kind.COUNT, 5)
        self.movement_at(_MIDNIGHT, kind.RECEIPT, 99, product=self.other)
        self.movement_at(_MIDNIGHT + timedelta(days=1), kind.RECEIPT, 51)

        report = self.client.get(self.report_url, {
            "start_date": first_day.date(), "end_date": _MIDNIGHT.date(), "q": self.product.sku, "page": 2,
        })
        sheet = self.sheet_for(report.context["stock_daily_export_url"], "daily", "2026-12-06_2026-12-08")
        self.assertEqual(list(sheet.values), [
            ("日期", "发货数量", "入库数量"),
            (datetime(2026, 12, 8), 7, 12),
            (datetime(2026, 12, 7), 0, 0),
            (datetime(2026, 12, 6), 0, 20),
        ])
        self.assertEqual(sheet["A2"].number_format, "yyyy-mm-dd")

    def test_details_include_every_record_and_preserve_values_and_associations(self):
        kind = StockMovement.Kind
        earlier = _MIDNIGHT - timedelta(microseconds=1)
        order = Order.objects.create(customer=self.customer, status=Order.Status.TRANSIT, total=0, checkout_token=uuid4())
        incoming = IncomingStock.objects.create(
            product=self.product, quantity=5, expected_at=_MIDNIGHT, received_at=_MIDNIGHT,
            created_by=self.operator, received_by=self.operator,
        )
        for minute in range(25):
            self.movement_at(_MIDNIGHT + timedelta(minutes=minute), kind.RECEIPT, 1)
        self.movement_at(earlier, kind.RECEIPT, 5, incoming_stock=incoming)
        self.movement_at(_MIDNIGHT + timedelta(minutes=30), kind.SHIPMENT, -4, order=order, note="=1+1")
        self.movement_at(_MIDNIGHT, kind.ISSUE, -2)
        self.movement_at(_MIDNIGHT, kind.RECEIPT, 99, product=self.other)

        report = self.client.get(self.report_url, {"preset": "7d", "q": self.product.sku})
        sheet = self.sheet_for(report.context["stock_detail_export_url"], "details", "2026-12-02_2026-12-08")
        self.assertEqual(sheet.max_row, 28)
        self.assertEqual(sheet.freeze_panes, "A2")
        self.assertEqual(list(sheet.values)[1], (
            datetime(2026, 12, 8, 0, 30), "测试商品", "包装: 小包装", "0007", "REPORT0001", "订单出库",
            -4, 120, self.operator.username, order.number, None, "=1+1",
        ))
        self.assertEqual(sheet["D2"].data_type, "s")
        self.assertEqual(sheet["L2"].data_type, "s")
        self.assertEqual(sheet["A28"].value, datetime(2026, 12, 7, 23, 59, 59))
        self.assertEqual(sheet["K28"].value, incoming.pk)

    def test_export_pins_preset_and_accepts_up_to_365_days(self):
        report = self.client.get(self.report_url, {"preset": "30d"})
        monthly = self.sheet_for(report.context["stock_daily_export_url"], "daily", "2026-11-09_2026-12-08")
        self.assertEqual(monthly.max_row, 31)
        start = _MIDNIGHT.date() - timedelta(days=364)
        yearly = self.sheet_for(
            self.export_url, "daily", f"{start}_{_MIDNIGHT.date()}",
            kind="daily", start_date=start, end_date=_MIDNIGHT.date(),
        )
        self.assertEqual(yearly.max_row, 366)

    def test_export_rejects_invalid_ranges_and_other_workspaces(self):
        today = _MIDNIGHT.date()
        for filters in (
            {},
            {"kind": "daily", "start_date": today},
            {"kind": "daily", "start_date": today + timedelta(days=1), "end_date": today},
            {"kind": "daily", "start_date": today, "end_date": today + timedelta(days=1)},
            {"kind": "daily", "start_date": today - timedelta(days=365), "end_date": today},
            {"kind": "ledger", "start_date": today, "end_date": today},
        ):
            with self.subTest(filters=filters):
                self.assertEqual(self.client.get(self.export_url, filters).status_code, 404)

        invalid = self.client.get(self.report_url, {"start_date": today})
        self.assertTrue(invalid.context["date_form"].errors)
        self.assertNotIn("stock_daily_export_url", invalid.context)
        self.assertNotIn("stock_detail_export_url", invalid.context)

        filters = {"kind": "details", "start_date": today, "end_date": today}
        self.assertEqual(self.client.post(self.export_url, filters).status_code, 405)
        customer = Client()
        customer.force_login(self.customer)
        self.assertEqual(customer.get(self.export_url, filters).status_code, 403)
        self.assertEqual(Client().get(self.export_url, filters).status_code, 302)
