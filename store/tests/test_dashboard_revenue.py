from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.factory import _dashboard_revenue, _revenue_views
from store.models import Order, OrderLine, Product, ProductGroup
from store.report_dates import BEIJING, ReportDateRangeForm


BEIJING_MIDNIGHT = datetime(2026, 12, 8, tzinfo=BEIJING)


@override_settings(TIME_ZONE="UTC")
class DashboardRevenueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.worker = users.create_user("revenue-warehouse")
        cls.customer = users.create_user("revenue-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)

    def setUp(self):
        clock = patch("django.utils.timezone.now", return_value=BEIJING_MIDNIGHT.astimezone(UTC) + timedelta(minutes=15))
        clock.start()
        self.addCleanup(clock.stop)
        self.client.force_login(self.worker)
        self.dashboard_url = reverse("factory:dashboard")

    def order(self, total, *, closed_at=None, status=Order.Status.CLOSED):
        return Order.objects.create(
            customer=self.customer, total=Decimal(total), status=status, closed_at=closed_at, checkout_token=uuid4(),
        )

    def test_uses_completed_order_totals_and_beijing_closure_date(self):
        midnight = BEIJING_MIDNIGHT
        order = self.order("12.35", closed_at=midnight)
        Order.objects.filter(pk=order.pk).update(created_at=midnight - timedelta(days=15))
        group = ProductGroup.objects.create(name="收入测试商品", option_names=["尺寸"])
        for number, price, quantity in ((1, "3.50", 2), (2, "5.35", 1)):
            product = Product.objects.create(
                group=group, name=group.name, sku=f"REV-{number}", asin=f"REV{number:07d}",
                option_values=[str(number)], price=Decimal("100.00"),
            )
            OrderLine.objects.create(order=order, product=product, sku=product.sku, asin=product.asin,
                                     name=product.name, quantity=quantity, unit_price=Decimal(price))
        self.order("7.64", closed_at=midnight + timedelta(minutes=1))
        self.order("3.25", closed_at=midnight - timedelta(microseconds=1))
        for status in (Order.Status.PENDING, Order.Status.DISPATCHED, Order.Status.TRANSIT, Order.Status.CANCELLED):
            self.order("900.00", status=status)

        response = self.client.get(self.dashboard_url)
        self.assertEqual(response.status_code, 200)
        rows = response.context["revenue_rows"]
        self.assertEqual(rows[0], {"date": midnight.date(), "order_count": 2, "amount": Decimal("19.99")})
        self.assertEqual(rows[1], {
            "date": midnight.date() - timedelta(days=1), "order_count": 1, "amount": Decimal("3.25"),
        })
        self.assertEqual(response.context["revenue_total_amount"], Decimal("23.24"))
        self.assertEqual(response.context["revenue_total_orders"], 3)

    def test_revenue_help_and_totals_reflect_final_settled_amount(self):
        order = self.order("112.00", closed_at=BEIJING_MIDNIGHT)
        Order.objects.filter(pk=order.pk).update(total=Decimal("132.00"))
        response = self.client.get(self.dashboard_url)
        self.assertEqual(response.context["revenue_rows"][0]["amount"], Decimal("132.00"))
        self.assertContains(response, "最终货值，计入实重和送达调整，以美元显示")
        self.assertNotContains(response, "货值按下单时")

    def test_ranges_fill_zero_days_and_exclude_orders_outside_local_boundaries(self):
        midnight = BEIJING_MIDNIGHT
        first_week_day = midnight - timedelta(days=6)
        first_month_day = midnight - timedelta(days=29)
        self.order("13.50", closed_at=first_week_day)
        self.order("23.00", closed_at=first_week_day - timedelta(microseconds=1))
        self.order("8.20", closed_at=first_month_day)
        self.order("100.00", closed_at=first_month_day - timedelta(microseconds=1))
        self.order("50.00", closed_at=midnight + timedelta(days=1))

        for requested, period, count, amount in (
            (None, "7d", 7, "13.50"), ("invalid", "7d", 7, "13.50"), ("30d", "30d", 30, "44.70"),
        ):
            with self.subTest(period=requested):
                query = {"revenue_period": requested} if requested else {}
                response = self.client.get(self.dashboard_url, query)
                rows = response.context["revenue_rows"]
                self.assertEqual(response.context["revenue_period"], period)
                self.assertEqual(response.context["revenue_total_amount"], Decimal(amount))
                self.assertEqual([row["date"] for row in rows], [midnight.date() - timedelta(days=i) for i in range(count)])
                self.assertEqual(rows[0], {"date": midnight.date(), "order_count": 0, "amount": Decimal("0.00")})

    def test_empty_30_day_report_uses_one_aggregate_query(self):
        with self.assertNumQueries(1):
            rows = _dashboard_revenue("30d")
        self.assertEqual(len(rows), 30)
        self.assertTrue(all(row["order_count"] == 0 and row["amount"] == Decimal("0.00") for row in rows))

    def test_inline_ranges_share_one_query_and_keep_their_own_order_links_and_totals(self):
        today = BEIJING_MIDNIGHT.date()
        self.order("14.10", closed_at=BEIJING_MIDNIGHT - timedelta(days=6))
        self.order("27.90", closed_at=BEIJING_MIDNIGHT - timedelta(days=7))
        self.order("100.00", closed_at=BEIJING_MIDNIGHT - timedelta(days=30))
        for key in ("7d", "30d"):
            with self.subTest(key=key), self.assertNumQueries(1):
                views = _revenue_views(ReportDateRangeForm({}), key, today - timedelta(days=364))
            self.assertEqual(views[0]["revenue_key"], key)
            reports = {item["revenue_key"]: item for item in views}
            self.assertEqual(len(reports), 2)
            self.assertEqual(reports["7d"]["revenue_rows"], reports["30d"]["revenue_rows"][:7])
            self.assertEqual(reports["7d"]["revenue_total_orders"], 1)
            self.assertEqual(reports["30d"]["revenue_total_orders"], 2)
            self.assertEqual(reports["7d"]["revenue_total_amount"], Decimal("14.10"))
            self.assertEqual(reports["30d"]["revenue_total_amount"], Decimal("42.00"))
            for period, report in reports.items():
                self.assertEqual(len(report["revenue_charts"]), 1)
                self.assertEqual(report["revenue_charts"][0]["total"], report["revenue_total_amount"])
                self.assertIn("period=" + period, report["revenue_orders_url"])
            response = self.client.get(self.dashboard_url, {"revenue_period": key})
            self.assertContains(response, f'<div data-revenue-view="{key}">', count=1)
            alternate = "30d" if key == "7d" else "7d"
            self.assertContains(response, f'<template data-revenue-view="{alternate}">', count=1)

    def test_custom_range_orders_link_and_archive_partition(self):
        midnight = BEIJING_MIDNIGHT
        archived = self.order("11.00", closed_at=midnight - timedelta(days=365))
        recent = self.order("7.50", closed_at=midnight - timedelta(days=364))
        self.order("90.00", closed_at=midnight - timedelta(days=366))
        start = archived.closed_at.date().isoformat()
        end = recent.closed_at.date().isoformat()
        response = self.client.get(self.dashboard_url, {"start_date": start, "end_date": end})
        self.assertTrue(response.context["revenue_is_custom"])
        self.assertEqual([row["amount"] for row in response.context["revenue_rows"]], [Decimal("7.50"), Decimal("11.00")])
        self.assertContains(response, "展开其余日期")
        for key, order in (("revenue_orders_url", recent), ("revenue_archive_url", archived)):
            linked = self.client.get(response.context[key])
            self.assertEqual([item.pk for item in linked.context["page"]], [order.pk])

        bad = self.client.get(self.dashboard_url, {"start_date": start, "end_date": midnight.date().isoformat()})
        self.assertTrue(bad.context["revenue_date_form"].errors)
        self.assertFalse(bad.context["revenue_is_custom"])


    def test_customer_has_no_dashboard_access(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(self.dashboard_url).status_code, 403)

    def test_draft_task_opens_creation_form_and_history(self):
        dashboard = self.client.get(self.dashboard_url)
        tasks = dashboard.text.split('id="dashboard-tasks-title"', 1)[1].split('</section>', 1)[0]
        target = reverse("factory:receipt_drafts")
        self.assertIn(f'data-task="receipt-draft" href="{target}"', tasks)
        self.assertNotContains(dashboard, "data-receipt-photo-form")
        board = self.client.get(target)
        self.assertContains(board, "data-receipt-photo-form")
        self.assertContains(board, 'name="receipt_sheet"')
        self.assertContains(board, 'name="document"')
        self.assertContains(board, 'name="photo"')
        self.assertContains(board, 'id="receipt-records-title"')

    def test_chart_is_chronological_has_zero_days_and_keeps_daily_order_links(self):
        self.order("13.50", closed_at=BEIJING_MIDNIGHT - timedelta(days=6))
        self.order("0.01", closed_at=BEIJING_MIDNIGHT)
        self.order("888.00", status=Order.Status.TRANSIT)
        response = self.client.get(self.dashboard_url)
        chart, = response.context["revenue_charts"]
        self.assertEqual((chart["currency"], chart["total"], chart["order_count"]), ("USD", Decimal("13.51"), 2))
        self.assertEqual([day["amount"] for day in chart["markers"]], [Decimal("13.50"), 0, 0, 0, 0, 0, Decimal("0.01")])
        self.assertEqual([point["date"] for point in chart["markers"]],
                         [row["date"] for row in reversed(response.context["revenue_rows"])])
        self.assertEqual(chart["scale"], [16, 12, 8, 4, 0])
        self.assertContains(response, '<polyline points="0.000,15.625 ')
        self.assertContains(response, 'revenue_period=30d#dashboard-revenue')
        self.assertContains(response, '?status=closed&amp;start_date=2026-12-02&amp;end_date=2026-12-02')

    def test_single_day_usd_totals_keep_cents(self):
        self.order("0.01", closed_at=BEIJING_MIDNIGHT)
        date = BEIJING_MIDNIGHT.date().isoformat()
        response = self.client.get(self.dashboard_url, {"start_date": date, "end_date": date})
        chart, = response.context["revenue_charts"]
        self.assertEqual(chart["scale"][0], Decimal("0.04"))
        self.order("2.50", closed_at=BEIJING_MIDNIGHT)
        response = self.client.get(self.dashboard_url, {"start_date": date, "end_date": date})
        chart, = response.context["revenue_charts"]
        self.assertEqual((chart["currency"], chart["total"], chart["order_count"]), ("USD", Decimal("2.51"), 2))
        self.assertContains(response, "US$2.51")
        # Inactive presets are inert template contents, outside the active report.
        active, templates = response.text.split('<template data-revenue-view=', 1)
        self.assertIn('<div data-revenue-view="custom">', active)
        self.assertEqual(active.count('cx="50%"'), 1)
        self.assertNotIn('<polyline points=', active)
        self.assertIn('<polyline points=', templates)

    def test_empty_year_is_bounded_and_invalid_dates_keep_inputs_open(self):
        end = BEIJING_MIDNIGHT.date()
        response = self.client.get(self.dashboard_url, {"start_date": end - timedelta(days=364), "end_date": end})
        chart, = response.context["revenue_charts"]
        self.assertEqual(len(chart["coordinates"].split()), 365)
        self.assertEqual(len(chart["markers"]), 7)
        self.assertEqual(sum(t["compact"] for t in chart["dates"]), 4)
        self.assertContains(response, "所选期间暂无已完成订单。")
        bad = self.client.get(self.dashboard_url, {"start_date": end - timedelta(days=365), "end_date": end})
        self.assertContains(bad, 'aria-controls="revenue-dates" checked')
        self.assertContains(bad, "查询时间范围最多 365 天。")
