from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import Order, Product, ProductCustomerOffer, ProductGroup, StockMovement
from store.offer_rules import set_customer_offer


class CustomerFormulaInventoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("formula-stock-admin")
        cls.first = users.create_user("formula-stock-a")
        cls.second = users.create_user("formula-stock-b")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.first, cls.second)
        group = ProductGroup.objects.create(name="Paper trays", asin="FORMULA001")
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="FORMULA-STOCK", price=Decimal("30.00"), cost_price=Decimal("18.50"),
            stock=10, is_listed=True, sold_by_case=True,
        )
        StockMovement.objects.create(
            product=cls.product, actor=cls.admin, kind=StockMovement.Kind.RECEIPT, quantity_delta=10, balance_after=10,
        )

    def setUp(self):
        self.client.force_login(self.admin)

    def formula(self, account, adjustment, discount_kind, discount_value):
        return set_customer_offer(
            self.admin, account.pk, self.product.pk, price=None, visibility=ProductCustomerOffer.Visibility.DEFAULT,
            pricing_mode="formula", adjustment=Decimal(adjustment), discount_kind=discount_kind,
            discount_value=Decimal(discount_value), expected_base_price=Decimal("30.00"), expected_currency="USD",
        )

    def purchase(self, account, quantity, expected):
        client = Client()
        client.force_login(account)
        response = client.post(reverse("shop:cart_add", args=[self.product.pk]), {"quantity": quantity})
        self.assertEqual(response.status_code, 302)
        review = client.post(reverse("shop:checkout"), {"selected": self.product.pk})
        self.assertEqual(review.status_code, 200)
        self.assertContains(review, f"{expected * quantity:.2f}")
        self.assertNotContains(review, "18.50")
        completed = client.post(reverse("shop:checkout_confirm"), {"quote": review.context["quote"]})
        self.assertEqual(completed.status_code, 302)
        order = Order.objects.get(customer=account)
        self.assertEqual((order.lines.get().unit_price, order.total), (expected, expected * quantity))
        return client, order

    def test_distinct_formulas_settle_at_displayed_prices_and_share_the_same_stock_ledger(self):
        kind = ProductCustomerOffer.DiscountKind
        # Simulate a fixed reduction saved before the move to rate-based discounts.
        first = ProductCustomerOffer.objects.create(
            customer=self.first, product=self.product, price=Decimal("24.00"), calculation_base=Decimal("30.00"),
            price_adjustment=Decimal("-2.00"), discount_kind=kind.AMOUNT, discount_value=Decimal("4.00"),
        )
        second = self.formula(self.second, "2.00", kind.PERCENT, "10.00")
        self.assertEqual((first.price, second.price), (Decimal("24.00"), Decimal("28.80")))
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved, self.product.stock_movements.count()), (10, 0, 1))

        with self.assertRaises(ValidationError):
            self.formula(self.second, "-2.00", kind.AMOUNT, "12.00")
        second.refresh_from_db()
        self.assertEqual(second.price, Decimal("28.80"))
        customer, cancelled = self.purchase(self.first, 3, first.price)
        _, shipped = self.purchase(self.second, 4, second.price)
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved, self.product.stock_movements.count()), (10, 7, 1))

        customer.post(reverse("shop:order_cancel", args=[cancelled.pk]))
        cancelled.refresh_from_db()
        self.assertEqual(cancelled.status, Order.Status.CANCELLED)
        self.client.post(reverse("factory:product_stock", args=[self.product.pk]), {
            "kind": StockMovement.Kind.RECEIPT, "quantity": 2, "token": uuid4(),
        })
        self.client.post(reverse("factory:order_action", args=[shipped.pk, "transit"]))
        shipped.refresh_from_db()
        self.assertEqual(shipped.status, Order.Status.TRANSIT)
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (8, 0))
        self.assertEqual(list(self.product.stock_movements.order_by("pk").values_list("quantity_delta", "balance_after")),
                         [(10, 10), (2, 12), (-4, 8)])
