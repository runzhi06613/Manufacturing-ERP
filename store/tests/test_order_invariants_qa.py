"""Cross-portal invariants. All requests use genuine forms and an isolated test database."""
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.urls import reverse

from store.models import CartItem, Order, OrderEvent, Product, ProductGroup, StockMovement
from store.services import checkout, transition_order
from .test_order_races_qa import _OrderFixture

Status, Event, Move = Order.Status, OrderEvent.Kind, StockMovement.Kind


class PortalLifecycle(_OrderFixture):
    def setUp(self):
        super().setUp()
        self.receive(8)

    def test_cancel_then_replay_checkout_and_cancel_again(self):
        claim = self.review(self.buyer, 3)
        first = self.confirm(self.buyer, claim)()
        self.assertEqual(first.status_code, 200)
        order = Order.objects.get()
        self.assert_stock(8, 3, 8)
        self.assertEqual(self.cancel(order)().status_code, 302)
        self.assertEqual(self.confirm(self.buyer, claim)().json(), first.json())
        self.assertEqual(self.cancel(order)().status_code, 302)
        self.assertEqual(Order.objects.count(), 1)
        self.assert_order(order, Status.CANCELLED, 3, Event.SUBMITTED, Event.CANCELLED)
        self.assert_stock(8, 0, 8)

    def test_foreign_buyer_cannot_cancel(self):
        order = self.place(self.buyer, 2)
        other = self.login(self.customer("qa-isolated"))
        self.assertEqual(other.post(reverse("shop:order_cancel", args=[order.pk])).status_code, 404)
        self.assert_order(order, Status.PENDING, 2, Event.SUBMITTED)
        self.assert_stock(8, 2, 8)

    def test_customer_cannot_cancel_legacy_dispatched(self):
        order = self.place(self.buyer, 3)
        self.assertEqual(self.ship(order)().status_code, 302)
        # Seed a historical already-dispatched order. There is no separate dispatch button now.
        Order.objects.filter(pk=order.pk).update(status=Status.DISPATCHED, fulfillment_close_due_at=None)
        OrderEvent.objects.filter(order=order, kind=Event.TRANSIT).update(kind=Event.DISPATCHED)
        self.assertEqual(self.cancel(order)().status_code, 302)
        self.assert_order(order, Status.DISPATCHED, 3, Event.SUBMITTED, Event.DISPATCHED)
        self.assert_stock(5, 0, 8, -3)

    def test_customer_cannot_cancel_after_shipment_or_completion(self):
        order = self.place(self.buyer, 3)
        self.assertEqual(self.ship(order)().status_code, 302)
        self.assertEqual(self.cancel(order)().status_code, 302)
        self.assert_order(order, Status.TRANSIT, 3, Event.SUBMITTED, Event.TRANSIT)
        self.assert_stock(5, 0, 8, -3)
        url = reverse("factory:order_action", args=[order.pk, "close"])
        self.assertEqual(self.login(self.admin).post(url, {"note": "结单"}).status_code, 302)
        self.assertEqual(self.cancel(order)().status_code, 302)
        self.assert_order(order, Status.CLOSED, 3, Event.SUBMITTED, Event.TRANSIT, Event.CLOSED)
        self.assert_stock(5, 0, 8, -3)
        for user, page in [(self.buyer, "shop:order_detail"), (self.admin, "factory:order_detail")]:
            self.assertContains(self.login(user).get(reverse(page, args=[order.pk])), order.number)

    def test_conflicting_key_and_quote_are_rejected(self):
        claim = self.review(self.buyer, 3)
        buyer = self.login(self.buyer)
        for value, key in [(claim[0], str(uuid4())), (claim[0] + "x", claim[1])]:
            r = buyer.post(reverse("shop:checkout_confirm"), {"quote": value}, headers={"Idempotency-Key": key})
            self.assertEqual(r.status_code, 400)
        self.assertTrue(CartItem.objects.filter(customer=self.buyer, quantity=3).exists())
        self.assertFalse(Order.objects.exists())
        self.assert_stock(8, 0, 8)
        self.assertEqual(self.confirm(self.buyer, claim)().status_code, 200)
        with self.assertRaises(ValidationError):
            checkout(self.buyer, {self.product.pk: (4, self.product.price, self.product.currency)}, claim[1])
        self.assert_order(Order.objects.get(), Status.PENDING, 3, Event.SUBMITTED)
        self.assert_stock(8, 3, 8)

    def test_rollback_between_reservation_and_cart_clear(self):
        claim = self.review(self.buyer, 5)
        commit = self.confirm(self.buyer, claim)
        with patch.object(OrderEvent.objects, 'create', side_effect=IntegrityError('qa injected after reserve')):
            with self.assertRaises(IntegrityError):
                commit()
        self.assertFalse(Order.objects.exists())
        self.assertEqual(CartItem.objects.get(customer=self.buyer).quantity, 5)
        self.assert_stock(8, 0, 8)
        self.assertEqual(commit().status_code, 200)
        self.assert_order(Order.objects.get(), Status.PENDING, 5, Event.SUBMITTED)
        self.assert_stock(8, 5, 8)

    def test_rollback_after_product_update_before_movement(self):
        order = self.place(self.buyer, 5)
        with patch.object(StockMovement.objects, 'bulk_create', side_effect=IntegrityError('qa ledger failure')):
            with self.assertRaises(IntegrityError):
                transition_order(self.admin, order.pk, 'transit')
        self.assert_order(order, Status.PENDING, 5, Event.SUBMITTED)
        self.assert_stock(8, 5, 8)
        self.assertEqual(self.ship(order)().status_code, 302)
        self.assert_stock(3, 0, 8, -5)

    def test_one_short_line_rolls_back_entire_cart(self):
        other = Product.objects.create(group=ProductGroup.objects.create(name="测试 B", asin="QAINV0002"),
                                       sku="QA-B", name="测试 B", price=Decimal("4.00"), is_listed=True)
        for item in [self.product, other]:
            CartItem.objects.create(product=item, customer=self.buyer, quantity=1)
        with self.assertRaises(ValidationError):
            checkout(self.buyer, {p.pk: (1, p.price, p.currency) for p in (self.product, other)}, uuid4())
        self.assertFalse(Order.objects.exists())
        self.assertEqual(CartItem.objects.count(), 2)
        self.assert_stock(8, 0, 8)
        other.refresh_from_db()
        self.assertEqual((other.stock, other.reserved, other.stock_movements.count()), (0, 0, 0))

    def test_manual_issue_key_replay_and_above_available(self):
        self.place(self.buyer, 6)
        path = reverse("factory:product_stock", args=[self.product.pk])
        operator = self.login(self.admin)
        post = dict(token=str(uuid4()), kind=Move.ISSUE, quantity=2)
        for _ in range(2):
            self.assertEqual(operator.post(path, post).status_code, 302)
        self.assertEqual(operator.post(path, {**post, "quantity":1}).status_code, 200)
        self.assertEqual(operator.post(path, {**post, "token":str(uuid4()), "quantity":1}).status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved, self.product.available_stock), (6, 6, 0))
        self.assertEqual(list(self.product.stock_movements.order_by('pk').values_list('quantity_delta','balance_after')),
                         [(8,8),(-2,6)])


