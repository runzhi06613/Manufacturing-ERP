from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase

from store.access import CUSTOMER_GROUP
from store.customer_catalog import customer_catalog
from store.models import CartItem, Currency, Product, ProductCustomerOffer, ProductGroup
from store.offer_rules import calculate_offer_price, set_customer_offer


Terms = ProductCustomerOffer


class OfferPriceCalculationTests(SimpleTestCase):
    def test_adjustments_then_discount_rounds_half_up(self):
        self.assertEqual(calculate_offer_price("20.00", "2.55", "percent", "10.00"), Decimal("20.30"))
        self.assertEqual(calculate_offer_price("20.00", "-2.55", "amount", "1.50"), Decimal("15.95"))
        self.assertEqual(calculate_offer_price("20.00", "2.55"), Decimal("22.55"))
        self.assertEqual(calculate_offer_price("20.00", None, "percent", "100"), Decimal("0.00"))

    def test_invalid_or_out_of_range_rules_are_rejected(self):
        for arguments in (
            ("20", "-21", "", None),
            ("20", "0", "amount", "21"),
            ("20", "0", "percent", "100.01"),
            ("20", "0", "amount", "-1"),
            ("20", "0", "", "3"),
            ("20", "0", "unsupported", "1"),
            ("20", "NaN", "", None),
            ("9999999999.99", ".01", "", None),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                calculate_offer_price(*arguments)


class OfferPricePersistenceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser(username="pricing-rule-factory")
        cls.customer = users.create_user(username="pricing-rule-customer")
        cls.other = users.create_user(username="pricing-rule-other")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer, cls.other)
        group = ProductGroup.objects.create(name="Customer pricing")
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="CUSTOM-PRICE-TERMS", stock=12, reserved=3,
            price="20.00", cost_price="15.00", currency=Currency.USD, is_listed=True,
        )

    def formula(self, **overrides):
        data = dict(pricing_mode="formula", adjustment="2.55", discount_kind="percent", discount_value="10",
                    visibility=Terms.Visibility.DEFAULT, expected_currency=Currency.USD, expected_base_price="20.00")
        data.update(overrides)
        return set_customer_offer(self.admin, self.customer.pk, self.product.pk, **data)

    def test_final_price_matches_customer_catalog_and_stock_is_shared(self):
        cart = CartItem.objects.create(customer=self.customer, product=self.product, quantity=3)
        offer = self.formula()
        self.assertEqual((offer.price, offer.calculation_base, offer.price_adjustment, offer.discount_kind,
                          offer.discount_value), (Decimal("20.30"), Decimal("20.00"), Decimal("2.55"),
                                                  Terms.DiscountKind.PERCENT, Decimal("10.00")))
        self.assertEqual(customer_catalog(self.customer).get(pk=self.product.pk).customer_price, Decimal("20.30"))
        self.assertEqual(customer_catalog(self.other).get(pk=self.product.pk).customer_price, Decimal("20.00"))
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (12, 3))
        cart.refresh_from_db()
        self.assertEqual(cart.quantity, 3)
        self.assertFalse(self.product.stock_movements.exists())

    def test_formula_reprices_automatically_and_rejects_stale_editors(self):
        self.formula()
        self.product.price = Decimal("30.00")
        self.product.save(update_fields=("price",))

        saved = self.formula(visibility=Terms.Visibility.VISIBLE, expected_base_price="30.00")
        self.assertEqual((saved.price, saved.calculation_base), (Decimal("29.30"), Decimal("30.00")))
        with self.assertRaisesMessage(ValidationError, "统一售价已变更"):
            self.formula(recalculate=True)
        with self.assertRaisesMessage(ValidationError, "统一售价已变更"):
            self.formula(adjustment="2.56")
        with self.assertRaisesMessage(ValidationError, "商品币种已变更"):
            self.formula(expected_base_price="30.00", expected_currency="CNY")

        new = self.formula(recalculate=True, expected_base_price="30.00")
        self.assertEqual((new.price, new.calculation_base), (Decimal("29.30"), Decimal("30.00")))

    def test_cost_guard_blocks_low_price_but_allows_hiding_an_existing_price(self):
        with self.assertRaisesMessage(ValidationError, "低于成本价"):
            self.formula(adjustment="-2.00", discount_value="20.00")
        self.assertFalse(Terms.objects.exists())

        self.formula()
        self.product.cost_price = Decimal("22.00")
        self.product.save(update_fields=("cost_price",))
        hidden = self.formula(visibility=Terms.Visibility.HIDDEN)
        self.assertEqual((hidden.price, hidden.visibility), (Decimal("20.30"), Terms.Visibility.HIDDEN))
        with self.assertRaisesMessage(ValidationError, "低于成本价"):
            self.formula(visibility=Terms.Visibility.VISIBLE)
        with self.assertRaisesMessage(ValidationError, "低于成本价"):
            self.formula(adjustment="0", discount_kind="", discount_value="0")
        hidden.refresh_from_db()
        self.assertEqual(hidden.visibility, Terms.Visibility.HIDDEN)
        self.assertFalse(customer_catalog(self.customer).filter(pk=self.product.pk).exists())

        new_terms = self.formula(adjustment="3.00", discount_kind="", discount_value="0",
                                 visibility=Terms.Visibility.VISIBLE)
        self.assertEqual(new_terms.price, Decimal("23.00"))

    def test_fixed_and_formula_modes_preserve_legacy_quotes(self):
        self.formula()
        previous = set_customer_offer(self.admin, self.customer.pk, self.product.pk, price=Decimal("20.30"))
        self.assertEqual(previous.calculation_base, Decimal("20.00"))
        explicit = set_customer_offer(self.admin, self.customer.pk, self.product.pk,
                                      pricing_mode="fixed", price=Decimal("20.30"))
        self.assertIsNone(explicit.calculation_base)
        self.assertEqual((explicit.price_adjustment, explicit.discount_kind, explicit.discount_value),
                         (Decimal("0"), "", Decimal("0")))

        restored = self.formula(adjustment="0", discount_kind="", discount_value="0")
        self.assertIsNone(restored)
        self.assertFalse(Terms.objects.exists())

    def test_unset_cost_does_not_prevent_saving(self):
        self.product.cost_price = None
        self.product.save(update_fields=("cost_price",))
        with self.assertRaisesMessage(ValidationError, "填写折数"):
            self.formula(adjustment="-5", discount_kind="amount", discount_value="5")
        saved = self.formula(adjustment="0", discount_kind="percent", discount_value="50")
        self.assertEqual(saved.price, Decimal("10"))

    def test_blank_discount_value_with_an_adjustment_saves_no_discount(self):
        saved = self.formula(adjustment="-1.00", discount_kind="amount", discount_value=None)
        self.assertEqual((saved.price, saved.discount_kind), (Decimal("19.00"), Terms.DiscountKind.NONE))
