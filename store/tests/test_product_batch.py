from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import AuditEvent, Order, OrderLine, Product, ProductGroup, StockMovement


class ProductBatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.operator = users.create_user("batch-warehouse")
        cls.customer = users.create_user("batch-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.operator)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        cls.groups = []
        for index in range(1, 5):
            group = ProductGroup.objects.create(name=f"批处理样品 {index}", asin=f"BATCH{index:05d}", option_names=["包装"])
            for option in ("盒", "箱"):
                Product.objects.create(group=group, name=group.name, sku=f"BATCH-{index}-{option}",
                                       option_values=[option], price=8, stock=10, is_listed=index in (2, 4))
            cls.groups.append(group)

    def setUp(self):
        self.client.force_login(self.operator)
        self.batch = reverse("factory:product_group_batch")
        self.inventory = reverse("factory:products")
        self.customer_client = Client()
        self.customer_client.force_login(self.customer)

    def test_batch_listing_changes_only_checked_ids_and_can_be_retried(self):
        first, second, _, fourth = self.groups
        self.assertContains(self.client.get(self.inventory), 'form="inventory-batch-form"', count=4)
        selection = {"action": "list", "selected": [first.pk, first.pk, fourth.pk],
                     "return_to": self.inventory + "?q=批处理&page=2"}
        success = reverse("factory:products", query={"q": "批处理", "page": 2, "batch_done": 1})
        for _ in range(2):
            self.assertRedirects(self.client.post(self.batch, selection), success, fetch_redirect_response=False)
        self.assertCountEqual(
            Product.objects.filter(is_listed=True).values_list("group_id", flat=True),
            [first.pk, first.pk, second.pk, second.pk, fourth.pk, fourth.pk],
        )
        self.assertEqual(AuditEvent.objects.filter(target_type="productgroup").count(), 1)
        self.assertContains(self.customer_client.get(reverse("shop:catalog"), {"q": first.asin}), first.name)

    def test_unlisting_requires_confirmation_and_uses_its_selection(self):
        _, second, _, fourth = self.groups
        preview = self.client.post(self.batch, {"action": "unlist", "selected": [second.pk], "confirm": "yes"})
        self.assertContains(preview, "确认批量下架")
        self.assertContains(preview, second.asin)
        self.assertNotContains(preview, fourth.asin)
        token = preview.context["confirmation"]
        self.assertEqual(second.variants.filter(is_listed=True).count(), 2)
        self.assertEqual(self.client.post(self.batch, {"confirmation": token}).status_code, 400)
        denied = self.client.post(self.batch, {"confirmation": token + "x", "confirm": "yes"})
        self.assertEqual(denied.status_code, 302)
        self.assertEqual(second.variants.filter(is_listed=True).count(), 2)
        response = self.client.post(self.batch, {
            "confirmation": token, "confirm": "yes", "selected": [fourth.pk], "action": "delete",
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(second.variants.filter(is_listed=True).exists())
        self.assertIsNone(ProductGroup.objects.get(pk=second.pk).deleted_at)
        self.assertEqual(fourth.variants.filter(is_listed=True).count(), 2)
        self.assertEqual(self.customer_client.get(reverse("shop:product_detail", args=[second.pk])).status_code, 404)

    def test_batch_delete_keeps_order_and_stock_and_hides_the_selected_products(self):
        first, second, _, fourth = self.groups
        item = second.variants.first()
        order = Order.objects.create(customer=self.customer, checkout_token=uuid4(), total=16)
        line = OrderLine.objects.create(order=order, product=item, sku=item.sku, asin=second.asin,
                                        name=item.name, variant_label=item.variant_label, quantity=2, unit_price=8)
        item.reserved = 2
        item.save(update_fields=("reserved",))
        movement = StockMovement.objects.create(product=item, actor=self.operator, kind=StockMovement.Kind.RECEIPT,
                                                quantity_delta=10, balance_after=10)
        preview = self.client.post(self.batch, {"action": "delete", "selected": [first.pk, second.pk]})
        self.assertContains(preview, "确认批量删除")
        self.assertContains(preview, first.asin)
        self.assertContains(preview, second.asin)
        self.assertNotContains(preview, fourth.asin)
        self.assertEqual(ProductGroup.objects.filter(deleted_at__isnull=False).count(), 0)

        confirmed = self.client.post(self.batch, {"confirmation": preview.context["confirmation"], "confirm": "yes"})
        self.assertEqual(confirmed.status_code, 302)
        self.assertCountEqual(ProductGroup.objects.filter(deleted_at__isnull=False).values_list("pk", flat=True),
                              [first.pk, second.pk])
        self.assertCountEqual(Product.objects.filter(is_listed=True).values_list("group_id", flat=True),
                              [fourth.pk, fourth.pk])
        item.refresh_from_db()
        self.assertEqual((item.stock, item.reserved), (10, 2))
        self.assertEqual(OrderLine.objects.get(pk=line.pk).quantity, 2)
        self.assertEqual(StockMovement.objects.get(pk=movement.pk).balance_after, 10)
        customer_detail = self.customer_client.get(reverse("shop:order_detail", args=[order.pk]))
        self.assertContains(customer_detail, item.name)
        self.assertContains(customer_detail, item.variant_label)
        self.assertNotContains(customer_detail, item.sku)
        self.assertNotContains(self.customer_client.get(reverse("shop:catalog"), {"q": second.asin}), second.name)
        self.assertContains(self.customer_client.get(reverse("shop:catalog"), {"q": fourth.asin}), fourth.name)

    def test_stale_confirmation_and_unavailable_selections_change_nothing(self):
        first, second, third, _ = self.groups
        preview = self.client.post(self.batch, {"action": "delete", "selected": [first.pk, second.pk]})
        second.name = "修改过的商品"
        second.save(update_fields=("name",))
        rejected = self.client.post(self.batch, {"confirmation": preview.context["confirmation"], "confirm": "yes"}, follow=True)
        self.assertContains(rejected, "所选商品已变更")
        self.assertFalse(ProductGroup.objects.filter(deleted_at__isnull=False).exists())
        invalid = self.client.post(self.batch, {"action": "list", "selected": [third.pk, 999999]}, follow=True)
        self.assertContains(invalid, "所选商品已变更")
        self.assertFalse(third.variants.filter(is_listed=True).exists())
        malformed = self.client.post(self.batch, {"action": "list", "selected": ["x"]}, follow=True)
        self.assertContains(malformed, "勾选的商品无效")
        self.assertFalse(AuditEvent.objects.exists())

    def test_access_and_missing_selection(self):
        self.assertEqual(self.client.get(self.batch).status_code, 405)
        self.assertEqual(self.customer_client.post(self.batch, {"action": "list", "selected": [self.groups[0].pk]}).status_code, 403)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.operator)
        self.assertEqual(strict.post(self.batch, {"action": "list", "selected": [self.groups[0].pk]}).status_code, 403)
        self.assertContains(self.client.post(self.batch, {"action": "list"}, follow=True), "请先勾选商品")
