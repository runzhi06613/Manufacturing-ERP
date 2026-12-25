from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import translation

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.ai_assistant import AssistantError
from store.ai_guides import workflow_guide
from store.models import AssistantConversation


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AssistantViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("assistant-admin")
        cls.warehouse = users.create_user("assistant-warehouse")
        cls.warehouse.groups.add(Group.objects.create(name=WAREHOUSE_GROUP))
        cls.customer = users.create_user("assistant-customer")
        cls.customer.groups.add(Group.objects.create(name=CUSTOMER_GROUP))

    def setUp(self):
        self.factory_url = reverse("factory:assistant")
        self.shop_url = reverse("shop:assistant")

    @translation.override("zh-hans")
    def test_discount_guidance_matches_rate_forms_and_permissions(self):
        for query, target, phrases in (
            ("怎么给不同客户设置不同折扣？", "customers", ["客户默认折数", "专属价", "单品折扣", "优惠不叠加"]),
            ("如何给单品打折？", "products", ["单品折数", "8.5 折", "85%"]),
            ("客戶下單後怎麼打折？", "orders", ["应付款", "实际收款", "确认结单才入账"]),
        ):
            answer, links = workflow_guide(self.admin, query)
            self.assertNotIn("金额或百分比", answer)
            for phrase in phrases:
                self.assertIn(phrase, answer)
            self.assertTrue(links[0]["url"].startswith(reverse("factory:" + target)))
        answer, links = workflow_guide(self.warehouse, "怎么填客户默认折数？")
        self.assertIn("工厂管理员", answer)
        self.assertFalse(links)

    @translation.override("zh-hans")
    def test_return_guidance_is_specific_to_role_and_receipt(self):
        for question in ("部分签收后怎么整单退货？", "簽收後如何取消訂單？"):
            answer, _ = workflow_guide(self.warehouse, question)
            for keyword in ("尚未关单", "累计实际退仓", "新增退仓", "确认整单退货", "应收归零"):
                self.assertIn(keyword, answer)
            customer_answer, _ = workflow_guide(self.customer, question)
            self.assertIn("联系工厂客服", customer_answer)
            self.assertNotIn("确认整单退货", customer_answer)
            self.assertNotIn("待出库", customer_answer)
        pending, _ = workflow_guide(self.warehouse, "客户未签收能取消订单吗？")
        self.assertIn("取消订单", pending)
        self.assertNotIn("确认整单退货", pending)
        receipt, _ = workflow_guide(self.warehouse, "怎么做收货核对？")
        self.assertIn("修正发货与收货", receipt)
        self.assertNotIn("核对送达数量", receipt)

    def test_return_guidance_english_and_traditional_chinese(self):
        for lang, query, staff_steps, customer_steps, before, before_steps in [
            ("en", "How do I return the entire order after partial receipt?",
             "cumulative quantity", "Contact factory support", "How can I cancel an order before delivery?",
             "cannot cancel a shipped order directly"),
            ("zh-hant", "部分簽收後如何整單退貨？", "累計實際退倉", "聯繫工廠客服",
             "尚未簽收如何取消訂單？", "客戶端無法直接取消"),
        ]:
            with self.subTest(lang=lang), translation.override(lang):
                answer, links = workflow_guide(self.warehouse, query)
                self.assertIn(staff_steps, answer)
                self.assertTrue(links[0]["url"].startswith(reverse("factory:orders")))
                customer, links = workflow_guide(self.customer, query)
                self.assertIn(customer_steps, customer)
                self.assertNotIn(staff_steps, customer)
                self.assertTrue(links[0]["url"].startswith(reverse("shop:orders")))
                pending, _ = workflow_guide(self.customer, before)
                self.assertIn(before_steps, pending)

    def test_workspaces_require_their_own_role(self):
        for url, login_name in ((self.factory_url, "factory_login"), (self.shop_url, "shop_login")):
            self.assertRedirects(self.client.get(url), f"{reverse(login_name)}?next={url}")

        customer = Client()
        customer.force_login(self.customer)
        self.assertContains(customer.get(self.shop_url), 'href="/shop/assistant/" aria-current="page"')
        self.assertEqual(customer.get(self.factory_url).status_code, 403)
        self.assertEqual(customer.post(self.factory_url, {"question": "今日的销量"}).status_code, 403)

        for user in (self.admin, self.warehouse):
            factory = Client()
            factory.force_login(user)
            response = factory.get(self.factory_url)
            self.assertContains(response, 'href="/factory/assistant/" aria-current="page"')
            self.assertEqual("怎么开通客户账号？" in response.context["assistant_examples"], user == self.admin)
            self.assertEqual(factory.get(self.shop_url).status_code, 403)

    @patch("store.ai_views.answer_question")
    def test_post_requires_csrf_and_safely_displays_answer_and_trusted_sources(self, ask):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.customer)
        csrf_client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        source_url = reverse("shop:purchase_summary")
        ask.return_value = {
            "answer": '<b>Example</b>\n<a href="https://untrusted.example/">Open this</a>',
            "sources": [{"url": source_url, "label": "<em>Purchase summary</em>"}],
        }

        response = csrf_client.get(self.shop_url)
        self.assertContains(response, 'aria-describedby="id_question_helptext"')
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(csrf_client.post(self.shop_url, {"question": "What did I buy?"}).status_code, 403)
        ask.assert_not_called()

        token = csrf_client.cookies[settings.CSRF_COOKIE_NAME].value
        response = csrf_client.post(self.shop_url, {
            "question": "What did I buy?", "revision": 0, "csrfmiddlewaretoken": token,
        }, follow=True)
        self.assertContains(response, "&lt;b&gt;Example&lt;/b&gt;\n&lt;a href=&quot;https://untrusted.example/&quot;&gt;")
        self.assertNotContains(response, 'href="https://untrusted.example/"')
        self.assertContains(response, f'href="{source_url}"')
        self.assertContains(response, "&lt;em&gt;Purchase summary&lt;/em&gt;")
        self.assertIn("no-store", response.headers["Cache-Control"])
        ask.assert_called_once_with(self.customer, "What did I buy?", language="en", history=[])

    @patch("store.ai_views.answer_question")
    def test_examples_prefill_without_sending_and_invalid_input_stays_local(self, ask):
        self.client.force_login(self.warehouse)
        known = "今天一共出了多少货？"
        response = self.client.get(self.factory_url, {"example": known})
        self.assertEqual(response.context["form"]["question"].value(), known)
        response = self.client.get(self.factory_url, {"example": "unrecognized"})
        self.assertIsNone(response.context["form"]["question"].value())

        for question in (" ", "字" * 2001):
            response = self.client.post(self.factory_url, {"question": question, "revision": 0})
            self.assertTrue(response.context["form"].has_error("question"))
        ask.assert_not_called()
        ask.return_value = {"answer": "收到", "sources": []}
        question = "长问题" + "字" * 1997
        self.assertEqual(self.client.post(self.factory_url, {"question": question, "revision": 0}).status_code, 302)
        self.assertEqual(ask.call_args.args[1], question)

    @patch("store.ai_views.answer_question")
    def test_setup_and_provider_errors_have_recoverable_states(self, ask):
        self.client.force_login(self.admin)
        with override_settings(ERP_AI_ENABLED=False):
            response = self.client.post(self.factory_url, {"question": "销售记录", "revision": 0})
        self.assertContains(response, "AI 助手待启用")
        self.assertNotContains(response, 'name="question"')
        ask.assert_not_called()

        ask.side_effect = AssistantError("助手暂时不可用，请稍后重试。")
        response = self.client.post(self.factory_url, {"question": "销售记录", "revision": 0})
        self.assertContains(response, "助手暂时不可用，请稍后重试。")
        self.assertEqual(response.context["form"]["question"].value(), "销售记录")

    @patch("store.ai_views.answer_question")
    def test_followup_keeps_previous_turn_and_only_resets_current_account(self, ask):
        first_query = {"name": "sales_ranking", "arguments": {"q": "BUN-1", "days": 7}}
        old_url = reverse("factory:sales", query={"q": "BUN-1", "days": 7})
        new_url = reverse("factory:sales", query={"q": "BUN-1", "days": 30})
        ask.side_effect = [
            {"answer": "近 7 天 7 件", "sources": [{"label": "销量统计", "url": old_url}], "query_context": first_query},
            {"answer": "近 30 天 20 件", "sources": [{"label": "销量统计", "url": new_url}],
             "query_context": {"name": "sales_ranking", "arguments": {"q": "BUN-1", "days": 30}}},
        ]
        self.client.force_login(self.warehouse)
        first = self.client.post(self.factory_url, {"question": "BUN-1 近 7 天销量", "revision": 0})
        self.assertEqual(first.status_code, 302)
        self.assertEqual(first.url, self.factory_url + "#assistant-latest")
        first_page = self.client.get(self.factory_url)
        self.assertContains(first_page, "近 7 天 7 件")
        self.assertEqual(first_page.context["assistant_revision"], 1)

        followup = self.client.post(self.factory_url, {"question": "改成30天", "revision": 1}, follow=True)
        self.assertContains(followup, "改成30天")
        self.assertContains(followup, "近 7 天 7 件")
        self.assertContains(followup, "近 30 天 20 件")
        self.assertContains(followup, 'href="' + old_url.replace("&", "&amp;") + '"')
        self.assertContains(followup, 'href="' + new_url.replace("&", "&amp;") + '"')
        self.assertEqual(ask.call_args.kwargs["history"][-1]["query_context"], first_query)

        other = Client()
        other.force_login(self.admin)
        self.assertNotContains(other.get(self.factory_url), "BUN-1")
        other.force_login(self.customer)
        self.assertNotContains(other.get(self.shop_url), "BUN-1")
        self.assertEqual(ask.call_count, 2)

        cleared = self.client.post(self.factory_url, {"action": "reset", "revision": 2}, follow=True)
        self.assertNotContains(cleared, "BUN-1")
        self.assertEqual(cleared.context["assistant_turns"], [])
        self.assertEqual(ask.call_count, 2)

    @patch("store.ai_views.answer_question")
    def test_concurrent_update_does_not_revive_reset_conversation(self, ask):
        self.client.force_login(self.warehouse)
        ask.return_value = {"answer": "旧对话", "sources": []}
        self.assertEqual(self.client.post(self.factory_url, {"question": "旧问题", "revision": 0}).status_code, 302)

        def finish_after_reset(*args, **kwargs):
            AssistantConversation.objects.filter(user=self.warehouse, workspace="factory").update(turns=[], revision=2)
            return {"answer": "过时回答", "sources": []}

        ask.side_effect = finish_after_reset
        response = self.client.post(self.factory_url, {"question": "还没提交的追问", "revision": 1})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.context["assistant_turns"], [])
        self.assertEqual(response.context["form"]["question"].value(), "还没提交的追问")
        self.assertEqual(int(response.context["form"]["revision"].value()), 2)
