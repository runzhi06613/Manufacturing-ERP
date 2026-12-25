"""Customer-scoped quantity limits for the catalog, detail page and shopping cart."""
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP
from store.live_cart import snapshot
from store.models import (
    MAX_QUANTITY, CartItem, CartReceipt, CustomerCategoryRestriction, InventoryCategory,
    Product, ProductCustomerOffer, ProductGroup,
)


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class CartBoundsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer = users.create_user("bounds-buyer")
        cls.other = users.create_user("bounds-other")
        Group.objects.get_or_create(name=CUSTOMER_GROUP)[0].user_set.add(cls.buyer, cls.other)
        cls.url = reverse("shop:live_cart")
        category = InventoryCategory.objects.create(name="Tea")
        cls.group = ProductGroup.objects.create(name="Tea", category=category, option_names=["Size"])
        cls.small = cls.variant("S", stock=16, reserved=12, max_order_quantity=7)
        cls.large = cls.variant("L", stock=25, reserved=3, max_order_quantity=2, sold_by_case=True)
        cls.single = cls.variant("XL", stock=9, reserved=8)
        cls.sold_out = cls.variant("XXL", stock=5, reserved=5)

    @classmethod
    def variant(cls, size, **kwargs):
        return Product.objects.create(
            group=cls.group, name="Tea", sku=f"BOUND-{size}", option_values=[size],
            price="11.50", is_listed=True, **kwargs,
        )

    def setUp(self):
        self.client.force_login(self.buyer)

    def change(self, product, quantity, *, expected=200, key=None):
        response = self.client.post(
            self.url, {"product": product.pk, "delta": quantity},
            headers={"Idempotency-Key": str(key or uuid4())},
        )
        self.assertEqual(response.status_code, expected)
        return response.json()

    def test_total_is_per_sku_and_batch_is_a_single_product_read(self):
        ids = {p.pk for p in [self.small, self.large, self.single, self.sold_out]}
        expected = {str(self.small.pk): 7, str(self.large.pk): 2,
                    str(self.single.pk): MAX_QUANTITY, str(self.sold_out.pk): 0}
        with self.assertNumQueries(2):
            self.assertEqual(snapshot(self.buyer, bound_ids=ids)["bounds"], expected)
        CartItem.objects.create(customer=self.buyer, product=self.small, quantity=3)
        CartItem.objects.create(customer=self.other, product=self.small, quantity=2)
        with self.assertNumQueries(2):
            self.assertEqual(snapshot(self.buyer, bound_ids=ids)["bounds"], expected)
        response = self.client.get(self.url, {"bounds": ",".join(map(str, ids))})
        self.assertIn("no-store", response["Cache-Control"])
        data = response.json()
        self.assertEqual(data["bounds"], expected)
        self.assertEqual(len(data["lines"]), 1)
        line = data["lines"][0]
        self.assertEqual((line["maxQuantity"], line["quantity"]), (7, 3))
        self.assertFalse(line.keys() & {"stock", "reserved", "available_stock", "sku", "asin", "cost"})
        original = self.client.get(self.url).json()
        self.assertNotIn("bounds", original)
        self.assertEqual(original["lines"], data["lines"])
        self.assertEqual(original["revision"], data["revision"])
        self.assertFalse(CartReceipt.objects.exists())

    def test_hidden_lines_never_get_metadata_and_unauthorized_ids_are_omitted(self):
        CartItem.objects.create(customer=self.buyer, product=self.small, quantity=1)
        ProductCustomerOffer.objects.create(
            customer=self.buyer, product=self.small, visibility=ProductCustomerOffer.Visibility.HIDDEN,
        )
        Product.objects.filter(pk=self.large.pk).update(customers_only=True)
        Product.objects.filter(pk=self.single.pk).update(is_listed=False)
        query = {"bounds": f"{self.small.pk},{self.large.pk},{self.single.pk},{self.sold_out.pk}"}
        state = self.client.get(self.url, query).json()
        self.assertEqual(state["bounds"], {str(self.sold_out.pk): 0})
        self.assertEqual(set(state["lines"][0]), {"id", "quantity", "reason"})
        self.assertEqual(self.change(self.small, 1, expected=409)["bounds"], {})
        self.assertEqual(self.change(self.small, -1)["bounds"], {})
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url, query).json()["bounds"],
                         {str(self.small.pk): 7, str(self.sold_out.pk): 0})
        CustomerCategoryRestriction.objects.create(customer=self.other, category=self.group.category)
        self.assertEqual(self.client.get(self.url, query).json()["bounds"], {})
        self.client.force_login(self.buyer)
        ProductGroup.objects.filter(pk=self.group.pk).update(deleted_at=timezone.now())
        self.assertEqual(self.client.get(self.url, query).json()["bounds"], {})

    def test_rejected_add_hides_balance_even_without_cart_line_and_replay_is_safe(self):
        pk = str(self.small.pk)
        self.assertEqual(self.client.get(self.url, {"bounds": pk}).json()["bounds"], {pk: 7})
        Product.objects.filter(pk=self.small.pk).update(reserved=14)
        conflict = self.change(self.small, 4, expected=409)
        self.assertEqual(conflict["bounds"], {pk: 7})
        self.assertEqual(conflict["lines"], [])
        key = uuid4()
        for _ in range(2):
            added = self.change(self.small, 2, key=key)
            self.assertEqual(added["bounds"], {pk: 7})
            self.assertEqual(added["lines"][0]["quantity"], 2)
        self.assertEqual(CartReceipt.objects.count(), 1)
        Product.objects.filter(pk=self.small.pk).update(reserved=16)
        rejected = self.change(self.small, 1, expected=409)
        self.assertEqual(rejected["bounds"], {pk: 0})
        self.assertEqual(rejected["lines"][0]["maxQuantity"], 0)
        self.assertTrue(rejected["lines"][0]["reason"])
        self.assertEqual(self.change(self.small, -1)["lines"][0]["quantity"], 1)
        self.assertEqual(self.change(self.small, -1)["lines"], [])
        self.small.refresh_from_db()
        self.assertEqual((self.small.stock, self.small.reserved), (16, 16))

    def test_malformed_oversized_duplicate_and_excess_ids_are_bounded(self):
        raw = f",{self.small.pk}, ,{self.small.pk},-1,0,1.2,1e9,9223372036854775808,{'9' * 5000}"
        self.assertEqual(self.client.get(self.url, {"bounds": raw}).json()["bounds"], {str(self.small.pk): 7})
        raw = f"{self.small.pk}," * 99 + f"{self.large.pk},{self.single.pk}"
        self.assertEqual(self.client.get(self.url, {"bounds": raw}).json()["bounds"],
                         {str(self.small.pk): 7, str(self.large.pk): 2})
        self.assertEqual(self.client.get(self.url, {"bounds": ""}).json()["bounds"], {})
        response = self.client.get(self.url, {"bounds": self.small.pk}, headers={"X-Cart-Customer": str(self.other.pk)})
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("bounds", response.json())
        self.assertNotIn("lines", response.json())
        self.assertFalse(CartItem.objects.exists())

    def maximum(self, product):
        response = self.client.get(self.url, {"maximum": product.pk}, headers={"X-Cart-Customer": str(self.buyer.pk)})
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        data = response.json()
        self.assertEqual(set(data), {"quantity", "limit", "revision"})
        self.assertEqual(data["revision"], snapshot(self.buyer)["revision"])
        return data["quantity"]

    def test_explicit_maximum_caps_inventory_limit_and_remaining_without_writing(self):
        self.assertEqual(self.maximum(self.large), 2)
        self.assertEqual(self.maximum(self.small), 4)
        self.assertEqual(self.maximum(self.single), 1)
        self.assertEqual(self.maximum(self.sold_out), 0)
        self.assertFalse(CartItem.objects.exists())
        self.assertFalse(CartReceipt.objects.exists())
        self.change(self.large, 1)
        self.assertEqual(self.maximum(self.large), 1)
        self.change(self.small, 2)
        remaining = self.maximum(self.small)
        self.assertEqual(remaining, 2)
        Product.objects.filter(pk=self.small.pk).update(reserved=14)
        self.change(self.small, remaining, expected=409)
        self.assertEqual(self.maximum(self.small), 0)
        self.assertEqual(CartItem.objects.get(product=self.small).quantity, 2)
        self.assertEqual(CartReceipt.objects.count(), 2)

    def test_shared_maximum_checks_both_directions_and_manual_writes(self):
        Product.objects.filter(pk=self.single.pk).update(stock=0, reserved=0, stock_source=self.small)
        CartItem.objects.create(customer=self.other, product=self.small, quantity=4)
        self.change(self.small, 1)
        self.assertEqual(self.maximum(self.single), 3)
        self.change(self.single, 2)
        self.assertEqual(self.maximum(self.small), 1)
        self.assertEqual(self.maximum(self.single), 1)
        self.change(self.single, 2, expected=409)
        self.change(self.small, 2, expected=409)
        self.client.post(reverse("shop:cart_add", args=[self.small.pk]), {"quantity": 2})
        self.assertEqual(CartItem.objects.get(customer=self.buyer, product=self.small).quantity, 1)
        self.change(self.small, 1)
        self.assertEqual(self.maximum(self.single), 0)
        self.change(self.small, -1)
        self.assertEqual(self.maximum(self.single), 1)
        Product.objects.filter(pk=self.small.pk).update(customers_only=True)
        self.assertEqual(self.maximum(self.single), 2)
        self.small.refresh_from_db()
        self.assertEqual((self.small.stock, self.small.reserved), (16, 12))

    def test_maximum_is_single_product_only_and_scoped_to_current_buyer(self):
        headers = {"X-Cart-Customer": str(self.buyer.pk)}
        for raw in ["", "0", "1,2", "4.0", "9"*5000, [self.small.pk, self.large.pk]]:
            result = self.client.get(self.url, {"maximum": raw}, headers=headers)
            self.assertEqual(result.status_code, 400)
            self.assertEqual(result.json(), {})
        query = {"maximum": self.small.pk}
        self.assertEqual(self.client.get(self.url, query).status_code, 400)
        Product.objects.filter(pk=self.small.pk).update(customers_only=True)
        self.assertEqual(self.client.get(self.url, query, headers=headers).status_code, 404)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url, query, headers=headers).status_code, 409)
