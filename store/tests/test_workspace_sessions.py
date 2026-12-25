import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=True)
class WorkspaceSessionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.password = "Sample-Workspace-Password-789"
        user_model = get_user_model()
        cls.manager = user_model.objects.create_superuser("workspace-manager", password=cls.password)
        cls.customer = user_model.objects.create_user("workspace-customer", password=cls.password)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)

    def setUp(self):
        self.browser = Client(enforce_csrf_checks=True)

    def _token(self, response):
        return re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', response.content).group(1).decode()

    def _login(self, route, user, token):
        return self.browser.post(reverse(route), {
            "username": user.username, "password": self.password, "csrfmiddlewaretoken": token,
        })

    def test_both_portals_stay_logged_in_and_logout_only_ends_one_session(self):
        shop_login = self.browser.get(reverse("shop_login"))
        factory_login = self.browser.get(reverse("factory_login"))
        self.assertRedirects(self._login("factory_login", self.manager, self._token(factory_login)), reverse("factory:dashboard"))
        self.assertRedirects(self._login("shop_login", self.customer, self._token(shop_login)), reverse("shop:catalog"))
        self.assertIn(f"{settings.SESSION_COOKIE_NAME}_factory", self.browser.cookies)
        self.assertIn(f"{settings.SESSION_COOKIE_NAME}_shop", self.browser.cookies)
        factory = self.browser.get(reverse("factory:dashboard"))
        shop = self.browser.get(reverse("shop:catalog"))
        self.assertContains(factory, self.manager.username)
        self.assertContains(shop, self.customer.username)
        self.assertContains(shop, f'action="{reverse("shop_logout")}"')
        self.assertContains(factory, f'action="{reverse("factory_logout")}"')
        self.assertRedirects(self.browser.post(reverse("shop_logout"), {"csrfmiddlewaretoken": self._token(shop)}),
                             reverse("shop_login"))
        self.assertContains(self.browser.get(reverse("factory:dashboard")), self.manager.username)
        self.assertRedirects(self.browser.get(reverse("shop:catalog")), reverse("shop_login") + "?next=/shop/")

    def test_duplicate_login_redirects_to_current_portal_and_unauthenticated_posts_remain_protected(self):
        shop_login = self.browser.get(reverse("shop_login"))
        token = self._token(shop_login)
        self.assertEqual(self.browser.post(reverse("shop_login"), {}).status_code, 403)
        self.assertRedirects(self._login("shop_login", self.customer, token), reverse("shop:catalog"))
        self.assertRedirects(self._login("shop_login", self.customer, token), reverse("shop:catalog"))
        self.assertRedirects(self.browser.get(reverse("factory:dashboard")), reverse("factory_login") + "?next=/factory/")
        home = self.browser.get(reverse("home"))
        self.assertContains(home, "工厂端")
        self.assertContains(home, "客户端")
