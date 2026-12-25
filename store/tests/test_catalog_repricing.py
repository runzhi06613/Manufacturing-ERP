from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.customer_catalog import customer_catalog
from store.live_cart import snapshot
from store.models import CartItem, CustomerDiscount, Order, Product, ProductCustomerOffer, ProductGroup
from store.offer_rules import set_customer_offer
from store.services import checkout


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class LinkedCatalogRatesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("rates-admin")
        cls.rate, cls.fixed, cls.legacy, cls.account, cls.standard = [
            users.create_user("rates-" + name) for name in ("rate", "fixed", "legacy", "account", "standard")
        ]
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(
            cls.rate, cls.fixed, cls.legacy, cls.account, cls.standard,
        )
        cls.group = ProductGroup.objects.create(name="鲜虾", asin="RATES00001")
        cls.item = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="RATES-A", stock=30, is_listed=True,
            price=Decimal("20.00"), cost_price=Decimal("5.00"), discount_kind="percent",
            discount_value=Decimal("20.00"),
        )
        for customer in (cls.rate, cls.account):
            CustomerDiscount.objects.create(customer=customer, percent=Decimal("15.00"))
        cls.offer = set_customer_offer(
            cls.admin, cls.rate.pk, cls.item.pk, pricing_mode="formula", adjustment="2.55",
            discount_kind="percent", discount_value="10", expected_base_price="20.00", visibility="default",
        )
        ProductCustomerOffer.objects.create(customer=cls.fixed, product=cls.item, price=Decimal("17.50"))
        ProductCustomerOffer.objects.create(
            customer=cls.legacy, product=cls.item, price=Decimal("16.00"), calculation_base=Decimal("20"),
            price_adjustment=Decimal("-2"), discount_kind="amount", discount_value=Decimal("2"),
        )
        ProductCustomerOffer.objects.create(customer=cls.account, product=cls.item)

    def setUp(self):
        self.client.force_login(self.admin)
        self.shop = Client()
        self.shop.force_login(self.rate)

    def edit(self, price, *, group=False):
        if group:
            return self.client.post(reverse("factory:product_group_edit", args=[self.group.pk]), {
                "name": self.group.name, "asin": self.group.asin,
                "variants-TOTAL_FORMS": 1, "variants-INITIAL_FORMS": 1,
                "variants-0-variant_id": self.item.pk, "variants-0-sku": self.item.sku,
                "variants-0-price": price, "variants-0-is_listed": "on", "variants-0-currency": self.item.currency,
            })
        return self.client.post(reverse("factory:product_edit", args=[self.item.pk]), {
            "name": self.item.name, "sku": self.item.sku, "price": price,
            "currency": self.item.currency, "is_listed": "on",
        })

    def assert_linked_prices(self):
        expected = {
            self.rate.pk: Decimal("29.30"), self.fixed.pk: Decimal("17.50"), self.legacy.pk: Decimal("16.00"),
            self.account.pk: Decimal("25.50"), self.standard.pk: Decimal("24.00"),
        }
        for user, price in expected.items():
            customer = get_user_model().objects.get(pk=user)
            self.assertEqual(customer_catalog(customer).get(pk=self.item.pk).customer_price, price)
            terms = self.client.get(reverse("factory:customer_terms", args=[user]))
            self.assertEqual(terms.context["rows"][0]["preview_price"], price)
        review = self.client.get(reverse("factory:customer_price_review"), {"product": self.item.pk})
        self.assertEqual({row["customer"].pk: row["customer_price"] for row in review.context["rows"]}, expected)
        offers = self.client.get(reverse("factory:product_offers", args=[self.item.pk]))
        self.assertEqual({row.customer_id: row.effective_price for row in offers.context["offers"]},
                         {k: v for k, v in expected.items() if k != self.standard.pk})
        for url in (reverse("shop:catalog"), reverse("shop:product_detail", args=[self.group.pk]), reverse("shop:cart")):
            self.assertContains(self.shop.get(url), "29.30")
        self.assertEqual(snapshot(self.rate)["lines"][0]["price"], "29.30")

    def test_list_edit_updates_linked_rates_not_agreements_or_existing_orders(self):
        CartItem.objects.create(customer=self.rate, product=self.item, quantity=2)
        old = checkout(self.rate, {self.item.pk: (2, Decimal("20.30"))}, uuid4())
        CartItem.objects.create(customer=self.rate, product=self.item, quantity=1)
        self.assertEqual(self.edit("30.00").status_code, 302)
        self.assert_linked_prices()
        self.offer.refresh_from_db()
        self.assertEqual((self.offer.price, self.offer.calculation_base), (Decimal("29.30"), Decimal("30.00")))
        legacy = ProductCustomerOffer.objects.get(customer=self.legacy)
        self.assertEqual((legacy.price, legacy.calculation_base), (Decimal("16"), Decimal("20")))
        with self.assertRaises(ValidationError):
            checkout(self.rate, {self.item.pk: (1, Decimal("20.30"))}, uuid4())
        self.item.refresh_from_db()
        self.assertEqual((Order.objects.count(), self.item.stock, self.item.reserved), (1, 30, 2))
        new = checkout(self.rate, {self.item.pk: (1, Decimal("29.30"))}, uuid4())
        self.assertEqual(old.lines.get().unit_price, Decimal("20.30"))
        self.assertEqual(new.lines.get().unit_price, Decimal("29.30"))

    def test_older_projection_recomputed_on_reads_without_writing(self):
        Product.objects.filter(pk=self.item.pk).update(price="30")
        CartItem.objects.create(customer=self.rate, product=self.item, quantity=1)
        self.assert_linked_prices()
        self.offer.refresh_from_db()
        self.assertEqual(self.offer.price, Decimal("20.30"))

    def test_group_editor_reprices_to_the_cent_and_safely_rejects_negative_adjustment(self):
        self.assertEqual(self.edit("31", group=True).status_code, 302)
        self.offer.refresh_from_db()
        self.assertEqual((self.offer.price, self.offer.calculation_base), (Decimal("30.20"), Decimal("31")))
        set_customer_offer(self.admin, self.standard.pk, self.item.pk, pricing_mode="formula", adjustment="-14")
        for group in (True, False):
            self.assertContains(self.edit("13", group=group), "调整后的客户价超出范围")
            self.assertContains(self.edit("15", group=group), "调整后有客户折后价低于成本")
        self.item.refresh_from_db()
        self.offer.refresh_from_db()
        self.assertEqual((self.item.price, self.offer.price), (Decimal("31"), Decimal("30.20")))

    def test_hiding_still_allowed_if_cost_has_risen(self):
        Product.objects.filter(pk=self.item.pk).update(price="30", cost_price="32")
        offer = set_customer_offer(
            self.admin, self.rate.pk, self.item.pk, pricing_mode="formula", adjustment="2.55",
            discount_kind="percent", discount_value="10", expected_base_price="30", visibility="hidden",
        )
        self.assertEqual(offer.price, Decimal("29.30"))
        self.assertFalse(customer_catalog(self.rate).exists())

    def test_failed_projection_write_rolls_back_all_prices(self):
        with patch("store.catalog_pricing.AuditEvent.objects.bulk_create", side_effect=IntegrityError):
            self.assertEqual(self.edit("30.00").status_code, 200)
        self.item.refresh_from_db()
        self.offer.refresh_from_db()
        self.assertEqual((self.item.price, self.offer.price), (Decimal("20"), Decimal("20.30")))
