from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from store.access import WAREHOUSE_GROUP
from store.models import IncomingStock, Order, OrderLine, Product, ProductGroup, StockMovement
from store.report_dates import BEIJING


class WarehouseQREntryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.worker = get_user_model().objects.create_user("qr-worker")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker)
        cls.buyer = get_user_model().objects.create_user("qr-buyer")
        first_group = ProductGroup.objects.create(name="扫码仓储")
        second_group = ProductGroup.objects.create(name="扫码仓储其他商品")
        cls.first = Product.objects.create(
            group=first_group, name=first_group.name, sku="QR-NEW-01", asin="QRASIN0001", price=12, stock=3,
        )
        cls.second = Product.objects.create(
            group=second_group, name=second_group.name, sku="QR-OTHER", asin="QRASIN0002", price=12, stock=10,
        )
        cls.order = Order.objects.create(customer=cls.buyer, total=120, checkout_token=uuid4())
        for product, sku, quantity in ((cls.first, "QR-OLD-01", 4), (cls.second, "QR-OTHER", 6)):
            OrderLine.objects.create(
                order=cls.order, product=product, sku=sku, asin=product.asin, name=product.name,
                quantity=quantity, unit_price=12,
            )
        cls.incoming = IncomingStock.objects.create(
            product=cls.first, quantity=5, expected_at=timezone.now(), created_by=cls.worker,
        )

    def setUp(self):
        self.client.force_login(self.worker)

    def test_outbound_search_accepts_snapshot_sku_without_changing_order_totals(self):
        url = reverse("factory:orders")
        response = self.client.get(url, {"q": "qr-old-01", "status": Order.Status.PENDING})
        self.assertContains(response, 'data-target="order-search"')
        self.assertEqual([(order.pk, order.ordered_units) for order in response.context["page"]], [(self.order.pk, 10)])
        for query in (self.order.number, self.buyer.username):
            with self.subTest(query=query):
                self.assertEqual(list(self.client.get(url, {"q": query}).context["page"]), [self.order])
        for query in ("QR-OLD-0", self.first.sku):
            with self.subTest(query=query):
                self.assertFalse(self.client.get(url, {"q": query}).context["page"])

    def test_order_detail_only_shows_sku_locator_before_shipment(self):
        url = reverse("factory:order_detail", args=[self.order.pk])
        response = self.client.get(url)
        self.assertContains(response, 'data-target="order-line-sku"')
        self.assertContains(response, 'data-order-line-sku="QR-OLD-01"')
        self.assertContains(response, 'data-order-line-sku="QR-OTHER"')
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.PENDING)
        self.assertFalse(StockMovement.objects.exists())

        Order.objects.filter(pk=self.order.pk).update(status=Order.Status.DISPATCHED)
        self.assertContains(self.client.get(url), 'data-target="order-line-sku"')
        Order.objects.filter(pk=self.order.pk).update(status=Order.Status.CLOSED, closed_at=timezone.now())
        self.assertNotContains(self.client.get(url), 'data-target="order-line-sku"')

    def test_inbound_scans_fill_fields_but_existing_exact_pair_controls_stock_changes(self):
        response = self.client.get(reverse("factory:incoming_list"), {"q": self.first.sku})
        self.assertContains(response, 'data-target="incoming-search"')
        self.assertEqual(list(response.context["page"]), [self.incoming])

        receive_url = reverse("factory:incoming_receive", args=[self.incoming.pk])
        response = self.client.get(receive_url)
        self.assertContains(response, 'data-target="id_sku"')
        self.assertContains(response, 'data-target="id_asin"')
        self.assertFalse(StockMovement.objects.exists())

        received_at = timezone.localtime(timezone.now() - timedelta(minutes=5), BEIJING)
        submitted = {"asin": self.first.asin, "received_at": received_at.strftime("%Y-%m-%dT%H:%M")}
        response = self.client.post(receive_url, {**submitted, "sku": self.second.sku})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].non_field_errors())
        self.assertFalse(StockMovement.objects.exists())

        response = self.client.post(receive_url, {**submitted, "sku": self.first.sku})
        self.assertRedirects(response, reverse("factory:incoming_detail", args=[self.incoming.pk]))
        self.first.refresh_from_db()
        self.assertEqual(self.first.stock, 8)
        self.assertEqual(StockMovement.objects.get(incoming_stock=self.incoming).quantity_delta, 5)
