from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import CartItem, Order, OrderEvent, Product, ProductGroup
from store.services import checkout, transition_order


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class CustomerCancelUITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.customer = users.create_user("cancel-shop-customer")
        cls.other_customer = users.create_user("cancel-shop-other-customer")
        cls.admin = users.create_superuser("cancel-shop-admin")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer, cls.other_customer)
        group = ProductGroup.objects.create(name="取消验收商品")
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="CANCEL-UI", asin="CANCEL0001", price=Decimal("12.50"), stock=8, is_listed=True,
        )
        CartItem.objects.create(customer=cls.customer, product=cls.product, quantity=3)
        cls.order = checkout(cls.customer, {cls.product.pk: (3, cls.product.price)}, uuid4())
        cls.detail_url = reverse("shop:order_detail", args=[cls.order.pk])
        cls.cancel_url = reverse("shop:order_cancel", args=[cls.order.pk])

    def test_pending_order_requires_confirmation_and_remains_in_both_workspaces(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.customer)

        self.assertContains(browser.get(self.detail_url), f'href="{self.cancel_url}"')
        confirmation = browser.get(self.cancel_url)
        self.assertContains(confirmation, self.order.number)
        self.assertContains(confirmation, "确认取消订单")
        self.assertContains(confirmation, "保留订单")
        self.assertContains(confirmation, "csrfmiddlewaretoken")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.PENDING)

        self.assertEqual(browser.post(self.cancel_url).status_code, 403)
        csrf = browser.cookies[settings.CSRF_COOKIE_NAME].value
        response = browser.post(self.cancel_url, HTTP_X_CSRFTOKEN=csrf)
        self.assertRedirects(response, self.detail_url, fetch_redirect_response=False)
        detail = browser.get(self.detail_url)
        self.assertContains(detail, "订单已取消。")
        self.assertContains(detail, "已取消")
        self.assertNotContains(detail, f'href="{self.cancel_url}"')
        self.assertContains(browser.get(reverse("shop:orders")), self.order.number)

        factory = Client()
        factory.force_login(self.admin)
        audit = factory.get(reverse("factory:order_detail", args=[self.order.pk]))
        self.assertContains(audit, "取消订单")
        self.assertContains(audit, self.customer.username)
        self.assertContains(audit, self.product.sku)
        self.assertContains(audit, "37.50")
        self.assertEqual(self.order.events.get(kind=OrderEvent.Kind.CANCELLED).actor, self.customer)

        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved, self.product.available_stock), (8, 0, 8))
        self.assertRedirects(browser.post(self.cancel_url, HTTP_X_CSRFTOKEN=csrf), self.detail_url)
        self.assertEqual(self.order.events.filter(kind=OrderEvent.Kind.CANCELLED).count(), 1)

    def test_other_customers_and_shipped_orders_cannot_be_cancelled(self):
        browser = Client()
        login = reverse("shop_login")
        self.assertRedirects(browser.get(self.cancel_url), f"{login}?next={self.cancel_url}")
        browser.force_login(self.other_customer)
        self.assertEqual(browser.get(self.cancel_url).status_code, 404)
        self.assertEqual(browser.post(self.cancel_url).status_code, 404)

        browser.force_login(self.customer)
        self.assertEqual(browser.get(self.cancel_url).status_code, 200)
        transition_order(self.admin, self.order.pk, "transit")
        self.assertNotContains(browser.get(self.detail_url), f'href="{self.cancel_url}"')
        self.assertRedirects(browser.get(self.cancel_url), self.detail_url)
        self.assertRedirects(browser.post(self.cancel_url), self.detail_url)

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.TRANSIT)
        self.assertFalse(self.order.events.filter(kind=OrderEvent.Kind.CANCELLED).exists())
