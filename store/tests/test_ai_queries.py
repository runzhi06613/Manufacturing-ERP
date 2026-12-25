import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.ai_queries import run_tool, tool_specs
from store.models import CartItem, IncomingStock, InventoryCategory, Order, OrderEvent, OrderLine, Product, ProductGroup, StockMovement
from store.report_dates import BEIJING
from store.services import receive_incoming_stock


class AIQueryTests(TestCase):
    today = date(2026, 12, 7)

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("ai-factory-admin")
        cls.warehouse = users.create_user("private-warehouse-user")
        cls.buyer = users.create_user("private-buyer")
        cls.other = users.create_user("private-other-buyer")
        Group.objects.get_or_create(name=WAREHOUSE_GROUP)[0].user_set.add(cls.warehouse)
        Group.objects.get_or_create(name=CUSTOMER_GROUP)[0].user_set.add(cls.buyer, cls.other)
        category = InventoryCategory.objects.create(name="面点")
        group = ProductGroup.objects.create(name="包子", option_names=["包装"], category=category)
        cls.bun = Product.objects.create(group=group, name=group.name, sku="BAO-1", asin="BAO0000001",
                                         option_values=["1个"], price=99, stock=10, reserved=7, is_listed=True)
        cls.bun2 = Product.objects.create(group=group, name=group.name, sku="BAO-2", asin="BAO0000002",
                                          option_values=["2个"], price=99, stock=2)
        other_group = ProductGroup.objects.create(name="饺子")
        cls.dumpling = Product.objects.create(group=other_group, name=other_group.name, sku="JIAO-1",
                                              asin="JIAO000001", price=2, stock=5, is_listed=True)

    @classmethod
    def order(cls, buyer, status, lines, *, placed_days_ago=0, completed_days_ago=None):
        today = datetime.combine(cls.today, datetime.min.time(), BEIJING)
        closed_at = None if completed_days_ago is None else today - timedelta(days=completed_days_ago)
        order = Order.objects.create(customer=buyer, status=status, checkout_token=uuid4(),
                                     closed_at=closed_at, total=sum(qty * price for _, qty, price in lines))
        Order.objects.filter(pk=order.pk).update(created_at=today - timedelta(days=placed_days_ago))
        for product, quantity, price in lines:
            OrderLine.objects.create(order=order, product=product, name=product.name, sku=product.sku,
                                     asin=product.asin, variant_label=product.variant_label,
                                     quantity=quantity, unit_price=Decimal(str(price)))
        return order

    def setUp(self):
        clock = patch("store.ai_queries.timezone.localdate", return_value=self.today)
        clock.start()
        self.addCleanup(clock.stop)

    def run_query(self, user, name, **args):
        data, sources = run_tool(user, name, args)
        json.dumps((data, sources), ensure_ascii=False)
        for source in sources:
            self.assertTrue(source["url"].startswith("/"))
            self.assertFalse(source["url"].startswith("//"))
        return data, sources

    def test_tools_are_role_bound_and_arguments_are_validated(self):
        self.assertEqual(tool_specs(AnonymousUser()), [])
        factory_names = {spec["function"]["name"] for spec in tool_specs(self.warehouse)}
        self.assertEqual(factory_names, {"sales_ranking", "inventory_lookup", "stock_movements", "order_history",
                                         "incoming_shipments", "product_sales_curve", "erp_page", "product_search"})
        buyer_names = {spec["function"]["name"] for spec in tool_specs(self.buyer)}
        self.assertEqual(buyer_names, {"catalog_lookup", "cart_status", "order_history", "purchase_totals", "erp_page",
                                       "product_search"})
        with self.assertRaises(PermissionDenied):
            run_tool(self.buyer, "sales_ranking", {})
        for name in ("incoming_shipments", "product_sales_curve"):
            with self.subTest(name=name), self.assertRaises(PermissionDenied):
                run_tool(self.buyer, name, {})
        with self.assertRaises(PermissionDenied):
            run_tool(self.warehouse, "cart_status", {})
        with self.assertRaises(PermissionDenied):
            run_tool(AnonymousUser(), "order_history", {})
        for args in ({"user_id": self.other.pk}, {"days": True}, {"days": 366}, {"days": 3, "period": "30d"},
                     {"start_date": "2026-12-07"}, {"start_date": "2026-12-07", "end_date": "2026-12-06"}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                run_tool(self.admin, "sales_ranking", args)

    def test_navigation_matches_the_current_workspace_and_admin_access(self):
        for user, key, route in (
            (self.warehouse, "feedback", "factory:feedback_internal"),
            (self.admin, "feedback", "factory:feedback"),
            (self.admin, "feedback_internal", "factory:feedback_internal"),
            (self.buyer, "feedback", "shop:feedback"),
            (self.warehouse, "orders", "factory:orders"),
            (self.buyer, "orders", "shop:orders"),
            (self.buyer, "cart", "shop:cart"),
            (self.admin, "customer_new", "factory:customer_new"),
        ):
            with self.subTest(key=key, route=route):
                _, links = self.run_query(user, "erp_page", destination=key)
                self.assertEqual([link["url"] for link in links], [reverse(route)])

    def test_navigation_accepts_only_authorized_destination_keys(self):
        for user, allowed, restricted in (
            (self.buyer, {"feedback", "cart", "orders"}, {"sales", "inventory", "customers"}),
            (self.warehouse, {"feedback", "sales", "orders"}, {"cart", "categories", "customers", "customer_new"}),
            (self.admin, {"sales", "categories", "customers", "customer_new"}, {"cart"}),
        ):
            with self.subTest(user=user):
                spec = next(tool["function"] for tool in tool_specs(user) if tool["function"]["name"] == "erp_page")
                keys = set(spec["parameters"]["properties"]["destination"]["enum"])
                self.assertTrue(allowed <= keys)
                self.assertFalse(restricted & keys)
                for key in restricted:
                    with self.subTest(key=key), self.assertRaises((ValueError, PermissionDenied)):
                        run_tool(user, "erp_page", {"destination": key})

        for args in ({}, {"destination": "https://untrusted.example/"}, {"destination": "//untrusted.example/"},
                     {"destination": "/factory/orders/"}, {"destination": "feedback", "url": "https://untrusted.example/"}):
            with self.subTest(args=args), self.assertRaises((ValueError, PermissionDenied)):
                run_tool(self.buyer, "erp_page", args)

    def test_sales_uses_historical_money_and_completion_date_and_can_group_variants(self):
        self.order(self.buyer, Order.Status.CLOSED, [(self.bun, 8, 2), (self.bun2, 5, 3)],
                   placed_days_ago=25, completed_days_ago=0)
        self.order(self.other, Order.Status.CLOSED, [(self.dumpling, 4, 20)], completed_days_ago=2)
        self.order(self.other, Order.Status.CLOSED, [(self.bun, 6, 5)], placed_days_ago=12, completed_days_ago=8)
        self.order(self.other, Order.Status.CLOSED, [(self.dumpling, 9, 20)], placed_days_ago=12, completed_days_ago=8)
        self.order(self.other, Order.Status.CANCELLED, [(self.bun, 50, 1)])
        self.order(self.other, Order.Status.PENDING, [(self.bun, 50, 1)])
        report, sources = self.run_query(self.warehouse, "sales_ranking")
        self.assertEqual(report["window"], {"start_date": "2026-12-01", "end_date": "2026-12-07", "time_zone": BEIJING.key})
        self.assertEqual(report["totals"], {"units": 17, "amount_usd": "111.00"})
        self.assertEqual([(row["sku"], row["units"]) for row in report["rows"]], [("BAO-1", 8), ("BAO-2", 5), ("JIAO-1", 4)])
        self.assertEqual(report["rows"][0]["previous_units"], 6)
        self.assertIn("days=7", sources[0]["url"])
        report, _ = self.run_query(self.admin, "sales_ranking", group_by="product", metric="amount", limit=1)
        self.assertEqual(report["rows"][0]["product"], "饺子")
        self.assertEqual(report["rows"][0]["amount_usd"], "80.00")
        self.assertTrue(report["has_more"])
        report, _ = self.run_query(self.admin, "sales_ranking", metric="decrease", limit=1)
        self.assertEqual((report["rows"][0]["sku"], report["rows"][0]["units_change"]), ("JIAO-1", -5))
        report, sources = self.run_query(self.admin, "sales_ranking", q="包子", start_date="2026-11-29", end_date="2026-11-29",
                                         group_by="product")
        self.assertEqual(report["rows"][0]["units"], 6)
        self.assertEqual(sources[0]["url"], "/factory/orders/?status=closed&start_date=2026-11-29&end_date=2026-11-29")
        report, _ = self.run_query(self.admin, "sales_ranking", q="无历史销量")
        self.assertEqual(report["rows"], [])
        self.assertEqual(report["totals"], {"units": 0, "amount_usd": "0.00"})

    def test_sales_navigation_keeps_requested_sku_and_period(self):
        self.order(self.buyer, Order.Status.CLOSED, [(self.bun, 2, 5), (self.dumpling, 4, 2)], completed_days_ago=1)
        _, links = self.run_query(self.warehouse, "sales_ranking", q=self.bun.sku, days=14)
        report_url = urlsplit(links[0]["url"])
        self.assertEqual(report_url.path, reverse("factory:sales"))
        filters = parse_qs(report_url.query)
        self.assertEqual(filters["q"], [self.bun.sku])
        self.assertEqual(filters["days"], ["14"])
        self.assertEqual(filters["sort"], ["desc"])

        self.client.force_login(self.warehouse)
        report = self.client.get(links[0]["url"])
        self.assertEqual(report.status_code, 200)
        self.assertEqual([(row["sku"], row["units"]) for row in report.context["page"]], [(self.bun.sku, 2)])

    def test_historical_sales_navigation_opens_the_exact_report_and_curve(self):
        self.order(self.buyer, Order.Status.CLOSED, [(self.bun, 3, 5), (self.dumpling, 4, 2)], completed_days_ago=5)
        self.order(self.buyer, Order.Status.CLOSED, [(self.bun, 7, 5)], completed_days_ago=1)
        result, links = self.run_query(self.warehouse, "sales_ranking", q=self.bun.group.name,
                                       start_date="2026-12-01", end_date="2026-12-03")
        report_url = urlsplit(links[0]["url"])
        self.assertEqual(report_url.path, reverse("factory:sales"))
        filters = parse_qs(report_url.query)
        self.assertEqual(filters["q"], [self.bun.group.name])
        self.assertEqual(filters["days"], ["3"])
        self.assertEqual(filters["end"], ["2026-12-03"])

        self.client.force_login(self.warehouse)
        report = self.client.get(links[0]["url"])
        self.assertEqual((report.context["start_date"], report.context["end_date"]), ("2026-12-01", "2026-12-03"))
        self.assertEqual(report.context["total_units"], result["totals"]["units"])
        row, series = next(
            (row, series) for row, series in zip(report.context["page"], report.context["sales_series"])
            if row["sku"] == self.bun.sku
        )
        self.assertEqual(series[-1]["date"], "2026-12-03")
        self.assertEqual(sum(point["units"] for point in series), row["units"])

        invalid = self.client.get(report_url.path, {"end": "2026-12-08"})
        self.assertTrue(invalid.context["form"].has_error("end"))
        self.assertFalse(invalid.context["results_available"])

    def test_incoming_tool_distinguishes_expected_arrivals_from_actual_receipts(self):
        noon = datetime(2026, 12, 7, 12, tzinfo=BEIJING)
        received = IncomingStock.objects.create(product=self.bun, quantity=3, expected_at=noon,
                                                created_by=self.warehouse, note="private supplier note")
        pending = IncomingStock.objects.create(product=self.bun, quantity=5, expected_at=noon + timedelta(days=1),
                                               created_by=self.warehouse)
        with patch("django.utils.timezone.now", return_value=noon):
            receive_incoming_stock(self.warehouse, received.pk, noon - timedelta(minutes=20))

        data, links = self.run_query(self.warehouse, "incoming_shipments", q=self.bun.sku, status="in_transit")
        self.assertEqual(data["totals"], {"shipments": 1, "in_transit_units": 5, "received_units": 0})
        self.assertEqual(data["rows"][0]["expected_arrival"], pending.expected_at.isoformat())
        self.assertEqual(data["rows"][0]["expected_arrival_us_eastern"], "2026-12-07T23:00:00-05:00")
        self.assertEqual(data["rows"][0]["expected_arrival_us_pacific"], "2026-12-07T20:00:00-08:00")
        self.assertIsNone(data["rows"][0]["actual_arrival"])
        self.assertCountEqual([link["url"] for link in links], [
            reverse("factory:incoming_list", query={"q": self.bun.sku, "status": "in_transit"}),
            reverse("factory:incoming_detail", args=[pending.pk]),
        ])
        data, _ = self.run_query(self.warehouse, "incoming_shipments", status="received")
        self.assertEqual(data["totals"]["received_units"], 3)
        self.assertEqual(data["rows"][0]["actual_arrival"], "2026-12-07T11:40:00+08:00")
        self.assertNotIn("private supplier note", json.dumps(data))

    def test_incoming_tool_finds_unassigned_stock_by_recorded_name(self):
        IncomingStock.objects.create(name="待配对新品", quantity=8, expected_at=timezone.now(), created_by=self.warehouse)

        data, _ = self.run_query(self.warehouse, "incoming_shipments", q="待配对")

        self.assertEqual(data["totals"]["in_transit_units"], 8)
        self.assertEqual(data["rows"][0]["product"], "待配对新品")
        self.assertIsNone(data["rows"][0]["asin"])
        self.assertIsNone(data["rows"][0]["sku"])

    def test_incoming_tool_filters_due_unreceived_shipments(self):
        now = datetime(2026, 12, 8, 10, tzinfo=BEIJING)
        IncomingStock.objects.create(name="预计已到", quantity=6, expected_at=now, created_by=self.warehouse)
        IncomingStock.objects.create(name="尚未到点", quantity=9, expected_at=now + timedelta(minutes=1),
                                     created_by=self.warehouse)
        IncomingStock.objects.create(product=self.bun, quantity=3, expected_at=now - timedelta(hours=1),
                                     received_at=now, received_by=self.warehouse, created_by=self.warehouse)

        with patch("django.utils.timezone.now", return_value=now):
            data, links = self.run_query(self.warehouse, "incoming_shipments", status="due")

        self.assertEqual(data["totals"]["in_transit_units"], 6)
        self.assertEqual([row["product"] for row in data["rows"]], ["预计已到"])
        self.assertIn("status=due", links[0]["url"])

    def test_curve_tool_uses_exact_sku_or_combined_group_with_same_report_window(self):
        self.order(self.buyer, Order.Status.CLOSED, [(self.bun, 4, 2), (self.bun2, 3, 3)], completed_days_ago=1)
        self.order(self.buyer, Order.Status.PENDING, [(self.bun, 9, 4)])
        report, links = self.run_query(self.warehouse, "product_sales_curve", q=self.bun.asin, days=2)
        self.assertEqual([row["units"] for row in report["rows"]], [4, 0])
        self.assertIn(f"days=2&variant={self.bun.pk}", links[0]["url"])
        report, _ = self.run_query(self.warehouse, "product_sales_curve", q="包子", days=2)
        self.assertEqual(report["total_units"], 7)

    def test_cancelled_orders_are_filtered_on_record_time_and_by_customer_scope(self):
        mine = self.order(self.buyer, Order.Status.CANCELLED, [(self.bun, 2, 5)], placed_days_ago=3)
        someone_elses = self.order(self.other, Order.Status.CANCELLED, [(self.bun, 1, 5)], placed_days_ago=4)
        old_record = self.order(self.buyer, Order.Status.CANCELLED, [(self.bun, 6, 5)])
        cancellation_time = datetime(2026, 12, 7, 10, tzinfo=BEIJING)
        for order, stamp in ((mine, cancellation_time), (someone_elses, cancellation_time),
                             (old_record, cancellation_time - timedelta(days=1))):
            with patch("django.utils.timezone.now", return_value=stamp):
                OrderEvent.objects.create(order=order, actor=order.customer, kind=OrderEvent.Kind.CANCELLED)

        facts, links = self.run_query(self.admin, "order_history", status="cancelled", period="today")
        self.assertEqual(facts["date_basis"], "cancelled_at")
        self.assertEqual(facts["total_orders"], 2)
        self.assertIn("status=cancelled", links[0]["url"])
        own, _ = self.run_query(self.buyer, "order_history", status="cancelled", period="today")
        self.assertEqual(own["total_orders"], 1)
        self.assertEqual(own["rows"][0]["number"], mine.number)
        self.assertEqual(own["rows"][0]["cancelled_at"], cancellation_time.isoformat())

    def test_stock_uses_factory_scope_and_movement_privacy(self):
        with patch.object(timezone, "now", return_value=datetime.combine(self.today, datetime.min.time(), BEIJING)):
            for kind, delta, balance in (("receipt", 17, 17), ("issue", -3, 14), ("shipment", -5, 9), ("count", 1, 10)):
                StockMovement.objects.create(product=self.bun, actor=self.warehouse, kind=kind,
                                             quantity_delta=delta, balance_after=balance, note="sensitive-ledger-note")
        data, _ = self.run_query(self.admin, "inventory_lookup", category="面点", max_available=3, listing="on")
        self.assertEqual(len(data["rows"]), 1)
        self.assertEqual(data["totals"], {"variants": 1, "on_hand": 10, "reserved": 7, "available_to_order": 3})
        row = data["rows"][0]
        self.assertEqual((row["sku"], row["on_hand"], row["reserved"], row["available_to_order"]), ("BAO-1", 10, 7, 3))
        movements, _ = self.run_query(self.warehouse, "stock_movements", q=self.bun.asin, period="all")
        self.assertEqual(movements["totals"], {"receipt": 17, "outbound": 8, "issue": 3, "shipment": 5, "count_delta": 1})
        details, _ = self.run_query(self.warehouse, "stock_movements", mode="details", kind="shipment", period="all")
        self.assertEqual(len(details["rows"]), 1)
        self.assertEqual(details["rows"][0]["quantity_delta"], -5)
        self.assertNotIn("sensitive-ledger-note", json.dumps(details))
        self.assertNotIn(self.warehouse.username, json.dumps(details))

    def test_stock_rankings_sort_all_matches_before_selecting_first_page(self):
        group = ProductGroup.objects.create(name="排序测试", option_names=["包装"])
        products = Product.objects.bulk_create([
            Product(group=group, name=group.name, sku=f"RANK-{index:02}", asin=f"RANK{index:06}",
                    option_values=[str(index)], price=10, stock=50, reserved=50 if index == 12 else index)
            for index in range(13)
        ])
        moves = [StockMovement(product=product, actor=self.warehouse, kind="receipt", quantity_delta=initial,
                               balance_after=initial)
                 for product, initial in zip(products, [10] * 11 + [90, 15])]
        moves.extend(StockMovement(product=product, actor=self.warehouse, kind="issue", quantity_delta=-quantity,
                                   balance_after=0)
                     for product, quantity in zip(products, [1] * 12 + [14]))
        with patch.object(timezone, "now", return_value=datetime.combine(self.today, datetime.min.time(), BEIJING)):
            StockMovement.objects.bulk_create(moves)

        default, _ = self.run_query(self.admin, "stock_movements", q="RANK-", period="all", limit=1)
        self.assertEqual(default["rows"][0]["sku"], "RANK-00")
        outbound, _ = self.run_query(self.admin, "stock_movements", q="RANK-", period="all", limit=1, sort="outbound")
        self.assertEqual((outbound["rows"][0]["sku"], outbound["rows"][0]["outbound"]), ("RANK-12", 14))
        receipt, _ = self.run_query(self.admin, "stock_movements", q="RANK-", period="all", limit=1, sort="receipt")
        self.assertEqual((receipt["rows"][0]["sku"], receipt["rows"][0]["receipt"]), ("RANK-11", 90))
        stock, _ = self.run_query(self.admin, "inventory_lookup", q="RANK-", limit=1, sort="available_asc")
        self.assertEqual((stock["rows"][0]["sku"], stock["rows"][0]["available_to_order"]), ("RANK-12", 0))
        self.assertEqual(stock["totals"]["variants"], 13)
        self.assertTrue(stock["has_more"])

    def test_order_detail_and_purchase_summary_cannot_read_another_customer(self):
        own = self.order(self.buyer, Order.Status.CLOSED, [(self.bun, 2, 4)], completed_days_ago=1)
        other = self.order(self.other, Order.Status.CLOSED, [(self.bun, 3, 8)], completed_days_ago=1)
        OrderEvent.objects.create(order=own, actor=self.warehouse, kind=OrderEvent.Kind.CLOSED, note="private-order-note")
        own_orders, _ = self.run_query(self.buyer, "order_history", status="closed", period="yesterday")
        self.assertEqual([order["number"] for order in own_orders["rows"]], [own.number])
        self.assertEqual(own_orders["date_basis"], "closed_at")
        hidden, sources = self.run_query(self.buyer, "order_history", order_number=other.number)
        self.assertEqual(hidden, {"found": False, "order_number": other.number})
        self.assertEqual(sources, [])
        factory_list, _ = self.run_query(self.warehouse, "order_history", status="closed", q=self.bun.sku, period="yesterday")
        self.assertEqual(factory_list["total_orders"], 2)
        self.assertEqual((factory_list["total_units"], factory_list["total_amount_usd"]), (5, "32.00"))
        for identity in (self.buyer.username, self.other.username):
            self.assertNotIn(identity, json.dumps(factory_list))
        detail, sources = self.run_query(self.buyer, "order_history", order_number=own.number)
        self.assertEqual(sources[0]["url"], reverse("shop:order_detail", args=[own.pk]))
        factory_detail, factory_sources = self.run_query(self.warehouse, "order_history", order_number=own.number)
        self.assertEqual(factory_detail["order"]["lines"][0]["sku"], self.bun.sku)
        self.assertEqual(factory_detail["order"]["lines"][0]["asin"], self.bun.asin)
        self.assertNotIn("sku", detail["order"]["lines"][0])
        self.assertNotIn("asin", detail["order"]["lines"][0])
        self.assertEqual(factory_sources[0]["url"], reverse("factory:order_detail", args=[own.pk]))
        self.assertEqual(detail["order"]["lines"][0]["ordered_price_usd"], "4.00")
        self.assertEqual(detail["order"]["events"][0]["event"], "closed")
        self.assertNotIn("private-order-note", json.dumps(detail))
        totals, sources = self.run_query(self.buyer, "purchase_totals")
        self.assertEqual(totals["totals"], {"units": 2, "amount_usd": "8.00"})
        variants, _ = self.run_query(self.buyer, "purchase_totals", group_by="sku", q=self.bun.sku)
        self.assertEqual(variants["rows"], [{"product": "包子", "variant": "包装: 1个", "units": 2, "amount_usd": "8.00"}])
        self.assertNotIn(self.bun.sku, json.dumps((totals, variants)))
        self.assertNotIn(self.bun.asin, json.dumps((totals, variants)))
        summary_url = reverse("shop:purchase_summary")
        self.assertEqual(sources[0]["url"], summary_url)
        _, dated_sources = self.run_query(self.buyer, "purchase_totals", period="yesterday")
        dated_url = urlsplit(dated_sources[0]["url"])
        yesterday = (self.today - timedelta(days=1)).isoformat()
        self.assertEqual(dated_url.path, summary_url)
        self.assertEqual(parse_qs(dated_url.query), {"start_date": [yesterday], "end_date": [yesterday]})

    def test_catalog_and_cart_expose_only_customer_visible_values(self):
        CartItem.objects.create(customer=self.buyer, product=self.bun, quantity=4)
        CartItem.objects.create(customer=self.buyer, product=self.bun2, quantity=1)
        CartItem.objects.create(customer=self.other, product=self.dumpling, quantity=2)
        catalog, _ = self.run_query(self.buyer, "catalog_lookup", q="包子", category="面点")
        self.assertEqual([row["product"] for row in catalog["rows"]], ["包子"])
        self.assertNotIn("sku", catalog["rows"][0])
        self.assertNotIn("asin", catalog["rows"][0])
        self.assertNotIn("on_hand", catalog["rows"][0])
        self.assertNotIn("reserved", catalog["rows"][0])
        cart, _ = self.run_query(self.buyer, "cart_status")
        self.assertEqual([(row["product"], row["status"]) for row in cart["rows"]],
                         [("包子", "unavailable"), ("不可购买的商品", "unavailable")])
        self.assertNotIn("sku", cart["rows"][0])
        self.assertNotIn("asin", cart["rows"][0])
        self.assertNotIn("available_to_order", catalog["rows"][0])
        self.assertNotIn("available_cases", catalog["rows"][0])
        self.assertNotIn("available_to_order", cart["rows"][0])
        self.assertEqual(cart["eligible_total_usd"], "0.00")

    def test_catalog_navigation_opens_exact_listed_specification(self):
        _, links = self.run_query(self.buyer, "catalog_lookup", q=self.bun.sku)
        product_url = reverse("shop:product_detail", args=[self.bun.group_id], query={"variant": self.bun.pk})
        self.assertEqual(links[0]["url"], product_url)
        self.assertNotIn(self.bun.sku, json.dumps(links))
        self.client.force_login(self.buyer)
        detail = self.client.get(links[0]["url"])
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.context["selected"], self.bun)

        _, links = self.run_query(self.buyer, "catalog_lookup", q=self.bun2.sku)
        self.assertEqual([link["url"] for link in links], [reverse("shop:catalog")])
