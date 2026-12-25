from datetime import timedelta
from decimal import Decimal
from functools import partial
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from store.live_cart import apply_delta, snapshot
from store.models import CartItem, Order, OrderEvent, Product
from store.order_settlement import save_payment
from store.sales_accounting import _sales_amounts
from store.services import transition_order
from . import test_order_races_qa as qa
from .test_cart_review import make_product


class WarehouseCheckout(qa._OrderFixture):
    race = qa.OrderRaceTests.race

    def setUp(self):
        super().setUp()
        self.receive(50)
        self.product.refresh_from_db()
        self.factory = self.login(self.admin)

    def test_cart_start_survives_deletion_first_line_and_restarts_only_after_empty(self):
        product2 = make_product("OTHER-QA", "TEST000002")
        apply_delta(self.buyer, self.product.pk, 1, uuid4())
        original = snapshot(self.buyer)["deadline"]
        apply_delta(self.buyer, product2.pk, 2, uuid4())
        apply_delta(self.buyer, self.product.pk, -1, uuid4())
        apply_delta(self.buyer, product2.pk, -1, uuid4())
        self.assertEqual(snapshot(self.buyer)["deadline"], original)
        apply_delta(self.buyer, product2.pk, -1, uuid4())
        self.assertNotIn("deadline", snapshot(self.buyer))
        apply_delta(self.buyer, self.product.pk, 1, uuid4())
        self.assertGreater(snapshot(self.buyer)["deadline"], original)
        response = self.login(self.buyer).get(reverse("shop:cart"))
        self.assertNotContains(response, 'name="delivery_note"')
        self.assertNotContains(response, 'id="cart-note"')
        self.assertContains(response, "data-cart-clock")

    def test_expiry_blocks_old_quote_but_fresh_review_and_retry_once(self):
        start = timezone.now() - timedelta(hours=48) + timedelta(seconds=20)
        CartItem.objects.create(customer=self.buyer, product=self.product, quantity=1, started_at=start)
        client = self.login(self.buyer)
        review = partial(client.post, reverse("shop:checkout"), {"selected": self.product.pk})
        old = review().context["quote"]
        later = start + timedelta(hours=48)
        with patch('django.utils.timezone.now', return_value=later):
            url = reverse('shop:checkout_confirm')
            denied = client.post(url, {"quote":old})
            self.assertContains(denied, '购物车已到期', status_code=409)
            self.assertTrue(CartItem.objects.filter(customer=self.buyer).exists())
            self.assertFalse(Order.objects.exists())
            new = review().context["quote"]
            for _ in range(5):
                result = client.post(url, {"quote":new}, headers={"Accept":"application/json"})
                self.assertEqual(result.status_code, 200)
        self.assertEqual(Order.objects.count(), 1)
        self.assert_stock(50, 1, 50)

    def test_change_draft_before_ship_then_close_and_replay(self):
        order = self.place(self.buyer, 40)
        url = reverse('factory:order_payment', args=(order.pk,))
        info = reverse('factory:order_detail', args=(order.pk,))
        self.assertContains(self.factory.get(info), url)
        payment = self.factory.get(url)
        self.assertContains(payment, '实际收款')
        self.assertContains(payment, 'data-symbol="US$"')
        self.assertContains(payment, 'US$100.00')
        editing = self.factory.get(reverse("factory:order_edit", args=(order.pk,)))
        self.assertContains(editing, self.product.name)
        self.assertNotContains(editing, 'name="discount_amount"')
        p = dict(revision=0,state='pending',due=100,rate='9.5',actual=1,acknowledge='on')
        self.assertEqual(self.factory.post(url,p).status_code,302)
        order.refresh_from_db()
        self.assertEqual(order.settlement_rate,Decimal("9.5"))
        self.assertEqual((order.total,order.settlement_paid,order.status), (100,95,'pending'))
        self.assert_stock(50,40,50)
        transition_order(self.admin,order.pk,'transit',revision=1)
        p.update(revision=1,state='transit',rate=8,action='close')
        for _ in range(5):
            self.assertEqual(self.factory.post(url,p).status_code,302)
        order.refresh_from_db()
        self.assertEqual((order.status,order.total,order.settlement_discount,order.settlement_payable),('closed',80,20,100))
        self.assertEqual(order.events.filter(kind='closed').count(),1)
        self.assertEqual(sum(_sales_amounts(order)),80)
        self.assertNotContains(self.factory.get(info),url)
        self.assert_stock(10,0,50,-40)

    def test_payable_discount_tax_and_total_match_for_one_cent_and_full_waiver(self):
        self.product.taxable=True
        self.product.sales_tax_rate=Decimal("8.875")
        self.product.save()
        for index, (rate, actual) in enumerate((('0.018','0.01'), ('0','0.00'), ('8','4.35'), ('10','5.44'))):
            order=self.place(self.customer('priced'+str(index)),2)
            transition_order(self.admin,order.pk,'transit',revision=0)
            order=save_payment(self.admin,order.pk,revision=0,state='transit',due=order.total,rate=Decimal(rate),close=True)
            order.refresh_from_db()
            self.assertEqual(order.total, Decimal(actual))
            self.assertEqual(sum(_sales_amounts(order))+order.tax_amount,order.total)
            self.assertEqual(order.tax_amount, order.lines.get().tax_amount)
            self.assertEqual(order.merchandise_total,Decimal('5.00'))
        self.assert_stock(42,0,50,-2,-2,-2,-2)

    def test_cannot_override_closed_receivable_or_stale_or_invalid(self):
        order = self.place(self.buyer, 1)
        apply = partial(save_payment, self.admin, order.pk, revision=0,state='pending',due=order.total)
        for bad in ("-1","10.1","1.0001"):
            with self.assertRaises(ValidationError):
                apply(rate=Decimal(bad))
        with self.assertRaises(PermissionDenied):
            save_payment(self.buyer,order.pk,revision=0,state='pending',due=order.total,rate=Decimal('0'))
        transition_order(self.admin,order.pk,'transit',revision=0)
        with self.assertRaises(ValidationError):
            apply(rate=Decimal('1'))
        Order.objects.filter(pk=order.pk).update(fulfillment_close_due_at=timezone.now()-timedelta(seconds=1))
        with self.assertRaises(ValidationError):
            apply(rate=Decimal('1'),state='transit')
        order.refresh_from_db()
        self.assertIsNone(order.settlement_paid)
        self.assertEqual(order.status,'transit')

    def test_race_two_admins_only_one_settlement(self):
        order=self.place(self.buyer,4)
        transition_order(self.admin,order.pk,'transit',revision=0)
        url=reverse("factory:order_payment",args=(order.pk,))
        second = self.login(qa.User.objects.create_superuser("other", password=self.password))
        requests=[partial(browser.post,url,dict(state="transit",revision=0,due="10.00",rate=amount,
                                               action="close",acknowledge="on"))
                  for browser,amount in [(self.factory,'6.00'),(second,'8.00')]]
        self.race(Order,*requests)
        order.refresh_from_db()
        self.assertIn(order.total,(6,8))
        self.assertEqual(order.events.filter(kind=OrderEvent.Kind.CLOSED).count(),1)
        self.assertEqual(order.settlement_discount+order.total,10)
        self.assert_stock(46,0,50,-4)
