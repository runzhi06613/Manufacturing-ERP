"""Settlement answers must match the current, role-visible order on every turn."""
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.utils import timezone

from store.access import CUSTOMER_GROUP, FINANCE_GROUP
from store.ai_assistant import answer_question
from store.models import Order


@override_settings(ERP_AI_ENABLED=True, DEEPSEEK_API_KEY="test-only")
class SettlementRateAnswers(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.customer = users.create_user("rate-customer")
        cls.other = users.create_user("rate-other")
        cls.admin = users.create_superuser("rate-warehouse")
        cls.reader = users.create_user("rate-finance")
        Group.objects.get_or_create(name=CUSTOMER_GROUP)[0].user_set.add(cls.customer, cls.other)
        Group.objects.get_or_create(name=FINANCE_GROUP)[0].user_set.add(cls.reader)
        cls.order = Order.objects.create(
            customer=cls.customer, checkout_token=uuid4(), status=Order.Status.TRANSIT, total=110,
            tax_amount=10, settlement_rate=Decimal("8.500"), settlement_payable=110, settlement_paid=Decimal("93.50"),
        )

    def ask(self, user, text, *history, lang="zh-hans"):
        with patch("store.ai_assistant._completion", side_effect=AssertionError("Must use fresh ERP data")):
            return answer_question(user, text, language=lang, history=history)

    def test_three_roles_requery_preview_and_posted_discount(self):
        roles = self.customer, self.admin, self.reader
        histories = {}
        for role in roles:
            first = self.ask(role, self.order.number)
            histories[role] = self.ask(role, "这笔订单打几折？", first)
            preview = histories[role]["answer"]
            for value in ("预计结算折扣 8.5 折", "预计结算减免（含税） USD 16.50", "预计折后应付 USD 93.50",
                          "应收余额 USD 110.00", "实收金额 USD 0.00"):
                self.assertIn(value, preview)
        Order.objects.filter(pk=self.order.pk).update(
            status=Order.Status.CLOSED, closed_at=timezone.now(), total="93.50", tax_amount="8.50", discount_amount=15,
        )
        for role in roles:
            for question in ("几折？", "打了几折？", "折扣率是多少？", "折扣呢？", "實收多少？"):
                result = self.ask(role, question, histories[role])
                answer = result["answer"]
                for value in (self.order.number, "结算折扣 8.5 折", "结算减免（含税） USD 16.50",
                              "税前订单折扣金额 USD 15.00", "销售税 USD 8.50", "实收金额 USD 93.50",
                              "应收余额 USD 0.00"):
                    self.assertIn(value, answer)
                self.assertNotIn("预计", answer)
                histories[role] = result
            self.assertIn("8.5", self.ask(role, "打幾折？", result, lang="zh-hant")["answer"])
            self.assertIn("8.5", self.ask(role, "What was the discount rate?", result, lang="en")["answer"])

    def test_full_waiver_full_price_and_exact_factor_even_if_amount_was_rounded(self):
        previous = self.ask(self.admin, self.order.number)
        for rate, paid, display in (("0.000", "0.00", "0"), ("10.000", "110.00", "10"), ("8.555", "94.11", "8.555")):
            Order.objects.filter(pk=self.order.pk).update(settlement_rate=rate, settlement_paid=paid)
            answer = self.ask(self.admin, "几折？", previous)["answer"]
            self.assertIn(f"预计结算折扣 {display} 折", answer)
            self.assertIn("预计折后应付 USD " + paid, answer)
            self.assertIn("应收余额 USD 110.00", answer)

    def test_no_rate_and_amount_only_legacy_discount(self):
        orders = Order.objects.filter(pk=self.order.pk)
        orders.update(settlement_rate=None, settlement_payable=None, settlement_paid=None)
        first = self.ask(self.customer, self.order.number)
        self.assertIn("无结算折扣", first["answer"])
        orders.update(status=Order.Status.CLOSED, closed_at=timezone.now(), total=88,
                      settlement_payable=110, settlement_paid=88, discount_amount=20, tax_amount=8)
        legacy = self.ask(self.customer, "那打几折？", first)["answer"]
        self.assertIn("未记录结算折数", legacy)
        self.assertIn("结算减免（含税） USD 22.00", legacy)
        self.assertNotIn("8 折", legacy)

    def test_no_leakage_across_customer_pending_order_or_cancellation(self):
        other = self.ask(self.other, f"这笔订单 {self.order.number} 打几折？")
        self.assertFalse(other["sources"])
        self.assertNotIn("8.5", other["answer"])
        self.assertIn("请先说明", self.ask(self.other, "几折？", other)["answer"])
        orders = Order.objects.filter(pk=self.order.pk)
        orders.update(status=Order.Status.PENDING)
        self.assertFalse(self.ask(self.reader, self.order.number)["sources"])
        own = self.ask(self.customer, f"这笔订单 {self.order.number} 打几折？")
        self.assertIn("预计结算折扣 8.5 折", own["answer"])
        orders.update(status=Order.Status.CANCELLED)
        answer = self.ask(self.customer, "打几折？", own)["answer"]
        self.assertNotIn("折", answer)
        self.assertIn("应收余额 USD 0.00", answer)
