from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import CartItem, Order, Product, ProductGroup
from store.services import checkout_direct


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class DirectCheckoutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        customers = Group.objects.create(name=CUSTOMER_GROUP)
        cls.buyer = users.create_user("direct-buyer")
        cls.other_buyer = users.create_user("direct-other-buyer")
        customers.user_set.add(cls.buyer, cls.other_buyer)
        cls.admin = users.create_superuser("direct-admin")
        cls.group = ProductGroup.objects.create(name="直购纸箱", option_names=["尺寸"])
        cls.large = Product.objects.create(
            group=cls.group, name="直购纸箱", sku="DIRECT-L", asin="DIRECT0001",
            option_values=["大"], price=Decimal("12.30"), stock=9, is_listed=True,
        )
        cls.small = Product.objects.create(
            group=cls.group, name="直购纸箱", sku="DIRECT-S", asin="DIRECT0002",
            option_values=["小"], price=Decimal("9.00"), stock=2, is_listed=True,
        )

    def setUp(self):
        self.client.force_login(self.buyer)
        self.review_url = reverse("shop:direct_review")
        self.confirm_url = reverse("shop:direct_confirm")
        self.detail_url = reverse("shop:product_detail", args=[self.group.pk], query={"variant": self.large.pk})

    def test_legacy_direct_checkout_redirects_to_cart_without_writing_orders(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.buyer)
        detail = browser.get(self.detail_url)
        self.assertContains(detail, "data-variant-add")
        self.assertNotContains(detail, "data-variant-buy")
        self.assertNotContains(detail, "data-restock-request")
        csrf = {"HTTP_X_CSRFTOKEN": browser.cookies[settings.CSRF_COOKIE_NAME].value}
        cart = reverse("shop:cart")
        for path in (self.review_url, self.confirm_url):
            self.assertRedirects(browser.get(path), cart)
            self.assertEqual(browser.post(path, {"product": self.large.pk}).status_code, 403)
            self.assertRedirects(browser.post(path, {"product": self.large.pk}, **csrf), cart)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(CartItem.objects.exists())


class DirectCheckoutConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_simultaneous_confirms_with_same_token_share_one_order_and_reservation(self):
        buyer = get_user_model().objects.create_user("direct-double-buyer")
        product = Product.objects.create(
            group=ProductGroup.objects.create(name="直购并发"), name="直购并发",
            sku="DIRECT-DOUBLE", asin="DIRECT0003", stock=1, price=Decimal("20.00"), is_listed=True,
        )
        token = uuid4()
        waiting = Barrier(2, timeout=8)

        def submit(_):
            try:
                waiting.wait()
                return checkout_direct(
                    buyer, product.pk, 1, product.price, token, sku=product.sku, asin=product.asin, variant_label="",
                ).pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            ids = list(executor.map(submit, range(2)))
        self.assertEqual(ids, [Order.objects.get(customer=buyer).pk] * 2)
        product.refresh_from_db()
        self.assertEqual(product.reserved, 1)
