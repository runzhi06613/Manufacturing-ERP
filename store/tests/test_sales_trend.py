import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from store.access import CUSTOMER_GROUP
from store.models import Order, OrderLine, Product, ProductGroup
from store.report_dates import BEIJING
from store.sales_trend import daily_sales
from store.workspace_sessions import workspace_reverse


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ProductSalesTrendTests(TestCase):
    today = date(2026, 12, 7)

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.manager = users.create_superuser("sales-trend-manager")
        cls.buyer = users.create_user("sales-trend-buyer")
        cls.buyer.groups.add(Group.objects.create(name=CUSTOMER_GROUP))
        cls.group = ProductGroup.objects.create(name="面点测试商品", option_names=["规格"])
        cls.first = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="TREND-SKU-1", asin="TREND00001",
            option_values=["家庭装"], price=Decimal("12.00"), stock=7, reserved=2, is_listed=True,
        )
        cls.second = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="TREND-SKU-2", asin="TREND00002",
            option_values=["小份"], price=Decimal("5.00"), stock=2, reserved=3, is_listed=False,
        )
        unrelated = ProductGroup.objects.create(name="其他商品")
        cls.unrelated = Product.objects.create(
            group=unrelated, name=unrelated.name, sku="TREND-OTHER", asin="TREND00003", price=Decimal("10.00"),
        )

    def order(self, product, quantity, *, completed_at=None, status=Order.Status.CLOSED):
        order = Order.objects.create(
            customer=self.buyer, checkout_token=uuid4(), status=status,
            closed_at=completed_at, total=product.price * quantity,
        )
        return OrderLine.objects.create(
            order=order, product=product, name=product.name, sku=product.sku, asin=product.asin,
            quantity=quantity, unit_price=product.price,
        )

    def test_daily_series_uses_completed_lines_and_beijing_midnight(self):
        start = datetime.combine(date(2026, 12, 1), time.min, BEIJING)
        end = datetime.combine(date(2026, 12, 8), time.min, BEIJING)
        self.order(self.first, 4, completed_at=start - timedelta(microseconds=1))
        self.order(self.first, 3, completed_at=start)
        self.order(self.second, 5, completed_at=end - timedelta(microseconds=1))
        self.order(self.first, 90, completed_at=end)
        self.order(self.first, 60, completed_at=start - timedelta(days=7, microseconds=1))
        self.order(self.unrelated, 55, completed_at=start)
        self.order(self.first, 50, status=Order.Status.TRANSIT)
        self.order(self.first, 45, status=Order.Status.CANCELLED)

        report = daily_sales(self.group.pk, days=7, today=self.today)
        self.assertEqual(report["start_date"], "2026-12-01")
        self.assertEqual(report["end_date"], "2026-12-07")
        self.assertEqual(report["time_zone"], "Asia/Shanghai")
        self.assertEqual([row["units"] for row in report["rows"]], [3, 0, 0, 0, 0, 0, 5])
        self.assertEqual(report["total_units"], 8)
        self.assertEqual(report["average_daily_units"], "1.14")
        self.assertEqual(report["previous_total_units"], 4)

        variant = daily_sales(self.group.pk, self.second.pk, days=7, today=self.today)
        self.assertEqual(variant["total_units"], 5)
        self.assertEqual(variant["previous_total_units"], 0)

    def test_product_routes_filter_variant_and_custom_days_safely(self):
        url = reverse("factory:product_group_sales", args=[self.group.pk])
        self.client.force_login(self.manager)
        with patch("store.sales_trend.timezone.localdate", return_value=self.today):
            report = self.client.get(url, {"variant": self.second.pk, "days": 4})
            self.assertContains(report, "销售曲线")
            self.assertContains(report, "所选期间暂无已完成订单。")
            self.assertContains(report, "每日销量明细")
            self.assertContains(report, f'<option value="{self.second.pk}" selected>', html=False)
            self.assertEqual(report.context["available"], 0)
            self.assertEqual(report.context["sales"]["days"], 4)
            self.assertEqual(report.context["sales"]["start_date"], "2026-12-04")

            default = self.client.get(url, {"days": "999999999999999999"})
            self.assertEqual(default.context["available"], 5)
            self.assertEqual(default.context["sales"]["days"], 30)
            self.assertEqual(self.client.get(url, {"variant": self.unrelated.pk}).status_code, 404)

        product_detail = reverse("factory:product_detail", args=[self.first.pk])
        self.assertContains(self.client.get(product_detail), f"{url}?variant={self.first.pk}")
        self.assertContains(self.client.get(reverse("factory:products")), f'href="{url}"')
        customer = Client()
        customer.force_login(self.buyer)
        self.assertEqual(customer.get(url).status_code, 403)

    def test_sales_row_curves_keep_same_sku_sales_together_after_group_asin_change(self):
        start = datetime.combine(self.today - timedelta(days=2), time.min, BEIJING)
        end = datetime.combine(self.today + timedelta(days=1), time.min, BEIJING)
        old_asin = self.first.asin
        self.group.asin = old_asin
        self.group.save(update_fields=["asin"])
        self.order(self.first, 4, completed_at=start - timedelta(microseconds=1))
        self.order(self.first, 3, completed_at=start)
        self.group.asin = "NEWASIN001"
        self.group.save(update_fields=["asin"])
        self.order(self.first, 8, completed_at=end - timedelta(microseconds=1))
        self.order(self.first, 13, completed_at=end)
        self.order(self.first, 50, status=Order.Status.CANCELLED)
        self.order(self.second, 6, completed_at=start)

        self.client.force_login(self.manager)
        with patch("store.factory.timezone.localdate", return_value=self.today):
            ranking = self.client.get(reverse("factory:sales"), {"days": 3, "sort": "asc", "q": self.first.sku})
        self.assertContains(ranking, 'id="sku-sales-0-day"')
        self.assertNotContains(ranking, 'id="sku-sales-1-day"')
        self.assertContains(ranking, 'class="sales-row-trend"', count=1)
        self.assertNotContains(ranking, '<details class="sales-row-trend"')
        self.assertContains(ranking, 'id="sales-row-trend-data"')
        rows = ranking.context["page"].object_list
        self.assertEqual([(row["asin"], row["units"], row["prior"]) for row in rows], [
            (self.group.asin, 11, 4),
        ])

        curves = ranking.context["sales_series"]
        self.assertEqual([[day["units"] for day in curve] for curve in curves], [[3, 0, 8]])
        for row, curve in zip(rows, curves):
            self.assertEqual(curve[-1]["date"], self.today.isoformat())
            self.assertEqual(sum(day["units"] for day in curve), row["units"])

    def test_sales_row_curve_supports_single_day_and_one_year_and_requires_factory_access(self):
        url = reverse("factory:sku_sales_trend")
        params = {"sku": self.first.sku, "asin": self.first.asin, "end": self.today.isoformat()}
        first_day = self.today - timedelta(days=364)
        midnight = datetime.combine(first_day, time.min, BEIJING)
        self.order(self.first, 3, completed_at=midnight - timedelta(microseconds=1))
        self.order(self.first, 7, completed_at=midnight)

        self.client.force_login(self.manager)
        with patch("store.sales_trend.timezone.localdate", return_value=self.today):
            single = self.client.get(url, {**params, "days": 1}).json()
            annual_response = self.client.get(url, {**params, "days": 365})
            self.assertIn("no-store", annual_response["Cache-Control"])
            annual = annual_response.json()
            ranking = self.client.get(reverse("factory:sales"), {"q": self.first.sku, "days": 365})
            for invalid in ({"days": 366}, {"days": 1, "end": "0001-01-02"}, {"end": "2026-12-08"}):
                self.assertEqual(self.client.get(url, {**params, "days": 7, **invalid}).status_code, 400)
        self.assertEqual(single["rows"], [{"date": self.today.isoformat(), "units": 0}])
        self.assertEqual(len(annual["rows"]), 365)
        self.assertEqual(annual["rows"][0], {"date": first_day.isoformat(), "units": 7})
        self.assertEqual(annual["total_units"], 7)
        self.assertEqual(ranking.context["sales_series"], [annual["rows"]])

        customer = Client()
        customer.force_login(self.buyer)
        self.assertEqual(customer.get(url, {**params, "days": 7}).status_code, 403)

    def test_custom_range_applies_to_the_ranking_and_each_curve(self):
        start = datetime.combine(date(2026, 11, 17), time.min, BEIJING)
        end = datetime.combine(date(2026, 11, 20), time.min, BEIJING)
        self.order(self.first, 7, completed_at=start - timedelta(microseconds=1))
        self.order(self.first, 3, completed_at=start)
        self.order(self.first, 5, completed_at=end - timedelta(microseconds=1))
        self.order(self.first, 11, completed_at=end)
        self.order(self.second, 13, completed_at=start)

        self.client.force_login(self.manager)
        custom = {"start_date": "2026-11-17", "end_date": "2026-11-19", "days": 7}
        with patch("django.utils.timezone.localdate", return_value=self.today):
            ranking = self.client.get(reverse("factory:sales"), {
                **custom, "end": "2026-12-03", "q": self.first.sku, "identifier": "sku", "sort": "asc",
            })
            row, = ranking.context["page"].object_list
            sku_series, = ranking.context["sales_series"]
            product = self.client.get(reverse("factory:product_group_sales", args=[self.group.pk]), {
                **custom, "variant": self.first.pk,
            }).context["sales"]
        self.assertEqual((ranking.context["start_date"], ranking.context["end_date"]), ("2026-11-17", "2026-11-19"))
        self.assertEqual((row["units"], row["prior"]), (8, 7))
        self.assertEqual(sku_series, product["rows"])
        self.assertEqual([point["units"] for point in sku_series], [3, 0, 5])

    def test_sku_picker_uses_variant_image_then_group_image(self):
        Product.objects.filter(pk=self.first.pk).update(image="products/variant-one.webp")
        ProductGroup.objects.filter(pk=self.group.pk).update(image="product-groups/main.webp")
        completed_at = datetime.combine(self.today, time.min, BEIJING)
        historical_line = self.order(self.first, 4, completed_at=completed_at)
        OrderLine.objects.filter(pk=historical_line.pk).update(asin="TRENDOLD01")
        self.client.force_login(self.manager)

        with patch("django.utils.timezone.localdate", return_value=self.today):
            report = self.client.get(reverse("factory:sales"))

        options = {sku: (asins, variant, group) for sku, asins, variant, group in report.context["sku_options"]}
        self.assertEqual(options, {
            self.first.sku: ([self.first.asin, "TRENDOLD01"], self.first.pk, self.group.pk),
            self.second.sku: ([self.second.asin], None, self.group.pk),
            self.unrelated.sku: ([self.unrelated.asin], None, None),
        })
        self.assertContains(report, f'data-sku="{self.first.sku}" data-asin="{self.first.asin} TRENDOLD01"')
        variant_url = workspace_reverse("product_image", "factory", args=[self.first.pk])
        group_url = workspace_reverse("product_group_image", "factory", args=[self.group.pk])
        self.assertContains(report, f'src="{variant_url}"')
        self.assertContains(report, f'src="{group_url}"')
        self.assertContains(report, '<span class="sales-sku-thumbnail" aria-hidden="true"></span>', count=1)

    def test_daily_sales_workbook_matches_the_selected_sku_and_beijing_dates(self):
        start = datetime(2026, 11, 17, tzinfo=BEIJING)
        end = datetime(2026, 11, 20, tzinfo=BEIJING)
        self.order(self.first, 20, completed_at=start - timedelta(microseconds=1))
        self.order(self.first, 3, completed_at=start)
        self.order(self.first, 5, completed_at=end - timedelta(microseconds=1))
        self.order(self.first, 40, completed_at=end)
        self.order(self.first, 60, status=Order.Status.CANCELLED)
        self.order(self.second, 9, completed_at=start)

        url = reverse("factory:sales")
        params = {"start_date": "2026-11-17", "end_date": "2026-11-19", "export_sku": self.first.sku}
        self.client.force_login(self.manager)
        with patch("django.utils.timezone.localdate", return_value=self.today):
            report = self.client.get(url, params)
            response = self.client.get(url, {**params, "export": "xlsx"})
        self.assertContains(report, 'name="export_sku"')
        self.assertContains(report, "导出所选日期销量（Excel）")
        self.assertEqual(response.status_code, 200)
        self.assertIn("daily-sales-2026-11-17_2026-11-19.xlsx", response["Content-Disposition"])
        self.assertIn("no-store", response["Cache-Control"])
        book = load_workbook(BytesIO(b"".join(response.streaming_content)))
        rows = list(book.active.values)
        self.assertEqual(rows[0], ("日期", "商品", "商品规格", "SKU", "ASIN", "每日销量"))
        self.assertEqual([(row[0].date(), row[3], row[4], row[5]) for row in rows[1:]], [
            (date(2026, 11, day), self.first.sku, self.first.asin, units)
            for day, units in [(17, 3), (18, 0), (19, 5)]
        ])
        self.assertEqual(book.active["D2"].data_type, "s")
        book.close()

    def test_product_totals_workbook_combines_skus_and_counts_sales_not_dates(self):
        start = datetime(2026, 12, 1, tzinfo=BEIJING)
        end = start + timedelta(days=7)
        self.order(self.first, 30, completed_at=start - timedelta(microseconds=1))
        self.order(self.first, 3, completed_at=start)
        self.order(self.second, 9, completed_at=end - timedelta(microseconds=1))
        self.order(self.second, 16, completed_at=end)
        self.order(self.second, 10, status=Order.Status.TRANSIT)
        self.order(self.second, 99, status=Order.Status.CANCELLED)
        ProductGroup.objects.filter(pk=self.group.pk).update(name="=X & <示例>")
        self.client.force_login(self.manager)
        url = reverse("factory:sales")
        params = {"start_date": "2026-12-01", "end_date": "2026-12-07", "summary": "1", "export": "xlsx"}
        with patch("django.utils.timezone.localdate", return_value=self.today):
            self.assertContains(self.client.get(url), 'name="summary" value="1"')
            report = self.client.get(url, {**params, "page": "2"})
            selected = self.client.post(url, {**params, "export_selection": json.dumps([self.first.sku] * 2)})
            self.assertEqual(self.client.get(url, {**params, "export_sku": "UNKNOWN"}).status_code, 400)
        for response, expected in ((report, [("=X & <示例>", 12), ("其他商品", 0)]),
                                   (selected, [("=X & <示例>", 3)])):
            self.assertIn("sales-summary-2026-12-01_2026-12-07.xlsx", response["Content-Disposition"])
            self.assertIn("no-store", response["Cache-Control"])
            book = load_workbook(BytesIO(b"".join(response.streaming_content)))
            self.addCleanup(book.close)
            self.assertEqual(list(book.active.values), [("商品", "销量"), *expected])
            self.assertEqual(book.active["A2"].data_type, "s")
            self.assertEqual(book.active["B2"].data_type, "n")
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(url, params).status_code, 403)

    def test_daily_sales_workbook_contains_all_checked_skus_in_one_file(self):
        start = datetime(2026, 11, 17, tzinfo=BEIJING)
        self.order(self.first, 3, completed_at=start)
        self.order(self.second, 9, completed_at=start + timedelta(days=1))
        self.order(self.unrelated, 50, completed_at=start)

        url = reverse("factory:sales")
        params = {
            "start_date": "2026-11-17", "end_date": "2026-11-18",
            "export_sku": [self.first.sku, self.second.sku, self.first.sku],
        }
        self.client.force_login(self.manager)
        with patch("django.utils.timezone.localdate", return_value=self.today):
            report = self.client.get(url, params)
            response = self.client.post(url, {**params, "export": "xlsx"})
            comparison = self.client.get(url, {**params, "compare": "1"})
            invalid = self.client.get(url, {**params, "export": "xlsx", "export_sku": [self.first.sku, "UNKNOWN"]})
        for item in (self.first, self.second):
            self.assertContains(report, f'name="export_sku" value="{item.sku}" checked')
        self.assertEqual([(row["sku"], row["total_units"]) for row in comparison.context["comparison_products"]], [
            (self.first.sku, 3), (self.second.sku, 9),
        ])
        self.assertEqual(invalid.status_code, 400)
        self.assertNotIn("Content-Disposition", invalid)
        self.assertEqual(response.status_code, 200)
        book = load_workbook(BytesIO(b"".join(response.streaming_content)))
        self.assertEqual(len(book.worksheets), 1)
        rows = list(book.active.values)[1:]
        self.assertEqual(len(rows), 4)
        self.assertEqual({(row[0].day, row[3], row[5]) for row in rows}, {
            (17, self.first.sku, 3), (18, self.first.sku, 0),
            (17, self.second.sku, 0), (18, self.second.sku, 9),
        })
        book.close()

    def test_daily_sales_workbook_all_skus_ignores_pagination_and_validates_filters(self):
        group = ProductGroup.objects.create(name="额外规格")
        Product.objects.bulk_create(
            Product(group=group, name=group.name, sku=f"EXPORT-{i:03d}", asin=f"EXPORT{i:04d}", option_values=[str(i)], price=1)
            for i in range(25)
        )
        url = reverse("factory:sales")
        self.client.force_login(self.manager)
        with patch("django.utils.timezone.localdate", return_value=self.today):
            response = self.client.get(url, {"days": 1, "page": 2, "export": "xlsx"})
            for filters in ({"start_date": "2026-12-01"}, {"export_sku": "UNKNOWN"}, {"days": 366},
                            {"q": self.first.sku, "export_sku": self.second.sku}):
                invalid = self.client.get(url, {"export": "xlsx", **filters})
                self.assertEqual(invalid.status_code, 400)
                self.assertNotIn("Content-Disposition", invalid)
        self.assertEqual(response.status_code, 200)
        book = load_workbook(BytesIO(b"".join(response.streaming_content)))
        rows = list(book.active.values)[1:]
        self.assertEqual(len(rows), Product.objects.count())
        self.assertTrue({self.first.sku, "EXPORT-000", "EXPORT-024"}.issubset({row[3] for row in rows}))
        self.assertTrue(all(row[5] == 0 for row in rows))
        book.close()
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(url, {"export": "xlsx"}).status_code, 403)

    def test_sales_picker_pages_preserve_selection_and_match_full_filtered_set(self):
        group = ProductGroup.objects.create(name="样品", asin="SF00000001", option_names=["规格"])
        Product.objects.bulk_create(
            Product(group=group, name=group.name, sku=f"SALES-{i:03d}", option_values=[str(i)], price=1)
            for i in range(52)
        )
        self.client.force_login(self.manager)
        url = reverse("factory:sales")
        report = self.client.get(url, {"q": "SALES-", "export_sku": "SALES-050"})
        self.assertEqual(report.context["picker_pages"], 3)
        self.assertEqual(report.context["picker_selected"], ["SALES-050"])
        self.assertContains(report, '<label data-sku="', count=24)
        self.assertContains(report, "data-download-status")
        params = {"q": "SALES-", "picker": "1"}
        page = self.client.post(url, {**params, "picker_page": 3}).json()
        self.assertEqual(page["count"], 52)
        self.assertEqual([r["sku"] for r in page["options"]], [f"SALES-{i:03d}" for i in range(48, 52)])
        batch = self.client.post(url, {
            **params, "picker_mode": "batch", "picker_query": "sf00000001，UNKNOWN\nSALES-001 TREND-SKU-1",
        }).json()
        self.assertEqual(len(batch["options"]), 24)
        self.assertEqual(len(batch["batch_matches"]), 52)
        self.assertEqual(batch["missing"], ["UNKNOWN", self.first.sku])
        for bad in ({"picker_page": 0}, {"picker_mode": "invalid"}, {"days": 366}):
            self.assertEqual(self.client.post(url, {**params, **bad}).status_code, 400)
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.post(url, params).status_code, 403)

    def test_daily_sales_post_selection_split_sheets_safe_text_and_dates(self):
        self.client.force_login(self.manager)
        url = reverse("factory:sales")
        ProductGroup.objects.filter(pk=self.group.pk).update(name="=1+2 & <样品>")
        self.order(self.first, 3, completed_at=datetime(2026, 12, 7, tzinfo=BEIJING))
        params = {"start_date": "2026-12-05", "end_date": "2026-12-07", "export": "xlsx"}
        with patch("store.sales_export._XLSX_DATA_ROWS", 2):
            response = self.client.post(url, {**params, "export_selection": json.dumps([self.first.sku] * 1500)})
        self.assertEqual(response.status_code, 200)
        book = load_workbook(BytesIO(b"".join(response.streaming_content)))
        self.addCleanup(book.close)
        self.assertEqual(len(book.worksheets), 2)
        self.assertEqual([ws.freeze_panes for ws in book], ["A2", "A2"])
        rows = [row for ws in book for row in list(ws.values)[1:]]
        self.assertEqual([r[0].date() for r in rows], [date(2026, 12, d) for d in (5, 6, 7)])
        self.assertEqual([r[5] for r in rows], [0, 0, 3])
        self.assertEqual({r[3] for r in rows}, {self.first.sku})
        self.assertEqual(book.active["B2"].data_type, "s")
        self.assertEqual(book.active["B2"].value, "=1+2 & <样品>")
        for invalid in ("bad", "null", "[1]", '["UNKNOWN"]', '["\\ud800"]', '[""]', '["TREND-SKU-1", null]'):
            bad = self.client.post(url, {**params, "export_selection": invalid})
            self.assertEqual(bad.status_code, 400)
            self.assertNotIn("Content-Disposition", bad)

    def test_date_ranges_are_bounded_and_recent_presets_clear_custom_dates(self):
        self.client.force_login(self.manager)
        ranking_url = reverse("factory:sales")
        product_url = reverse("factory:product_group_sales", args=[self.group.pk])
        with patch("django.utils.timezone.localdate", return_value=self.today):
            too_long = {"start_date": "2025-12-07", "end_date": "2026-12-07"}
            for url in (ranking_url, product_url):
                invalid = self.client.get(url, too_long)
                self.assertTrue(invalid.context["date_form"].errors)
                self.assertNotContains(invalid, 'data-sales-plot')

            annual = {"start_date": "2025-12-08", "end_date": "2026-12-07"}
            self.assertEqual(self.client.get(ranking_url, annual).context["days"], 365)
            self.assertEqual(len(self.client.get(product_url, annual).context["sales"]["rows"]), 365)

            ranking = self.client.get(ranking_url, {**annual, "end": "2026-01-01", "preset_days": 7, "sort": "asc", "q": "TREND-"})
            self.assertEqual((ranking.context["days"], ranking.context["start_date"], ranking.context["end_date"]),
                             (7, "2026-12-01", "2026-12-07"))
            self.assertEqual((ranking.context["sort"], ranking.context["q"]), ("asc", "TREND-"))
            product = self.client.get(product_url, {**annual, "days": 14, "variant": self.first.pk, "use_days": 1})
            self.assertEqual(product.context["sales"]["start_date"], "2026-11-24")
            self.assertEqual(product.context["variant"], self.first)
