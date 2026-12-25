import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import PermissionDenied
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store import ai_assistant, factory_urls, finance_urls, shop_urls
from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.ai_workflows import WORKFLOWS
from store.models import CartItem, CustomerDiscount, Order, OrderLine, Product, ProductGroup


def request_tool(name, args, call_id="example-call"):
    return {"content": None, "tool_calls": [{
        "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }]}


class AIWorkflowCoverageTests(SimpleTestCase):
    def test_every_workspace_route_has_ai_evaluation(self):
        routes = {f"{namespace}:{pattern.name}" for namespace, patterns in (
            ("factory", factory_urls.urlpatterns), ("shop", shop_urls.urlpatterns), ("finance", finance_urls.urlpatterns),
        ) for pattern in patterns if pattern.name}
        covered = [route for workflow in WORKFLOWS.values() for route in workflow.routes]
        self.assertCountEqual(routes, covered, "Add an AI help or data-query case for new workspace routes.")
        check_ids = []
        for name, workflow in WORKFLOWS.items():
            self.assertTrue(workflow.checks, f"Missing AI case for {name}")
            for check in workflow.checks:
                check_ids.append(check.name)
                self.assertTrue(check.terms or check.source, f"Missing AI acceptance criterion for {check.name}")
        self.assertEqual(len(set(check_ids)), len(check_ids))


@override_settings(DEEPSEEK_API_KEY="mock-test-key")
class AssistantIntegrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.customer = users.create_user("non-public-customer-name")
        cls.customer.groups.add(Group.objects.create(name=CUSTOMER_GROUP))
        cls.operator = users.create_user("non-public-warehouse-name")
        cls.operator.groups.add(Group.objects.create(name=WAREHOUSE_GROUP))

    def test_each_question_reads_latest_rule_version_and_excludes_account_identifier(self):
        with TemporaryDirectory() as folder:
            rules = Path(folder) / "erp_ai_rules.txt"
            with patch.object(ai_assistant, "RULES_PATH", rules), patch.object(
                ai_assistant, "_completion", return_value={"content": "Short ERP guide answer"},
            ) as completion:
                for text in ("initial ERP guide", "updated product rules"):
                    rules.write_text(text, encoding="utf-8")
                    ai_assistant.answer_question(self.customer, "What kinds of ERP work can you explain?", language="en")
                    payload = completion.call_args.args[0]
                    self.assertIn(text, payload["messages"][0]["content"])
                    self.assertIn("answer language=English", payload["messages"][0]["content"])
                    self.assertNotIn(self.customer.username, json.dumps(payload))

    def test_customer_stock_count_and_new_shortage_questions_use_local_guidance(self):
        for question, route in (("牛肉库存有多少箱？", "catalog"),
                                ("库存不够，怎么提交缺货需求？", "feedback")):
            with self.subTest(question=question), patch.object(
                ai_assistant, "_completion", side_effect=AssertionError("Customer guide should use local rules"),
            ):
                result = ai_assistant.answer_question(self.customer, question, language="zh-hans")
                self.assertEqual(result["sources"][0]["url"], reverse(f"shop:{route}"))
                self.assertNotIn("申请补货", result["answer"])

    def test_factory_historical_tool_returns_local_source_from_erp(self):
        lookup = request_tool("erp_page", {"destination": "sales"}, call_id="general-sales-page")
        lookup["tool_calls"].extend(request_tool("sales_ranking", {"days": 7})["tool_calls"])
        replies = [lookup, {"content": "没有已完成销量。"}]
        with patch.object(ai_assistant, "_completion", side_effect=replies) as completion:
            result = ai_assistant.answer_question(self.operator, "最近卖的最好的是哪个？", language="zh-hans")
        self.assertIn("没有已完成销量。", result["answer"])
        self.assertTrue(result["sources"][0]["url"].startswith("/factory/sales/?"))
        self.assertIn("days=7", result["sources"][0]["url"])
        self.assertNotIn("/factory/sales/", [source["url"] for source in result["sources"]])
        tool_result = json.loads(completion.call_args.args[0]["messages"][-1]["content"])
        self.assertEqual(tool_result["date_basis"], "completed_at")
        self.assertEqual(tool_result["totals"]["units"], 0)

    def test_sales_followup_requeries_same_exact_sku_and_updates_the_report(self):
        group = ProductGroup.objects.create(name="连续对话测试", option_names=["包装"])
        first = Product.objects.create(group=group, name=group.name, sku="CHAT-SKU", asin="CHATSKU001",
                                       price=2, option_values=["单个"])
        other = Product.objects.create(group=group, name=group.name, sku="CHAT-SKU-2", asin="CHATSKU002",
                                       price=2, option_values=["两个"])
        now = timezone.now()
        for product, quantity, age in ((first, 7, 2), (first, 13, 15), (other, 100, 2)):
            order = Order.objects.create(customer=self.customer, total=2 * quantity, checkout_token=uuid4(),
                                         status=Order.Status.CLOSED, closed_at=now - timedelta(days=age))
            OrderLine.objects.create(order=order, product=product, name=product.name, sku=product.sku, asin=product.asin,
                                     quantity=quantity, unit_price=2)
        first_question = "查 CHAT-SKU 近 7 天的销量"
        with patch.object(ai_assistant, "_completion", side_effect=[
            request_tool("sales_ranking", {"q": first.sku, "days": 7}), {"content": "近 7 天 7 件"},
        ]) as completion:
            original = ai_assistant.answer_question(self.operator, first_question, language="zh-hans")
        self.assertEqual(json.loads(completion.call_args.args[0]["messages"][-1]["content"])["totals"]["units"], 7)

        history = [{"question": first_question, **original}]
        with patch.object(ai_assistant, "_completion", return_value={"content": "近 30 天 20 件"}) as completion:
            followup = ai_assistant.answer_question(self.operator, "改成30天", language="zh-hans", history=history)
        completion.assert_not_called()
        self.assertIn("20 件", followup["answer"])
        self.assertIn(first.sku, followup["answer"])
        self.assertEqual(followup["query_context"]["arguments"], {"q": first.sku, "days": 30})
        url = followup["sources"][0]["url"]
        self.assertEqual(parse_qs(urlsplit(url).query), {
            "days": ["30"], "sort": ["desc"], "q": [first.sku], "identifier": ["sku"],
        })
        self.client.force_login(self.operator)
        linked_report = self.client.get(url)
        self.assertEqual(linked_report.context["total_units"], 20)
        self.assertEqual([row["sku"] for row in linked_report.context["page"]], [first.sku])

    def test_same_order_followup_fetches_fresh_record_and_uses_its_detail_url(self):
        order = Order.objects.create(customer=self.customer, total=0, checkout_token=uuid4())
        history = [{"question": f"查 {order.number}", "answer": "旧回答",
                    "query_context": {"name": "order_history", "arguments": {"order_number": order.number}}}]
        with patch.object(ai_assistant, "_completion", return_value={"content": "已查到这笔订单"}) as completion:
            followup = ai_assistant.answer_question(self.customer, "这笔订单什么状态？", language="zh-hans", history=history)
        completion.assert_not_called()
        self.assertIn(order.number, followup["answer"])
        self.assertIn(order.get_status_display(), followup["answer"])
        self.assertEqual(followup["sources"][0]["url"], reverse("shop:order_detail", args=[order.pk]))

        with patch.object(ai_assistant, "_completion", return_value={"content": "请确认其他订单"}) as completion:
            explicit = ai_assistant.answer_question(self.customer, "这笔订单和另一笔SO-987654有区别吗？",
                                                   language="zh-hans", history=history)
        self.assertEqual(completion.call_args.args[0]["tool_choice"], "auto")
        self.assertEqual(explicit["sources"], [])

    def test_operation_help_attaches_only_the_server_resolved_page(self):
        for user, destination, route in (
            (self.customer, "cart", "shop:cart"),
            (self.operator, "product_new", "factory:product_new"),
        ):
            with self.subTest(destination=destination):
                first = request_tool("erp_page", {"destination": destination})
                second = request_tool("erp_page", {"destination": destination}, call_id="second-request")
                first["tool_calls"].extend(second["tool_calls"])
                reply = {"content": "打开对应页面。 https://untrusted.example/",
                         "sources": [{"url": "/factory/customers/", "label": "Forged source"}]}
                with patch.object(ai_assistant, "_completion", side_effect=[first, reply]):
                    result = ai_assistant.answer_question(user, "打开操作页面", language="zh-hans")
                self.assertEqual([source["url"] for source in result["sources"]], [reverse(route)])

    def test_navigation_rejects_disallowed_and_model_supplied_urls(self):
        for args in ({"destination": "inventory"},
                     {"destination": "cart", "url": "https://untrusted.example/"},
                     {"destination": "/shop/cart/"}):
            with self.subTest(args=args):
                replies = [request_tool("erp_page", args), {"content": "无法打开。"}]
                with patch.object(ai_assistant, "_completion", side_effect=replies) as completion:
                    result = ai_assistant.answer_question(self.customer, "打开一个页面", language="zh-hans")
                self.assertEqual(result["sources"], [])
                payload = completion.call_args.args[0]
                self.assertIn("error", json.loads(payload["messages"][-1]["content"]))

    def test_traditional_chinese_uses_selected_answer_language(self):
        with patch.object(ai_assistant, "_completion", return_value={"content": "從右上角切換繁體中文。"}) as completion:
            result = ai_assistant.answer_question(self.customer, "這個系統怎麼使用？", language="zh-hant")
        self.assertIn("answer language=Traditional Chinese", completion.call_args.args[0]["messages"][0]["content"])
        self.assertEqual(result["answer"], "從右上角切換繁體中文。")

    def test_customer_cannot_call_factory_data_function(self):
        replies = [request_tool("sales_ranking", {"days": 7}), {"content": "仅工厂可以查看。"}]
        with patch.object(ai_assistant, "_completion", side_effect=replies) as completion:
            result = ai_assistant.answer_question(self.customer, "我能查所有商品的工厂销量吗？", language="zh-hans")
        payload = completion.call_args.args[0]
        self.assertNotIn("sales_ranking", {tool["function"]["name"] for tool in payload["tools"]})
        self.assertIn("error", json.loads(payload["messages"][-1]["content"]))
        self.assertEqual(result["sources"], [])

    def test_cart_answers_use_current_account_and_attach_checkout_page(self):
        group = ProductGroup.objects.create(name="购物车核对")
        product = Product.objects.create(group=group, name=group.name, sku="VERIFY-CART", asin="CARTTEST01",
                                         price=11, stock=12, is_listed=True)
        other = get_user_model().objects.create_user("unrelated-customer")
        CartItem.objects.create(customer=other, product=product, quantity=10)
        history = [{"question": "之前的购物车", "answer": "旧记录 VERIFY-CART 10 件"}]
        with patch.object(ai_assistant, "_completion") as completion:
            empty = ai_assistant.answer_question(
                self.customer, "查一下我现在购物车里有什么商品。", language="zh-hans", history=history,
            )
            self.assertIn("购物车共 0 项", empty["answer"])
            self.assertNotIn(product.sku, empty["answer"])
            CartItem.objects.create(customer=self.customer, product=product, quantity=2)
            current = ai_assistant.answer_question(
                self.customer, "查一下我现在购物车里有什么商品。", language="zh-hans", history=history,
            )
        completion.assert_not_called()
        self.assertIn(f"{product.name} · 2 件", current["answer"])
        self.assertNotIn(product.sku, current["answer"])
        self.assertNotIn(product.asin, current["answer"])
        self.assertNotIn("10 件", current["answer"])
        for response in (empty, current):
            self.assertEqual([source["url"] for source in response["sources"]], [reverse("shop:cart")])

    def test_invalid_tool_arguments_and_missing_key_do_not_leak_or_call_provider(self):
        invalid = request_tool("order_history", {})
        invalid["tool_calls"][0]["function"]["arguments"] = "[1]"
        with patch.object(ai_assistant, "_completion", side_effect=[invalid, {"content": "请说明查询时间。"}]) as completion:
            result = ai_assistant.answer_question(self.customer, "查看我的订单", language="zh-hans")
            self.assertFalse(result["sources"])
            self.assertIn("error", json.loads(completion.call_args.args[0]["messages"][-1]["content"]))
        with patch.object(ai_assistant, "_completion") as completion, override_settings(DEEPSEEK_API_KEY=""):
            with self.assertRaises(ai_assistant.AssistantError):
                ai_assistant.answer_question(self.customer, "查看我的订单", language="zh-hans")
            with self.assertRaises(PermissionDenied):
                ai_assistant.answer_question(AnonymousUser(), "查看订单", language="zh-hans")
            completion.assert_not_called()


    @patch.object(ai_assistant, "_completion", side_effect=AssertionError("Expected live ERP query"))
    def test_price_cart_and_compound_request_use_current_buyer_discount_and_weight(self, completion):
        group = ProductGroup.objects.create(name="牛肉")
        beef = Product.objects.create(group=group, name=group.name, sku="PRIVATE-BEEF", price=10,
                                      stock=7, sold_by_case=True, price_per_pound=True, weight_lb=3, is_listed=True)
        CartItem.objects.create(customer=self.customer, product=beef, quantity=2)
        CustomerDiscount.objects.create(customer=self.customer, percent=15)
        result = ai_assistant.answer_question(self.customer, "牛肉多少钱；我的购物车一共多少钱？", language="zh-hans")
        self.assertEqual(len(result["sources"]), 3)
        self.assertIn(reverse("shop:cart"), [source["url"] for source in result["sources"]])
        self.assertIn("USD 8.50 / 磅", result["answer"])
        self.assertIn("2 箱", result["answer"])
        self.assertIn("USD 51.00", result["answer"])
        self.assertNotIn(beef.sku, result["answer"])
        self.assertNotIn("库存", result["answer"])
        CustomerDiscount.objects.filter(customer=self.customer).update(percent=10)
        latest = ai_assistant.answer_question(self.customer, "What is my cart total?", language="en", history=[result])
        self.assertIn("USD 54.00", latest["answer"])
        self.assertNotIn("51.00", latest["answer"])

    @patch.object(ai_assistant, "_completion", side_effect=AssertionError("Expected live ERP query"))
    def test_multi_order_query_role_bound_and_payment_preview_is_not_a_payment(self, completion):
        own = Order.objects.create(customer=self.customer, total=100, checkout_token=uuid4(),
                                   status=Order.Status.TRANSIT, fulfillment_closed_at=timezone.now(),
                                   settlement_rate=8, settlement_payable=100, settlement_paid=80)
        other = Order.objects.create(customer=self.operator, total=943, checkout_token=uuid4())
        mixed = ai_assistant.answer_question(self.customer, f"查 {own.number} 和 {other.number}", language="zh-hans")
        self.assertEqual(len(mixed["sources"]), 1)
        self.assertIn("已关单 · 待收款", mixed["answer"])
        self.assertIn("实收金额 USD 0.00", mixed["answer"])
        self.assertIn("应收余额 USD 100.00", mixed["answer"])
        self.assertIn("预计折后应付 USD 80.00", mixed["answer"])
        self.assertNotIn("943", mixed["answer"])
        self.assertNotIn(other.number, mixed["answer"])
        self.assertNotIn("query_context", mixed)
        previous = ai_assistant.answer_question(self.customer, f"{own.number} 原来是人民币吗", language="zh-hans")
        Order.objects.filter(pk=own.pk).update(total=80, discount_amount=20, status=Order.Status.CLOSED, closed_at=timezone.now())
        payment = ai_assistant.answer_question(self.customer, "实收多少？", history=[previous], language="zh-hans")
        self.assertIn("实收金额 USD 80.00", payment["answer"])
        self.assertIn("应收余额 USD 0.00", payment["answer"])
        self.assertNotIn("预计折后", payment["answer"])

    @patch.object(ai_assistant, "_completion", side_effect=AssertionError("Expected live ERP query"))
    def test_dual_period_for_all_languages_and_legacy_filter_followups(self, completion):
        for question in ("近 7 天和 30 天的销售额排行", "近 7 天和 30 天的銷售額排行", "Sales rankings for the last 7 and 30 days"):
            data = ai_assistant.answer_question(self.operator, question, language="zh-hans")
            self.assertEqual(len(data["sources"]), 2)
            self.assertEqual(data["query_context"]["arguments"], {"days": 30, "metric": "amount"})
        original = {"query_context": {"name": "sales_ranking", "arguments": {
            "currency": "CNY", "metric": "amount", "days": 30, "page": 2,
        }}}
        new = ai_assistant.answer_question(self.operator, "换成按销量排序", language="zh-hans", history=[original])
        self.assertEqual(new["query_context"]["arguments"], {"currency": "USD", "metric": "units", "days": 30})
        self.assertEqual(original["query_context"]["arguments"]["currency"], "CNY")
        next_page = ai_assistant.answer_question(self.operator, "下一页", language="zh-hans", history=[new])
        self.assertEqual(next_page["query_context"]["arguments"]["page"], 2)
        period = ai_assistant.answer_question(self.operator, "再看看近7天", language="zh-hans", history=[next_page])
        self.assertEqual(period["query_context"]["arguments"], {"currency": "USD", "metric": "units", "days": 7})

    def test_unverified_amounts_and_old_context_are_excluded_but_help_still_works(self):
        old = [{"question": "旧订单", "answer": "CNY 12.00"}, {"question": "旧购物车", "answer": "USD 10.00"}]
        history = [{"question": f"问题{n}", "answer": f"回答{n}"} for n in range(8)]
        with patch.object(ai_assistant, "_completion", return_value={"content": "The order is USD 345."}) as model:
            result = ai_assistant.answer_question(self.customer, "请告诉我订单的详情", language="zh-hans", history=history + old)
            self.assertNotIn("345", result["answer"])
            messages = str(model.call_args.args[0]["messages"])
            self.assertIn("问题2", messages)
            self.assertNotIn("问题1", messages)
            self.assertNotIn("CNY 12.00", messages)
            self.assertNotIn("USD 10.00", messages)
        with patch.object(ai_assistant, "_completion", return_value={"content": "核对订单中的每行小计。"}):
            result = ai_assistant.answer_question(self.customer, "金额怎么算出来的？", language="zh-hans")
            self.assertIn("每行小计", result["answer"])
