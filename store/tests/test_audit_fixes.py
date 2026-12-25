from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.ai_assistant import answer_question
from store.models import AssistantUsage, AuditEvent, Order, Product, ProductGroup, RestockRequest, StockMovement
from store.services import cancel_customer_order, change_stock, checkout_direct, ship_order_part, transition_order


def create_stock_and_users():
    users = get_user_model().objects
    manager = users.create_superuser("validation-manager")
    buyer = users.create_user("validation-buyer")
    other = users.create_user("validation-other")
    Group.objects.create(name=CUSTOMER_GROUP).user_set.add(buyer, other)
    group = ProductGroup.objects.create(name="验收商品")
    item = Product.objects.create(
        group=group, name=group.name, sku="VALIDATION", asin="AUDIT00001",
        price=Decimal("8.00"), is_listed=True, units_per_case=12,
    )
    change_stock(manager, item.pk, StockMovement.Kind.RECEIPT, 10)
    item.refresh_from_db()
    return manager, buyer, other, item


def order_for(buyer, item, quantity):
    return checkout_direct(
        buyer, item.pk, quantity, item.price, uuid4(), sku=item.sku, asin=item.asin,
        variant_label="", delivery_note="从二号门收货",
    )


class AuditFixTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager, cls.buyer, cls.other, cls.item = create_stock_and_users()

    def test_fifo_shortage_and_cancellation_are_consistent(self):
        first = order_for(self.buyer, self.item, 4)
        second = order_for(self.other, self.item, 4)
        change_stock(self.manager, self.item.pk, StockMovement.Kind.COUNT, 5)
        self.assertFalse(first.has_shortage)
        self.assertTrue(second.has_shortage)
        transition_order(self.manager, first.pk, "transit")
        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.reserved), (1, 4))
        cancel_customer_order(self.other, second.pk, "重下此单")
        self.assertEqual(second.events.get(kind="cancelled").note, "重下此单")
        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.reserved), (1, 0))

    def test_zero_difference_counts_are_audited_without_inventory_movement(self):
        token = uuid4()
        for _ in range(2):
            self.assertIsNone(change_stock(self.manager, self.item.pk, StockMovement.Kind.COUNT, 10, token=token))
        self.assertEqual(AuditEvent.objects.filter(action="stock_count").count(), 1)
        self.assertFalse(self.item.stock_movements.filter(kind="count").exists())

    def test_receipt_case_conversion_is_shown_and_draft_is_private(self):
        self.client.force_login(self.manager)
        response = self.client.post(reverse("factory:receipt_drafts"), {"document": "SKU VALIDATION 2 箱"})
        page = self.client.get(response.url)
        self.assertEqual(page.context["formset"].forms[0].initial["quantity"], 24)
        self.assertContains(page, "× 12")
        self.item.refresh_from_db()
        self.assertEqual(self.item.stock, 10)

    @override_settings(ERP_CUSTOMER_RESTOCK_ENABLED=True)
    def test_restock_close_requires_reason_and_customer_cannot_withdraw_another_demand(self):
        demand = RestockRequest.objects.create(
            customer=self.buyer, product=self.item, sku=self.item.sku, asin=self.item.asin,
            quantity=25, submission_token=uuid4(),
        )
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reverse("shop:restock_withdraw", args=[demand.pk])).status_code, 404)
        self.client.force_login(self.manager)
        close_url = reverse("factory:restock_close", args=[demand.pk])
        self.client.post(close_url, {})
        demand.refresh_from_db()
        self.assertFalse(demand.resolution)
        self.client.post(close_url, {"note": "本周停产"})
        demand.refresh_from_db()
        self.assertEqual(demand.resolution, RestockRequest.Resolution.CLOSED)
        self.client.force_login(self.buyer)
        detail = self.client.get(reverse("shop:restock_detail", args=[demand.pk]))
        self.assertContains(detail, "本周停产")

    @override_settings(DEEPSEEK_API_KEY="fake-test-key", ERP_AI_PER_HOUR=1)
    def test_ai_answers_today_shipment_from_ledger_and_limits_each_account(self):
        first = order_for(self.buyer, self.item, 4)
        transition_order(self.manager, first.pk, "transit")
        with patch("store.ai_assistant._completion") as model:
            answer = answer_question(self.manager, "今天一共出了多少货？", language="zh-hans")
        model.assert_not_called()
        self.assertIn("4 件", answer["answer"])
        self.assertTrue(answer["sources"][0]["url"].startswith("/factory/orders/stock/"))
        self.client.force_login(self.manager)
        url = reverse("factory:assistant")
        first_request = self.client.post(url, {"question": "今天一共出了多少货？", "revision": 0})
        self.assertEqual(first_request.status_code, 302)
        second_request = self.client.post(url, {"question": "今天一共出了多少货？", "revision": 1})
        self.assertEqual(second_request.status_code, 429)
        self.assertEqual(AssistantUsage.objects.filter(user=self.manager).count(), 1)


class SplitShipmentConcurrencyTests(TransactionTestCase):
    def test_parallel_form_replay_posts_one_batch_and_cancels_only_the_balance(self):
        manager, buyer, _other, item = create_stock_and_users()
        source = order_for(buyer, item, 7)
        line = source.lines.get()
        sync = Barrier(2)
        token = uuid4()

        def send():
            try:
                sync.wait(timeout=5)
                return ship_order_part(manager, source.pk, {line.pk: 3}, token, revision=source.warehouse_revision).pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(send) for _ in range(2)]
            first, second = [future.result(timeout=10) for future in futures]

        self.assertEqual(first, second)
        shipped = Order.objects.get(pk=first)
        source.refresh_from_db()
        self.assertEqual((source.lines.get().quantity, source.total), (4, Decimal("32.00")))
        self.assertEqual((shipped.lines.get().quantity, shipped.total), (3, Decimal("24.00")))
        self.assertEqual(shipped.delivery_note, "从二号门收货")
        self.assertEqual(shipped.stock_movements.get().quantity_delta, -3)
        cancel_customer_order(buyer, source.pk, "取消余量")
        transition_order(manager, first, "close")
        item.refresh_from_db()
        self.assertEqual((item.stock, item.reserved), (7, 0))
