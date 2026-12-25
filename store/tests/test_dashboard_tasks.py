from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import Currency, IncomingStock, Order, Product, ProductGroup, RestockOffer, RestockRequest


class DashboardTasksTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("tasks-admin")
        cls.warehouse = users.create_user("tasks-warehouse")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse)
        cls.customer = users.create_user("tasks-customer")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        group = ProductGroup.objects.create(name="拣货测试")
        cls.product = Product.objects.create(group=group, name=group.name, sku="TASK-BOX", price=5, is_listed=True)
        now = timezone.now()
        for offset in (-1, 1):
            IncomingStock.objects.create(
                product=cls.product, quantity=5, created_by=cls.warehouse, expected_at=now + timedelta(days=offset),
            )
        cls.pending = cls.create_order(Order.Status.PENDING)
        cls.dispatched = cls.create_order(Order.Status.DISPATCHED)
        cls.create_order(Order.Status.TRANSIT)

    @classmethod
    def create_order(cls, status):
        return Order.objects.create(customer=cls.customer, status=status, total=5, checkout_token=uuid4())

    def demand(self, *, quantity=3, resolution=""):
        return RestockRequest.objects.create(
            customer=self.customer, product=self.product, sku=self.product.sku, asin="",
            quantity=quantity, allow_split=True, submission_token=uuid4(), resolution=resolution,
        )

    def offer(self, demand, quantity, *, order=None):
        return RestockOffer.objects.create(
            demand=demand, author=self.admin, quantity=quantity, unit_price=5, currency=Currency.USD, order=order,
        )

    def test_queues_follow_business_state_and_factory_permissions(self):
        waiting = self.demand()
        noted = self.demand()
        self.offer(noted, 0)
        partially_ordered = self.demand()
        self.offer(partially_ordered, 1, order=self.pending)
        fully_ordered = self.demand(quantity=1)
        self.offer(fully_ordered, 1, order=self.dispatched)
        waiting_customer = self.demand()
        self.offer(waiting_customer, 1)
        self.demand(resolution=RestockRequest.Resolution.CLOSED)

        dashboard = reverse("factory:dashboard")
        followups = reverse("factory:restock_board") + "?followup=1"
        self.client.force_login(self.admin)
        workbench = self.client.get(dashboard)
        self.assertEqual(workbench.context["queue_orders"], {"pending": 1, "dispatched": 1})
        self.assertEqual(workbench.context["incoming_due_count"], 1)
        self.assertEqual(workbench.context["restock_followup_count"], 3)
        self.assertContains(workbench, f'href="{followups}"')
        review = self.client.get(followups)
        self.assertEqual({row["demand"].pk for row in review.context["rows"]}, {waiting.pk, noted.pk, partially_ordered.pk})
        self.offer(partially_ordered, 2)
        self.assertEqual(self.client.get(dashboard).context["restock_followup_count"], 2)

        self.client.force_login(self.warehouse)
        warehouse = self.client.get(dashboard)
        self.assertContains(warehouse, 'data-task="inbound"')
        self.assertNotContains(warehouse, 'data-task="restock"')
        self.assertEqual(self.client.get(followups).status_code, 403)
