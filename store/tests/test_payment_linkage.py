from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from store.access import FINANCE_GROUP
from store.customer_statements import _balance_rows
from store.delivery_reconciliation import reconcile_delivery
from store.models import Order
from store.order_edits import ORDER_FIELDS, update_pending
from store.order_settlement import save_payment
from store.order_weighing import _save_weights
from store.report_dates import BEIJING
from store.services import ship_order_part, transition_order
from . import test_order_races_qa as qa


class LinkedPaymentTests(qa._OrderFixture):
    def setUp(self):
        super().setUp()
        self.receive(50)
        self.product.refresh_from_db()
        self.factory = self.login(self.admin)
        self.shop = self.login(self.buyer)

    def proposal(self, units=4, rate="8.5"):
        order = self.place(self.buyer, units)
        return save_payment(self.admin, order.pk, revision=0, state="pending", due=order.total, rate=Decimal(rate))

    def assert_delivery_ledger(self):
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock,self.product.reserved),(47,0))
        rows = list(self.product.stock_movements.order_by("pk"))
        self.assertEqual([(r.quantity_delta,r.balance_after) for r in rows], [(50,50),(-5,45),(2,47)])
        self.assertEqual(rows[-1].kind,qa.Move.RECEIPT)
        self.assertEqual(rows[-1].shipment_event.kind,"delivery")

    def test_warehouse_reprices_then_delivers_and_collects_across_portals(self):
        self.product.taxable = True
        self.product.sales_tax_rate = Decimal("10.000")
        self.product.save()
        order = self.proposal()
        self.assertEqual(order.settlement_paid, Decimal("9.35"))
        header = {name: getattr(order, name) for name in ORDER_FIELDS}
        header["revision"] = 1
        order = update_pending(self.admin, order.pk, header, [
            dict(sku=self.product.sku, quantity=5, unit_price=Decimal("6"), warehouse_note="", case_weights=[])])
        self.assertEqual((order.total,order.tax_amount,order.settlement_paid), (33,3,Decimal("28.05")))
        self.assertFalse(order.active_settlement)
        self.assert_stock(50,5,50)
        for url in ("shop:order_detail_updates", "shop:order_history_updates"):
            page = self.shop.get(reverse(url, args=[order.pk] if "detail" in url else []))
            self.assertContains(page, "28.05")
            self.assertContains(page, "8.5折")
        transition_order(self.admin, order.pk, "transit", revision=2)
        row = order.lines.get()
        reconcile_delivery(self.admin, order.pk, shipment_id=order.events.get(kind="transit").pk,
                           revision=2, quantities={row.pk:3}, returned={row.pk:2},
                           received_boxes={row.pk:[]}, note="联动签收")
        order.refresh_from_db()
        self.assertEqual((order.total, order.settlement_payable, order.settlement_paid),
                         (Decimal("19.80"),Decimal("19.80"), Decimal("16.83")))
        self.assert_delivery_ledger()
        month = timezone.localdate(timezone=BEIJING).replace(day=1)
        balance = lambda: _balance_rows(self.buyer, order.currency, month)
        self.assertEqual(balance()["closing"], Decimal("19.80"))
        # The projected rate is not a payment. A stale click cannot acknowledge a different amount.
        for bad in [None,"28.05"]:
            with self.assertRaises(ValidationError):
                transition_order(self.admin, order.pk,"close",revision=3, reviewed_paid=bad)
        self.assertEqual(order.events.filter(kind="closed").count(),0)
        detail = self.factory.get(reverse("factory:order_detail",args=[order.pk]))
        self.assertContains(detail,'name="reviewed_paid" value="16.83"')
        url = reverse("factory:order_action",args=[order.pk,"close"])
        for _ in range(5):
            self.assertEqual(self.factory.post(url,dict(revision=3, reviewed_paid="16.83")).status_code,302)
        order.refresh_from_db()
        self.assertEqual(order.events.filter(kind="closed").count(),1)
        self.assertEqual((order.total,order.tax_amount,order.discount_amount),
                         (Decimal("16.83"),Decimal("1.53"),Decimal("2.70")))
        self.assertEqual((balance()["payments"],balance()["closing"]), (Decimal("16.83"),0))
        for url in ("shop:invoice","shop:order_detail_updates"):
            page = self.shop.get(reverse(url,args=[order.pk]))
            for value in ("16.83","1.53","8.5折"):
                self.assertContains(page,value)
            self.assertNotContains(page, "预计折后应付")
        finance = qa.User.objects.create_user("finance-linked", password=self.password)
        Group.objects.get_or_create(name=FINANCE_GROUP)[0].user_set.add(finance)
        client = Client()
        self.assertEqual(client.post(reverse("finance_login"), {"username": finance.username, "password": self.password}).status_code, 302)
        report = client.get(reverse("finance:monthly_statements"))
        group = report.context["summaries"][0]
        self.assertEqual((group["merchandise"], group["total"], group["tax"]),
                         (18,Decimal("16.83"),Decimal("1.53")))
        self.assert_delivery_ledger()

    def test_transfer_clears_rate_and_old_access(self):
        order = self.proposal()
        new = self.customer("second-buyer")
        url = reverse("factory:order_transfer",args=[order.pk])
        data = dict(target=new.pk,revision=1)
        review = self.factory.post(url,data)
        response = self.factory.post(url,{**data,"quote":review.context["quote"],"confirm":new.pk})
        self.assertEqual(response.status_code,302)
        order.refresh_from_db()
        self.assertEqual((order.customer_id,order.total,order.proposed_rate,order.settlement_paid),(new.pk,10,None,None))
        self.assertEqual(self.shop.get(reverse("shop:order_detail",args=[order.pk])).status_code,404)
        self.assert_stock(50,4,50)

    def test_split_previews_are_confirmed_separately_with_zero_rate(self):
        order = self.proposal(rate="0")
        line = order.lines.get()
        part = ship_order_part(self.admin, order.pk, {line.pk:1}, uuid4(), revision=1)
        order.refresh_from_db()
        for item in (part,order):
            self.assertEqual(item.settlement_paid,0)
            self.assertFalse(item.active_settlement)
            self.assertEqual(item.proposed_rate,0)
        self.assertEqual(order.settlement_payable+part.settlement_payable,10)
        transition_order(self.admin,part.pk,"close",revision=0,reviewed_paid="0.00")
        self.assertEqual(Order.objects.get(pk=part.pk).total,0)
        self.assert_stock(49,3,50,-1)

    def test_reweigh_does_not_reprice_another_order_or_change_box_count(self):
        self.product.sold_by_case = self.product.price_per_pound = True
        self.product.weight_lb = Decimal("2.000")
        self.product.save()
        order = self.proposal(2,"8")
        _save_weights(self.admin,order.pk,dict(revision=1,weights={order.lines.get().pk:["3.125","1.400"]}))
        order.refresh_from_db()
        self.assertEqual((order.total, order.settlement_paid), (Decimal("11.31"),Decimal("9.05")))
        self.assert_stock(50,2,50)
