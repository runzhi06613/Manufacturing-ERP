from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import IncomingStock, Product, ProductGroup
from store.report_dates import BEIJING


class IncomingReminderTests(TestCase):
    now = datetime(2026, 12, 8, 2, 9, tzinfo=UTC)

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.operator = users.create_user("reminder-warehouse")
        cls.customer = users.create_user("reminder-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.operator)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        group = ProductGroup.objects.create(name="商品档案名称")
        product = Product.objects.create(
            group=group, name=group.name, sku="REMINDER-SKU", asin="ARRIVAL123", price=12,
        )
        cls.past = cls._create_incoming(name="前一批", expected_at=cls.now - timedelta(minutes=1))
        cls.at_time = cls._create_incoming(product=product, expected_at=cls.now)
        cls.at_time_later = cls._create_incoming(name="同一时间登记", expected_at=cls.now)
        cls.future = cls._create_incoming(name="下一批", expected_at=cls.now + timedelta(minutes=5))
        cls.received = cls._create_incoming(
            product=product, expected_at=cls.past.expected_at,
            received_at=cls.now, received_by=cls.operator,
        )

    @classmethod
    def _create_incoming(cls, **fields):
        return IncomingStock.objects.create(quantity=1, created_by=cls.operator, **fields)

    def setUp(self):
        self.enterContext(patch("store.receiving.timezone.now", return_value=self.now))
        self.client.force_login(self.operator)
        self.reminders_url = reverse("factory:incoming_reminders")

    def test_exact_arrival_boundary_is_due_and_received_batches_are_excluded(self):
        response = self.client.get(self.reminders_url, {
            "watch": f"{self.at_time.pk},{self.received.pk},0,-4,１２,9223372036854775808,invalid",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertIn("private", response.headers["Cache-Control"])
        data = response.json()
        self.assertEqual(data["server_now"], self.now.isoformat())
        self.assertEqual(data["due_count"], 3)
        self.assertEqual(
            [item["id"] for item in data["due"]],
            [self.at_time_later.pk, self.at_time.pk, self.past.pk],
        )
        self.assertEqual(data["due"][1], {
            "id": self.at_time.pk,
            "name": self.at_time.product.group.name,
            "url": reverse("factory:incoming_detail", args=[self.at_time.pk]),
            "expected_at": self.now.isoformat(),
        })
        self.assertEqual(data["next_at"], self.future.expected_at.isoformat())
        self.assertEqual(data["watched"], {
            str(self.at_time.pk): {
                "expected_at": self.now.isoformat(),
                "expected_text": "2026-12-08 10:09",
                "expected_eastern_text": "2026-12-07 21:09",
                "expected_pacific_text": "2026-12-07 18:09",
                "received_at": None,
            },
            str(self.received.pk): {
                "expected_at": self.past.expected_at.isoformat(),
                "expected_text": "2026-12-08 10:08",
                "expected_eastern_text": "2026-12-07 21:08",
                "expected_pacific_text": "2026-12-07 18:08",
                "received_at": self.now.isoformat(),
            },
        })

    def test_due_count_is_not_capped_and_watch_ids_are_capped(self):
        for i in range(13):
            self._create_incoming(name=f"补充批次 {i}", expected_at=self.now)
        response = self.client.get(self.reminders_url, {
            "watch": ",".join([str(self.at_time.pk)] * 30 + [str(self.future.pk)]),
        })
        data = response.json()
        self.assertEqual(data["due_count"], 16)
        self.assertEqual(len(data["due"]), 12)
        self.assertEqual(data["due"][0]["name"], "补充批次 12")
        self.assertEqual(list(data["watched"]), [str(self.at_time.pk)])

    def test_watched_times_follow_us_daylight_saving_time(self):
        summer_eta = datetime(2026, 7, 8, 2, 9, tzinfo=UTC)
        batch = self._create_incoming(name="夏季到货", expected_at=summer_eta)
        response = self.client.get(self.reminders_url, {"watch": str(batch.pk)})
        self.assertEqual(response.json()["watched"][str(batch.pk)], {
            "expected_at": summer_eta.isoformat(),
            "expected_text": "2026-07-08 10:09",
            "expected_eastern_text": "2026-07-07 22:09",
            "expected_pacific_text": "2026-07-07 19:09",
            "received_at": None,
        })

    def test_rescheduling_moves_batch_to_future_and_refreshes_watched_time(self):
        new_eta = self.now + timedelta(minutes=3)
        self.assertRedirects(
            self.client.post(reverse("factory:incoming_edit", args=[self.at_time.pk]), {
                "expected_at": timezone.localtime(new_eta, BEIJING).strftime("%Y-%m-%dT%H:%M"),
                "note": "司机延迟",
            }),
            reverse("factory:incoming_detail", args=[self.at_time.pk]),
        )
        data = self.client.get(self.reminders_url, {"watch": str(self.at_time.pk)}).json()
        self.assertEqual(data["due_count"], 2)
        self.assertEqual(data["next_at"], new_eta.isoformat())
        self.assertEqual(data["watched"][str(self.at_time.pk)]["expected_text"], "2026-12-08 10:12")

    def test_due_filter_shows_only_due_pending_items_and_respects_search(self):
        response = self.client.get(reverse("factory:incoming_list"), {"status": "due"})
        self.assertEqual(response.context["arrival_now"], self.now)
        self.assertEqual(response.context["status"], "due")
        self.assertEqual(
            set(response.context["page"].object_list),
            {self.past, self.at_time, self.at_time_later},
        )
        filtered = self.client.get(reverse("factory:incoming_list"), {"status": "due", "q": "前一批"})
        self.assertEqual(list(filtered.context["page"].object_list), [self.past])
        detail = self.client.get(reverse("factory:incoming_detail", args=[self.at_time.pk]))
        self.assertEqual(detail.context["arrival_now"], self.now)

    def test_endpoint_requires_factory_login_and_is_read_only(self):
        self.assertEqual(Client().get(self.reminders_url).status_code, 302)
        self.assertEqual(self.client.post(self.reminders_url).status_code, 405)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(self.reminders_url).status_code, 403)
