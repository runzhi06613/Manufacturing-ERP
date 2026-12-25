from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.models import AuditEvent, Currency, Order, OrderEvent, TemporaryPassword
from store.settlements import SETTLEMENT_WINDOW


class FinancePortalTests(TestCase):
    initial_password = "Sample-Ledger-Initial-78"
    new_password = "Sample-Ledger-Personal-45"

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("finance-test-admin", password=cls.initial_password)
        cls.worker = users.create_user("finance-test-worker", password=cls.initial_password)
        cls.customer = users.create_user("finance-test-buyer", password=cls.initial_password)
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)

    def login(self, browser, user, route, password=None):
        return browser.post(reverse(route), {
            "username": user.username, "password": password or self.initial_password,
        })

    def create_finance_user(self):
        admin_browser = Client()
        admin_browser.force_login(self.admin)
        response = admin_browser.post(reverse("factory:customer_finance_new"), {
            "username": "ledger-user", "password": self.initial_password,
            "password_confirm": self.initial_password,
        })
        self.assertRedirects(response, reverse("factory:customer_finance_accounts"))
        return get_user_model().objects.get(username="ledger-user"), admin_browser

    def order(self, *, status, closed_at=None, total="25", currency=Currency.USD):
        return Order.objects.create(customer=self.customer, total=total, currency=currency,
                                    checkout_token=uuid4(), status=status, closed_at=closed_at)

    def ship_on(self, order, when):
        event = OrderEvent.objects.create(order=order, actor=self.worker, kind=OrderEvent.Kind.TRANSIT)
        OrderEvent.objects.filter(pk=event.pk).update(created_at=when)

    def test_finance_account_onboarding_and_scoped_session(self):
        finance_user, admin_browser = self.create_finance_user()
        self.assertEqual(list(finance_user.groups.values_list("name", flat=True)), [FINANCE_GROUP])
        self.assertTrue(TemporaryPassword.objects.filter(user=finance_user).exists())
        factory = reverse("factory:dashboard")
        finance = reverse("finance:dashboard")
        password_url = reverse("finance_change_password")
        self.assertRedirects(self.login(admin_browser, finance_user, "finance_login"), password_url)
        self.assertRedirects(admin_browser.get(finance), password_url)
        self.assertContains(admin_browser.get(factory), self.admin.username)

        self.assertRedirects(admin_browser.post(password_url, {
            "old_password": self.initial_password, "password": self.new_password, "password_confirm": self.new_password,
        }), finance)
        self.assertFalse(TemporaryPassword.objects.filter(user=finance_user).exists())
        self.assertContains(admin_browser.get(finance), "财务工作台")
        self.assertContains(admin_browser.get(factory), self.admin.username)
        self.assertNotContains(admin_browser.get(reverse("factory:customers")), finance_user.username)
        self.assertRedirects(admin_browser.post(reverse("finance_logout")), reverse("finance_login"))
        self.assertContains(admin_browser.get(factory), self.admin.username)
        self.assertRedirects(admin_browser.get(finance), reverse("finance_login") + "?next=/finance/")

    def test_role_restrictions_and_admin_reset_disable(self):
        finance_user, admin_browser = self.create_finance_user()
        finance = reverse("finance:dashboard")
        accounts = reverse("factory:customer_finance_accounts")
        status = reverse("factory:customer_finance_status", args=[finance_user.pk])
        reset = reverse("factory:customer_finance_password", args=[finance_user.pk])
        for user in (self.customer, self.worker, self.admin):
            self.assertContains(self.login(Client(), user, "finance_login"), "登录财务端")
        for route in ("factory_login", "shop_login", "login"):
            self.assertEqual(self.login(Client(), finance_user, route).status_code, 200)
        worker_browser = Client()
        worker_browser.force_login(self.worker)
        self.assertEqual(worker_browser.get(accounts).status_code, 403)
        self.assertEqual(worker_browser.post(status, {"active": "0"}).status_code, 403)
        self.assertEqual(worker_browser.get(reset).status_code, 403)

        browser = Client()
        self.assertRedirects(self.login(browser, finance_user, "finance_login"), reverse("finance_change_password"))
        TemporaryPassword.objects.filter(user=finance_user).delete()
        self.assertNotContains(browser.get(finance), reverse("factory:orders"))
        self.assertEqual(browser.post(finance).status_code, 405)
        self.assertRedirects(browser.get(accounts), reverse("factory_login") + "?next=/factory/customers/finance/")

        self.assertRedirects(admin_browser.post(reset, {
            "password": self.new_password, "password_confirm": self.new_password,
        }), accounts)
        self.assertRedirects(browser.get(finance), reverse("finance_login") + "?next=/finance/")
        self.assertRedirects(self.login(browser, finance_user, "finance_login", self.new_password),
                             reverse("finance_change_password"))
        self.assertRedirects(admin_browser.post(status, {"active": "0"}), accounts)
        self.assertRedirects(browser.get(finance), reverse("finance_login") + "?next=/finance/")
        self.assertTrue(AuditEvent.objects.filter(actor=self.admin, action="password_reset", target_id=finance_user.pk).exists())

    def test_receivables_follow_actual_shipment_and_flows_follow_closing_date(self):
        finance_user, _ = self.create_finance_user()
        TemporaryPassword.objects.filter(user=finance_user).delete()
        self.assertRedirects(self.login(self.client, finance_user, "finance_login"), reverse("finance:dashboard"))

        now = timezone.now()
        overdue = self.order(status=Order.Status.TRANSIT, total="125")
        upcoming = self.order(status=Order.Status.TRANSIT, currency=Currency.USD)
        unrecorded = self.order(status=Order.Status.TRANSIT)
        pending = self.order(status=Order.Status.PENDING)
        recent = self.order(status=Order.Status.CLOSED, closed_at=now - timedelta(days=2), total="222")
        prior = self.order(status=Order.Status.CLOSED, closed_at=now - timedelta(days=12), currency=Currency.USD)
        older = self.order(status=Order.Status.CLOSED, closed_at=now - timedelta(days=50))
        self.ship_on(overdue, now - timedelta(days=16))
        self.ship_on(upcoming, now - timedelta(days=3))

        response = self.client.get(reverse("finance:dashboard"))
        self.assertEqual([row.pk for row in response.context["receivable_page"]], [overdue.pk, upcoming.pk, unrecorded.pk])
        self.assertEqual(response.context["receivable_page"][1].settlement["deadline"], now - timedelta(days=3) + SETTLEMENT_WINDOW)
        self.assertEqual([row.pk for row in response.context["flow_page"]], [recent.pk, prior.pk])
        self.assertContains(response, "US$247.00")
        self.assertNotContains(response, "全部币种")
        self.assertEqual([(row["currency"], row["amount"]) for row in response.context["flow_totals"]],
                         [(Currency.USD, Decimal("247"))])
        for order in (pending, older):
            self.assertNotContains(response, order.number)
        response = self.client.get(reverse("finance:dashboard"), {"due": "1", "period": "7d"})
        self.assertEqual([row.pk for row in response.context["receivable_page"]], [overdue.pk])
        self.assertEqual([row.pk for row in response.context["flow_page"]], [recent.pk])
