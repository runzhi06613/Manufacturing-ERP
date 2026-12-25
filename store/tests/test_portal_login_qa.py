"""Reproduce two tabs in one cookie jar. No external service or real credentials."""
import os
import re
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import CartItem, LoginThrottle, Product, ProductGroup


class WindowsSessionConfigTests(SimpleTestCase):
    def test_windows_defaults_and_explicit_site_override(self):
        import ops_runtime

        key = "ERP_SEPARATE_WORKSPACE_SESSIONS"
        for value, expected in ((None, "1"), ("0", "0"), ("1", "1")):
            with self.subTest(value=value), patch.dict(os.environ), patch.object(ops_runtime, "importlib") as loader:
                os.environ.pop(key, None)
                config = loader.util.module_from_spec.return_value
                config.load_config.side_effect = lambda: os.environ.update({key: value} if value else {})
                ops_runtime.configure()
                self.assertEqual(os.environ[key], expected)


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=True,
                   PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PortalLoginTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.password = uuid4().hex
        users = get_user_model().objects
        cls.admin = users.create_superuser("qa-tabs-admin", password=cls.password)
        cls.buyer = users.create_user("qa-tabs-buyer", password=cls.password)
        cls.buyer.groups.add(Group.objects.get_or_create(name=CUSTOMER_GROUP)[0])
        group = ProductGroup.objects.create(name="测试纸碟", asin="QALOGIN001")
        cls.product = Product.objects.create(group=group, name=group.name, sku="QA-TABS",
                                             price="4.25", stock=5, is_listed=True)

    def setUp(self):
        self.browser = Client(enforce_csrf_checks=True)
        self.factory = reverse("factory_login", query={"next": reverse("factory:products")})
        self.shop = reverse("shop_login", query={"next": reverse("shop:catalog")})

    def token(self, url, *, after=b""):
        page = self.browser.get(url)
        self.assertEqual(page.status_code, 200)
        html = page.content.split(after, 1)[1] if after else page.content
        return re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', html).group(1).decode()

    def login(self, url, user, token, **extra):
        return self.browser.post(url, {"username": user.username, "password": self.password,
                                      "csrfmiddlewaretoken": token}, **extra)

    def test_shop_first_then_factory_keeps_preexisting_shop_drawer_token_valid(self):
        factory_token = self.token(self.factory)
        shop_token = self.token(self.shop)
        self.assertEqual(self.login(self.shop, self.buyer, shop_token).status_code, 302)
        drawer_token = self.token(reverse("shop:catalog"), after=b'id="quick-cart"')
        self.assertEqual(self.login(self.factory, self.admin, factory_token).status_code, 302)
        self.assertContains(self.browser.get(reverse("factory:products")), self.admin.username)
        self.assertContains(self.browser.get(reverse("shop:catalog")), self.buyer.username)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, self.browser.cookies)
        self.assertNotIn(settings.CSRF_COOKIE_NAME, self.browser.cookies)
        url = reverse("shop:live_cart")
        data = {"product": self.product.pk, "delta": 2}
        key = str(uuid4())
        for token in ("", shop_token, self.token(reverse("factory:products"))):
            response = self.browser.post(url, data, HTTP_X_CSRFTOKEN=token, HTTP_IDEMPOTENCY_KEY=key)
            self.assertEqual(response.status_code, 403)
        self.assertFalse(CartItem.objects.exists())
        for _ in range(2):
            response = self.browser.post(url, data, HTTP_X_CSRFTOKEN=drawer_token, HTTP_IDEMPOTENCY_KEY=key,
                                         HTTP_X_CART_CUSTOMER=str(self.buyer.pk))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["lines"][0]["quantity"], 2)
        self.assertEqual(CartItem.objects.get(customer=self.buyer).quantity, 2)
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (5, 0))

    def test_stale_login_form_opens_fresh_get_and_never_replays_credentials(self):
        stale = self.token(self.factory)
        del self.browser.cookies[f"{settings.CSRF_COOKIE_NAME}_factory"]
        self.token(self.factory)
        retry = self.login(self.factory, self.admin, stale)
        self.assertEqual(retry.status_code, 303)
        self.assertEqual(retry.url, reverse("factory_login", query={"expired": "1", "next": reverse("factory:products")}))
        self.assertFalse(LoginThrottle.objects.exists())
        self.assertNotIn(f"{settings.SESSION_COOKIE_NAME}_factory", self.browser.cookies)
        form = self.browser.get(retry.url)
        self.assertContains(form, 'role="alert"')
        self.assertNotContains(form, self.password)
        self.assertNotContains(form, self.admin.username)
        self.assertEqual(self.login(retry.url, self.admin, self.token(retry.url)).status_code, 302)
        self.assertContains(self.browser.get(reverse("factory:products")), self.admin.username)

    def test_bad_origin_malformed_and_absent_tokens_stay_forbidden_after_login(self):
        token = self.token(self.shop)
        self.assertEqual(self.login(self.shop, self.buyer, token).status_code, 302)
        for value in ("", "bad-token"):
            self.assertEqual(self.login(self.shop, self.buyer, value).status_code, 403)
        self.assertEqual(self.login(self.shop, self.buyer, token, HTTP_ORIGIN="https://invalid.example").status_code, 403)
        self.assertEqual(self.browser.post(reverse("shop:checkout"), {"csrfmiddlewaretoken": token}).status_code, 403)

    @override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
    def test_shared_cookie_site_rejects_an_old_factory_post_without_replacing_customer(self):
        old = self.token(self.factory)
        self.assertEqual(self.login(self.shop, self.buyer, self.token(self.shop)).status_code, 302)
        self.assertRedirects(self.login(self.factory, self.admin, old), reverse("home"), fetch_redirect_response=False)
        self.assertContains(self.browser.get(reverse("shop:catalog")), self.buyer.username)
        self.assertEqual(self.browser.get(reverse("factory:products")).status_code, 403)
        self.admin.refresh_from_db()
        self.assertIsNone(self.admin.last_login)
