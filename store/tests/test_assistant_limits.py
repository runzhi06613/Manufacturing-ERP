from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from store.ai_usage import UsageLimit, track_usage
from store.ai_views import AssistantQuestionForm
from store.models import AssistantUsage


class LongerQuestionTests(SimpleTestCase):
    def test_long_question_limits_at_input_and_validation(self):
        for length in (601, 1999, 2000, 2001):
            with self.subTest(length=length):
                form = AssistantQuestionForm({"revision": 0, "question": "查" * length})
                self.assertEqual(form.is_valid(), length <= 2000)
                self.assertEqual(int(form["question"].field.widget.attrs["maxlength"]), 2000)


class AssistantUsageTests(TestCase):
    @override_settings(ERP_AI_PER_HOUR=60, ERP_AI_PER_DAY=100)
    def test_sixtieth_allowed_usage_stays_per_account(self):
        User = get_user_model()
        first = User.objects.create(username="first")
        second = User.objects.create(username="second")
        AssistantUsage.objects.bulk_create([AssistantUsage(user=first) for _ in range(59)])
        with track_usage(first):
            pass
        with self.assertRaises(UsageLimit), track_usage(first):
            self.fail("Hour limit did not apply")
        with track_usage(second):
            pass
        self.assertEqual(AssistantUsage.objects.filter(user=first).count(), 60)
        self.assertEqual(AssistantUsage.objects.filter(user=second).count(), 1)
