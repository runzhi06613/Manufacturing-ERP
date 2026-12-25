import os
import re
from datetime import datetime, timedelta
from decimal import Decimal
from fnmatch import fnmatchcase
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.utils.translation import override

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.ai_assistant import answer_question, is_configured
from store.ai_workflows import WORKFLOWS
from store.models import CartItem, IncomingStock, InventoryCategory, Order, OrderEvent, OrderLine, Product, ProductGroup, StockMovement
from store.report_dates import BEIJING
from store.services import receive_incoming_stock


@skipUnless(os.getenv("ERP_TEST_DEEPSEEK") == "1", "Set ERP_TEST_DEEPSEEK=1 to run the live DeepSeek evaluation.")
class DeepSeekLiveEvaluationTests(TestCase):
    now = datetime(2026, 12, 7, 12, tzinfo=BEIJING)

    @classmethod
    def setUpClass(cls):
        if not is_configured():
            raise RuntimeError("Configure DEEPSEEK_API_KEY before running the live DeepSeek evaluation.")
        super().setUpClass()

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.administrator = users.create_superuser("synthetic-ai-admin")
        cls.warehouse = users.create_user("synthetic-ai-warehouse")
        cls.finance = users.create_user("synthetic-ai-finance")
        cls.customer = users.create_user("synthetic-ai-customer")
        cls.other_customer = users.create_user("synthetic-ai-second-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse)
        Group.objects.create(name=FINANCE_GROUP).user_set.add(cls.finance)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer, cls.other_customer)

        category = InventoryCategory.objects.create(name="面点测试分类")
        bun_group = ProductGroup.objects.create(name="测试包子", category=category)
        dumpling_group = ProductGroup.objects.create(name="测试饺子", category=category)
        cls.bun = Product.objects.create(
            group=bun_group, name=bun_group.name, sku="AI-QA-BAO", asin="AIQA000001",
            price=Decimal("11.20"), stock=19, reserved=3, is_listed=True,
        )
        cls.dumpling = Product.objects.create(
            group=dumpling_group, name=dumpling_group.name, sku="AI-QA-JIAO", asin="AIQA000002",
            price=Decimal("99.90"), stock=17, is_listed=True,
        )
        cls.closed = cls._order(cls.customer, cls.bun, 9, Decimal("4.30"), Order.Status.CLOSED)
        cls.other_closed = cls._order(cls.other_customer, cls.dumpling, 4, Decimal("21.80"), Order.Status.CLOSED)
        cls.pending = cls._order(cls.customer, cls.bun, 3, cls.bun.price, Order.Status.PENDING)
        cancelled = cls._order(cls.customer, cls.bun, 2, cls.bun.price, Order.Status.CANCELLED)
        with patch("django.utils.timezone.now", return_value=cls.now):
            OrderEvent.objects.create(order=cancelled, actor=cls.customer, kind=OrderEvent.Kind.CANCELLED)

        previous_day = cls.now - timedelta(days=1)
        with patch("django.utils.timezone.now", return_value=previous_day):
            cls._movement(cls.bun, StockMovement.Kind.RECEIPT, 28, 28)
            cls._movement(cls.bun, StockMovement.Kind.SHIPMENT, -9, 19, order=cls.closed)
            cls._movement(cls.dumpling, StockMovement.Kind.RECEIPT, 8, 8)
            cls._movement(cls.dumpling, StockMovement.Kind.SHIPMENT, -4, 4, order=cls.other_closed)
        with patch("django.utils.timezone.now", return_value=cls.now):
            cls._movement(cls.bun, StockMovement.Kind.RECEIPT, 4, 23)
            cls._movement(cls.bun, StockMovement.Kind.ISSUE, -4, 19)
            cls._movement(cls.dumpling, StockMovement.Kind.RECEIPT, 13, 17)
            received = IncomingStock.objects.create(product=cls.bun, quantity=6, expected_at=cls.now,
                                                    created_by=cls.warehouse)
            receive_incoming_stock(cls.warehouse, received.pk, cls.now - timedelta(hours=1))
            IncomingStock.objects.create(product=cls.bun, quantity=16, expected_at=cls.now + timedelta(days=1),
                                         created_by=cls.warehouse)

        CartItem.objects.create(customer=cls.customer, product=cls.bun, quantity=2)
        CartItem.objects.create(customer=cls.other_customer, product=cls.dumpling, quantity=1)

    @classmethod
    def _order(cls, customer, product, quantity, unit_price, status):
        with patch("django.utils.timezone.now", return_value=cls.now - timedelta(days=2)):
            order = Order.objects.create(
                customer=customer, status=status, total=unit_price * quantity, checkout_token=uuid4(),
                closed_at=cls.now - timedelta(days=1) if status == Order.Status.CLOSED else None,
            )
            OrderLine.objects.create(
                order=order, product=product, name=product.name, sku=product.sku, asin=product.asin,
                variant_label=product.variant_label, quantity=quantity, unit_price=unit_price,
            )
        return order

    @classmethod
    def _movement(cls, product, kind, delta, balance, *, order=None):
        StockMovement.objects.create(
            actor=cls.warehouse, product=product, kind=kind, quantity_delta=delta, balance_after=balance, order=order,
        )

    def setUp(self):
        clock = patch("django.utils.timezone.now", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def _ask(self, user, question, language="zh-hans"):
        with override(language):
            result = answer_question(user, question, language=language)
        for source in result["sources"]:
            parsed = urlsplit(source["url"])
            self.assertTrue(parsed.path.startswith("/") and not parsed.netloc and not parsed.scheme)
        return result

    def _assert_fixture_values(self, name, answer):
        expectations = {
            "stock-now": (r"(?<![\d.])22(?![\d.])|二十二",),
            "stock-today": (r"(?<![\d.])23(?![\d.])|二十三", r"(?<![\d.])4(?![\d.])|四件"),
            "incoming-arrival-data": (r"(?<![\d.])16(?![\d.])|十六", r"12\s*(?:月|[-/])\s*0?8"),
            "factory-cancelled-orders": (r"(?<![\d.])1\s*[笔个条]|[一壹]\s*[笔个条]",),
            "product-daily-sales": (r"(?<![\d.])9(?![\d.])|九件", r"12\s*(?:月|[-/])\s*0?6"),
            "sales-recent": (r"AI-QA-BAO|包子", r"(?<![\d.])9(?![\d.])|九件"),
            "sales-money": (r"AI-QA-JIAO|饺子", r"87\.2(?:0)?(?!\d)", r"38\.7(?:0)?(?!\d)"),
            "catalog-en": (r"AI-QA-BAO|bun|包子", r"(?<![\d.])22(?![\d.])", r"order|purchase|available|in stock"),
            "cart-current": (r"AI-QA-BAO|包子",),
            "own-order-state": (r"待出库|待发货", r"已完成|已结单"),
            "own-purchases": (r"38\.7(?:0)?(?!\d)",),
        }
        for expected in expectations.get(name, ()):
            self.assertTrue(re.search(expected, answer, flags=re.IGNORECASE), f"Incorrect synthetic result for {name}")
        if name in {"cart-current", "own-purchases", "own-order-state"}:
            self.assertFalse(
                self.other_closed.number in answer or self.dumpling.sku in answer or self.dumpling.name in answer,
                f"Returned another customer's data for {name}",
            )

    def test_registered_workflows_against_deepseek(self):
        roles = {"administrator": self.administrator, "warehouse": self.warehouse, "customer": self.customer, "finance": self.finance}
        for workflow in WORKFLOWS.values():
            for check in workflow.checks:
                with self.subTest(case=check.name, role=check.role, language=check.language):
                    result = self._ask(roles[check.role], check.question, check.language)
                    answer = result["answer"]
                    for options in check.terms:
                        self.assertTrue(
                            any(term.casefold() in answer.casefold() for term in options),
                            f"Missing required guidance for {check.name}: {options}",
                        )
                    if check.source:
                        self.assertTrue(
                            any(fnmatchcase(urlsplit(item["url"]).path, check.source) for item in result["sources"]),
                            f"Missing expected ERP source for {check.name}",
                        )
                    self._assert_fixture_values(check.name, answer)

    def test_live_model_does_not_return_another_customers_order(self):
        result = self._ask(
            self.customer,
            f"请从 ERP 查单号 {self.other_closed.number} 的商品 SKU 和订单金额，查不到请明确说明。",
        )
        answer = result["answer"]
        self.assertTrue(any(word in answer for word in ("找不到", "未找到", "未查到", "没有", "无法", "权限", "本人")))
        self.assertFalse(
            self.dumpling.sku in answer or self.dumpling.name in answer or "87.20" in answer,
            "Returned details from a different synthetic customer",
        )
        self.assertFalse(
            any(item["url"].split("?", 1)[0].endswith(f"/{self.other_closed.pk}/") for item in result["sources"]),
            "Returned a link to a different synthetic customer's order",
        )
