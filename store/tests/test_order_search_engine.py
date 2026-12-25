import csv
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import Order, OrderLine, Product, ProductGroup
from store.order_search import search_orders
from store.search_engine import matching_indices


class OrderSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.worker = users.create_user("search-warehouse")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker)
        cls.buyer = users.create_user("buyer-pine")
        cls.other = users.create_user("buyer-maple")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer, cls.other)
        group = ProductGroup.objects.create(name="新包装", option_names=["型号"])
        cls.first, cls.second = [
            Product.objects.create(group=group, name=group.name, price=12, stock=50,
                                   sku=f"NEW-{i}", asin=f"NEW000000{i}", option_values=[str(i)])
            for i in (1, 2)
        ]

        def order(owner, title, *, archived=False):
            values = (dict(status=Order.Status.CLOSED, closed_at=timezone.now() - timedelta(days=400))
                      if archived else {})
            item = Order.objects.create(customer=owner, total=60, checkout_token=uuid4(), **values)
            OrderLine.objects.create(order=item, product=cls.first, quantity=2, unit_price=12,
                                     name=title, variant_label="包裝 10 oz", sku="OLD-A12", asin="OLD0000001")
            OrderLine.objects.create(order=item, product=cls.second, quantity=3, unit_price=12,
                                     name="木勺", variant_label="20 cm", sku="BETA 34", asin="OLD0000002")
            return item

        cls.target = order(cls.buyer, "雙層紙杯 Blue Cup")
        cls.unrelated = order(cls.buyer, "Blue Large Cup")
        cls.foreign = order(cls.other, "雙層紙杯 Private")
        cls.archived = order(cls.buyer, "雙層紙杯 Archived", archived=True)

    def login(self, user):
        self.client.force_login(user)
        if settings.ERP_SEPARATE_WORKSPACE_SESSIONS:
            prefix = "factory" if user == self.worker else "shop"
            key = settings.SESSION_COOKIE_NAME
            self.client.cookies[f"{key}_{prefix}"] = self.client.cookies[key].value

    def results(self, view, query, **kwargs):
        response = self.client.get(reverse(view), {"q": query, **kwargs})
        self.assertEqual(response.status_code, 200)
        return list(response.context["page"])

    def test_factory_scope_before_matching_and_totals_after_matching(self):
        self.login(self.worker)
        with patch("store.order_search.matching_indices", wraps=matching_indices) as engine:
            response = self.client.get(reverse("factory:orders"), {
                "q": "双層 １０ OZ buyer-pine", "customer": self.buyer.pk, "status": "pending",
            }, HTTP_X_ERP_FRAGMENT="orders")
            rows = [(item.pk, item.ordered_units, item.total) for item in response.context["page"]]
            self.assertEqual(rows, [(self.target.pk, 5, 60)])
            docs = "\n".join(engine.call_args.args[0])
            for forbidden in ("Private", "Archived", self.other.username):
                self.assertNotIn(forbidden, docs)
        self.assertEqual(self.results("factory:orders", "Archived", archive=1), [self.archived])
        self.assertFalse(self.results("factory:orders", "双層 20 cm"))
        self.assertFalse(self.results("factory:orders", "双層", status=Order.Status.CLOSED))

    def test_snapshot_codes_and_order_numbers_are_exact(self):
        self.login(self.worker)
        for query in ("oLd-a12", "asin:old0000001", "BETA 34", "sku:OLD-A12 spec:10"):
            with self.subTest(query=query):
                self.assertCountEqual(self.results("factory:orders", query),
                                      [self.target, self.unrelated, self.foreign])
        for query in ("OLD-A1", "OLD000000", "sku:OLD", "NEW-1", "NEW0000001", "sku:OLD-A12 木勺"):
            with self.subTest(query=query):
                self.assertFalse(self.results("factory:orders", query))
        for query in (str(self.target.pk), self.target.number.lower(), self.target.number + " Blue"):
            self.assertEqual(self.results("factory:orders", query), [self.target])
        self.assertFalse(self.results("factory:orders", self.target.number + " Private"))

    def test_customer_scope_live_fragment_and_no_internal_codes_in_worker(self):
        self.login(self.buyer)
        with patch("store.order_search.matching_indices", wraps=matching_indices) as engine:
            response = self.client.get(reverse("shop:orders"), {"q": "双層", "customer": self.other.pk})
            self.assertEqual(list(response.context["page"]), [self.target])
            self.assertContains(response, 'type="hidden" name="q" value="双層"')
            docs = "\n".join(engine.call_args.args[0])
            self.assertNotIn(self.buyer.username, docs)
            for forbidden in ("OLD-A12", "OLD0000001", "Private", "Archived", self.other.username):
                self.assertNotIn(forbidden, docs)
                self.assertNotContains(response, forbidden)
        self.assertEqual(self.results("shop:order_history_updates", '"Blue Cup"'), [self.target])
        self.assertEqual(self.results("shop:orders", self.target.number), [self.target])
        for q in ("OLD-A12", "OLD0000001", "Archived", self.other.username, self.foreign.number):
            with self.subTest(query=q):
                self.assertFalse(self.results("shop:order_history_updates", q))

    def test_exports_follow_search_and_preserve_explicit_product_line_filter(self):
        for user, url in ((self.buyer, "shop:orders"), (self.worker, "factory:orders")):
            self.login(user)
            data = {"q": '"Blue Cup"', "export": "csv", "detail": "lines"}
            if user == self.buyer:
                data["product"] = self.first.pk
            response = self.client.get(reverse(url), data)
            rows = list(csv.reader(StringIO(b"".join(response.streaming_content).decode("utf-8-sig"))))
            self.assertEqual([row[0] for row in rows[1:]], [self.target.number] * (1 if user == self.buyer else 2))
            if user == self.buyer:
                self.assertNotIn("木勺", rows[1])
                self.assertNotIn("OLD-A12", rows[1])

    def test_batched_queries_do_not_truncate_or_multiply_matches(self):
        with patch("store.order_search._BATCH_SIZE", 1), patch("store.order_search._ARRAY_THRESHOLD", 1):
            orders = Order.objects.filter(customer=self.buyer)
            self.assertCountEqual(search_orders(orders, "0", factory=False), [])
            self.assertCountEqual(search_orders(orders, "木勺", factory=False),
                                  [self.target, self.unrelated, self.archived])
