from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP


class FactoryNavigationTests(TestCase):
    password = "Navigation-Test-47"

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser(username="nav-admin")
        for role, group_name in (("warehouse", WAREHOUSE_GROUP), ("customer", CUSTOMER_GROUP), ("finance", FINANCE_GROUP)):
            user = users.create_user(username=f"nav-{role}")
            user.groups.add(Group.objects.create(name=group_name))
            setattr(cls, role, user)
        cls.finance.set_password(cls.password)
        cls.finance.save(update_fields=["password"])

    def page(self, user, route):
        browser = Client()
        browser.force_login(user)
        return browser.get(reverse(route))

    def navigation(self, response):
        self.assertContains(response, 'data-factory-navigation')
        return response.content.decode().split('<nav class="factory-nav-links"', 1)[1].split('</nav>', 1)[0]

    def test_admin_navigation_has_grouped_routes_and_one_active_item(self):
        routes = (
            "incoming_list", "inventory_shortages", "warehouse_stocktake", "order_stock_report",
            "order_settlements", "sales", "customer_price_review", "customer_finance_accounts",
            "sales_tax_settings", "audit_log",
        )
        for route in routes:
            with self.subTest(route=route):
                route = f"factory:{route}"
                nav = self.navigation(self.page(self.admin, route))
                self.assertEqual(nav.count('aria-current="page"'), 1)
                self.assertIn(f'href="{reverse(route)}" aria-current="page"', nav)
                for section in ("overview", "inventory", "orders", "reports", "customers", "system"):
                    self.assertIn(f'aria-labelledby="factory-nav-{section}"', nav)

    def test_sidebar_routes_follow_warehouse_permissions(self):
        response = self.page(self.warehouse, "factory:products")
        nav = self.navigation(response)
        self.assertIn('id="factory-nav-inventory"', nav)
        self.assertNotIn('id="factory-nav-customers"', nav)
        for route in ("audit_log", "customer_price_review", "restock_board", "customer_finance_accounts", "category_settings"):
            with self.subTest(route=route):
                route = f"factory:{route}"
                self.assertNotIn(f'href="{reverse(route)}"', nav)
                self.assertEqual(self.page(self.warehouse, route).status_code, 403)
        self.assertIn(f'href="{reverse("factory:sales_tax_settings")}"', nav)
        self.assertEqual(self.page(self.warehouse, "factory:sales_tax_settings").status_code, 200)

    def test_existing_reminders_and_header_controls_keep_their_endpoints(self):
        response = self.page(self.admin, "factory:orders")
        for selector, route in (
            ("data-new-orders", "factory:order_notifications"),
            ("data-incoming-reminders", "factory:incoming_reminders"),
            ("data-settlement-notice", "factory:order_settlement_reminders"),
        ):
            self.assertContains(response, selector, count=1)
            self.assertContains(response, f'data-endpoint="{reverse(route)}"')
        self.assertContains(response, 'data-incoming-reminder-indicator', count=1)
        self.assertContains(response, 'data-settlement-nav', count=1)
        self.assertContains(response, 'data-support-channel="factory_reception"')
        self.assertContains(response, 'data-support-channel="factory_restock"')
        self.assertContains(response, 'data-support-channel="factory_internal"')
        self.assertContains(response, f'data-support-endpoint="{reverse("factory:message_counts")}"')
        self.assertContains(response, f'class="text-button header-settings" href="{reverse("factory_settings")}"')

    def test_customer_and_finance_do_not_render_the_factory_sidebar(self):
        self.assertNotContains(self.page(self.customer, "shop:catalog"), "factory-sidebar")
        browser = Client()
        login = browser.post(reverse("finance_login"), {"username": self.finance.username, "password": self.password})
        self.assertRedirects(login, reverse("finance:dashboard"))
        self.assertNotContains(browser.get(reverse("finance:dashboard")), "factory-sidebar")