class StockReplayRegression(_OrderFixture):
    """These assertions are deliberately fail-closed on an unsafe release."""
    def test_missing_key_must_not_move_stock(self):
        self.receive(8)
        path = reverse("factory:product_stock", args=[self.product.pk])
        operator = self.login(self.admin)
        for _ in range(2):
            operator.post(path, dict(kind=Move.ISSUE, quantity=2, token=''))
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.stock_movements.count()), (8, 1))

    def test_reversal_never_returns_pieces_as_cases(self):
        self.receive(3)
        order = self.place(self.buyer, 3)
        self.assertEqual(self.ship(order)().status_code, 302)
        event = order.events.get(kind=Event.TRANSIT)
        path = reverse("factory:product_edit", args=[self.product.pk])
        edit = self.login(self.admin).post(path, dict(
            price='2.50', sku=self.product.sku, currency='USD', sold_by_case='on', units_per_case=12,
            is_listed='on', ordering_preferences='1',
        ))
        self.product.refresh_from_db()
        if not self.product.sold_by_case:
            self.assertIn("sold_by_case", edit.context["form"].errors)
            return
        self.undo(order, event)()
        self.product.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual((order.status,self.product.stock,self.product.reserved), (Status.TRANSIT,0,0))

    def test_old_cart_review_cannot_consume_readded_line(self):
        self.receive(8)
        claim = self.review(self.buyer, 2)
        client = self.login(self.buyer)
        first_line = CartItem.objects.get().pk
        old = client.post(reverse('shop:checkout'), {'selected':[self.product.pk],
                          'cart_revision':client.get(reverse('shop:live_cart')).json()['revision']})
        old_claim = (old.context['quote'],old.context['token'])
        self.assertNotEqual(old_claim[1], claim[1])
        self.assertEqual(self.confirm(self.buyer,claim)().status_code, 200)
        self.review(self.buyer, 2)
        self.assertNotEqual(CartItem.objects.get().pk, first_line)
        result = self.confirm(self.buyer,old_claim)()
        self.assertEqual((result.status_code,Order.objects.count(),CartItem.objects.count()), (409,1,1))
        self.assert_stock(8,2,8)

    def test_count_form_stale_after_shipment(self):
        self.receive(8)
        order = self.place(self.buyer, 3)
        path = reverse("factory:product_stock", args=[self.product.pk])
        operator = self.login(self.admin)
        form = operator.get(path).context['form']
        data = {field.name:field.value() for field in form.hidden_fields() if field.value() is not None}
        self.assertIn('token',data)
        self.assertEqual(self.ship(order)().status_code,302)
        operator.post(path,{**data,'kind':Move.COUNT,'quantity':8,'note':'旧盘点表'})
        self.assert_stock(5,0,8,-3)

