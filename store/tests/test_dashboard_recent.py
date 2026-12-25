import re
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from store.access import WAREHOUSE_GROUP
from store.models import Order, Product, ProductGroup, StockMovement


class DashboardRecentRecordsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.worker = users.create_user("recent-records-worker")
        cls.customer = users.create_user("recent-records-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker)
        group = ProductGroup.objects.create(name="Recent records item")
        cls.product = Product.objects.create(group=group, name=group.name, sku="RECENT-1", asin="RECENT0001", price=8)

    def setUp(self):
        self.client.force_login(self.worker)

    def order(self):
        return Order.objects.create(customer=self.customer, checkout_token=uuid4(), total=8)

    def movement(self, note):
        return StockMovement.objects.create(
            product=self.product, actor=self.worker, kind=StockMovement.Kind.RECEIPT,
            quantity_delta=1, balance_after=2, note=note,
        )

    def section(self, response, name):
        match = re.search(
            rf'<section\b[^>]*aria-labelledby="dashboard-recent-{name}-title"[^>]*>(.*?)</section>',
            response.text, re.S,
        )
        self.assertIsNotNone(match, name)
        return match[1]

    def test_each_section_places_only_older_rows_in_its_closed_disclosure(self):
        earlier_order = self.order()
        latest_order = self.order()
        self.movement("Earlier inventory note")
        self.movement("Latest inventory note")
        response = self.client.get(reverse("factory:dashboard"))

        for name, earlier, latest in (
            ("orders", earlier_order.number, latest_order.number),
            ("movements", "Earlier inventory note", "Latest inventory note"),
        ):
            with self.subTest(section=name):
                preview, disclosure = self.section(response, name).split(
                    '<details class="dashboard-disclosure dashboard-recent-disclosure">', 1,
                )
                self.assertIn(latest, preview)
                self.assertNotIn(earlier, preview)
                self.assertIn(earlier, disclosure)
                self.assertNotIn(latest, disclosure)

    def test_sections_without_additional_records_have_no_disclosure(self):
        self.order()
        response = self.client.get(reverse("factory:dashboard"))
        for name in ("orders", "movements"):
            with self.subTest(section=name):
                self.assertNotIn("dashboard-recent-disclosure", self.section(response, name))
