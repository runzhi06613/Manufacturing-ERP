from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.ai_assistant import AssistantError
from store.ai_views import MAX_HISTORY_ENTRIES
from store.models import AssistantConversation, AssistantHistoryEntry, Product, ProductGroup
from store.report_dates import BEIJING


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AssistantHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.customer = users.objects.create_user("history-reader")
        cls.other = users.objects.create_user("different-history-reader")
        cls.warehouse = users.objects.create_user("warehouse-history-reader")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer, cls.other)
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse)
        cls.conversation = AssistantConversation.objects.create(user=cls.customer, workspace="customer")
        cls.other_conversation = AssistantConversation.objects.create(user=cls.other, workspace="customer")
        cls.warehouse_conversation = AssistantConversation.objects.create(user=cls.warehouse, workspace="factory")

    def setUp(self):
        self.url = reverse("shop:assistant")
        self.client.force_login(self.customer)

    def test_history_search_uses_beijing_dates_and_excludes_other_accounts(self):
        day = timezone.localdate(timezone=BEIJING)
        midnight = datetime.combine(day, time.min, BEIJING)
        self.conversation.history_entries.create(
            question="我的订单", answer="X92 完成", answered_at=midnight,
        )
        self.conversation.history_entries.create(
            question="X92", answer="昨天的结果", answered_at=midnight - timedelta(seconds=1),
        )
        self.conversation.history_entries.create(
            question="X92", answer="较早的记录", answered_at=None,
        )
        self.other_conversation.history_entries.create(
            question="X92", answer="其他客户", answered_at=midnight,
        )
        self.warehouse_conversation.history_entries.create(
            question="X92", answer="仓库记录", answered_at=midnight,
        )

        response = self.client.get(self.url, {"history": "1", "q": " x92 "})
        self.assertEqual([item.answer for item in response.context["assistant_history_page"]], [
            "X92 完成", "昨天的结果", "较早的记录",
        ])
        self.assertIn("no-store", response.headers["Cache-Control"])
        response = self.client.get(self.url, {
            "history": "1", "q": "x92", "start_date": day.isoformat(), "end_date": day.isoformat(),
        })
        self.assertEqual([item.answer for item in response.context["assistant_history_page"]], ["X92 完成"])
        invalid = self.client.get(self.url, {"history": "1", "start_date": day.isoformat()})
        self.assertTrue(invalid.context["assistant_history_form"].non_field_errors())
        self.assertEqual(list(invalid.context["assistant_history_page"]), [])
        self.assertEqual(self.client.get(reverse("factory:assistant"), {"history": "1"}).status_code, 403)

        self.client.force_login(self.warehouse)
        response = self.client.get(reverse("factory:assistant"), {"history": "1", "q": "x92"})
        self.assertEqual([item.answer for item in response.context["assistant_history_page"]], ["仓库记录"])

    def test_legacy_customer_answer_and_jump_hide_exact_codes_without_changing_saved_entries(self):
        group = ProductGroup.objects.create(name="可樂", asin="HIST000001")
        product = Product.objects.create(group=group, name=group.name, sku="HIST-COLA", price=5, stock=10, is_listed=True)
        source = {"label": f"{group.name} · {product.sku}",
                  "url": reverse("shop:catalog", query={"q": product.sku})}
        content = {"question": "我想查可樂", "answer": f"可樂 · {product.sku} · {group.asin} · 20.00",
                   "sources": [source]}
        entry = self.conversation.history_entries.create(**content)
        AssistantConversation.objects.filter(pk=self.conversation.pk).update(turns=[content])

        response = self.client.get(self.url, {"history": "1"})
        self.assertContains(response, "可樂")
        self.assertContains(response, "20.00")
        self.assertNotContains(response, product.sku)
        self.assertNotContains(response, group.asin)
        entry.refresh_from_db()
        self.assertEqual(entry.answer, content["answer"])
        self.assertEqual(entry.sources, [source])

    @patch("store.ai_views.answer_question")
    def test_successful_answers_are_kept_through_reset_and_capped(self, ask):
        old_time = timezone.now() - timedelta(days=1)
        AssistantHistoryEntry.objects.bulk_create(
            AssistantHistoryEntry(
                conversation=self.conversation,
                question=f"问题 {index + 1}",
                answer="之前的答案",
                answered_at=old_time,
            )
            for index in range(MAX_HISTORY_ENTRIES)
        )
        source = {"label": "消费合集", "url": reverse("shop:purchase_summary")}
        ask.return_value = {"answer": "刚完成的答案", "sources": [source]}
        post = self.client.post(self.url, {"question": "刚问的问题", "revision": 0})
        self.assertEqual(post.url, f"{self.url}#assistant-latest")
        history = self.conversation.history_entries
        self.assertEqual(history.count(), MAX_HISTORY_ENTRIES)
        self.assertFalse(history.filter(question="问题 1").exists())
        saved = history.first()
        self.assertEqual((saved.question, saved.answer, saved.sources), ("刚问的问题", "刚完成的答案", [source]))
        self.assertIsNotNone(saved.answered_at)

        self.client.post(self.url, {"action": "reset", "revision": 1})
        response = self.client.get(self.url, {"history": "1", "page": "2"})
        self.assertEqual(response.context["assistant_turns"], [])
        page = response.context["assistant_history_page"]
        self.assertEqual(page.number, 2)
        self.assertEqual(len(page), 10)
        self.assertEqual(page.paginator.count, MAX_HISTORY_ENTRIES)
        self.assertTrue(history.filter(pk=saved.pk).exists())

        self.client.post(self.url, {"question": "新的对话", "revision": 2})
        self.assertEqual(ask.call_args.kwargs["history"], [])

    @patch("store.ai_views.answer_question")
    def test_provider_failures_and_stale_revisions_do_not_add_entries(self, ask):
        ask.side_effect = AssistantError("引擎出错")
        failed = self.client.post(self.url, {"question": "失败的问题", "revision": 0})
        self.assertTrue(failed.context["form"].non_field_errors())

        def finish_after_reset(*args, **kwargs):
            AssistantConversation.objects.filter(pk=self.conversation.pk).update(revision=1)
            return {"answer": "之前的回复", "sources": []}

        ask.side_effect = finish_after_reset
        stale = self.client.post(self.url, {"question": "迟到的问题", "revision": 0})
        self.assertEqual(stale.status_code, 409)
        self.assertFalse(self.conversation.history_entries.exists())
