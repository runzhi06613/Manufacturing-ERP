"""Live customer quotes are versioned independently of selection and receipt recovery."""
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.live_cart import snapshot, visible_prices
from store.models import (
    CartItem, CustomerCategoryRestriction, CustomerDiscount, InventoryCategory, Order,
    Product, ProductCustomerOffer, ProductGroup, SalesTaxSettings,
)


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class LiveCartPricingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer, cls.other = users.create_user("price-one"), users.create_user("price-two")
        Group.objects.get_or_create(name=CUSTOMER_GROUP)[0].user_set.add(cls.buyer, cls.other)
        cls.category = InventoryCategory.objects.create(name="Pack")
        cls.group = ProductGroup.objects.create(name="Box", category=cls.category, option_names=["Size"])
        cls.item = Product.objects.create(group=cls.group, sku="P1", name="Box", option_values=["S"],
                                          price="20.00", stock=60, is_listed=True)
        cls.other_sku = Product.objects.create(group=cls.group, sku="P2", name="Box", option_values=["L"],
                                               price="24.00", stock=60, is_listed=True)
        CartItem.objects.create(customer=cls.buyer, product=cls.item, quantity=3)
        cls.url = reverse("shop:live_cart")

    def setUp(self):
        self.client.force_login(self.buyer)
        self.headers = {"X-Cart-Customer": str(self.buyer.pk)}

    def watch(self, version="", status=200, **headers):
        res = self.client.get(self.url, {"bounds": self.other_sku.pk, "watch": version},
                              headers={**self.headers, **headers})
        self.assertEqual(res.status_code, status)
        self.assertIn("no-store", res["Cache-Control"])
        if status == 204:
            self.assertEqual(res.content, b"")
        else:
            return res.json()

    def test_read_cost_is_bounded_and_unchanged_skips_projection(self):
        CartItem.objects.create(customer=self.buyer, product=self.other_sku, quantity=2)
        with self.assertNumQueries(2):
            data = snapshot(self.buyer, watch="", prices=True)
        self.assertEqual(len(data["lines"]), 2)
        with self.assertNumQueries(1):
            self.assertIsNone(snapshot(self.buyer, watch=data["watch"], prices=True))
        ProductCustomerOffer.objects.create(customer=self.other, product=self.item, price="2.34")
        CustomerDiscount.objects.create(customer=self.other, percent="90")
        Product.objects.filter(pk=self.item.pk).update(reserved=4)
        self.watch(data["watch"], 204)
        self.assertIsNone(self.watch(data["watch"], **{"X-Checkout-Token": str(uuid4())})["checkout"])
        self.assertTrue(self.watch(data["watch"], 409, **{"X-Cart-Customer": str(self.other.pk)})["accountChanged"])

    def test_base_sku_customer_and_formula_changes_do_not_reset_draft_or_deadline(self):
        start = self.watch()
        original = start["watch"]
        def changed(price):
            nonlocal original
            data = self.watch(original)
            self.assertNotEqual(data["watch"], original)
            original = data["watch"]
            self.assertEqual((data["revision"], data["deadline"]), (start["revision"], start["deadline"]))
            self.assertEqual(data["lines"][0]["price"], price)
            self.assertEqual(data["lines"][0]["currency"], "USD")
            self.assertEqual(data["prices"][str(self.item.pk)]["price"], "US$" + price)
            self.assertIn(str(self.other_sku.pk), data["prices"])
            self.watch(original, 204)

        products = Product.objects.filter(pk=self.item.pk)
        products.update(price="25.00")
        changed("25.00")
        products.update(discount_kind="percent", discount_value="15.00")
        changed("21.25")
        default = CustomerDiscount.objects.create(customer=self.buyer, percent="20.00")
        changed("20.00")
        offer = ProductCustomerOffer.objects.create(customer=self.buyer, product=self.item, price="9.91")
        changed("9.91")
        ProductCustomerOffer.objects.filter(pk=offer.pk).update(
            calculation_base="25.00", price="19.80", discount_kind="percent",
            discount_value="10.00", price_adjustment="-3.00",
        )
        changed("19.80")
        products.update(price="29.00")
        changed("23.40")
        offer.delete()
        changed("23.20")
        default.delete()
        changed("24.65")

    def test_visible_card_probe_only_reads_authorized_requested_skus(self):
        ids = {self.item.pk, self.other_sku.pk}
        ProductCustomerOffer.objects.create(customer=self.buyer, product=self.item,
                                            visibility=ProductCustomerOffer.Visibility.HIDDEN)
        with self.assertNumQueries(1):
            first = visible_prices(self.buyer, ids, "")
        self.assertEqual(set(first), {"prices", "watch"})
        self.assertEqual(set(first["prices"]), {str(self.other_sku.pk)})
        with self.assertNumQueries(1):
            self.assertIsNone(visible_prices(self.buyer, ids, first["watch"]))
        query = {"visible": f"{self.item.pk},{self.other_sku.pk},bad", "watch": first["watch"]}
        self.assertEqual(self.client.get(self.url, query, headers=self.headers).status_code, 204)
        CustomerDiscount.objects.create(customer=self.buyer, percent="15")
        changed = self.client.get(self.url, query, headers=self.headers).json()
        self.assertIn("20.40", changed["prices"][str(self.other_sku.pk)]["price"])
        self.assertNotIn(str(self.item.pk), changed["prices"])
        self.assertNotIn("lines", changed)
        ProductCustomerOffer.objects.create(customer=self.buyer, product=self.other_sku, price="7.80")
        update = visible_prices(self.buyer, ids, changed["watch"])
        self.assertIn("7.80", update["prices"][str(self.other_sku.pk)]["price"])
        self.assertIsNone(visible_prices(self.buyer, ids, update["watch"]))

    def test_restriction_removes_metadata_and_prices(self):
        start = self.watch()
        CustomerCategoryRestriction.objects.create(customer=self.buyer, category=self.category)
        hidden = self.watch(start["watch"])
        self.assertEqual(hidden["prices"], {})
        self.assertEqual(hidden["bounds"], {})
        self.assertEqual(set(hidden["lines"][0]), {"id", "quantity", "reason"})
        self.assertTrue(hidden["lines"][0]["reason"])

    def test_weight_and_tax_changes_require_new_quote_even_when_case_estimate_is_equal(self):
        Product.objects.filter(pk=self.item.pk).update(
            sold_by_case=True, price_per_pound=True, price="20.00", weight_lb="0.100", taxable=True,
        )
        first = self.watch()
        self.assertEqual(first["lines"][0]["unit"], "2.00")
        SalesTaxSettings.objects.update_or_create(pk=1, defaults={"default_rate": "8.125"})
        taxed = self.watch(first["watch"])
        self.assertEqual(taxed["lines"][0]["tax"], "8.125")
        Product.objects.filter(pk=self.item.pk).update(price="20.01")
        next_line = self.watch(taxed["watch"])["lines"][0]
        self.assertEqual((next_line["price"], next_line["unit"], next_line["weight"]), ("20.01", "2.00", "0.100"))

    def test_old_confirmation_rejected_new_explicit_confirmation_replay_is_idempotent(self):
        review = self.client.post(reverse("shop:checkout"), {"selected": [self.item.pk]})
        self.assertEqual(review.status_code, 200)
        quote, token = review.context["quote"], review.context["token"]
        def confirm(value):
            return self.client.post(reverse("shop:checkout_confirm"), {"quote": value},
                                    headers={"Idempotency-Key": token, "Accept": "application/json"})
        CustomerDiscount.objects.create(customer=self.buyer, percent="15.00")
        conflict = confirm(quote)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.context["subtotal"], Decimal("51.00"))
        self.assertNotEqual(conflict.context["quote"], quote)
        self.assertFalse(Order.objects.exists())
        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.reserved), (60, 0))
        self.assertEqual(CartItem.objects.get().quantity, 3)
        accepted = confirm(conflict.context["quote"]).json()
        CustomerDiscount.objects.filter(customer=self.buyer).update(percent="30")
        self.assertEqual(confirm(conflict.context["quote"]).json(), accepted)
        order = Order.objects.get()
        self.assertEqual((order.total, order.lines.get().unit_price), (Decimal("51"), Decimal("17")))
        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.reserved), (60, 3))
        self.assertFalse(CartItem.objects.exists())
