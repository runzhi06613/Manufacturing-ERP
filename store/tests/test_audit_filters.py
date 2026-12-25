from datetime import datetime

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.models import AuditEvent


class AuditFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("audit-manager")
        for role, name in ((WAREHOUSE_GROUP, "Lily-Warehouse"), (FINANCE_GROUP, "finance"), (CUSTOMER_GROUP, "customer")):
            user = users.create_user(name)
            Group.objects.create(name=role).user_set.add(user)
        cls.operator = users.get(username="Lily-Warehouse")

    def setUp(self):
        self.url = reverse("factory:audit_log")
        self.client.force_login(self.admin)

    def create_event(self, *, actor=None, instant=None, **overrides):
        values = {"action": AuditEvent.Action.UPDATE, "target_type": AuditEvent.Target.PRODUCT, "target_id": 17}
        event = AuditEvent.objects.create(actor=actor or self.operator, **(values | overrides))
        if instant:
            AuditEvent.objects.filter(pk=event.pk).update(created_at=datetime.fromisoformat(instant))
        return event

    def test_filters_combine_and_pagination_retains_them(self):
        expected = [self.create_event() for _ in range(41)]
        self.create_event(actor=self.admin)
        self.create_event(action=AuditEvent.Action.CREATE)
        self.create_event(target_type=AuditEvent.Target.PRODUCT_GROUP)
        self.create_event(target_id=171)
        params = {"operator": "lily", "action": "update", "target_type": "product", "target_id": 17}
        response = self.client.get(self.url, params)
        self.assertContains(response, "operator=lily&amp;action=update&amp;target_type=product&amp;target_id=17&amp;page=2")
        self.assertEqual(list(response.context["page"]), list(reversed(expected[1:])))
        page_two = self.client.get(self.url, params | {"page": 2})
        self.assertEqual(list(page_two.context["page"]), [expected[0]])
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_date_filter_and_display_use_pacific_day_across_daylight_saving(self):
        before = self.create_event(instant="2025-03-09T07:59:59+00:00")
        midnight = self.create_event(instant="2025-03-09T08:00:00+00:00")
        last = self.create_event(instant="2025-03-10T06:59:59+00:00")
        after = self.create_event(instant="2025-03-10T07:00:00+00:00")
        response = self.client.get(self.url, {"start_date": "2025-03-09", "end_date": "2025-03-09"})
        self.assertEqual(list(response.context["page"]), [last, midnight])
        self.assertContains(response, "2025-03-09 00:00:00 PST")
        self.assertContains(response, "2025-03-09 23:59:59 PDT")
        self.assertEqual(
            list(self.client.get(self.url, {"end_date": "2025-03-09"}).context["page"]),
            [last, midnight, before],
        )
        self.assertEqual(
            list(self.client.get(self.url, {"start_date": "2025-03-09"}).context["page"]),
            [after, last, midnight],
        )

    def test_invalid_selection_does_not_show_unfiltered_rows(self):
        self.create_event()
        for filters in (
            {"action": "unsupported"},
            {"target_id": "9223372036854775808"},
            {"start_date": "2025-03-10", "end_date": "2025-03-09"},
            {"end_date": "9999-12-31"},
        ):
            with self.subTest(filters=filters):
                response = self.client.get(self.url, filters)
                self.assertContains(response, "请修正筛选条件后再查询。")
                self.assertFalse(list(response.context["page"]))

    def test_only_the_factory_administrator_can_read_operation_logs(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)
        for username in ("Lily-Warehouse", "finance", "customer"):
            with self.subTest(username=username):
                self.client.force_login(get_user_model().objects.get(username=username))
                self.assertEqual(self.client.get(self.url).status_code, 403)
