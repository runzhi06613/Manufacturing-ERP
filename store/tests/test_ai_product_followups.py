import json
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.ai_assistant import answer_question
from store.ai_queries import run_tool
from store.models import Order, OrderLine, Product, ProductCustomerOffer, ProductGroup


@override_settings(ERP_AI_ENABLED=True, DEEPSEEK_API_KEY="test-only")
class ProductInquiryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def user(name, role):
            account = get_user_model().objects.create_user(name)
            account.groups.add(Group.objects.create(name=role))
            return account

        cls.buyer = user("inquiry-shop", CUSTOMER_GROUP)
        cls.warehouse = user("inquiry-warehouse", WAREHOUSE_GROUP)
        cls.finance = user("inquiry-finance", FINANCE_GROUP)
        cls.tray = cls.product("#200 船形紙碗 1000只", "TEST-PAPER-0031-STD", "30.00", stock=10, reserved=12)
        cls.beef = cls.product("牛肉", "TEST-BEEF-001", "24.50", stock=7, sold_by_case=True,
                               price_per_pound=True, weight_lb=Decimal("2.351"))
        cls.offer = ProductCustomerOffer.objects.create(customer=cls.buyer, product=cls.tray, price=Decimal("18.99"))

    @staticmethod
    def product(name, sku, price, **kw):
        return Product.objects.create(group=ProductGroup.objects.create(name=name), name=name,
                                      sku=sku, price=price, cost_price=Decimal("9.98"), is_listed=True, **kw)

    def ask(self, role, question, previous=None):
        with patch("store.ai_assistant._complete", side_effect=AssertionError("ERP data only")):
            return answer_question(role, question, language="zh-hans", history=[previous] if previous else [])

    def test_compound_request_uses_buyer_offer_and_fresh_availability_without_stock(self):
        question = "想买#200 船形纸碗 1000只，按我的价格是多少钱，现在能下单吗？"
        first = self.ask(self.buyer, question)
        self.assertEqual(first["query_context"]["arguments"], {"q": "#200 船形纸碗 1000只"})
        self.assertIn("USD 18.99 / 件", first["answer"])
        self.assertIn("暂时不可购买", first["answer"])
        for private in ("30.00", "9.98", "在库", "已占用", self.tray.sku):
            self.assertNotIn(private, json.dumps(first, ensure_ascii=False))
        Product.objects.filter(pk=self.tray.pk).update(stock=13)
        ProductCustomerOffer.objects.filter(pk=self.offer.pk).update(price=Decimal("16.42"))
        for followup in ("现在能下单吗？", "這個多少錢？", "按我的价格是多少钱？"):
            updated = self.ask(self.buyer, followup, first)
            self.assertIn("USD 16.42", updated["answer"])
            self.assertIn("可以购买", updated["answer"])
        ProductCustomerOffer.objects.filter(pk=self.offer.pk).update(visibility=ProductCustomerOffer.Visibility.HIDDEN)
        self.assertIn("未找到", self.ask(self.buyer, question)["answer"])
        self.assertIn("未找到", self.ask(self.buyer, "现在能下单吗？", first)["answer"])
        self.assertFalse(Order.objects.exists())

    def test_packaging_numbers_and_quantity_survive_multiple_questions(self):
        for q in ("想買 2 件 #200 船形紙碗 1000只，按我的價格是多少，現在能下單嗎？",
                  "I want to buy 2 units #200 船形紙碗 1000只, what's my price and can I order now?"):
            with self.subTest(q=q):
                reply = self.ask(self.buyer, q)
                self.assertEqual(reply["query_context"]["arguments"], {"quantity": 2, "unit": "unit", "q": self.tray.name})
                self.assertIn("USD 18.99", reply["answer"])
        plain = self.ask(self.buyer, "#200 船形纸碗 1000只，价格多少，现在能下单吗？")
        self.assertIn("18.99", plain["answer"])

    def test_price_only_uses_live_list_price_and_configured_unit(self):
        reply = self.ask(self.warehouse, f"{self.tray.sku} 这个商品当前统一售价多少美元？请只回答单价。")
        self.assertIn("统一售价 USD 30.00 / 件", reply["answer"])
        self.assertEqual(reply["sources"][0]["url"], reverse("factory:product_detail", args=[self.tray.pk]))
        for field in ("在库", "已占用", "重量", "18.99", "9.98"):
            self.assertNotIn(field, reply["answer"])
        Product.objects.filter(pk=self.tray.pk).update(price=Decimal("33.15"))
        second = self.ask(self.warehouse, "售价和重量呢？", reply)
        self.assertIn("USD 33.15 / 件", second["answer"])
        self.assertIn("未填写", second["answer"])
        other = self.ask(self.warehouse, "牛肉的售价和重量呢？", second)
        self.assertIn("USD 24.50 / 磅", other["answer"])
        self.assertIn("2.351", other["answer"])
        self.assertNotIn("33.15", other["answer"])

    def test_inventory_and_shared_stock_prices_are_not_conflated(self):
        current = self.ask(self.warehouse, self.beef.sku)
        self.assertIn("在库 7 箱", current["answer"])
        self.assertIn("USD 24.50 / 磅", current["answer"])
        self.assertIn("可下单 7 箱", current["answer"])
        for prompt in ("这个 SKU 的售价和重量各是多少？", "What are the price and weight?", "SKU TEST-BEEF-001 的價格和重量呢？"):
            with self.subTest(prompt=prompt):
                updated = self.ask(self.warehouse, prompt, current)
                self.assertIn("USD 24.50 / 磅", updated["answer"])
                self.assertIn("2.351", updated["answer"])
        alias = self.product("共享纸碗", "TEST-ALIAS", "11.50", stock_source=self.tray)
        separate = self.ask(self.warehouse, f"What is the price of {alias.sku}?", current)
        self.assertIn("USD 11.50 / 件", separate["answer"])
        self.assertNotIn("USD 30.00", separate["answer"])
        for role in (self.buyer, self.finance):
            with self.assertRaises(PermissionDenied):
                run_tool(role, "product_search", {"q": self.tray.sku, "detail": "price"})

    def test_finance_matches_only_complete_historical_codes_in_its_own_scope(self):
        def order(sku, status):
            record = Order.objects.create(customer=self.buyer, checkout_token=uuid4(), status=status, total="10.00")
            OrderLine.objects.create(order=record, product=self.tray, sku=sku, name="历史纸碗", quantity=1, unit_price=10)
            return record

        historical = order("TEST-OLD-401", Order.Status.TRANSIT)
        order("TEST-OLD-401", Order.Status.PENDING)
        order("TEST-OLD-4010", Order.Status.TRANSIT)
        order("TEST-PENDING", Order.Status.PENDING)
        for query in ("test-old-401", "SKU：TEST-OLD-401", "搜索 SKU TEST-OLD-401", "历史纸碗"):
            with self.subTest(query=query):
                reply = self.ask(self.finance, query)
                self.assertIn("历史纸碗", reply["answer"])
                if query != "历史纸碗":
                    self.assertIn(historical.number, reply["answer"])
                    self.assertEqual(reply["sources"][0]["url"], reverse("finance:order_detail", args=[historical.pk]))
                self.assertNotIn("在库", reply["answer"])
                self.assertNotIn("30.00", reply["answer"])
        for hidden in (self.tray.sku, "TEST-OLD-40", "TEST-PENDING"):
            response = self.ask(self.finance, "搜索 " + hidden)
            self.assertIn("未找到", response["answer"])
            self.assertEqual(response["sources"], [])

    @override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=True)
    def test_assistant_views_reach_the_same_read_only_queries(self):
        order = Order.objects.create(customer=self.buyer, checkout_token=uuid4(), status=Order.Status.TRANSIT, total=10)
        OrderLine.objects.create(order=order, product=self.tray, name="历史纸碗", sku="PAST-001", quantity=1, unit_price=10)
        for role, portal, prompts in (
            (self.buyer, "shop", [("想买#200 船形纸碗 1000只，按我的价格是多少钱，现在能下单吗？", "USD 18.99"),
                                  ("现在能下单吗？", "暂时不可购买")]),
            (self.warehouse, "factory", [(self.beef.sku, "在库 7 箱"), ("售价和重量呢？", "2.351")]),
            (self.finance, "finance", [("搜索 PAST-001", order.number), ("搜索 TEST-PAPER-0031-STD", "未找到")]),
        ):
            client = Client(enforce_csrf_checks=True)
            client.force_login(role)
            cookie = settings.SESSION_COOKIE_NAME
            client.cookies[f"{cookie}_{portal}"] = client.cookies[cookie].value
            url = reverse(portal + ":assistant")
            self.assertEqual(client.get(url).status_code, 200)
            for rev, (question, expected) in enumerate(prompts):
                with self.subTest(question=question), patch("store.ai_assistant._complete", side_effect=AssertionError):
                    token = client.cookies[f"{settings.CSRF_COOKIE_NAME}_{portal}"].value
                    reply = client.post(url, {"question": question, "revision": rev, "csrfmiddlewaretoken": token},
                                        follow=True)
                    self.assertContains(reply, expected)
                    self.assertIn(expected, reply.context["assistant_turns"][-1]["answer"])
        self.assertEqual(Order.objects.count(), 1)
