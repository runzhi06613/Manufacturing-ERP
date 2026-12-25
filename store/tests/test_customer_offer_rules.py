from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.tests.account_review import reviewed_post
from store.access import CUSTOMER_GROUP
from store.cart_batch import _batch_products
from store.customer_catalog import customer_catalog
from store.models import CartItem, Currency, Order, Product, ProductCustomerOffer, ProductGroup, RestockRequest
from store.offer_rules import set_customer_offer


class CustomerOfferRulesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        accounts = get_user_model().objects
        cls.admin = accounts.create_superuser(username="terms-admin")
        cls.buyer = accounts.create_user(username="terms-first")
        cls.other = accounts.create_user(username="terms-second")
        customers = Group.objects.create(name=CUSTOMER_GROUP)
        cls.buyer.groups.add(customers)
        cls.other.groups.add(customers)
        group = ProductGroup.objects.create(name="折扣规则商品")
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="TERMS-RULES-01", price="20.00",
            stock=30, currency=Currency.USD, is_listed=True,
        )
        cls.rule = ProductCustomerOffer.Visibility

    def offer(self, *, price=None, visibility=None, actor=None, expected_currency=None):
        return set_customer_offer(
            actor or self.admin, self.buyer.pk, self.product.pk,
            price=price, visibility=visibility, expected_currency=expected_currency,
        )

    def test_default_visible_and_hidden_override_without_affecting_other_customer(self):
        self.offer(price=Decimal("14.75"), visibility=self.rule.DEFAULT)
        self.assertEqual(customer_catalog(self.buyer).get().customer_price, Decimal("14.75"))
        self.assertEqual(customer_catalog(self.other).get().customer_price, Decimal("20.00"))

        self.product.customers_only = True
        self.product.save(update_fields=("customers_only",))
        self.assertFalse(customer_catalog(self.buyer).exists())
        self.offer(price=Decimal("14.75"), visibility=self.rule.VISIBLE)
        self.assertEqual(customer_catalog(self.buyer).get().customer_price, Decimal("14.75"))
        self.assertFalse(customer_catalog(self.other).exists())

        self.product.customers_only = False
        self.product.save(update_fields=("customers_only",))
        hidden = self.offer(price=Decimal("14.75"), visibility=self.rule.HIDDEN)
        self.assertEqual(hidden.price, Decimal("14.75"))
        self.assertFalse(customer_catalog(self.buyer).exists())
        self.assertEqual(customer_catalog(self.other).get().customer_price, Decimal("20.00"))
        catalog = Client()
        catalog.force_login(self.buyer)
        self.assertEqual(catalog.get(reverse("shop:product_detail", args=(self.product.group_id,))).status_code, 404)

        self.assertIsNone(self.offer(visibility=self.rule.DEFAULT))
        self.assertFalse(ProductCustomerOffer.objects.exists())
        self.assertEqual(customer_catalog(self.buyer).get().customer_price, Decimal("20.00"))

    def test_visibility_override_never_makes_globally_unlisted_product_purchasable(self):
        self.offer(price=Decimal("12.00"), visibility=self.rule.VISIBLE)
        self.product.is_listed = False
        self.product.save(update_fields=("is_listed",))
        self.assertFalse(customer_catalog(self.buyer).exists())

        item = CartItem.objects.create(customer=self.buyer, product=self.product, quantity=1)
        cart = {self.product.pk: item}
        self.assertTrue(_batch_products(self.buyer, cart).exists())
        self.offer(visibility=self.rule.HIDDEN)
        self.assertFalse(_batch_products(self.buyer, cart).exists())

    def test_legacy_form_keeps_existing_visibility_and_explicit_removal_restores_default(self):
        factory = Client()
        factory.force_login(self.admin)
        url = reverse("factory:product_offers", args=(self.product.pk,))
        self.assertEqual(reviewed_post(factory, self.buyer, url, {"customer": self.buyer.pk, "price": "15.00"}).status_code, 302)
        self.assertEqual(ProductCustomerOffer.objects.get().visibility, self.rule.VISIBLE)
        self.offer(price=Decimal("15.00"), visibility=self.rule.HIDDEN)
        self.assertEqual(reviewed_post(factory, self.buyer, url, {"customer": self.buyer.pk, "price": "14.00"}).status_code, 302)
        offer = ProductCustomerOffer.objects.get()
        self.assertEqual((offer.visibility, offer.price), (self.rule.HIDDEN, Decimal("14.00")))
        self.assertEqual(reviewed_post(factory, self.buyer, url, {"customer": self.buyer.pk, "action": "remove"}).status_code, 302)
        self.assertFalse(ProductCustomerOffer.objects.exists())
        self.assertEqual(customer_catalog(self.buyer).get().customer_price, Decimal("20.00"))

    def test_permission_and_currency_guard_leave_existing_terms_intact(self):
        self.offer(price=Decimal("12.50"), visibility=self.rule.VISIBLE, expected_currency=Currency.USD)
        with self.assertRaises(PermissionDenied):
            self.offer(price=Decimal("1.00"), actor=self.buyer)
        with self.assertRaises(ValidationError):
            self.offer(price=Decimal("1.00"), expected_currency="CNY")
        with self.assertRaises(ValidationError):
            self.offer(price=Decimal("-0.10"), visibility=self.rule.DEFAULT)
        self.assertEqual(ProductCustomerOffer.objects.get().price, Decimal("12.50"))

    @override_settings(ERP_CUSTOMER_RESTOCK_ENABLED=True)
    def test_open_restock_offer_uses_customer_price_and_obeys_new_visibility(self):
        self.offer(price=Decimal("14.75"), visibility=self.rule.VISIBLE)
        staff = Client()
        staff.force_login(self.admin)
        buyer = Client()
        buyer.force_login(self.buyer)
        demand = RestockRequest.objects.create(
            customer=self.buyer, product=self.product, sku=self.product.sku,
            quantity=5, allow_split=True, submission_token=uuid4(),
        )
        offer_url = reverse("factory:restock_detail", args=(demand.pk,))
        detail_url = reverse("shop:restock_detail", args=(demand.pk,))
        self.assertEqual(staff.post(offer_url, {"revision": 0, "quantity": 5}).status_code, 302)
        sent = demand.offers.get()
        self.assertEqual(sent.unit_price, Decimal("14.75"))
        review = buyer.get(detail_url)
        self.assertTrue(review.context["can_confirm"])
        quote = review.context["offer_quote"]

        self.offer(price=Decimal("14.75"), visibility=self.rule.HIDDEN)
        self.assertFalse(buyer.get(detail_url).context["can_confirm"])
        confirm_url = reverse("shop:restock_confirm", args=(demand.pk, sent.pk))
        self.assertRedirects(buyer.post(confirm_url, {"quote": quote}), detail_url)
        self.assertFalse(Order.objects.exists())
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (30, 0))
