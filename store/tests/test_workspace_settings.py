from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.models import TemporaryPassword


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=True)
class WorkspaceSettingsTests(TestCase):
    password = "Sample-Guide-Account-77"

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("guide-admin", password=cls.password)
        cls.warehouse = users.create_user("guide-warehouse", password=cls.password)
        cls.customer = users.create_user("guide-customer", password=cls.password)
        cls.finance = users.create_user("guide-finance", password=cls.password)
        for user, role in ((cls.warehouse, WAREHOUSE_GROUP), (cls.customer, CUSTOMER_GROUP), (cls.finance, FINANCE_GROUP)):
            Group.objects.create(name=role).user_set.add(user)

    def login(self, prefix, user):
        browser = Client()
        response = browser.post(reverse(f"{prefix}_login"), {"username": user.username, "password": self.password})
        self.assertEqual(response.status_code, 302)
        return browser

    def test_settings_and_every_feature_link_open_for_the_correct_roles(self):
        accounts = (("factory", self.admin), ("factory", self.warehouse), ("shop", self.customer), ("finance", self.finance))
        for prefix, user in accounts:
            with self.subTest(workspace=prefix, administrator=user.is_superuser):
                browser = self.login(prefix, user)
                settings_path = reverse(f"{prefix}_settings")
                guide_path = reverse(f"{prefix}_features")
                settings_page = browser.get(settings_path)
                self.assertContains(settings_page, f'href="{guide_path}"')
                self.assertContains(settings_page, f'href="{reverse(f"{prefix}_change_password")}"')
                guide = browser.get(guide_path)
                self.assertContains(guide, "<h1>功能介绍</h1>", html=True)
                self.assertContains(guide, f'href="{settings_path}"')
                self.assertGreaterEqual(len(guide.context["feature_cards"]), 3)
                for _, route, _ in guide.context["feature_cards"]:
                    path = reverse(route)
                    self.assertContains(guide, f'href="{path}"')
                    self.assertEqual(browser.get(path).status_code, 200, path)
                if prefix == "factory":
                    customers = f'href="{reverse("factory:customers")}"'
                    if user.is_superuser:
                        self.assertContains(guide, customers)
                    else:
                        self.assertNotContains(guide, customers)
                        self.assertNotContains(guide, reverse("factory:audit_log"))

    def test_settings_requires_matching_workspace_and_accepts_read_only_requests(self):
        for prefix in ("factory", "shop", "finance"):
            for page in ("settings", "features"):
                path = reverse(f"{prefix}_{page}")
                self.assertRedirects(self.client.get(path), f"{reverse(f'{prefix}_login')}?next={path}", fetch_redirect_response=False)
        browser = self.login("factory", self.warehouse)
        self.assertEqual(browser.post(reverse("factory_features")).status_code, 405)
        self.assertRedirects(browser.get(reverse("shop_features")), "/shop/login/?next=/shop/settings/features/", fetch_redirect_response=False)

    def test_guide_respects_account_language_and_password_setup(self):
        browser = self.login("shop", self.customer)
        guide = reverse("shop_features")
        self.assertContains(browser.get(guide, headers={"Accept-Language": "en"}), "Feature guide")
        self.assertContains(browser.get(guide, headers={"Accept-Language": "zh-Hant"}), "功能介紹")
        TemporaryPassword.objects.create(user=self.customer)
        self.assertRedirects(browser.get(guide), reverse("shop_change_password"), fetch_redirect_response=False)
