from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from functools import partial
from threading import Barrier
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature

from store.access import CUSTOMER_GROUP
from store.models import CartItem, Order, OrderEvent, Product, ProductGroup, StockMovement
from store.services import cancel_customer_order, checkout, transition_order


def _customer(username):
    user = get_user_model().objects.create_user(username)
    group, _created = Group.objects.get_or_create(name=CUSTOMER_GROUP)
    user.groups.add(group)
    return user


def _product(sku, stock, price):
    group = ProductGroup.objects.create(name=sku)
    return Product.objects.create(
        group=group, name=sku, sku=sku, asin=sku, price=Decimal(price), stock=stock, is_listed=True,
    )


def _place_order(customer, reservations):
    for product, quantity in reservations:
        CartItem.objects.create(customer=customer, product=product, quantity=quantity)
    return checkout(
        customer, {product.pk: (quantity, product.price) for product, quantity in reservations}, uuid4(),
    )


class CustomerCancellationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = _customer("cancel-service-buyer")
        cls.other = _customer("cancel-service-other")
        cls.factory = get_user_model().objects.create_superuser("cancel-service-factory")
        cls.red = _product("CANCEL-RED", stock=10, price="2.40")
        cls.blue = _product("CANCEL-BLU", stock=8, price="3.15")
        cls.order = _place_order(cls.buyer, [(cls.red, 2), (cls.blue, 3)])
        cls.other_order = _place_order(cls.other, [(cls.red, 4)])

    def test_cancel_releases_only_this_order_and_records_the_customer_once(self):
        original_lines = list(self.order.lines.values())
        original_total = self.order.total
        self.assertEqual(cancel_customer_order(self.buyer, self.order.pk).status, Order.Status.CANCELLED)
        self.assertEqual(cancel_customer_order(self.buyer, self.order.pk).pk, self.order.pk)

        for product in (self.red, self.blue):
            product.refresh_from_db()
        self.order.refresh_from_db()
        self.other_order.refresh_from_db()
        self.assertEqual((self.red.stock, self.red.reserved, self.red.available_stock), (10, 4, 6))
        self.assertEqual((self.blue.stock, self.blue.reserved, self.blue.available_stock), (8, 0, 8))
        self.assertEqual(self.other_order.status, Order.Status.PENDING)
        self.assertEqual(self.order.status, Order.Status.CANCELLED)
        self.assertEqual(self.order.total, original_total)
        self.assertEqual(list(self.order.lines.values()), original_lines)
        self.assertFalse(StockMovement.objects.filter(order=self.order).exists())
        self.assertEqual(
            list(self.order.events.values_list("kind", "actor_id")),
            [(OrderEvent.Kind.SUBMITTED, self.buyer.pk), (OrderEvent.Kind.CANCELLED, self.buyer.pk)],
        )

    def test_cancel_service_requires_an_active_customer_and_their_own_order(self):
        for actor in (AnonymousUser(), self.factory):
            with self.subTest(actor=actor), self.assertRaises(PermissionDenied):
                cancel_customer_order(actor, self.order.pk)
        self.buyer.is_active = False
        with self.assertRaises(PermissionDenied):
            cancel_customer_order(self.buyer, self.order.pk)
        with self.assertRaises(ValidationError):
            cancel_customer_order(self.other, self.order.pk)
        with self.assertRaises(PermissionDenied):
            transition_order(self.other, self.order.pk, "cancel")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.PENDING)
        self.assertEqual(self.order.events.count(), 1)

    def test_shipment_prevents_late_customer_cancellation(self):
        transition_order(self.factory, self.order.pk, "transit")
        with self.assertRaises(ValidationError):
            cancel_customer_order(self.buyer, self.order.pk)

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.TRANSIT)
        self.assertFalse(self.order.events.filter(kind=OrderEvent.Kind.CANCELLED).exists())
        self.assertEqual(StockMovement.objects.filter(order=self.order).count(), 2)


class CustomerCancellationRaceTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_only_one_of_customer_cancellation_and_factory_shipment_wins(self):
        customer = _customer("cancel-race-customer")
        factory = get_user_model().objects.create_superuser("cancel-race-factory")
        product = _product("RACE-ITEM", stock=10, price="3.00")
        order = _place_order(customer, [(product, 3)])
        ready = Barrier(2, timeout=8)

        def attempt(operation):
            try:
                ready.wait()
                return operation().status
            except ValidationError:
                return None
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(attempt, (
                partial(cancel_customer_order, customer, order.pk),
                partial(transition_order, factory, order.pk, "transit"),
            )))

        product.refresh_from_db()
        order.refresh_from_db()
        self.assertCountEqual(outcomes, [order.status, None])
        cancelled = order.status == Order.Status.CANCELLED
        self.assertEqual(product.reserved, 0)
        self.assertEqual(product.stock, 10 if cancelled else 7)
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 0 if cancelled else 1)
        self.assertEqual(order.events.count(), 2)
        event = order.events.exclude(kind=OrderEvent.Kind.SUBMITTED).get()
        self.assertEqual(event.kind, OrderEvent.Kind.CANCELLED if cancelled else OrderEvent.Kind.TRANSIT)
        self.assertEqual(event.actor_id, customer.pk if cancelled else factory.pk)
