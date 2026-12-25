from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.models import CartItem, Currency, Order, Product, ProductCustomerOffer, ProductGroup, StockMovement


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class WarehouseCartTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("manager")
        cls.warehouse = users.create_user("warehouse")
        cls.finance = users.create_user("finance")
        cls.buyer = users.create_user("buyer-1", first_name="北区店", email="private@example.org")
        cls.other = users.create_user("buyer-2", first_name="北区店")
        cls.customers = Group.objects.get_or_create(name=CUSTOMER_GROUP)[0]
        cls.customers.user_set.add(cls.buyer, cls.other)
        Group.objects.get_or_create(name=WAREHOUSE_GROUP)[0].user_set.add(cls.warehouse)
        Group.objects.get_or_create(name=FINANCE_GROUP)[0].user_set.add(cls.finance)
        group = ProductGroup.objects.create(name="Coffee", option_names=["Size"])
        cls.cup = Product.objects.create(group=group, name="Paper cup", sku="CU-1", option_values=["S"],
                                         stock=20, price="5.00", currency=Currency.USD, is_listed=True)
        cls.coffee = Product.objects.create(group=group, name="Beans", sku="BE-2", option_values=["L"],
                                            price="4.00", stock=10, price_per_pound=True, weight_lb="2.25",
                                            sold_by_case=True, currency=Currency.USD, is_listed=True)
        ProductCustomerOffer.objects.create(customer=cls.buyer, product=cls.cup, price="3.00")
        cls.early = CartItem.objects.create(customer=cls.buyer, product=cls.cup, quantity=2,
                                             started_at=timezone.now()-timedelta(hours=49))
        CartItem.objects.create(customer=cls.buyer, product=cls.coffee, quantity=3)
        CartItem.objects.create(customer=cls.other, product=cls.cup, quantity=3)
        cls.url = reverse("factory:customer_carts")
        cls.detail = reverse("factory:customer_cart", args=[cls.buyer.pk])

    def setUp(self):
        self.client.force_login(self.warehouse)

    def test_expired_and_active_rows_match_customer_currency_and_weight(self):
        result = self.client.get(self.url)
        self.assertContains(result, "已到期")
        self.assertContains(result, "Size: L")
        self.assertContains(result, "BE-2")
        self.assertNotContains(result, "private@example.org")
        self.assertIn("no-store", result["Cache-Control"])
        cart, other = result.context["carts"]
        self.assertEqual(cart["deadline"], self.early.deadline)
        self.assertEqual([item["expired"] for item in cart["rows"]], [True, False])
        self.assertEqual(cart["totals"], [("USD", Decimal("33.00"))])
        self.assertEqual(other["totals"], [("USD", Decimal("15.00"))])

    def test_role_permissions_read_only_and_links(self):
        before = list(CartItem.objects.values())
        self.assertContains(self.client.get(reverse("factory:orders")), self.url)
        self.assertContains(self.client.get(self.detail), "北区店")
        self.assertEqual(self.client.post(self.detail, {"quantity": 99}).status_code, 405)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("factory:customers")), self.url)
        self.assertContains(self.client.get(reverse("factory:customer_detail", args=[self.buyer.pk])), self.detail)
        for actor in (self.buyer, self.finance):
            self.client.force_login(actor)
            for path in (self.detail, self.url):
                self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(list(CartItem.objects.values()), before)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(StockMovement.objects.exists())

    def test_scoped_cart_search_and_pagination(self):
        result = self.client.get(self.detail)
        self.assertNotContains(result, self.other.username)
        self.assertEqual(len(self.client.get(self.url, {"q":"北区"}).context["carts"]), 2)
        self.assertEqual(len(self.client.get(self.url, {"q":"buyer-1"}).context["carts"]), 1)
        self.assertContains(self.client.get(self.url, {"q":"no match"}), "暂无购物车商品")
        for index in range(9):
            account = get_user_model().objects.create_user(f"buyer-{index+10}")
            self.customers.user_set.add(account)
            CartItem.objects.create(customer=account, quantity=1, product=self.cup)
        result = self.client.get(self.url, {"q":"buyer-", "page": 2})
        self.assertEqual(len(result.context["carts"]), 1)
        self.assertEqual(result.context["page"].paginator.count, 11)
        self.assertContains(result, "q=buyer-")

    def test_restricted_and_unavailable_items_keep_labels_but_have_no_estimate(self):
        Product.objects.filter(pk=self.cup.pk).update(customers_only=True)
        ProductCustomerOffer.objects.filter(customer=self.buyer).update(visibility="default")
        Product.objects.filter(pk=self.coffee.pk).update(max_order_quantity=2)
        result = self.client.get(self.detail)
        self.assertContains(result, "对该客户不可售")
        self.assertContains(result, "CU-1")
        self.assertContains(result, "超过每单限购")
        self.assertEqual(result.context["carts"][0]["totals"], [])
        Product.objects.filter(pk=self.cup.pk).update(customers_only=False, reserved=19)
        self.assertContains(self.client.get(self.detail), "库存不足")

    def test_shared_stock_overcommit_is_not_counted_twice(self):
        Product.objects.filter(pk=self.cup.pk).update(stock=4)
        Product.objects.filter(pk=self.coffee.pk).update(stock=0, stock_source=self.cup, currency=Currency.USD)
        result = self.client.get(self.detail)
        self.assertContains(result, "共享库存不足", count=2)
        self.assertEqual(result.context["carts"][0]["totals"], [])

    def test_private_cart_change_hints_and_read_only_partial_refresh(self):
        from store.factory_live import cart_version, live_version

        with self.assertNumQueries(1):
            initial = cart_version()
        standard = live_version()
        endpoint = reverse("factory:order_notifications")
        for path in [self.url, self.detail]:
            response = self.client.get(path)
            self.assertContains(response, f'data-live-version="{initial}"')
            self.assertContains(response, 'data-live-carts')
            self.assertContains(response, 'data-cart-expiry')
        CartItem.objects.filter(pk=self.early.pk).update(quantity=3)
        self.assertEqual(live_version(), standard)
        data = self.client.get(endpoint, {"watch": "carts"})
        self.assertIn("no-store", data["Cache-Control"])
        self.assertEqual(set(data.json()), {"count", "checked_at", "version", "viewer"})
        self.assertNotEqual(data.json()["version"], initial)
        self.assertEqual(data.json()["version"], cart_version())
        self.assertEqual(data.json()["viewer"], str(self.warehouse.pk))
        result = self.client.get(self.url, {"q": "buyer-1"}, headers={"X-ERP-Fragment": "balances"})
        self.assertNotContains(result, self.other.username)
        self.assertEqual(result.context["carts"][0]["totals"][0], ("USD", Decimal("36.00")))
        CartItem.objects.filter(customer=self.buyer).delete()
        self.assertNotEqual(cart_version(), data.json()["version"])
        empty = self.client.get(self.detail, headers={"X-ERP-Fragment": "balances"})
        self.assertContains(empty, 'data-live-carts')
        self.assertContains(empty, '暂无购物车商品')
        self.assertNotContains(empty, self.other.username)
        for user in [self.buyer, self.finance]:
            self.client.force_login(user)
            self.assertEqual(self.client.get(endpoint, {"watch": "carts"}).status_code, 403)
            self.assertEqual(self.client.get(self.detail, headers={"X-ERP-Fragment":"balances"}).status_code, 403)
