from datetime import timedelta
from io import BytesIO
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from store.access import WAREHOUSE_GROUP
from store.models import IncomingStock, Product, ProductGroup, StockMovement
from store.report_dates import BEIJING


class IncomingMultipleSkuTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.operator = get_user_model().objects.create_user("multisku-warehouse")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.operator)
        cls.group = ProductGroup.objects.create(name="测试包装组合", option_names=["包装"])
        cls.first = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="BATCH-ONE", asin="BATCHE0001",
            price=12, stock=3, option_values=["一盒"],
        )
        cls.second = Product.objects.create(
            group=cls.group, name=cls.group.name, sku="BATCH-TWO", asin="BATCHE0002",
            price=18, stock=11, option_values=["两盒"],
        )

    def setUp(self):
        media_root = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media_root))
        group = ProductGroup.objects.get(pk=self.group.pk)
        group.image.save("catalog.png", ContentFile(self._photo("blue")))
        self.client.force_login(self.operator)
        self.new_url = reverse("factory:incoming_new")
        self.pending_url = reverse("factory:incoming_list", query={"status": "in_transit"})
        now = timezone.localtime(timezone.now(), BEIJING).replace(second=0, microsecond=0)
        self.expected = now + timedelta(days=1)
        self.actual = now - timedelta(hours=1)
        self.token = self.client.get(self.new_url).context["form"]["token"].value()

    def _photo(self, color):
        output = BytesIO()
        Image.new("RGB", (8, 8), color=color).save(output, format="PNG")
        return output.getvalue()

    def _photo_upload(self, color):
        return SimpleUploadedFile(f"{color}.png", self._photo(color), content_type="image/png")

    def _registration(self, **changes):
        return {
            "product": self.first.pk,
            "sku_mode": "existing",
            "quantity": 4,
            "expected_at": self.expected.strftime("%Y-%m-%dT%H:%M"),
            "note": "同一批到仓",
            "token": self.token,
            "lines-TOTAL_FORMS": 1,
            "lines-INITIAL_FORMS": 0,
            "lines-0-product": self.second.pk,
            "lines-0-sku_mode": "new",
            "lines-0-quantity": 7,
            "lines-0-image": SimpleUploadedFile("second.png", self._photo("green"), content_type="image/png"),
            **changes,
        }

    def test_register_multiple_skus_together_and_receive_each_independently(self):
        self.assertRedirects(self.client.post(self.new_url, self._registration()), self.pending_url)
        first = IncomingStock.objects.get(product=self.first)
        second = IncomingStock.objects.get(product=self.second)
        self.assertEqual((first.quantity, second.quantity), (4, 7))
        self.assertFalse(first.image)
        self.assertTrue(second.image)
        for shipment in (first, second):
            self.assertEqual(shipment.expected_at, self.expected)
            self.assertEqual(shipment.note, "同一批到仓")
            self.assertIsNone(shipment.received_at)
        self.assertFalse(StockMovement.objects.exists())

        for shipment, product, expected_stock in ((first, self.first, 7), (second, self.second, 18)):
            url = reverse("factory:incoming_receive", args=[shipment.pk])
            self.assertRedirects(
                self.client.post(url, {
                    "sku": product.sku,
                    "asin": product.asin,
                    "received_at": self.actual.strftime("%Y-%m-%dT%H:%M"),
                }),
                reverse("factory:incoming_detail", args=[shipment.pk]),
            )
            product.refresh_from_db()
            self.assertEqual(product.stock, expected_stock)
            self.assertEqual(StockMovement.objects.get(incoming_stock=shipment).quantity_delta, shipment.quantity)
            if shipment == first:
                self.second.refresh_from_db()
                self.assertEqual(self.second.stock, 11)
                self.assertFalse(StockMovement.objects.filter(incoming_stock=second).exists())

        self.assertRedirects(self.client.post(self.new_url, self._registration()), self.pending_url)
        self.assertEqual(IncomingStock.objects.count(), 2)
        self.assertEqual(StockMovement.objects.count(), 2)

    def test_reusing_token_with_changed_extra_line_rejects_all_changes(self):
        self.assertRedirects(self.client.post(self.new_url, self._registration()), self.pending_url)
        changed = self.client.post(self.new_url, self._registration(**{"lines-0-quantity": 8}))
        self.assertTrue(changed.context["form"].non_field_errors())
        self.assertEqual(
            dict(IncomingStock.objects.values_list("product_id", "quantity")),
            {self.first.pk: 4, self.second.pk: 7},
        )
        self.assertFalse(StockMovement.objects.exists())

    def test_bad_extra_row_and_unresolved_new_sku_cannot_save_any_rows(self):
        invalid = self.client.post(self.new_url, self._registration(**{"lines-0-quantity": 0}))
        self.assertIn("quantity", invalid.context["lines"].forms[0].errors)
        self.assertFalse(IncomingStock.objects.exists())

        unresolved = self.client.post(self.new_url, self._registration(**{
            "lines-0-name": "尚未创建的规格",
            "lines-0-product": "",
        }))
        self.assertIn("product", unresolved.context["lines"].forms[0].errors)
        self.assertFalse(IncomingStock.objects.exists())
        self.assertFalse(StockMovement.objects.exists())

    def test_removed_line_does_not_require_sku_or_quantity(self):
        response = self.client.post(self.new_url, self._registration(**{
            "lines-0-product": "", "lines-0-quantity": "", "lines-0-DELETE": "on",
        }))
        shipment = IncomingStock.objects.get()
        self.assertEqual((shipment.product, shipment.quantity), (self.first, 4))
        self.assertRedirects(response, reverse("factory:incoming_detail", args=[shipment.pk]))

    def test_incomplete_formset_management_is_not_a_single_row_submission(self):
        data = self._registration()
        del data["lines-TOTAL_FORMS"]
        response = self.client.post(self.new_url, data)
        self.assertTrue(response.context["lines"].non_form_errors())
        self.assertFalse(IncomingStock.objects.exists())

    def test_extra_rows_share_uploaded_photo_without_overriding_catalog_or_entered_details(self):
        other_group = ProductGroup.objects.create(name="另一款商品")
        other = Product.objects.create(
            group=other_group, name=other_group.name, sku="BATCH-OTHER", asin="BATCHE0003", price=15,
        )

        def registration():
            return self._registration(**{
                "name": "本次手写货名", "image": self._photo_upload("red"),
                "lines-TOTAL_FORMS": 4, "lines-0-product": other.pk, "lines-0-image": "",
                "lines-1-product": self.second.pk, "lines-1-quantity": 2,
                "lines-2-quantity": 3,
                "lines-3-name": "独立货名", "lines-3-image": self._photo_upload("green"), "lines-3-quantity": 5,
            })

        self.assertRedirects(self.client.post(self.new_url, registration()), self.pending_url)
        main = IncomingStock.objects.get(product=self.first)
        inherited_photo = IncomingStock.objects.get(product=other)
        catalog = IncomingStock.objects.get(product=self.second)
        unbound = IncomingStock.objects.get(product__isnull=True, quantity=3)
        explicit = IncomingStock.objects.get(product__isnull=True, quantity=5)
        self.assertEqual(inherited_photo.name, other_group.name)
        self.assertEqual(catalog.name, self.group.name)
        self.assertFalse(catalog.image)
        self.assertEqual(unbound.name, main.name)
        self.assertEqual(explicit.name, "独立货名")
        with (main.image.open("rb") as primary_bytes, inherited_photo.image.open("rb") as other_bytes,
              unbound.image.open("rb") as unbound_bytes, explicit.image.open("rb") as explicit_bytes):
            shared = primary_bytes.read()
            self.assertTrue(shared)
            self.assertEqual(other_bytes.read(), shared)
            self.assertEqual(unbound_bytes.read(), shared)
            self.assertNotEqual(explicit_bytes.read(), shared)
        self.assertRedirects(self.client.post(self.new_url, registration()), self.pending_url)
        self.assertEqual(IncomingStock.objects.count(), 5)
        self.assertFalse(StockMovement.objects.exists())

    def test_missing_photo_on_other_sku_does_not_use_the_main_skus_catalog_photo(self):
        other_group = ProductGroup.objects.create(name="没有产品图片")
        other = Product.objects.create(
            group=other_group, name=other_group.name, sku="BATCH-UNPICTURED", asin="BATCHE0004", price=15,
        )
        response = self.client.post(self.new_url, self._registration(**{
            "lines-0-product": other.pk, "lines-0-image": "",
        }))
        self.assertIn("image", response.context["lines"][0].errors)
        self.assertFalse(IncomingStock.objects.exists())
