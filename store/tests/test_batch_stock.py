from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import Product, ProductGroup, StockAdjustmentBatch, StockMovement
from store.services import adjust_group_stock


class GroupStockAdjustmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.warehouse_user = users.create_user("batch-stock-operator")
        cls.customer = users.create_user("batch-stock-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse_user)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        cls.group = ProductGroup.objects.create(name="包子", option_names=["包装数量"])
        other_group = ProductGroup.objects.create(name="馒头")
        cls.first = Product.objects.create(
            group=cls.group, name="包子", sku="BATCH-1", asin="BASTOCK001",
            option_values=["1个"], stock=12, reserved=2, price="10.00",
        )
        cls.second = Product.objects.create(
            group=cls.group, name="包子", sku="BATCH-2", asin="BASTOCK002",
            option_values=["2个"], stock=5, reserved=4, price="20.00",
        )
        cls.unselected = Product.objects.create(
            group=cls.group, name="包子", sku="BATCH-3", asin="BASTOCK003",
            option_values=["3个"], stock=6, price="30.00",
        )
        cls.outside = Product.objects.create(
            group=other_group, name="馒头", sku="BATCH-4", asin="BASTOCK004",
            stock=20, price="15.00",
        )

    def setUp(self):
        self.adjustment_url = reverse("factory:group_stock_adjustment", args=[self.group.pk])
        self.warehouse = Client()
        self.warehouse.force_login(self.warehouse_user)

    def inventory(self):
        return dict(Product.objects.values_list("sku", "stock"))

    def test_increase_and_decrease_each_selected_sku_with_balanced_movements(self):
        selected = [self.first.pk, self.second.pk]
        receipt = self.warehouse.post(self.adjustment_url, {
            "product_ids": selected,
            "kind": StockMovement.Kind.RECEIPT,
            "quantity": 3,
            "token": uuid4(),
            "note": "同批入库",
        })
        self.assertEqual(receipt.status_code, 302)
        self.assertEqual(self.inventory(), {"BATCH-1": 15, "BATCH-2": 8, "BATCH-3": 6, "BATCH-4": 20})

        issue = self.warehouse.post(self.adjustment_url, {
            "product_ids": selected,
            "kind": StockMovement.Kind.ISSUE,
            "quantity": 2,
            "token": uuid4(),
            "note": "同批出库",
        })
        self.assertEqual(issue.status_code, 302)
        self.assertEqual(self.inventory(), {"BATCH-1": 13, "BATCH-2": 6, "BATCH-3": 6, "BATCH-4": 20})
        self.assertEqual(StockAdjustmentBatch.objects.count(), 2)
        movements = StockMovement.objects.order_by("pk").values_list(
            "product__sku", "kind", "quantity_delta", "balance_after", "note",
        )
        self.assertEqual(list(movements), [
            ("BATCH-1", StockMovement.Kind.RECEIPT, 3, 15, "同批入库"),
            ("BATCH-2", StockMovement.Kind.RECEIPT, 3, 8, "同批入库"),
            ("BATCH-1", StockMovement.Kind.ISSUE, -2, 13, "同批出库"),
            ("BATCH-2", StockMovement.Kind.ISSUE, -2, 6, "同批出库"),
        ])
        self.assertTrue(
            all(batch.movements.count() == 2 for batch in StockAdjustmentBatch.objects.all())
        )

    def test_other_group_sku_is_rejected_without_changes(self):
        before = self.inventory()
        with self.assertRaises(ValidationError):
            adjust_group_stock(
                self.warehouse_user, self.group.pk, [self.first.pk, self.outside.pk],
                StockMovement.Kind.RECEIPT, 3, uuid4(),
            )
        self.assertEqual(self.inventory(), before)
        self.assertFalse(StockMovement.objects.exists())
        self.assertFalse(StockAdjustmentBatch.objects.exists())

    def test_insufficient_unreserved_stock_rolls_back_every_selected_sku(self):
        before = self.inventory()
        with self.assertRaises(ValidationError):
            adjust_group_stock(
                self.warehouse_user, self.group.pk, [self.first.pk, self.second.pk],
                StockMovement.Kind.ISSUE, 2, uuid4(),
            )
        self.assertEqual(self.inventory(), before)
        self.assertEqual(Product.objects.get(pk=self.second.pk).reserved, 4)
        self.assertFalse(StockMovement.objects.exists())
        self.assertFalse(StockAdjustmentBatch.objects.exists())

    def test_replayed_token_does_not_repeat_movement_and_rejects_changed_quantity(self):
        token = uuid4()
        original = adjust_group_stock(
            self.warehouse_user, self.group.pk, [self.first.pk, self.second.pk],
            StockMovement.Kind.RECEIPT, 3, token, note="同一次提交",
        )
        repeated = adjust_group_stock(
            self.warehouse_user, self.group.pk, [self.second.pk, self.first.pk],
            StockMovement.Kind.RECEIPT, 3, token, note="同一次提交",
        )
        self.assertEqual(repeated.pk, original.pk)
        with self.assertRaises(ValidationError):
            adjust_group_stock(
                self.warehouse_user, self.group.pk, [self.first.pk, self.second.pk],
                StockMovement.Kind.RECEIPT, 4, token, note="同一次提交",
            )
        self.assertEqual(self.inventory(), {"BATCH-1": 15, "BATCH-2": 8, "BATCH-3": 6, "BATCH-4": 20})
        self.assertEqual(StockAdjustmentBatch.objects.count(), 1)
        self.assertEqual(original.movements.count(), 2)

    def test_page_defaults_to_group_variants_and_rejects_customer_posts(self):
        response = self.warehouse.get(self.adjustment_url)
        self.assertEqual(response.status_code, 200)
        selected = response.context["form"]["product_ids"].value()
        self.assertEqual({int(pk) for pk in selected}, {self.first.pk, self.second.pk, self.unselected.pk})
        self.assertNotContains(response, self.outside.sku)

        customer = Client()
        customer.force_login(self.customer)
        self.assertEqual(customer.get(self.adjustment_url).status_code, 403)
        rejected = customer.post(self.adjustment_url, {
            "product_ids": [self.first.pk], "kind": StockMovement.Kind.RECEIPT,
            "quantity": 1, "token": uuid4(),
        })
        self.assertEqual(rejected.status_code, 403)
        self.assertFalse(StockMovement.objects.exists())
