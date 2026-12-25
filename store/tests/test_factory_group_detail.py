from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import InventoryCategory, Product, ProductGroup


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class FactoryProductGroupDetailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.factory = users.objects.create_superuser("detail-factory")
        cls.customer = users.objects.create_user("detail-customer")
        cls.customer.groups.add(Group.objects.get_or_create(name=CUSTOMER_GROUP)[0])
        category = InventoryCategory.objects.create(name="详情分类")
        cls.group = ProductGroup.objects.create(
            name="详情示例商品", asin="DETAIL0001", category=category, option_names=["尺寸"],
        )
        cls.small = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="DETAIL-S", price="12.00",
            stock=6, reserved=2, is_listed=True, option_values=["小"],
        )
        cls.large = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="DETAIL-L", price="15.00",
            stock=9, is_listed=True, option_values=["大"],
        )

    def test_inventory_link_opens_group_with_both_skus_and_preserves_list_filters(self):
        self.client.force_login(self.factory)
        listing = reverse("factory:products") + "?q=DETAIL0001&listing=on"
        detail = reverse("factory:product_group_detail", args=[self.group.pk])
        response = self.client.get(listing)
        self.assertContains(response, f'{detail}?return_to={quote(listing, safe="")}')
        self.assertContains(response, 'class="factory-inventory-disclosure"')
        self.assertContains(response, "data-batch-product")

        response = self.client.get(detail, {"return_to": listing})
        self.assertEqual(response.context["return_to"], listing)
        self.assertContains(response, "详情分类")
        self.assertContains(response, self.group.asin)
        for variant in (self.small, self.large):
            with self.subTest(sku=variant.sku):
                self.assertContains(response, variant.sku)
                self.assertContains(response, reverse("factory:product_detail", args=[variant.pk]))
        self.assertContains(response, "<strong>4</strong>", html=True)

    def test_group_detail_is_factory_only_and_uses_local_inventory_return(self):
        detail = reverse("factory:product_group_detail", args=[self.group.pk])
        self.assertEqual(self.client.get(detail).status_code, 302)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.client.force_login(self.factory)
        response = self.client.get(detail, {"return_to": "//external.invalid/"})
        self.assertEqual(response.context["return_to"], reverse("factory:products"))
