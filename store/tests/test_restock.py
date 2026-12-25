from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import signing
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.ai_guides import workflow_guide
from store.ai_navigation import allowed_pages
from store.ai_views import _hide_customer_reply_codes
from store.models import AuditEvent, Currency, Order, Product, ProductGroup, RestockRequest, StockMovement, SupportNotification
from store.restock import OFFER_SALT, _offer_summary
from store.services import cancel_customer_order, change_stock


@override_settings(ERP_CUSTOMER_RESTOCK_ENABLED=True)
class RestockTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.staff = users.create_superuser(username="restock-manager")
        cls.warehouse = users.create_user(username="restock-warehouse")
        cls.warehouse.groups.add(Group.objects.create(name=WAREHOUSE_GROUP))
        cls.buyer = users.create_user(username="restock-buyer")
        cls.other = users.create_user(username="other-buyer")
        customer_group = Group.objects.create(name=CUSTOMER_GROUP)
        for user in (cls.buyer, cls.other):
            user.groups.add(customer_group)
        group = ProductGroup.objects.create(name="补货商品")
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="RS-01", asin="B000RS0001",
            stock=1200, price="5.00", currency=Currency.USD, sold_by_case=True, is_listed=True,
        )

    def setUp(self):
        self.client.force_login(self.buyer)
        self.staff_client = Client()
        self.staff_client.force_login(self.staff)
        self.next_week = (timezone.localdate() + timedelta(days=7)).isoformat()

    def create_request(self, *, split=True, quantity=2000):
        return RestockRequest.objects.create(
            customer=self.buyer, product=self.product, sku=self.product.sku, asin=self.product.asin,
            quantity=quantity, desired_date=self.next_week, allow_split=split, submission_token=uuid4(),
        )

    @override_settings(ERP_CUSTOMER_RESTOCK_ENABLED=False)
    def test_hidden_customer_history_preserves_factory_and_records(self):
        demand = self.create_request()
        board = reverse("shop:restock_board")
        catalog = reverse("shop:catalog")
        detail = reverse("shop:restock_detail", args=[demand.pk])
        for url in (catalog, reverse("shop_features"), reverse("shop:orders")):
            page = self.client.get(url)
            self.assertNotContains(page, board)
            self.assertNotContains(page, "缺货需求")
        self.assertRedirects(self.client.get(board), catalog, fetch_redirect_response=False)
        self.assertRedirects(self.client.get(detail), catalog, fetch_redirect_response=False)
        self.assertRedirects(self.client.post(reverse("shop:restock_withdraw", args=[demand.pk])), catalog,
                             fetch_redirect_response=False)
        demand.refresh_from_db()
        self.assertFalse(demand.resolution)
        self.assertContains(self.staff_client.get(reverse("factory:restock_board")), self.buyer.username)
        self.assertEqual(self.offer(demand, quantity=100).status_code, 302)
        offer = demand.offers.get()
        with self.settings(ERP_CUSTOMER_RESTOCK_ENABLED=True):
            self.assertContains(self.client.get(catalog), board)
            self.assertContains(self.client.get(reverse("shop_features")), board)
            self.assertEqual(self.client.get(reverse("shop:message_counts")).json()["customer_restock"], 1)
            quote = self.client.get(detail).context["offer_quote"]
        self.assertNotIn("customer_restock", self.client.get(reverse("shop:message_counts")).json())
        confirm = reverse("shop:restock_confirm", args=[demand.pk, offer.pk])
        self.assertRedirects(self.client.post(confirm, {"quote": quote}), catalog, fetch_redirect_response=False)
        self.assertFalse(Order.objects.exists())
        self.assertTrue(demand.offers.filter(pk=offer.pk, order__isnull=True).exists())
        self.assertEqual(self.staff_client.get(detail).status_code, 403)
        self.assertRedirects(Client().get(board), reverse("shop_login") + "?next=" + board,
                             fetch_redirect_response=False)

    @override_settings(ERP_CUSTOMER_RESTOCK_ENABLED=False)
    def test_restocks_direct_to_support_without_removing_history(self):
        question = "我的历史缺货需求在哪里看？"
        answer, sources = workflow_guide(self.buyer, question)
        self.assertIn("客服部", answer)
        self.assertEqual(sources[0]["url"], reverse("shop:feedback"))
        self.assertNotIn("restock", allowed_pages(self.buyer))
        self.assertIn("restock", allowed_pages(self.staff))
        with self.settings(ERP_CUSTOMER_RESTOCK_ENABLED=True):
            _, prior = workflow_guide(self.buyer, question)
            self.assertEqual(prior[0]["url"], reverse("shop:restock_board"))
        turns = [{"answer": "历史记录", "sources": prior + sources}]
        self.assertEqual(_hide_customer_reply_codes(self.buyer, turns, ())[0]["sources"], sources)
        self.assertEqual(turns[0]["sources"], prior + sources)

    def test_customer_cannot_open_or_submit_a_new_shortage_request(self):
        url = f"/shop/restock/new/{self.product.pk}/"
        self.assertEqual(self.client.get(url, {"quantity": 2000, "split": 1}).status_code, 404)
        self.assertEqual(self.client.post(url, {
            "quantity": 2000, "desired_date": self.next_week, "allow_split": "1", "submission_token": uuid4(),
        }).status_code, 404)
        self.assertFalse(RestockRequest.objects.exists())

    def test_factory_offer_for_existing_request_cannot_exceed_order_limit(self):
        Product.objects.filter(pk=self.product.pk).update(reserved=150, max_order_quantity=1000)
        demand = self.create_request(quantity=1100)
        rejected = self.offer(demand, quantity=1050)
        self.assertIn("quantity", rejected.context["form"].errors)
        self.assertFalse(demand.offers.exists())
        self.assertFalse(Order.objects.exists())
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (1200, 150))

    def offer(self, demand, **data):
        data.setdefault("revision", demand.offers.values_list("pk", flat=True).first() or 0)
        return self.staff_client.post(reverse("factory:restock_detail", args=[demand.pk]), data)

    def confirm(self, offer, client=None):
        browser = client or self.client
        review = browser.get(reverse("shop:restock_detail", args=[offer.demand_id]))
        quote = review.context["offer_quote"] if review.status_code == 200 else ""
        return browser.post(reverse("shop:restock_confirm", args=[offer.demand_id, offer.pk]), {"quote": quote or ""})

    def test_split_uses_checkout_and_waits_for_receipt(self):
        demand = self.create_request()
        self.assertContains(self.staff_client.get(reverse("factory:restock_board")), self.buyer.username)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(self.offer(demand, quantity=1200, balance_dispatch_date=self.next_week).status_code, 302)
        first = demand.offers.first()
        self.assertTrue(SupportNotification.objects.filter(
            restock=demand, recipient=self.buyer, channel=SupportNotification.Channel.CUSTOMER_RESTOCK,
        ).exists())
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (1200, 0))
        self.client.post(reverse("shop:restock_confirm", args=[demand.pk, first.pk]))
        self.assertFalse(Order.objects.exists())
        response = self.confirm(first)
        first.refresh_from_db()
        order_url = reverse("shop:order_detail", args=[first.order_id])
        self.assertRedirects(response, order_url)
        self.assertRedirects(self.confirm(first), order_url)
        self.assertEqual(first.order.currency, Currency.USD)
        self.assertEqual(first.order.lines.get().quantity, 1200)
        self.assertTrue(first.order.lines.get().sold_by_case)
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (1200, 1200))

        self.assertEqual(self.offer(demand, quantity=800, dispatch_date=self.next_week).status_code, 302)
        second = demand.offers.first()
        detail = reverse("shop:restock_detail", args=[demand.pk])
        self.assertContains(self.client.get(detail), "等本批库存备齐后可确认下单")
        self.assertRedirects(self.confirm(second), detail)
        self.assertEqual(Order.objects.count(), 1)

        change_stock(self.staff, self.product.pk, StockMovement.Kind.RECEIPT, 800)
        self.assertEqual(self.confirm(second).status_code, 302)
        self.assertContains(self.client.get(detail), "已转订单")
        self.assertEqual(Order.objects.count(), 2)

        cancel_customer_order(self.buyer, first.order_id)
        response = self.client.get(detail)
        self.assertEqual(response.context["remaining"], 1200)
        self.assertContains(response, "部分已转订单")

    def test_no_split_waits_for_all_stock_and_accepts_only_latest_plan(self):
        demand = self.create_request(split=False)
        self.assertContains(self.offer(demand, quantity=1200), "本批数量须等于剩余需求")
        self.assertEqual(self.offer(demand, note="正在与生产核对交期").status_code, 302)
        self.assertContains(self.client.get(reverse("shop:restock_board")), "等待补货安排")
        self.assertEqual(self.offer(demand, quantity=2000, dispatch_date=self.next_week).status_code, 302)
        previous = demand.offers.first()
        self.assertEqual(self.offer(demand, quantity=2000, dispatch_date=self.next_week, note="最新回复").status_code, 302)
        latest = demand.offers.first()
        detail = reverse("shop:restock_detail", args=[demand.pk])
        self.assertRedirects(self.confirm(latest), detail)
        self.assertFalse(Order.objects.exists())
        change_stock(self.staff, self.product.pk, StockMovement.Kind.RECEIPT, 800)
        self.assertRedirects(self.confirm(previous), detail)
        self.assertFalse(Order.objects.exists())
        response = self.confirm(latest)
        latest.refresh_from_db()
        self.assertRedirects(response, reverse("shop:order_detail", args=[latest.order_id]))
        self.assertEqual(latest.order.lines.get().quantity, 2000)
        self.assertContains(self.client.get(detail), "已转订单")

    def test_factory_closure_records_customer_visible_reason_without_reserving_stock(self):
        demand = self.create_request()
        close = reverse("factory:restock_close", args=[demand.pk])
        detail = reverse("shop:restock_detail", args=[demand.pk])
        self.assertEqual(self.client.post(close, {"note": "自审"}).status_code, 403)
        self.assertEqual(self.staff_client.post(close, {"note": "无法按期补货"}).status_code, 302)
        demand.refresh_from_db()
        self.assertEqual(demand.resolution, RestockRequest.Resolution.CLOSED)
        self.assertContains(self.client.get(detail), "无法按期补货")
        self.assertFalse(Order.objects.exists())
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (1200, 0))

    def test_weighted_batch_uses_nominal_case_estimate_and_new_quote_after_weight_change(self):
        Product.objects.filter(pk=self.product.pk).update(price_per_pound=True, weight_lb=Decimal("4.500"))
        demand = self.create_request()
        self.assertEqual(self.offer(demand, quantity=2).status_code, 302)
        offer = demand.offers.first()
        detail = reverse("shop:restock_detail", args=[demand.pk])
        response = self.client.get(detail)
        self.assertContains(response, "US$45.00")
        quote = response.context["offer_quote"]
        self.assertTrue(quote)
        Product.objects.filter(pk=self.product.pk).update(weight_lb=Decimal("5.000"))
        confirm = reverse("shop:restock_confirm", args=[demand.pk, offer.pk])
        self.assertRedirects(self.client.post(confirm, {"quote": quote}), detail)
        self.assertFalse(Order.objects.exists())
        self.assertContains(self.client.get(detail), "US$50.00")
        confirmed = self.confirm(offer)
        offer.refresh_from_db()
        self.assertRedirects(confirmed, reverse("shop:order_detail", args=[offer.order_id]))
        self.assertEqual(offer.order.total, Decimal("50.00"))
        self.assertTrue(offer.order.lines.get().price_per_pound)

    def test_warehouse_can_weigh_and_ship_a_confirmed_restock_batch(self):
        Product.objects.filter(pk=self.product.pk).update(price_per_pound=True, weight_lb=Decimal("4.500"))
        demand = self.create_request()
        self.assertEqual(self.offer(demand, quantity=2).status_code, 302)
        offer = demand.offers.first()
        self.assertEqual(self.confirm(offer).status_code, 302)
        order = Order.objects.get(restock_offer=offer)
        line = order.lines.get()
        weighing = reverse("factory:order_restock_weights", args=[order.pk])
        detail = reverse("factory:order_detail", args=[order.pk])
        ship = reverse("factory:order_action", args=[order.pk, "transit"])
        data = {"revision": order.warehouse_revision, f"weights_{line.pk}": "4.100，5.600"}
        warehouse = Client()
        warehouse.force_login(self.warehouse)

        self.assertContains(warehouse.get(detail), weighing)
        self.assertNotContains(warehouse.get(detail), reverse("factory:order_edit", args=[order.pk]))
        self.assertEqual(self.client.get(weighing).status_code, 403)
        self.assertEqual(self.client.post(weighing, data).status_code, 403)
        self.assertContains(warehouse.post(ship), "须完成逐箱称重后才能发货")

        wrong_count = warehouse.post(weighing, {**data, f"weights_{line.pk}": "4.100"})
        self.assertContains(wrong_count, "实际磅数必须与本批箱数逐一对应")
        order.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual(order.total, Decimal("45.00"))
        self.assertEqual(line.case_weights, [])
        self.assertFalse(AuditEvent.objects.filter(target_id=order.pk, target_type="order").exists())

        self.assertRedirects(warehouse.post(weighing, data), detail)
        order.refresh_from_db()
        line.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(order.total, Decimal("48.50"))
        self.assertEqual(line.case_weights, ["4.100", "5.600"])
        self.assertEqual((line.quantity, line.unit_price), (2, Decimal("5.00")))
        self.assertEqual((self.product.stock, self.product.reserved), (1200, 2))
        self.assertEqual(AuditEvent.objects.get(target_id=order.pk, target_type="order").actor, self.warehouse)

        stale = warehouse.post(weighing, {**data, f"weights_{line.pk}": "1.000 1.000"})
        self.assertContains(stale, "订单状态或内容已经变化")
        revision = warehouse.get(detail).context["form"]["revision"].value()
        self.assertEqual(revision, order.warehouse_revision)
        self.assertRedirects(warehouse.post(ship, {"revision": revision}), detail)
        order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual((order.status, order.total), (Order.Status.TRANSIT, Decimal("48.50")))
        self.assertEqual((self.product.stock, self.product.reserved), (1198, 0))
        self.assertEqual(order.stock_movements.get().quantity_delta, -2)
        self.assertNotContains(warehouse.get(detail), weighing)
        self.assertRedirects(warehouse.post(weighing, data), detail)

    def test_customer_ownership_and_factory_permissions(self):
        demand = self.create_request()
        self.assertEqual(self.offer(demand, quantity=1200).status_code, 302)
        offer = demand.offers.first()
        other = Client()
        other.force_login(self.other)
        board = reverse("shop:restock_board")
        demand_url = reverse("shop:restock_detail", args=[demand.pk])
        self.assertContains(self.client.get(board), demand_url)
        existing = self.client.get(demand_url)
        self.assertNotContains(existing, "当前可购买")
        self.assertNotContains(existing, "库存 1200")
        self.assertContains(self.staff_client.get(reverse("factory:restock_detail", args=[demand.pk])), "可用库存")
        self.assertNotContains(other.get(board), demand_url)
        self.assertEqual(other.get(demand_url).status_code, 404)
        self.assertEqual(self.confirm(offer, other).status_code, 404)
        other.force_login(self.warehouse)
        self.assertEqual(other.get(reverse("factory:restock_board")).status_code, 403)

    def test_currency_changes_require_fresh_reply(self):
        demand = self.create_request()
        self.assertEqual(self.offer(demand, quantity=500).status_code, 302)
        offer = demand.offers.first()
        # A customer kept the former quote open while USD became the sole currency.
        offer.currency = "CNY"
        quote = signing.dumps(_offer_summary(demand, offer), salt=OFFER_SALT)
        response = self.client.post(reverse("shop:restock_confirm", args=[demand.pk, offer.pk]), {"quote": quote})
        self.assertRedirects(response, reverse("shop:restock_detail", args=[demand.pk]))
        self.assertFalse(Order.objects.exists())
