import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store import ai_assistant
from store.access import CUSTOMER_GROUP, FINANCE_GROUP
from store.ai_queries import run_tool, tool_specs
from store.models import AssistantConversation, AssistantHistoryEntry, InventoryCategory, Order, OrderDeliveryReceipt, OrderEvent, OrderLine, Product, ProductGroup


@override_settings(DEEPSEEK_API_KEY="mock-finance-test", ERP_AI_ENABLED=True)
class FinanceAssistantTests(TestCase):
    password = "Synthetic-finance-password-59"

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.reader = users.create_user("finance-ai-reader", password=cls.password)
        cls.other_reader = users.create_user("finance-ai-other", password=cls.password)
        cls.customer = users.create_user("finance-ai-customer-private")
        cls.admin = users.create_superuser("finance-ai-administrator")
        Group.objects.create(name=FINANCE_GROUP).user_set.add(cls.reader, cls.other_reader)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)

        category = InventoryCategory.objects.create(name="冷冻点心")
        group = ProductGroup.objects.create(name="当前商品名称", category=category)
        product = Product.objects.create(group=group, name=group.name, sku="FIN-01", asin="FINTEST001", price=99)
        now = timezone.now()
        cls.closed = cls.order(Order.Status.CLOSED, "USD", 128, now - timedelta(days=1))
        cls.older = cls.order(Order.Status.CLOSED, "USD", 62, now - timedelta(days=15))
        cls.shipped = cls.order(Order.Status.TRANSIT, "USD", 46)
        cls.pending = cls.order(Order.Status.PENDING, "USD", 90)
        event = OrderEvent.objects.create(order=cls.shipped, actor=cls.admin, kind=OrderEvent.Kind.TRANSIT)
        OrderEvent.objects.filter(pk=event.pk).update(created_at=now - timedelta(days=17))
        for order in (cls.closed, cls.shipped):
            OrderLine.objects.create(order=order, product=product, name="下单时的包子", sku=product.sku,
                                     asin=product.asin, variant_label="包装数量: 2个", quantity=2, unit_price=23)

    @classmethod
    def order(cls, status, currency, total, closed_at=None):
        return Order.objects.create(customer=cls.customer, total=total, currency=currency,
                                    checkout_token=uuid4(), status=status, closed_at=closed_at)

    def login(self, browser, reader):
        response = browser.post(reverse("finance_login"), {"username": reader.username, "password": self.password})
        self.assertEqual(response["Location"], reverse("finance:dashboard"))

    def test_finance_orders_open_read_only_details_from_both_lists(self):
        self.login(self.client, self.reader)
        dashboard = self.client.get(reverse("finance:dashboard"), {"currency": "USD", "due": "1"})
        transit_url = reverse("finance:order_detail", args=[self.shipped.pk])
        self.assertContains(dashboard, transit_url)
        self.assertContains(dashboard, self.closed.number)
        dashboard = self.client.get(reverse("finance:dashboard"))
        completed_url = reverse("finance:order_detail", args=[self.closed.pk])
        self.assertContains(dashboard, completed_url)
        for url, section in ((transit_url, "receivables"), (completed_url, "flow")):
            detail = self.client.get(url)
            for value in ("下单时的包子", "冷冻点心", "包装数量: 2个", "FIN-01"):
                self.assertContains(detail, value)
            self.assertEqual(detail.context["back_url"], f"/finance/#{section}")
            self.assertEqual(self.client.post(url).status_code, 405)
        self.assertEqual(self.client.get(reverse("finance:order_detail", args=[self.pending.pk])).status_code, 404)

    def test_only_finance_tools_run_and_results_only_contain_finance_fields(self):
        names = {item["function"]["name"] for item in tool_specs(self.reader)}
        self.assertEqual(names, {"erp_page", "finance_ledger", "finance_receivables", "finance_order", "product_search"})
        with self.assertRaises(PermissionDenied):
            run_tool(self.reader, "order_history", {"order_number": self.pending.number})
        with self.assertRaises(PermissionDenied):
            run_tool(self.customer, "finance_order", {"order_number": self.closed.number})
        with self.assertRaises(PermissionDenied):
            run_tool(self.reader, "erp_page", {"destination": "products"})
        ledger, links = run_tool(self.reader, "finance_ledger", {"days": 30})
        self.assertEqual(ledger["totals_by_currency"], [
            {"amount": "190.00", "orders": 2, "currency": "USD"},
        ])
        self.assertEqual(links[0]["url"], "/finance/ledger/?period=30d&currency=USD#flow")
        due, links = run_tool(self.reader, "finance_receivables", {"status": "due", "currency": "USD"})
        self.assertEqual(due["rows"][0]["order_number"], self.shipped.number)
        self.assertEqual(due["rows"][0]["settlement_status"], "due")
        self.assertEqual(links[0]["url"], "/finance/?due=1&currency=USD#receivables")
        result, links = run_tool(self.reader, "finance_order", {"order_number": self.closed.number})
        self.assertEqual(result["rows"][0]["current_category"], "冷冻点心")
        self.assertNotIn(self.customer.username, json.dumps([ledger, result, due]))
        self.assertEqual(links[0]["url"], reverse("finance:order_detail", args=[self.closed.pk]))
        self.assertFalse(run_tool(self.reader, "finance_order", {"order_number": self.pending.number})[0]["found"])

    def test_finance_followup_updates_period_and_history_is_private(self):
        self.login(self.client, self.reader)
        view = reverse("finance:assistant")
        self.assertContains(self.client.get(view), "现在哪些货款已到期")
        tool_call = {"content": None, "tool_calls": [{
            "id": "finance-test", "type": "function",
            "function": {"name": "finance_ledger", "arguments": '{"days":7,"currency":"USD"}'},
        }]}
        with patch.object(ai_assistant, "_completion", side_effect=[tool_call, {"content": "首次财务查询"},
                                                                     {"content": "不应再发起第二次模型查询"}]) as completion:
            self.assertEqual(self.client.post(view, {"question": "近7天美元结单流水", "revision": 0}).status_code, 302)
            self.assertEqual(self.client.post(view, {"question": "改成30天", "revision": 1}).status_code, 302)
        self.assertEqual(completion.call_count, 2)
        history = AssistantHistoryEntry.objects.filter(conversation__user=self.reader,
                                                       conversation__workspace=AssistantConversation.Workspace.FINANCE)
        self.assertEqual(history.count(), 2)
        link = history.first().sources[0]["url"]
        self.assertEqual(parse_qs(urlsplit(link).query), {"period": ["30d"], "currency": ["USD"]})
        self.assertEqual(urlsplit(link).path, "/finance/ledger/")
        self.assertEqual(urlsplit(link).fragment, "flow")
        self.assertIn("USD 190.00", history.first().answer)
        self.assertNotIn("CNY", history.first().answer)
        self.assertContains(self.client.get(view, {"history": "1"}), "USD 190.00")

        other = Client()
        self.login(other, self.other_reader)
        self.assertNotContains(other.get(view, {"history": "1"}), "USD 190.00")

    @patch.object(ai_assistant, "_completion", side_effect=AssertionError("Expected ERP reporting"))
    def test_daily_finance_questions_and_stale_currency_get_verified_usd_reports(self, completion):
        for question in ("近7天已结单的订单金额是多少？", "近7天已結單的訂單金額是多少？",
                         "What is the value of orders closed in the past 7 days?", "近7天RMB已结单订单金额是多少？"):
            result = ai_assistant.answer_question(self.reader, question, language="zh-hans")
            self.assertIn("USD 128.00", result["answer"])
            self.assertIn("/finance/ledger/", result["sources"][0]["url"])
        due = ai_assistant.answer_question(self.reader, "现在哪些货款已到期？按美元汇总。", language="zh-hans")
        self.assertIn("USD 46.00", due["answer"])
        self.assertNotIn(self.pending.number, due["answer"])
        with self.assertRaises(ValueError):
            run_tool(self.reader, "finance_ledger", {"currency": "CNY"})

    def test_receipt_snapshot_does_not_override_subsequent_posted_discount(self):
        event = OrderEvent.objects.create(order=self.closed, actor=self.admin, kind=OrderEvent.Kind.TRANSIT)
        OrderDeliveryReceipt.objects.create(
            order=self.closed, actor=self.admin, shipment=event, outcome="confirmed", original_total=180, final_total=160,
            original_discount=0, final_discount=0, lines=[], fingerprint="receipt",
        )
        Order.objects.filter(pk=self.closed.pk).update(settlement_payable=160, settlement_paid=128, discount_amount=32)
        result, _ = run_tool(self.reader, "finance_order", {"order_number": self.closed.number})
        self.assertEqual((result["order_value"], result["paid_usd"], result["balance_usd"]), ("128.00", "128.00", "0.00"))
        self.assertEqual((result["payable_usd"], result["discount_usd"]), ("160.00", "32.00"))
