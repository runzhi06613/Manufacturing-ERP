from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import Product, ProductGroup, StockMovement


class IncomingBatchVariantTests(TestCase):
    def setUp(self):
        self.operator = get_user_model().objects.create_user("batch-operator")
        self.operator.groups.add(Group.objects.create(name=WAREHOUSE_GROUP))
        self.client.force_login(self.operator)
        self.url = reverse("factory:incoming_variants_batch")

    def payload(self, *, group=None, values=(("葱香", "单包"), ("芝麻", "双包"))):
        data = {"variants-TOTAL_FORMS": str(len(values)), "variants-INITIAL_FORMS": "0"}
        if group:
            data["group"] = str(group.pk)
        else:
            data.update(product_name="点心", asin="B000000000", option_name_1="口味", option_name_2="包装")
        for index, options in enumerate(values):
            prefix = f"variants-{index}-"
            for option_index, value in enumerate(options, 1):
                data[f"{prefix}option_value_{option_index}"] = value
            data.update({
                f"{prefix}sku": f"NEW-{index}",
                f"{prefix}price": "6.00",
                f"{prefix}initial_stock": "500",
                f"{prefix}is_listed": "on",
            })
        return data

    def test_create_new_product_and_multiple_option_combinations(self):
        response = self.client.post(f"{self.url}?fragment=1&limit=2", self.payload())
        self.assertEqual(response.status_code, 200)
        variants = response.json()["variants"]
        group = ProductGroup.objects.get(name="点心")
        self.assertEqual(group.option_names, ["口味", "包装"])
        self.assertEqual([variant.asin for variant in group.variants.all()], ["B000000000"] * 2)
        self.assertEqual(len(variants), 2)
        self.assertIn("口味: 葱香", variants[0]["label"])
        self.assertIn("包装: 双包", variants[1]["label"])
        self.assertEqual(
            list(group.variants.values_list("option_values", "stock", "is_listed")),
            [(["葱香", "单包"], 0, False), (["芝麻", "双包"], 0, False)],
        )
        self.assertFalse(StockMovement.objects.exists())

    def test_existing_product_keeps_its_axes_and_rejects_existing_combination(self):
        group = ProductGroup.objects.create(name="Bread", option_names=["颜色", "尺寸"])
        previous = group.variants.create(
            name=group.name, sku="old-l", asin="B100000011", price=1, stock=8,
            is_listed=True, option_values=["black", "large"],
        )
        invalid = self.payload(group=group, values=(("ＢＬＡＣＫ", "large"), ("green", "large")))
        response = self.client.post(f"{self.url}?fragment=1", invalid)
        self.assertContains(response, "每个规格组合只能有一个变体。")
        self.assertEqual(group.variants.count(), 1)

        valid = self.payload(group=group, values=(("red", "large"),))
        valid["option_name_1"] = "覆盖原规格名"
        response = self.client.post(f"{self.url}?fragment=1", valid)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["variants"]), 1)
        group.refresh_from_db()
        previous.refresh_from_db()
        self.assertEqual(group.option_names, ["颜色", "尺寸"])
        self.assertEqual((previous.stock, previous.is_listed, previous.option_values), (8, True, ["black", "large"]))

    def test_limit_and_case_insensitive_codes_abort_the_entire_batch(self):
        response = self.client.post(f"{self.url}?fragment=1&limit=1", self.payload())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["formset"].non_form_errors())
        self.assertFalse(ProductGroup.objects.exists())

        old_group = ProductGroup.objects.create(name="Old")
        old_group.variants.create(name="Old", sku="new-1", asin="B100000011", price=2)
        response = self.client.post(f"{self.url}?fragment=1", self.payload())
        self.assertContains(response, "该 SKU 已被使用。")
        self.assertEqual(Product.objects.count(), 1)
        self.assertFalse(ProductGroup.objects.filter(name="点心").exists())

    def test_customer_accounts_cannot_create_batch_variants(self):
        user = get_user_model().objects.create_user("buyer")
        user.groups.add(Group.objects.create(name=CUSTOMER_GROUP))
        self.client.force_login(user)
        self.assertEqual(self.client.post(f"{self.url}?fragment=1", self.payload()).status_code, 403)
