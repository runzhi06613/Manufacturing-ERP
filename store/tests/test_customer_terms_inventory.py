from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.ai_queries import run_tool
from store.models import Currency, Order, Product, ProductCustomerOffer, ProductGroup, StockMovement
from store.offer_rules import set_customer_offer
from store.services import checkout_direct


Visibility = ProductCustomerOffer.Visibility
Movement = StockMovement.Kind


def fixtures():
    users = get_user_model().objects
    admin = users.create_superuser("terms-admin")
    first = users.create_user("terms-buyer-a")
    second = users.create_user("terms-buyer-b")
    Group.objects.get_or_create(name=CUSTOMER_GROUP)[0].user_set.add(first, second)
    group = ProductGroup.objects.create(name="Test order cases", asin="TERMS00001")
    product = Product.objects.create(
        group=group, name=group.name, sku="TERMS-SHARED-SKU", price=Decimal("30.00"),
        cost_price=Decimal("17.37"), currency=Currency.USD, stock=10,
        sold_by_case=True, is_listed=True,
    )
    StockMovement.objects.create(
        product=product, actor=admin, kind=Movement.RECEIPT, quantity_delta=10, balance_after=10,
    )
    return admin, first, second, product


class CustomerTermsInventoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin, cls.first, cls.second, cls.product = fixtures()

    def setUp(self):
        self.client.force_login(self.admin)
        self.buyer = Client()
        self.buyer.force_login(self.first)
        self.other = Client()
        self.other.force_login(self.second)

    def terms(self, account, price, visibility=Visibility.DEFAULT):
        return set_customer_offer(
            self.admin, account.pk, self.product.pk, price=Decimal(price) if price is not None else None,
            visibility=visibility,
        )

    def balances(self, stock, reserved, deltas):
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved, self.product.available_stock),
                         (stock, reserved, max(0, stock - reserved)))
        entries = list(self.product.stock_movements.order_by("pk").values_list("quantity_delta", "balance_after"))
        running = 0
        expected = []
        for delta in deltas:
            running += delta
            expected.append((delta, running))
        self.assertEqual(entries, expected)
        self.assertEqual(running, stock)

    def review(self, browser, quantity):
        created = browser.post(reverse("shop:cart_add", args=[self.product.pk]), {"quantity": quantity})
        self.assertEqual(created.status_code, 302)
        quote = browser.post(reverse("shop:checkout"), {"selected": self.product.pk})
        self.assertEqual(quote.status_code, 200)
        return quote.context["quote"]

    def buy(self, browser, account, quantity, unit_price):
        quote = self.review(browser, quantity)
        self.assertEqual(browser.post(reverse("shop:checkout_confirm"), {"quote": quote}).status_code, 302)
        order = Order.objects.get(customer=account)
        line = order.lines.get()
        self.assertEqual((line.product_id, line.quantity, line.unit_price, order.total),
                         (self.product.pk, quantity, Decimal(unit_price), Decimal(unit_price) * quantity))
        return order

    def change_stock(self, kind, quantity):
        return self.client.post(reverse("factory:product_stock", args=[self.product.pk]), {
            "kind": kind, "quantity": quantity, "token": uuid4(), "note": "Customer terms stock verification",
        })

    def test_distinct_prices_share_stock_across_checkout_cancellation_shipping_and_manual_movements(self):
        self.terms(self.first, "22.00")
        self.terms(self.second, "28.00")
        self.balances(10, 0, [10])

        first_order = self.buy(self.buyer, self.first, 4, "22.00")
        self.balances(10, 4, [10])
        second_order = self.buy(self.other, self.second, 5, "28.00")
        self.balances(10, 9, [10])
        self.assertContains(self.change_stock(Movement.ISSUE, 2), "可出库数量不足")
        self.balances(10, 9, [10])

        # Changing what a customer can see or pay must not change already-placed orders.
        self.terms(self.first, "21.00", Visibility.HIDDEN)
        self.terms(self.second, "29.00")
        first_order.refresh_from_db()
        second_order.refresh_from_db()
        self.assertEqual((first_order.total, second_order.total), (Decimal("88.00"), Decimal("140.00")))
        self.balances(10, 9, [10])

        cancel_url = reverse("shop:order_cancel", args=[first_order.pk])
        for _ in range(2):
            self.assertEqual(self.buyer.post(cancel_url).status_code, 302)
        first_order.refresh_from_db()
        self.assertEqual(first_order.status, Order.Status.CANCELLED)
        self.balances(10, 5, [10])

        self.assertEqual(self.change_stock(Movement.RECEIPT, 3).status_code, 302)
        self.balances(13, 5, [10, 3])
        self.assertEqual(self.change_stock(Movement.ISSUE, 2).status_code, 302)
        self.balances(11, 5, [10, 3, -2])
        dispatch = reverse("factory:order_action", args=[second_order.pk, "transit"])
        for _ in range(2):
            self.assertEqual(self.client.post(dispatch).status_code, 302)
        second_order.refresh_from_db()
        self.assertEqual(second_order.status, Order.Status.TRANSIT)
        self.balances(6, 0, [10, 3, -2, -5])

    def test_stale_quotes_cannot_buy_at_previous_price_or_buy_newly_hidden_product(self):
        self.terms(self.first, "22.00")
        self.terms(self.second, "28.00")
        quote = self.review(self.buyer, 2)
        self.terms(self.first, "21.00")
        repriced = self.buyer.post(reverse("shop:checkout_confirm"), {"quote": quote})
        self.assertContains(repriced, "US$42.00", status_code=409)
        self.balances(10, 0, [10])

        self.terms(self.first, "21.00", Visibility.HIDDEN)
        rejected = self.buyer.post(reverse("shop:checkout_confirm"), {"quote": repriced.context["quote"]})
        self.assertEqual(rejected.status_code, 409)
        self.assertFalse(Order.objects.exists())
        self.balances(10, 0, [10])
        self.buy(self.other, self.second, 2, "28.00")
        self.balances(10, 2, [10])

    def test_customer_visibility_and_internal_cost_never_reach_customer_catalog_or_ai(self):
        self.terms(self.first, "22.00", Visibility.HIDDEN)
        self.terms(self.second, "28.00")
        detail = reverse("shop:product_detail", args=[self.product.group_id])
        catalog = reverse("shop:catalog")
        self.assertEqual(self.buyer.get(detail).status_code, 404)
        hidden_search = self.buyer.get(catalog, {"q": self.product.name})
        self.assertNotContains(hidden_search, detail)
        self.assertContains(hidden_search, "没有找到匹配的商品。")
        self.assertEqual(self.buyer.post(reverse("shop:cart_add", args=[self.product.pk]), {"quantity": 1}).status_code, 404)
        result, _ = run_tool(self.first, "catalog_lookup", {"q": self.product.name})
        self.assertEqual(result["rows"], [])
        for response in (self.other.get(catalog), self.other.get(detail)):
            self.assertContains(response, "US$28.00")
            self.assertNotContains(response, "17.37")
            self.assertNotContains(response, "22.00")
        result, _ = run_tool(self.second, "catalog_lookup", {"q": self.product.name})
        self.assertEqual(result["rows"][0]["price_usd"], "28.00")
        self.assertNotIn("17.37", str(result))
        self.balances(10, 0, [10])


class ConcurrentCustomerTermsInventoryTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_parallel_customers_cannot_reserve_the_same_last_units_at_different_prices(self):
        admin, first, second, product = fixtures()
        accounts = ((first, Decimal("22.00")), (second, Decimal("28.00")))
        for customer, price in accounts:
            set_customer_offer(admin, customer.pk, product.pk, price=price, visibility=Visibility.DEFAULT)
        starting = Barrier(2)

        def buy(customer, price):
            close_old_connections()
            try:
                starting.wait(timeout=10)
                order = checkout_direct(
                    customer, product.pk, 6, price, uuid4(), sku=product.sku,
                    asin=product.asin, variant_label=product.variant_label, currency=product.currency,
                )
                return order.pk
            except ValidationError:
                return None
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            jobs = [executor.submit(buy, customer, price) for customer, price in accounts]
            results = [job.result(timeout=20) for job in jobs]
        self.assertEqual(sum(result is not None for result in results), 1)
        order = Order.objects.get()
        self.assertEqual(order.total, dict((customer.pk, price) for customer, price in accounts)[order.customer_id] * 6)
        product.refresh_from_db()
        self.assertEqual((product.stock, product.reserved, product.available_stock), (10, 6, 4))
