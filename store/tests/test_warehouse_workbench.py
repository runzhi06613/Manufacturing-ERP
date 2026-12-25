from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import IncomingStock, Order, OrderLine, Product, ProductGroup, StockAdjustmentBatch, StockMovement


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class WarehouseWorkbenchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        warehouse_group = Group.objects.create(name=WAREHOUSE_GROUP)
        customer_group = Group.objects.create(name=CUSTOMER_GROUP)
        cls.warehouse = users.objects.create_user("warehouse-operator")
        cls.warehouse.groups.add(warehouse_group)
        cls.other_operator = users.objects.create_user("other-operator")
        cls.other_operator.groups.add(warehouse_group)
        cls.buyer = users.objects.create_user("warehouse-buyer")
        cls.buyer.groups.add(customer_group)
        group_a = ProductGroup.objects.create(name="盘点餐盒", asin="WARE000001")
        group_b = ProductGroup.objects.create(name="盘点纸袋", asin="WARE000002")
        cls.box = Product.objects.create(group=group_a, name=group_a.name, sku="COUNT-BOX",
                                         price=10, stock=8, reserved=2, is_listed=True)
        cls.bag = Product.objects.create(group=group_b, name=group_b.name, sku="COUNT-BAG",
                                         price=5, stock=0, is_listed=True)
        now = timezone.now()
        cls.due = IncomingStock.objects.create(
            product=cls.bag, quantity=9, expected_at=now - timedelta(days=1), created_by=cls.warehouse,
        )
        IncomingStock.objects.create(
            product=cls.bag, quantity=6, expected_at=now + timedelta(days=1), created_by=cls.warehouse,
        )
        cls.order = Order.objects.create(customer=cls.buyer, total=20, checkout_token=uuid4())
        OrderLine.objects.create(order=cls.order, product=cls.box, quantity=2, unit_price=10,
                                 name=cls.box.name, sku=cls.box.sku, asin=group_a.asin)

    def setUp(self):
        self.client.force_login(self.warehouse)
        self.workbench = reverse("factory:warehouse_workbench")
        self.stocktake = reverse("factory:warehouse_stocktake")
        self.confirm = reverse("factory:warehouse_stocktake_confirm")

    def preview(self):
        return self.client.post(self.stocktake, {
            f"count_{self.box.pk}": 7, f"count_{self.bag.pk}": 4, "note": "盘点核对",
        })

    def test_workbench_connects_current_warehouse_queues(self):
        response = self.client.get(self.workbench)
        self.assertContains(response, "仓储工作台")
        self.assertEqual(response.context["incoming_totals"], {"total": 2, "due": 1})
        self.assertContains(response, reverse("factory:incoming_detail", args=[self.due.pk]))
        self.assertContains(response, "美东")
        self.assertContains(response, "美西")
        self.assertEqual(response.context["stock_totals"], {"on_hand": 8, "reserved": 2, "available": 6, "out": 1, "low": 1})
        self.assertEqual(response.context["outbound_totals"]["pending"], 1)
        self.assertContains(response, reverse("factory:order_detail", args=[self.order.pk]))

    def test_preview_is_read_only_and_confirm_is_idempotent(self):
        page = self.preview()
        self.assertContains(page, "核对盘点差异")
        self.assertEqual({row["sku"]: row["delta"] for row in page.context["rows"]}, {"COUNT-BOX": -1, "COUNT-BAG": 4})
        self.assertFalse(StockMovement.objects.exists())
        self.assertEqual(Product.objects.get(pk=self.box.pk).stock, 8)
        token = page.context["quote"]

        response = self.client.post(self.confirm, {"quote": token})
        self.assertRedirects(response, self.stocktake + "?page=1")
        self.assertEqual(list(
            StockMovement.objects.order_by("quantity_delta").values_list("kind", "quantity_delta", "balance_after"),
        ), [(StockMovement.Kind.COUNT, -1, 7), (StockMovement.Kind.COUNT, 4, 4)])
        self.assertEqual(Product.objects.get(pk=self.box.pk).reserved, 2)
        self.assertEqual(StockAdjustmentBatch.objects.filter(actor=self.warehouse).count(), 2)

        Product.objects.filter(pk=self.box.pk).update(stock=10)
        self.client.post(self.confirm, {"quote": token})
        self.assertEqual(Product.objects.get(pk=self.box.pk).stock, 10)
        self.assertEqual(StockMovement.objects.count(), 2)

    def test_stale_snapshot_blocks_the_entire_batch(self):
        token = self.preview().context["quote"]
        Product.objects.filter(pk=self.box.pk).update(reserved=3)
        response = self.client.post(self.confirm, {"quote": token})
        self.assertContains(response, "请重新核对本批盘点", status_code=409)
        self.assertEqual(Product.objects.get(pk=self.bag.pk).stock, 0)
        self.assertFalse(StockMovement.objects.exists())

    def test_zero_is_a_count_and_blank_rows_are_skipped(self):
        page = self.client.post(self.stocktake, {f"count_{self.box.pk}": 0, f"count_{self.bag.pk}": ""})
        self.assertEqual([row["actual"] for row in page.context["rows"]], [0])
        self.assertContains(page, "低于已占用")
        response = self.client.post(self.confirm, {"quote": page.context["quote"]})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Product.objects.get(pk=self.box.pk).stock, 0)
        self.assertEqual(StockMovement.objects.get().product, self.box)

    def test_confirm_is_bound_to_operator_and_warehouse_access(self):
        token = self.preview().context["quote"]
        self.client.force_login(self.other_operator)
        self.assertRedirects(self.client.post(self.confirm, {"quote": token}), self.stocktake)
        self.assertFalse(StockMovement.objects.exists())
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(self.workbench).status_code, 403)
        self.assertEqual(self.client.get(self.stocktake).status_code, 403)
        self.assertEqual(self.client.post(self.confirm, {"quote": token}).status_code, 403)
