from urllib.parse import quote
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.html import escape

from store.access import WAREHOUSE_GROUP
from store.models import InventoryCategory, Product, ProductGroup, StockMovement


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class FactoryStockNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.operator = get_user_model().objects.create_user("stock-list-operator")
        cls.operator.groups.add(Group.objects.create(name=WAREHOUSE_GROUP))
        category = InventoryCategory.objects.create(name="测试库存")
        cls.group = ProductGroup.objects.create(name="纸盒 & 茶杯", category=category, option_names=["型号"])
        cls.items = [
            Product.objects.create(group=cls.group, name=cls.group.name, sku=f"QA-{size}",
                                   option_values=[size], stock=10, price=5, is_listed=True)
            for size in ("S", "L")
        ]
        cls.filters = {"q": cls.group.name, "category": category.pk, "listing": "on", "page": 1}
        cls.source = reverse("factory:products", query=cls.filters)
        cls.back = reverse("factory:products", query={**cls.filters, "open": cls.group.pk},
                           fragment=f"inventory-group-{cls.group.pk}")
        cls.single = reverse("factory:product_stock", args=[cls.items[0].pk])
        cls.batch = reverse("factory:group_stock_adjustment", args=[cls.group.pk])

    def setUp(self):
        self.client.force_login(self.operator)

    def test_single_and_batch_links_return_to_filtered_expanded_group(self):
        page = self.client.get(self.source + "&open=999999&batch_done=1")
        for path in (self.single, self.batch):
            with self.subTest(path=path):
                target = path + "?return_to=" + quote(self.source, safe="")
                self.assertContains(page, f'href="{target}"')
                entry = self.client.get(target)
                self.assertContains(entry, "返回商品与库存")
                self.assertContains(entry, f'href="{escape(self.back)}"', count=2)
                payload = {"token": uuid4(), "kind": "receipt", "quantity": 2, "product_ids": [self.items[0].pk]}
                result = self.client.post(target, payload, follow=True)
                self.assertRedirects(result, self.back)
                self.assertContains(result, f'id="inventory-group-{self.group.pk}" open')
                self.assertEqual(result.context["q"], self.group.name)
        self.assertEqual(list(Product.objects.order_by("pk").values_list("stock", flat=True)), [14, 10])
        self.assertEqual(StockMovement.objects.count(), 2)

    def test_rejected_quantities_keep_filters_and_rebuild_group_from_sku(self):
        forged = self.source + "&open=999999&batch_done=1&extra=bad#inventory-group-999999"
        for path in (self.single, self.batch):
            with self.subTest(path=path):
                result = self.client.post(path, {"token": uuid4(), "kind": "issue", "quantity": 99,
                                                "product_ids": [self.items[0].pk]}, query_params={"return_to": forged})
                self.assertTrue(result.context["form"].non_field_errors())
                self.assertContains(result, f'href="{escape(self.back)}"', count=2)
                self.assertContains(result, "data-edit-pending")
        self.assertFalse(StockMovement.objects.exists())

    def test_detail_defaults_and_untrusted_sources(self):
        detail = reverse("factory:product_detail", args=[self.items[0].pk])
        group = reverse("factory:product_group_detail", args=[self.group.pk])
        self.assertContains(self.client.get(group), f'href="{self.single}"')
        self.assertContains(self.client.get(self.single), "返回商品详情")
        for fake in ("", "//external.invalid", "https://example.invalid" + self.source,
                     self.source.split("?")[0] + "../orders/", reverse("factory:orders")):
            for path, fallback in ((self.single, detail), (self.batch, reverse("factory:products"))):
                with self.subTest(path=path, fake=fake):
                    self.assertEqual(self.client.get(path, {"return_to": fake}).context["back_url"], fallback)
