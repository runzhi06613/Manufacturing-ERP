from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import AuditEvent, Order, Product, ProductGroup, StockMovement


class ProductLifecycleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.worker = users.create_user("catalog-worker")
        cls.customer = users.create_user("catalog-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        cls.group = ProductGroup.objects.create(name="蓝天规格商品", asin="CLOUD00001", option_names=["尺寸"])
        cls.small = Product.objects.create(group=cls.group, name=cls.group.name, sku="SKY-S",
                                           option_values=["小"], price=Decimal("12"), stock=8, is_listed=True)
        cls.large = Product.objects.create(group=cls.group, name=cls.group.name, sku="SKY-L",
                                           option_values=["大"], price=Decimal("15"), stock=6)

    def setUp(self):
        self.client.force_login(self.worker)
        self.buyer = Client()
        self.buyer.force_login(self.customer)
        self.inventory = reverse("factory:products")
        self.shop = reverse("shop:product_detail", args=[self.group.pk])

    def status(self, action):
        return reverse("factory:product_group_status", args=[self.group.pk, action])

    def test_group_listing_and_confirmed_unlisting_reach_the_customer_catalog(self):
        found = self.client.get(self.inventory, {"listing": "on", "q": self.group.asin})
        self.assertContains(found, self.status("list"))
        self.assertContains(found, self.status("unlist"))
        self.assertEqual(self.client.get(self.status("list")).status_code, 405)
        self.assertEqual(self.client.post(self.status("list")).status_code, 302)
        self.assertEqual(self.group.variants.filter(is_listed=True).count(), 2)
        detail = self.buyer.get(self.shop)
        self.assertContains(detail, f'value="{self.large.option_values[0]}"')
        self.assertContains(detail, f'/shop/cart/{self.large.pk}/add/')
        self.assertNotContains(detail, self.large.sku)

        confirmation = self.client.get(self.status("unlist"), {"return_to": self.inventory + "?q=CLOUD"})
        self.assertContains(confirmation, "确认下架商品")
        cancel = reverse("factory:products", query={"q": "CLOUD", "open": self.group.pk},
                         fragment=f"inventory-group-{self.group.pk}")
        self.assertContains(confirmation, cancel.replace("&", "&amp;"))
        self.assertEqual(self.group.variants.filter(is_listed=True).count(), 2)
        self.assertEqual(self.client.post(self.status("unlist")).status_code, 400)
        self.assertEqual(self.client.post(self.status("unlist"), {"confirm": "yes"}).status_code, 302)
        self.assertFalse(self.group.variants.filter(is_listed=True).exists())
        self.assertEqual(self.buyer.get(self.shop).status_code, 404)
        self.assertCountEqual(self.group.variants.values_list("stock", flat=True), [8, 6])

    def test_removing_a_group_preserves_linked_orders_and_allows_recovery(self):
        self.buyer.post(reverse("shop:cart_add", args=[self.small.pk]), {"quantity": 2})
        review = self.buyer.post(reverse("shop:checkout"), {"selected": [self.small.pk]})
        self.buyer.post(reverse("shop:checkout_confirm"), {"quote": review.context["quote"]})
        order = Order.objects.get(customer=self.customer)
        move_count = StockMovement.objects.count()
        self.assertContains(self.client.get(self.status("delete")), "确认删除商品")
        self.assertEqual(self.client.post(self.status("delete")).status_code, 400)
        self.assertFalse(ProductGroup.objects.filter(pk=self.group.pk, deleted_at__isnull=False).exists())
        self.assertEqual(self.client.post(self.status("delete"), {"confirm": "yes"}).status_code, 302)
        self.group.refresh_from_db()
        self.assertIsNotNone(self.group.deleted_at)
        self.assertNotContains(self.client.get(self.inventory), self.group.name)
        self.assertNotContains(self.client.get(reverse("factory:inventory_report")), self.small.sku)
        self.assertContains(self.client.get(self.inventory, {"listing": "deleted"}), self.status("restore"))
        self.assertEqual(self.buyer.get(self.shop).status_code, 404)
        self.assertEqual(self.client.get(reverse("factory:product_group_edit", args=[self.group.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("factory:product_edit", args=[self.small.pk]), {"is_listed": "on"}).status_code, 404)
        self.assertEqual(self.client.post(self.status("list")).status_code, 302)
        self.assertFalse(self.group.variants.filter(is_listed=True).exists())
        self.assertEqual(StockMovement.objects.count(), move_count)
        self.assertContains(self.client.get(reverse("factory:product_detail", args=[self.small.pk])), "已删除")
        self.assertEqual(order.lines.get().asin, self.group.asin)

        self.assertEqual(self.client.post(reverse("factory:order_action", args=[order.pk, "transit"])).status_code, 302)
        order.refresh_from_db()
        self.small.refresh_from_db()
        self.assertEqual(order.status, Order.Status.TRANSIT)
        self.assertEqual((self.small.stock, self.small.reserved), (6, 0))
        detail = self.buyer.get(reverse("shop:order_detail", args=[order.pk]))
        self.assertContains(detail, self.small.name)
        self.assertContains(detail, self.small.variant_label)
        self.assertNotContains(detail, self.small.sku)

        self.assertEqual(self.client.post(self.status("restore")).status_code, 302)
        self.group.refresh_from_db()
        self.assertIsNone(self.group.deleted_at)
        self.assertFalse(self.group.variants.filter(is_listed=True).exists())
        self.assertContains(self.client.get(self.inventory), self.group.name)

    def test_replay_does_not_add_duplicate_audit_entries_or_follow_external_urls(self):
        payload = {"confirm": "yes", "return_to": "https://example.invalid/factory/products/"}
        for _ in range(2):
            response = self.client.post(self.status("delete"), payload)
            self.assertRedirects(response, self.inventory, fetch_redirect_response=False)
        self.assertEqual(AuditEvent.objects.filter(target_type="productgroup", target_id=self.group.pk).count(), 1)
        self.assertFalse(self.group.variants.filter(is_listed=True).exists())

    def test_publish_controls_require_a_factory_account_and_csrf(self):
        self.assertEqual(self.buyer.post(self.status("delete"), {"confirm": "yes"}).status_code, 403)
        self.assertEqual(Client().get(self.status("unlist")).status_code, 302)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.worker)
        self.assertEqual(csrf_client.post(self.status("delete"), {"confirm": "yes"}).status_code, 403)
        self.assertFalse(ProductGroup.objects.filter(pk=self.group.pk, deleted_at__isnull=False).exists())
