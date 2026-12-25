from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import CartItem, Currency, Order, Product, ProductCustomerOffer, ProductGroup


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class CheckoutCustomerDiscountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.discounted = users.create_user("discounted-checkout")
        cls.regular = users.create_user("regular-checkout")
        cls.higher = users.create_user("higher-price-checkout")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.discounted, cls.regular, cls.higher)
        group = ProductGroup.objects.create(name="加價與折扣測試商品", asin="DISCOUNT01")
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="DISCOUNT-01", stock=30,
            price=Decimal("15.00"), currency=Currency.USD, is_listed=True,
            sold_by_case=True, price_per_pound=True, weight_lb=Decimal("3.000"),
        )
        ProductCustomerOffer.objects.create(product=cls.product, customer=cls.discounted, price=Decimal("12.00"))
        ProductCustomerOffer.objects.create(product=cls.product, customer=cls.higher, price=Decimal("18.00"))
        for customer in (cls.discounted, cls.regular, cls.higher):
            CartItem.objects.create(customer=customer, product=cls.product, quantity=2)

    def review(self, customer):
        self.client.force_login(customer)
        return self.client.post(reverse("shop:checkout"), {"selected": [self.product.pk]})

    def assert_discount_rendered(self, response, price, *, original="US$15.00", status_code=200):
        self.assertContains(response, f"{price} / 磅", status_code=status_code)
        self.assertContains(response, f"{original} / 磅", status_code=status_code)
        self.assertContains(response, 'class="shop-discount-original"', status_code=status_code)
        self.assertContains(response, "专属折扣", status_code=status_code)

    def test_existing_offer_is_visible_before_confirmation_and_matches_order(self):
        review = self.review(self.discounted)
        cart = self.client.get(reverse("shop:cart"))
        for page in (cart, review):
            self.assert_discount_rendered(page, "US$12.00")
            self.assertContains(page, "US$72.00")
            self.assertNotContains(page, self.product.sku)
            self.assertNotContains(page, self.product.asin)
        result = self.client.post(reverse("shop:checkout_confirm"), {"quote": review.context["quote"]})
        order = Order.objects.get(customer=self.discounted)
        self.assertRedirects(result, reverse("shop:order_detail", args=[order.pk]))
        self.assertEqual(order.total, Decimal("72.00"))
        self.assertEqual(order.lines.get().unit_price, Decimal("12.00"))

    def test_offer_is_scoped_to_customer_and_higher_price_is_not_a_discount(self):
        for customer, price, total in (
            (self.regular, "US$15.00", "US$90.00"),
            (self.higher, "US$18.00", "US$108.00"),
        ):
            with self.subTest(customer=customer):
                review = self.review(customer)
                for page in (review, self.client.get(reverse("shop:cart"))):
                    self.assertContains(page, f"{price} / 磅")
                    self.assertContains(page, total)
                    self.assertNotContains(page, "专属折扣")
                    self.assertNotContains(page, "US$12.00")

    def test_offer_update_requires_reconfirming_new_total(self):
        original = self.review(self.discounted)
        ProductCustomerOffer.objects.filter(product=self.product, customer=self.discounted).update(price=Decimal("10.00"))
        refreshed = self.client.post(reverse("shop:checkout_confirm"), {"quote": original.context["quote"]})
        self.assert_discount_rendered(refreshed, "US$10.00", status_code=409)
        self.assertContains(refreshed, "US$60.00", status_code=409)
        self.assertFalse(Order.objects.exists())
        confirmed = self.client.post(reverse("shop:checkout_confirm"), {"quote": refreshed.context["quote"]})
        self.assertEqual(confirmed.status_code, 302)
        self.assertEqual(Order.objects.get(customer=self.discounted).total, Decimal("60.00"))
