from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import Currency, Product, ProductCustomerOffer, ProductGroup


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class CatalogPriceDisplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer = users.create_user("catalog-tier-buyer")
        cls.other = users.create_user("catalog-tier-other")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer, cls.other)
        cls.produce = ProductGroup.objects.create(name="試用玉米", asin="LIMIT00001")
        cls.corn = Product.objects.create(
            group=cls.produce, name=cls.produce.name, sku="QA-PRICE-PRIVATE-CORN", price=Decimal("18"),
            currency=Currency.USD, stock=180, sold_by_case=True, max_order_quantity=4, is_listed=True,
        )
        ProductCustomerOffer.objects.create(customer=cls.buyer, product=cls.corn, price=Decimal("13.50"))

        cls.packs = ProductGroup.objects.create(name="試用果乾", asin="LIMIT00002", option_names=["包装"])
        cls.small = Product.objects.create(
            group=cls.packs, name=cls.packs.name, sku="QA-PRICE-PRIVATE-SMALL", price=Decimal("9.25"),
            stock=100, option_values=["小盒"], max_order_quantity=3, is_listed=True,
        )
        cls.large = Product.objects.create(
            group=cls.packs, name=cls.packs.name, sku="QA-PRICE-PRIVATE-LARGE", price=Decimal("14"),
            stock=100, option_values=["大盒"], is_listed=True,
        )
        ProductCustomerOffer.objects.create(customer=cls.buyer, product=cls.small, price=Decimal("7.20"))
        ProductCustomerOffer.objects.create(customer=cls.buyer, product=cls.large, price=Decimal("15"))

    def setUp(self):
        self.client.force_login(self.buyer)

    def test_single_variant_shows_customer_discount_and_case_limit_without_leaking_codes(self):
        route = reverse("shop:catalog")
        page = self.client.get(route, {"q": self.produce.name})
        for text in ("US$13.50", "US$18.00", "专属折扣", "每单限购 4 箱"):
            self.assertContains(page, text)
        for text in (self.corn.sku, self.corn.asin, "可下单 180"):
            self.assertNotContains(page, text)

        other = Client()
        other.force_login(self.other)
        other_page = other.get(route, {"q": self.produce.name})
        self.assertContains(other_page, "US$18.00")
        self.assertContains(other_page, "每单限购 4 箱")
        self.assertNotContains(other_page, "US$13.50")
        self.assertContains(other_page, "data-discount-label hidden")

    def test_variant_has_its_own_currency_price_and_limit_instead_of_a_group_discount(self):
        page = self.client.get(reverse("shop:catalog"), {"q": self.packs.name})
        self.assertContains(page, "依规格限购")
        self.assertNotContains(page, "¥")
        self.assertContains(page, 'data-original-price="US$9.25"')
        self.assertContains(page, 'data-limit-label="每单限购 3 件"')
        self.assertContains(page, 'data-limit-quantity="3"')

        detail = reverse("shop:product_detail", args=[self.packs.pk])
        selected = self.client.get(detail, {"option_0": self.small.option_values[0]})
        self.assertEqual((selected.context["price"], selected.context["original_price"], selected.context["limit_label"]),
                         ("US$7.20", "US$9.25", "每单限购 3 件"))
        self.assertContains(selected, 'max="3"')
        self.assertNotContains(selected, self.small.sku)
        self.assertNotContains(selected, self.large.asin)

        higher_custom_price = self.client.get(detail, {"option_0": self.large.option_values[0]})
        self.assertEqual((higher_custom_price.context["price"], higher_custom_price.context["original_price"],
                          higher_custom_price.context["limit_label"]), ("US$15.00", "", ""))
        self.assertContains(higher_custom_price, "data-discount-label hidden")
