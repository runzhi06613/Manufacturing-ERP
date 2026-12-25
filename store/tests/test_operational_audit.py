from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models.query import prefetch_related_objects
from django.test import Client, TestCase
from django.urls import reverse
from PIL import Image

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import CartItem, Order, Product, ProductGroup, StockMovement


class OperationalAuditTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("audit-admin")
        cls.operator = users.create_user("audit-operator")
        cls.buyer = users.create_user("audit-buyer")
        cls.second_buyer = users.create_user("audit-second-buyer")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.operator)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer, cls.second_buyer)

        cls.product_group = ProductGroup.objects.create(name="试验手工面")
        cls.item = Product.objects.create(
            group=cls.product_group, name=cls.product_group.name, sku="AUDIT-NOODLES",
            asin="AUDIT00001", price="12.50", stock=5, is_listed=True,
        )

    def setUp(self):
        self.factory = Client()
        self.factory.force_login(self.admin)
        self.warehouse = Client()
        self.warehouse.force_login(self.operator)
        self.shop = Client()
        self.shop.force_login(self.buyer)

    def test_publication_change_between_catalog_queries(self):
        catalog_url = reverse("shop:catalog")
        detail_url = reverse("shop:product_detail", args=[self.product_group.pk])
        self.assertContains(self.shop.get(catalog_url), self.product_group.name)
        self.assertContains(self.shop.get(detail_url), self.product_group.name)

        def unlist_before_variants(instances, *lookups):
            # Simulate a warehouse update after the group query but before its variant query.
            if instances and isinstance(instances[0], ProductGroup):
                Product.objects.filter(pk=self.item.pk).update(is_listed=False)
            return prefetch_related_objects(instances, *lookups)

        for url, status in ((catalog_url, 200), (detail_url, 404)):
            with self.subTest(url=url), patch(
                "django.db.models.query.prefetch_related_objects", side_effect=unlist_before_variants,
            ):
                Product.objects.filter(pk=self.item.pk).update(is_listed=True)
                self.assertNotContains(self.shop.get(url), self.product_group.name, status_code=status)

    def test_group_image_visibility_follows_publication_and_old_image_is_removed(self):
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            image = BytesIO()
            Image.new("RGB", (24, 18), "#0d5af2").save(image, "PNG")
            payload = {
                "name": "试验图片商品", "variants-TOTAL_FORMS": "1", "variants-INITIAL_FORMS": "0",
                "variants-0-sku": "AUDIT-IMAGE", "variants-0-asin": "AUDIT00002",
                "variants-0-price": "6.80", "variants-0-initial_stock": "2", "variants-0-is_listed": "on",
            }
            response = self.warehouse.post(reverse("factory:product_new"), {
                **payload, "image": SimpleUploadedFile("cover.png", image.getvalue(), content_type="image/png"),
            })
            item = Product.objects.select_related("group").get(sku="AUDIT-IMAGE")
            group = item.group
            edit_url = reverse("factory:product_group_edit", args=[group.pk])
            self.assertRedirects(response, edit_url)
            media_url = reverse("product_group_image", args=[group.pk])
            self.assertEqual(Client().get(media_url).status_code, 302)
            self.assertContains(self.shop.get(reverse("shop:product_detail", args=[group.pk])), media_url)
            response = self.shop.get(media_url)
            self.assertEqual(response["Content-Type"], "image/webp")
            self.assertIn(b"WEBP", b"".join(response.streaming_content)[:16])

            payload.update({"variants-INITIAL_FORMS": "1", "variants-0-variant_id": item.pk})
            payload.pop("variants-0-is_listed")
            self.assertRedirects(self.warehouse.post(edit_url, payload), edit_url)
            self.assertEqual(self.shop.get(media_url).status_code, 404)
            response = self.warehouse.get(media_url)
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"WEBP", b"".join(response.streaming_content)[:16])

            old_image_name = group.image.name
            storage = group.image.storage
            self.assertTrue(storage.exists(old_image_name))
            with self.captureOnCommitCallbacks(execute=True):
                response = self.warehouse.post(edit_url, {**payload, "remove_image": "on"})
            self.assertRedirects(response, edit_url)
            self.assertFalse(storage.exists(old_image_name))
            self.assertEqual(self.warehouse.get(media_url).status_code, 404)

    def test_cart_update_remove_and_checkout_keep_customer_and_stock_consistent(self):
        add = reverse("shop:cart_add", args=[self.item.pk])
        update = reverse("shop:cart_update", args=[self.item.pk])
        remove = reverse("shop:cart_remove", args=[self.item.pk])
        cart = reverse("shop:cart")
        other_line = CartItem.objects.create(customer=self.second_buyer, product=self.item, quantity=4)

        for quantity in (1, 2):
            self.assertRedirects(self.shop.post(add, {"quantity": quantity}), cart)
        self.assertEqual(CartItem.objects.get(customer=self.buyer).quantity, 3)
        self.assertRedirects(self.shop.post(update, {"quantity": 2}), cart)
        self.assertRedirects(self.shop.post(update, {"quantity": 6}), cart)
        self.assertEqual(CartItem.objects.get(customer=self.buyer).quantity, 2)
        self.assertEqual(self.shop.get(cart).context["checked_total"], Decimal("25.00"))

        self.assertRedirects(self.shop.post(remove), cart)
        self.assertEqual(self.shop.get(cart).context["rows"], [])
        self.assertRedirects(self.shop.post(add, {"quantity": 1}), cart)
        review = self.shop.post(reverse("shop:checkout"), {"selected": [self.item.pk]})
        response = self.shop.post(reverse("shop:checkout_confirm"), {"quote": review.context["quote"]})
        order = Order.objects.get(customer=self.buyer)
        self.assertRedirects(response, reverse("shop:order_detail", args=[order.pk]))
        self.assertFalse(CartItem.objects.filter(customer=self.buyer).exists())
        other_line.refresh_from_db()
        self.assertEqual(other_line.quantity, 4)
        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.reserved), (5, 1))
        self.assertFalse(StockMovement.objects.filter(product=self.item).exists())

    def test_order_and_summary_show_the_original_product_and_each_variant_once(self):
        self.product_group.option_names = ["口味"]
        self.product_group.save(update_fields=["option_names"])
        self.item.option_values = ["原味"]
        self.item.save(update_fields=["option_values"])
        spicy = Product.objects.create(
            group=self.product_group, name=self.product_group.name, sku="AUDIT-SPICY",
            asin="AUDIT00003", price=Decimal("10.00"), stock=6,
            is_listed=True, option_values=["辣味"],
        )
        cart_url = reverse("shop:cart")
        for item, quantity in ((self.item, 2), (spicy, 3)):
            add_url = reverse("shop:cart_add", args=[item.pk])
            self.assertRedirects(self.shop.post(add_url, {"quantity": quantity}), cart_url)

        review = self.shop.post(reverse("shop:checkout"), {"selected": [self.item.pk, spicy.pk]})
        order_response = self.shop.post(reverse("shop:checkout_confirm"), {"quote": review.context["quote"]})
        order = Order.objects.get(customer=self.buyer)
        shop_detail = reverse("shop:order_detail", args=[order.pk])
        self.assertRedirects(order_response, shop_detail)
        saved_names = list(order.lines.values_list("name", flat=True))
        self.assertEqual(saved_names, ["试验手工面", "试验手工面"])

        factory_detail = reverse("factory:order_detail", args=[order.pk])
        for order_page in (self.shop.get(shop_detail), self.warehouse.get(factory_detail)):
            self.assertContains(order_page, "口味: 原味", count=1)
            self.assertContains(order_page, "口味: 辣味", count=1)
        for action in ("transit", "close"):
            action_url = reverse("factory:order_action", args=[order.pk, action])
            self.assertRedirects(self.warehouse.post(action_url), factory_detail)

        Product.objects.filter(group=self.product_group).update(name="现行手工面")
        ProductGroup.objects.filter(pk=self.product_group.pk).update(name="现行手工面")
        summary = self.shop.get(reverse("shop:purchase_summary"))
        [row] = summary.context["products"]
        self.assertEqual((row["name"], row["quantity"], row["amount"]), ("试验手工面", 5, Decimal("55.00")))
        self.assertCountEqual(
            [variant["variant_label"] for variant in row["variants"]],
            ["口味: 原味", "口味: 辣味"],
        )
        self.assertEqual(list(order.lines.values_list("name", flat=True)), saved_names)

    def test_single_stock_registration_retries_are_idempotent(self):
        stock_url = reverse("factory:product_stock", args=[self.item.pk])
        product_url = reverse("factory:product_detail", args=[self.item.pk])

        for kind, quantity, stock, delta in (("receipt", 2, 7, 2), ("issue", 3, 4, -3), ("count", 5, 5, 1)):
            with self.subTest(kind=kind):
                form_page = self.warehouse.get(stock_url)
                token = form_page.context["form"]["token"].value()
                self.assertContains(form_page, str(token))
                payload = {"token": token, "kind": kind, "quantity": quantity,
                           "count_version": form_page.context["form"]["count_version"].value()}

                self.assertRedirects(self.warehouse.post(stock_url, payload), product_url)
                self.assertRedirects(self.warehouse.post(stock_url, payload), product_url)
                conflict = self.warehouse.post(stock_url, {**payload, "quantity": quantity + 1})
                self.assertContains(conflict, "这次库存调整已处理")

                self.item.refresh_from_db()
                self.assertEqual(self.item.stock, stock)
                movement = self.item.stock_movements.get(kind=kind)
                self.assertEqual((movement.quantity_delta, movement.balance_after, movement.note), (delta, stock, ""))
