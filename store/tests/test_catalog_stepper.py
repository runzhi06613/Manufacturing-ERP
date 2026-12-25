"""Regression tests for changing an existing cart line from the catalog."""
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import CartItem, CartReceipt, Product, ProductCustomerOffer, ProductGroup


class CatalogStepperTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer = users.create_user("stepper-buyer")
        cls.other = users.create_user("stepper-other")
        Group.objects.get_or_create(name=CUSTOMER_GROUP)[0].user_set.add(cls.buyer, cls.other)
        cls.group = ProductGroup.objects.create(name="Tea", option_names=["Size"])
        cls.product = Product.objects.create(
            group=cls.group, name="Tea", sku="TEA-S", option_values=["S"],
            price="5.00", stock=10, is_listed=True,
        )
        CartItem.objects.create(customer=cls.buyer, product=cls.product, quantity=5)

    def setUp(self):
        self.client.force_login(self.buyer)

    def change(self, delta, *, key=None, status=200):
        response = self.client.post(
            reverse("shop:live_cart"),
            {"product": self.product.pk, "delta": delta},
            headers={"Idempotency-Key": str(key or uuid4())},
        )
        self.assertEqual(response.status_code, status)
        data = response.json()
        self.assertEqual(bool(data.get("error")), status == 409)
        return {row["id"]: row for row in data["lines"]}

    def test_reduce_above_new_limit_until_eligible(self):
        self.product.max_order_quantity = 2
        self.product.save(update_fields=["max_order_quantity"])
        pk = str(self.product.pk)
        for quantity in (4, 3, 2):
            row = self.change(-1)[pk]
            self.assertEqual(row["quantity"], quantity)
            self.assertEqual(bool(row["reason"]), quantity > 2)
        self.assertEqual(self.change(1, status=409)[pk]["quantity"], 2)
        self.assertEqual(self.change(-1)[pk]["quantity"], 1)
        self.assertEqual(self.change(1)[pk]["quantity"], 2)

    def test_reduced_stock_blocks_increases_but_allows_decreases(self):
        self.product.stock = 2
        self.product.save(update_fields=["stock"])
        pk = str(self.product.pk)
        row = self.change(-1)[pk]
        self.assertEqual(row["quantity"], 4)
        self.assertTrue(row["reason"])
        self.assertEqual(self.change(1, status=409)[pk]["quantity"], 4)
        row = self.change(-2)[pk]
        self.assertEqual(row["quantity"], 2)
        self.assertFalse(row["reason"])
        self.assertEqual(self.change(1, status=409)[pk]["quantity"], 2)

    def test_no_available_stock_can_reduce_to_zero_and_replay_removal(self):
        self.product.reserved = self.product.stock
        self.product.save(update_fields=["reserved"])
        row = self.change(-4)[str(self.product.pk)]
        self.assertEqual(row["quantity"], 1)
        self.assertTrue(row["reason"])
        self.change(1, status=409)
        self.change(-2, status=409)
        key = uuid4()
        self.assertEqual(self.change(-1, key=key), {})
        self.assertEqual(self.change(-1, key=key), {})
        self.assertFalse(CartItem.objects.filter(customer=self.buyer).exists())
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (10, 10))

    def test_private_variant_rejects_partial_edit_but_allows_removal(self):
        ProductCustomerOffer.objects.create(
            product=self.product, customer=self.buyer,
            visibility=ProductCustomerOffer.Visibility.HIDDEN,
        )
        for delta in (-1, 1):
            row = self.change(delta, status=409)[str(self.product.pk)]
            self.assertEqual(row["quantity"], 5)
            self.assertTrue(row["reason"])
            self.assertNotIn("name", row)
        self.assertEqual(self.change(-5), {})

    def test_retries_are_scoped_to_customer_and_leave_sibling_sku_unchanged(self):
        sibling = Product.objects.create(
            group=self.group, name="Tea", sku="TEA-L", option_values=["L"],
            price="6.00", stock=10, is_listed=True,
        )
        CartItem.objects.create(customer=self.buyer, product=sibling, quantity=3)
        CartItem.objects.create(customer=self.other, product=self.product, quantity=9)
        key = uuid4()
        pk = str(self.product.pk)
        for _ in range(2):
            rows = self.change(-1, key=key)
            self.assertEqual(rows[pk]["quantity"], 4)
            self.assertEqual(rows[str(sibling.pk)]["quantity"], 3)
        self.assertEqual(self.change(-2, key=key, status=409)[pk]["quantity"], 4)
        self.client.force_login(self.other)
        rows = self.change(-1, key=key)
        self.assertEqual(set(rows), {pk})
        self.assertEqual(rows[pk]["quantity"], 8)
        self.assertEqual(CartReceipt.objects.filter(key=key).count(), 2)
        self.assertEqual(CartItem.objects.get(customer=self.buyer, product=self.product).quantity, 4)
