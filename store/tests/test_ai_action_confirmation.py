from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.ai_assistant import _history_messages
from store.models import AuditEvent, FeedbackReply, FeedbackThread, Order, Product, ProductGroup, StockMovement


@override_settings(ERP_AI_ENABLED=True, DEEPSEEK_API_KEY="", ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class AssistantActionConfirmationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("ai-approve-admin")
        cls.warehouse = users.create_user("ai-approve-warehouse")
        cls.finance = users.create_user("ai-approve-finance")
        cls.buyer = users.create_user("ai-approve-buyer")
        for actor, name in ((cls.warehouse, WAREHOUSE_GROUP), (cls.finance, FINANCE_GROUP), (cls.buyer, CUSTOMER_GROUP)):
            Group.objects.create(name=name).user_set.add(actor)
        group = ProductGroup.objects.create(name="牛肉")
        cls.product = Product.objects.create(group=group, name=group.name, sku="BEEF-AI", price=16, stock=5, is_listed=True)
        cls.thread = FeedbackThread.objects.create(
            author=cls.buyer, subject="配送时间", body="请问几时送达", origin=FeedbackThread.Origin.CUSTOMER,
        )
        cls.order = Order.objects.create(
            customer=cls.buyer, total=32, status=Order.Status.TRANSIT, checkout_token=uuid4(),
        )

    def propose(self, path, question, *, focus=None, revision=0):
        fields = {"question": question, "revision": revision}
        if focus:
            fields["focus"] = focus
        page = self.client.post(path, fields, follow=True)
        self.assertContains(page, 'id="assistant-confirmation"')
        return page.context["action_preview"]["token"]

    def finish(self, path, token, *, focus=None, action="confirm_action"):
        fields = {"confirmation_token": token, "action": action}
        if focus:
            fields["focus"] = focus
        return self.client.post(path, fields, follow=True)

    def test_stock_is_confirmed_once_and_tied_to_actor(self):
        self.client.force_login(self.warehouse)
        url = reverse("factory:assistant")
        token = self.propose(url, "给 SKU BEEF-AI 增加库存 10")
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 5)
        other = Client()
        other.force_login(self.admin)
        other.post(url, {"action": "confirm_action", "confirmation_token": token})
        self.assertFalse(StockMovement.objects.exists())

        self.finish(url, token)
        self.finish(url, token)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 15)
        self.assertEqual(StockMovement.objects.filter(product=self.product).count(), 1)

        next_token = self.propose(url, "BEEF-AI 减少库存 2", revision=2)
        Product.objects.filter(pk=self.product.pk).update(stock=18)
        stale = self.finish(url, next_token)
        self.assertContains(stale, "数据已变化")
        self.finish(url, next_token, action="cancel_action")
        self.finish(url, next_token)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 18)
        self.assertEqual(StockMovement.objects.filter(product=self.product).count(), 1)

    def test_support_is_separate_and_an_unconfirmed_reply_does_not_send(self):
        url = reverse("factory:assistant")
        self.client.force_login(self.warehouse)
        self.assertEqual(self.client.get(url, {"focus": "support"}).status_code, 403)
        self.client.force_login(self.admin)
        listing = self.client.post(url, {"focus": "support", "question": "哪些客户会话待回复？", "revision": 0}, follow=True)
        self.assertContains(listing, "配送时间")
        token = self.propose(url, f"回复客服会话 #{self.thread.pk}：周五发货", focus="support", revision=1)
        self.assertFalse(FeedbackReply.objects.exists())
        self.finish(url, token)
        self.assertFalse(FeedbackReply.objects.exists())
        self.finish(url, token, focus="support")
        self.finish(url, token, focus="support")
        self.assertEqual(list(FeedbackReply.objects.values_list("body", flat=True)), ["周五发货"])

    def test_finance_note_changes_no_order_amount_or_status(self):
        url = reverse("finance:assistant")
        self.client.force_login(self.finance)
        cookie = settings.SESSION_COOKIE_NAME
        self.client.cookies[cookie + "_finance"] = self.client.cookies[cookie].value
        token = self.propose(url, f"给订单 {self.order.number} 记录对账备注：已通知财务核对")
        self.order.refresh_from_db()
        self.assertEqual(self.order.finance_note, "")
        self.finish(url, token)
        order_page = self.client.get(reverse("finance:order_detail", args=[self.order.pk]))
        self.assertContains(order_page, "已通知财务核对")
        self.order.refresh_from_db()
        self.assertEqual((self.order.total, self.order.status), (32, Order.Status.TRANSIT))
        self.assertTrue(AuditEvent.objects.filter(actor=self.finance, target_id=self.order.pk).exists())
        self.client.force_login(self.buyer)
        self.assertNotContains(self.client.get(reverse("shop:order_detail", args=[self.order.pk])), "已通知财务核对")

    def test_review_and_support_data_are_not_sent_as_external_history(self):
        safe = {"question": "查牛肉", "answer": "牛肉有货"}
        turns = [
            safe,
            {"question": "回复内容", "answer": "已确认", "draft": {"state": "applied"}},
            {"question": "哪些会话待回复", "answer": "客户留言标题", "local_only": True},
        ]
        self.assertEqual([message["content"] for message in _history_messages(turns)], list(safe.values()))
