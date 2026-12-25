import csv
import io
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import AuditEvent, InventoryCategory, InventoryExport, Product, ProductGroup

PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


@override_settings(PASSWORD_HASHERS=PASSWORD_HASHERS)
class InventoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("stock-admin")
        cls.worker = users.create_user("stock-operator")
        cls.other_worker = users.create_user("second-operator")
        cls.customer = users.create_user("stock-customer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker, cls.other_worker)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        cls.frozen = InventoryCategory.objects.create(name="冷冻面点")
        cls.dry = InventoryCategory.objects.create(name="Dry goods")
        cls.buns = ProductGroup.objects.create(name="包子", asin="BATEST0001", option_names=["包装数量"])
        cls.rice = ProductGroup.objects.create(name="米面", category=cls.dry)
        cls.pork = Product.objects.create(
            group=cls.buns, name=cls.buns.name, sku="SKU-BUN-1", asin="BATEST0001",
            option_values=["1个"], stock=24, reserved=2, price="10.00", is_listed=True,
        )
        cls.chive = Product.objects.create(
            group=cls.buns, name=cls.buns.name, sku="SKU-BUN-2", asin="BATEST0002",
            option_values=["2个"], stock=17, reserved=0, price="20.00", is_listed=False,
        )
        Product.objects.create(
            group=cls.rice, name=cls.rice.name, sku="SKU-RICE", asin="BATEST0003",
            stock=16, price="15.00", is_listed=True,
        )

    def setUp(self):
        self.factory = Client()
        self.factory.force_login(self.admin)
        self.warehouse = Client()
        self.warehouse.force_login(self.worker)
        self.customer_browser = Client()
        self.customer_browser.force_login(self.customer)

    def group_form(self, group, category=None):
        variants = list(group.variants.order_by("pk"))
        fields = {
            "name": group.name, "asin": group.asin, "option_name_1": group.option_names[0],
            "variants-TOTAL_FORMS": len(variants), "variants-INITIAL_FORMS": len(variants),
        }
        if category is not None:
            fields["category"] = category
        for index, item in enumerate(variants):
            prefix = f"variants-{index}-"
            fields.update({prefix + key: value for key, value in {
                "variant_id": item.pk, "sku": item.sku,
                "price": str(item.price), "option_value_1": item.option_values[0],
            }.items()})
            if item.is_listed:
                fields[prefix + "is_listed"] = "on"
        return fields

    def test_category_actions_and_permissions(self):
        settings = reverse("factory:category_settings")
        create = reverse("factory:category_new")
        self.assertEqual(self.warehouse.get(settings).status_code, 403)
        self.assertEqual(self.warehouse.post(create, {"name": "未经授权"}).status_code, 403)
        self.assertEqual(self.customer_browser.get(settings).status_code, 403)
        self.assertRedirects(self.factory.post(create, {"name": "  包装辅料  "}), settings)
        self.assertTrue(InventoryCategory.objects.filter(name="包装辅料").exists())
        self.assertEqual(self.factory.post(create, {"name": "dry GOODS"}).status_code, 200)
        self.assertEqual(InventoryCategory.objects.filter(is_meat=False).count(), 3)

        edit = reverse("factory:category_edit", args=[self.dry.pk])
        update_status = reverse("factory:category_status", args=[self.dry.pk])
        self.assertRedirects(self.factory.post(edit, {"name": "常温干货"}), settings)
        self.assertEqual(self.factory.get(update_status).status_code, 405)
        self.assertRedirects(self.factory.post(update_status, {"active": "0"}), settings)
        self.dry.refresh_from_db()
        self.rice.refresh_from_db()
        self.assertEqual((self.dry.name, self.dry.is_active, self.rice.category_id), ("常温干货", False, self.dry.pk))
        self.assertRedirects(self.factory.post(update_status, {"active": "1"}), settings)

    def test_new_product_can_create_and_use_a_classification_without_saving_the_product_first(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.admin)
        product_form = reverse("factory:product_new")
        create = reverse("factory:category_new")
        response = browser.get(product_form)
        self.assertContains(response, "data-inline-category-choice")
        self.assertContains(response, "新建分类")
        self.assertNotContains(self.warehouse.get(product_form), "data-inline-category-choice")
        self.assertEqual(self.warehouse.post(create, {"name": "Restricted"}, HTTP_ACCEPT="application/json").status_code, 403)
        self.assertEqual(browser.post(create, {"name": "New class"}, HTTP_ACCEPT="application/json").status_code, 403)
        token = browser.cookies[settings.CSRF_COOKIE_NAME].value

        response = browser.post(create, {"name": " New class "}, HTTP_ACCEPT="application/json", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 201)
        category = InventoryCategory.objects.get(name="New class")
        self.assertEqual(response.json(), {"id": category.pk, "name": category.name})
        self.assertFalse(ProductGroup.objects.filter(category=category).exists())
        duplicate = browser.post(create, {"name": "new CLASS"}, HTTP_ACCEPT="application/json", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(duplicate.json(), response.json())
        self.assertEqual(AuditEvent.objects.filter(actor=self.admin, action="create").count(), 1)

        saved = browser.post(product_form, {
            "name": "分类在商品表单中创建", "category": category.pk, "sku": "INLINE-CATEGORY-1",
            "asin": "QACAT00001", "price": "12.50", "stock": "2",
        }, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(ProductGroup.objects.get(name="分类在商品表单中创建").category_id, category.pk)

    def test_inline_category_returns_validation_errors_instead_of_using_inactive_names(self):
        create = reverse("factory:category_new")
        self.dry.is_active = False
        self.dry.save(update_fields=["is_active"])
        for name in ("", "x" * 61, "DRY GOODS"):
            with self.subTest(name=name):
                response = self.factory.post(create, {"name": name}, HTTP_ACCEPT="application/json")
                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.json()["error"])
        self.assertEqual(InventoryCategory.objects.filter(is_meat=False).count(), 2)

    def test_group_assignment_filter_and_archive_compatibility(self):
        edit = reverse("factory:product_group_edit", args=[self.buns.pk])
        stock = reverse("factory:products")
        before = self.factory.get(stock, {"category": "uncategorized"})
        self.assertEqual([group.pk for group in before.context["page"]], [self.buns.pk])
        self.assertRedirects(self.warehouse.post(edit, self.group_form(self.buns, self.frozen.pk)), edit)
        self.buns.refresh_from_db()
        self.assertEqual(self.buns.category_id, self.frozen.pk)
        result = self.factory.get(stock, {"category": self.frozen.pk, "q": self.chive.sku})
        self.assertEqual([group.pk for group in result.context["page"]], [self.buns.pk])
        self.assertContains(result, self.pork.sku)
        self.assertContains(result, self.chive.sku)
        self.assertNotContains(result, "SKU-RICE")

        self.factory.post(reverse("factory:category_status", args=[self.frozen.pk]), {"active": "0"})
        self.assertRedirects(self.warehouse.post(edit, self.group_form(self.buns)), edit)
        self.buns.refresh_from_db()
        self.assertEqual(self.buns.category_id, self.frozen.pk)
        self.assertContains(self.factory.get(stock, {"category": self.frozen.pk}), self.pork.sku)
        self.assertRedirects(self.warehouse.post(edit, self.group_form(self.buns, "")), edit)
        self.buns.refresh_from_db()
        self.assertIsNone(self.buns.category_id)
        rejected = self.warehouse.post(edit, self.group_form(self.buns, self.frozen.pk))
        self.assertEqual(rejected.status_code, 200)
        self.buns.refresh_from_db()
        self.pork.refresh_from_db()
        self.assertIsNone(self.buns.category_id)
        self.assertEqual((self.pork.stock, self.pork.reserved), (24, 2))

    def test_inventory_summaries_start_closed_and_keep_variants_together(self):
        stock = reverse("factory:products")
        more = [
            Product(group=self.buns, name=self.buns.name, sku=f"SKU-BUN-{i}", asin=f"BEXTR{i:05}",
                    option_values=[f"{i}个"], price="1.00", is_listed=True)
            for i in range(3, 30)
        ]
        Product.objects.bulk_create(more)
        initial = self.factory.get(stock, {"q": self.chive.asin})
        self.assertEqual(initial.context["page"].paginator.count, 1)
        group = list(initial.context["page"])[0]
        self.assertEqual(len(group.inventory_variants), 29)
        self.assertEqual(group.asin, self.buns.asin)
        markup = initial.content.decode()
        tag, summary = re.search(
            r'(<details[^>]*class="[^"]*\bfactory-inventory-group\b[^"]*"[^>]*>)\s*'
            r'<summary[^>]*class="factory-inventory-summary"[^>]*>(.*?)</summary>', markup, re.S,
        ).groups()
        self.assertNotRegex(tag, r"\bopen\b")
        self.assertIn(self.buns.asin, summary)
        self.assertEqual(markup.count(f'<span class="factory-code">{self.buns.asin}</span>'), 1)
        self.assertNotIn(self.chive.sku, summary)
        self.assertNotIn(self.pork.sku, summary)
        self.assertNotIn(more[-1].sku, summary)
        self.assertContains(initial, more[-1].sku)
        listed = self.factory.get(stock, {"q": self.buns.name, "listing": "on"})
        matching = list(listed.context["page"])[0].inventory_variants
        self.assertTrue(all(item.is_listed for item in matching))
        self.assertEqual(len(matching), 28)

    def test_export_records_frozen_filtered_csv_and_role_scope(self):
        report = reverse("factory:inventory_report")
        export_url = reverse("factory:inventory_export")
        records = reverse("factory:inventory_exports")
        self.buns.category = self.frozen
        self.buns.save(update_fields=["category"])
        self.chive.sku = "=1+1"
        self.chive.save(update_fields=["sku"])

        self.assertEqual(self.customer_browser.get(report).status_code, 403)
        self.assertContains(self.warehouse.get(report, {"category": self.frozen.pk}), self.pork.asin)
        self.assertNotContains(self.warehouse.get(report, {"category": self.frozen.pk}), "SKU-RICE")
        self.assertEqual(self.warehouse.get(export_url).status_code, 405)
        response = self.warehouse.post(export_url, {"category": str(self.frozen.pk)})
        self.assertEqual(response.status_code, 200)
        data = b"".join(response.streaming_content) if response.streaming else response.content
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 3)
        self.assertIn(self.pork.asin, rows[1] + rows[2])
        self.assertIn("'=1+1", rows[1] + rows[2])
        self.assertNotIn("SKU-RICE", rows[1] + rows[2])
        record = InventoryExport.objects.get()
        self.assertEqual(record.row_count, 2)
        self.assertEqual(record.created_by, self.worker)
        self.assertEqual(bytes(record.csv_bytes), data)

        self.pork.stock = 33
        self.pork.save(update_fields=["stock"])
        saved_url = reverse("factory:inventory_export_download", args=[record.pk])
        self.assertContains(self.warehouse.get(records), record.file_name)
        frozen = self.factory.get(saved_url)
        self.assertEqual(frozen.status_code, 200)
        frozen_data = b"".join(frozen.streaming_content) if frozen.streaming else frozen.content
        self.assertEqual(frozen_data, data)
        stranger = Client()
        stranger.force_login(self.other_worker)
        self.assertNotContains(stranger.get(records), record.file_name)
        self.assertEqual(stranger.get(saved_url).status_code, 404)
