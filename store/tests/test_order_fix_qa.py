"""Compatibility, replay and stale-write guards for the order/stock candidate."""
from functools import partial
from uuid import uuid4

from django.core import signing
from django.urls import reverse

from store.cart_checkout import QUOTE_SALT
from store.models import CartItem, Order, OrderEvent, Product, StockAdjustmentBatch, StockMovement
from . import test_order_races_qa as rq

Status, Event, Move = Order.Status, OrderEvent.Kind, StockMovement.Kind


class OrderFixTests(rq._OrderFixture):
    race = rq.OrderRaceTests.race

    def setUp(self):
        super().setUp()
        self.receive(8)
        self.factory = self.login(self.admin)
        self.path = reverse("factory:product_stock", args=[self.product.pk])

    def fresh_fields(self, path):
        response = self.factory.get(path)
        self.assertEqual(response.status_code, 200)
        hidden = {field.name: field.value() for field in response.context["form"].hidden_fields()}
        for key, value in hidden.items():
            self.assertContains(response, f'name="{key}" value="{value}"')
        return hidden

    def test_whole_shipment_undo_and_newly_reviewed_reship(self):
        order = self.place(self.buyer, 3)
        detail = reverse("factory:order_detail", args=[order.pk])
        ship = reverse("factory:order_action", args=[order.pk, "transit"])
        old = self.fresh_fields(detail)
        self.assertEqual(old, {"revision": 0})
        self.assertEqual(self.factory.post(ship, old).status_code, 302)
        self.assertEqual(self.undo(order, order.events.get(kind=Event.TRANSIT))().status_code, 302)
        self.assertContains(self.factory.post(ship, old), "订单状态或内容已经变化")
        self.assertContains(self.factory.post(ship, {}), "订单状态或内容已经变化")
        self.assert_stock(8, 3, 8, -3, 3)
        fresh = self.fresh_fields(detail)
        self.assertEqual(fresh, {"revision": 1})
        for _ in range(5):
            self.assertEqual(self.factory.post(ship, fresh).status_code, 302)
        self.assert_order(order, Status.TRANSIT, 3, Event.SUBMITTED, Event.TRANSIT, Event.UNSHIP, Event.TRANSIT)
        self.assert_stock(5, 0, 8, -3, 3, -3)

    def test_stock_token_missing_or_blank_on_every_operation(self):
        for kind in (Move.RECEIPT, Move.ISSUE, Move.COUNT):
            for token in ({}, {"token": ""}, {"token": "bad"}):
                with self.subTest(kind=kind, token=token):
                    rejected = self.factory.post(self.path, {"kind": kind, "quantity": 3, **token})
                    self.assertContains(rejected, "库存调整凭据无效")
        self.assert_stock(8, 0, 8)

    def test_count_binds_version_to_token_and_does_not_duplicate_adjustment(self):
        original = self.fresh_fields(self.path)
        self.assertEqual(set(original), {"token", "count_version"})
        body = {"kind": Move.COUNT, "quantity": 6, **original}
        for wrong in ({"count_version": ""}, {"count_version": "bad"}, {"token": str(uuid4())}):
            rejected = self.factory.post(self.path, {**body, **wrong})
            self.assertContains(rejected, "库存或规格已变化")
        self.assert_stock(8, 0, 8)
        self.assertFalse(StockAdjustmentBatch.objects.filter(token=original["token"]).exists())
        for _ in range(5):
            self.assertEqual(self.factory.post(self.path, body).status_code, 302)
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (6, 0))
        self.assertEqual(list(self.product.stock_movements.order_by("pk").values_list("quantity_delta", flat=True)),
                         [8, -2])

    def test_count_invalidated_by_reservations_or_a_zero_net_movement(self):
        old = self.fresh_fields(self.path)
        order = self.place(self.buyer, 2)
        body = {**old, "kind": Move.COUNT, "quantity": 4}
        self.assertContains(self.factory.post(self.path, body), "库存或规格已变化")
        self.assert_stock(8, 2, 8)
        self.assertEqual(self.cancel(order)().status_code, 302)
        for kind in (Move.RECEIPT, Move.ISSUE):
            form = self.fresh_fields(self.path)
            post = {**form, "kind": kind, "quantity": 1}
            for _ in range(2):
                self.assertEqual(self.factory.post(self.path, post).status_code, 302)
        self.assertContains(self.factory.post(self.path, body), "库存或规格已变化")
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (8, 0))
        self.assertEqual(list(self.product.stock_movements.order_by("pk").values_list("quantity_delta", flat=True)),
                         [8, 1, -1])

    def test_case_size_mismatch_blocks_undo_until_units_match(self):
        Product.objects.filter(pk=self.product.pk).update(sold_by_case=True, units_per_case=12)
        order = self.place(self.buyer, 8)
        self.assertEqual(self.ship(order)().status_code, 302)
        undo = self.undo(order, order.events.get(kind=Event.TRANSIT))
        Product.objects.filter(pk=self.product.pk).update(units_per_case=24)
        self.assertEqual(undo().status_code, 302)
        self.assert_order(order, Status.TRANSIT, 8, Event.SUBMITTED, Event.TRANSIT)
        self.assert_stock(0, 0, 8, -8)
        Product.objects.filter(pk=self.product.pk).update(units_per_case=12)
        self.assertEqual(undo().status_code, 302)
        self.assert_order(order, Status.PENDING, 8, Event.SUBMITTED, Event.TRANSIT, Event.UNSHIP)
        self.assert_stock(8, 8, 8, -8, 8)

    def test_legacy_review_requires_recheck_but_committed_request_returns_same_receipt(self):
        quote, key = self.review(self.buyer, 2)
        payload = signing.loads(quote, salt=QUOTE_SALT)
        payload.pop("cart_lines")
        old = (signing.dumps(payload, salt=QUOTE_SALT), key)
        self.assertEqual(self.confirm(self.buyer, old)().status_code, 409)
        self.assertFalse(Order.objects.exists())
        self.assert_stock(8, 0, 8)
        first = self.confirm(self.buyer, (quote, key))()
        self.assertEqual(first.status_code, 200)
        new = self.review(self.buyer, 2)
        second_line = CartItem.objects.get().pk
        for retry in (old, (quote, key)):
            self.assertEqual(self.confirm(self.buyer, retry)().json(), first.json())
            self.assertEqual(CartItem.objects.get().pk, second_line)
        self.assertEqual(self.confirm(self.buyer, new)().status_code, 409)
        self.assertEqual(CartItem.objects.get().pk, second_line)
        self.assert_stock(8, 2, 8)
        repeat = self.confirm(self.buyer, new)
        repeat.args[1]["repeat_order"] = "1"
        self.assertEqual(repeat().status_code, 200)
        self.assertEqual(Order.objects.count(), 2)
        self.assert_stock(8, 4, 8)

    def test_two_admins_counting_the_same_stock_can_only_apply_one_snapshot(self):
        manager = rq.User.objects.create_superuser("counter-other", password=self.password)
        other = self.login(manager)
        first = {**self.fresh_fields(self.path), "kind": Move.COUNT, "quantity": 6}
        form = other.get(self.path).context["form"]
        second = {**{f.name: f.value() for f in form.hidden_fields()}, "kind": Move.COUNT, "quantity": 7}
        results = self.race(rq.ProductGroup, partial(self.factory.post, self.path, first),
                            partial(other.post, self.path, second))
        self.assertCountEqual([r.status_code for r in results], [200, 302])
        winner = next(i for i, r in enumerate(results) if r.status_code == 302)
        self.assertContains(results[1 - winner], "库存或规格已变化")
        actor, accepted, rejected = ((self.admin, first, second), (manager, second, first))[winner]
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, accepted["quantity"])
        movement = self.product.stock_movements.get(kind=Move.COUNT)
        self.assertEqual((movement.actor_id, movement.quantity_delta, movement.balance_after),
                         (actor.pk, accepted["quantity"] - 8, accepted["quantity"]))
        self.assertFalse(StockAdjustmentBatch.objects.filter(token=rejected["token"]).exists())
