from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase
from django.utils.translation import override


class AssistantActionPreviewTemplateTests(SimpleTestCase):
    def test_card_only_exposes_confirmation_controls_and_escapes_proposed_text(self):
        request = RequestFactory().get("/factory/assistant/?focus=support")
        request.user = AnonymousUser()
        preview = {
            "token": "preview-token",
            "title": "客服回复",
            "target": "会话 #12",
            "changes": [{"label": "回复", "before": 0, "after": '<a href="/fake">内容</a>\n第二行'}],
        }
        with override("zh-hans"):
            markup = render_to_string(
                "store/ai_action_preview.html", {"preview": preview, "assistant_focus": "support"}, request,
            )
        self.assertIn('method="post" action="/factory/assistant/#assistant-confirmation"', markup)
        self.assertIn('name="csrfmiddlewaretoken"', markup)
        self.assertIn('name="focus" value="support"', markup)
        self.assertIn('name="confirmation_token" value="preview-token"', markup)
        self.assertIn('name="action" value="confirm_action"', markup)
        self.assertIn('name="action" value="cancel_action"', markup)
        self.assertIn('class="assistant-change-value">0</p>', markup)
        self.assertIn('&lt;a href=&quot;/fake&quot;&gt;内容&lt;/a&gt;\n第二行', markup)
        self.assertNotIn('href="/fake"', markup)
