from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import IncomingStock, Product, ProductGroup, StockMovement
from store.report_dates import BEIJING
from store.services import receive_incoming_stock


@override_settings(TIME_ZONE="UTC")
class IncomingWarehouseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.operator = users.create_user("receiving-warehouse")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.operator)
        cls.customer = users.create_user("receiving-customer")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        group = ProductGroup.objects.create(name="入库测试商品", option_names=["包装"])
        cls.product = Product.objects.create(
            group=group, name=group.name, sku="RECEIVING-SKU", asin="BARRIVE123",
            price=Decimal("12.00"), stock=8, option_values=["两盒"], is_listed=True,
        )

    def setUp(self):
        media_root = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media_root))
        self.client.force_login(self.operator)

    def _photo(self):
        photo = BytesIO()
        Image.new("RGB", (8, 8), color="blue").save(photo, format="PNG")
        return photo.getvalue()

    def test_dashboard_incoming_card_counts_pending_batches_and_links_to_warehouse_actions(self):
        now = timezone.now()
        IncomingStock.objects.create(
            product=self.product, quantity=4, expected_at=now, created_by=self.operator,
        )
        IncomingStock.objects.create(
            name="待匹配商品", quantity=5, expected_at=now, created_by=self.operator,
        )
        arrived = IncomingStock.objects.create(
            product=self.product, quantity=7, expected_at=now, created_by=self.operator,
        )
        receive_incoming_stock(self.operator, arrived.pk, now)

        response = self.client.get(reverse("factory:dashboard"))
        self.assertEqual(response.context["incoming_count"], 2)
        incoming_link = f'href="{reverse("factory:incoming_list")}?status=in_transit"'
        register_link = f'href="{reverse("factory:incoming_new")}"'
        self.assertContains(response, "factory-metric-incoming")
        self.assertContains(response, incoming_link, count=1)
        self.assertContains(response, register_link, count=1)
        content = response.content.decode()
        card_start = content.index("factory-metric-incoming")
        self.assertLess(card_start, content.index(incoming_link))
        self.assertLess(card_start, content.index(register_link))

    def test_incoming_arrival_flow_uses_beijing_and_updates_the_ledger_once(self):
        new_url = reverse("factory:incoming_new")
        list_url = reverse("factory:incoming_list")
        self.assertContains(self.client.get(reverse("factory:products")), list_url)
        form_page = self.client.get(new_url)
        self.assertContains(form_page, 'enctype="multipart/form-data"')
        self.assertContains(form_page, 'id="id_product"')
        self.assertContains(form_page, reverse("factory:incoming_variant_new"))
        expected = timezone.localtime(timezone.now(), BEIJING).replace(second=0, microsecond=0) + timedelta(days=2)
        registration = {
            "name": "整箱试收货", "quantity": 4, "expected_at": expected.strftime("%Y-%m-%dT%H:%M"),
            "note": "入库测试", "token": form_page.context["form"]["token"].value(),
        }

        def register(**overrides):
            return self.client.post(new_url, {
                **registration,
                "image": SimpleUploadedFile("arrival.png", self._photo(), content_type="image/png"),
                **overrides,
            })

        response = register()
        item = IncomingStock.objects.get()
        detail_url = reverse("factory:incoming_detail", args=[item.pk])
        image_url = reverse("factory:incoming_image", args=[item.pk])
        product_url = reverse("factory:product_detail", args=[self.product.pk])
        self.assertRedirects(response, detail_url)
        self.assertRedirects(register(), detail_url)
        conflict = register(quantity=5)
        self.assertContains(conflict, "这次入库登记已提交")
        self.assertEqual(IncomingStock.objects.count(), 1)
        self.assertEqual(item.expected_at, expected)
        self.assertEqual(item.status, "in_transit")
        self.assertEqual(item.created_by, self.operator)
        self.assertIsNone(item.product_id)
        self.assertFalse(StockMovement.objects.exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 8)
        detail = self.client.get(detail_url)
        self.assertContains(detail, registration["name"])
        self.assertContains(detail, image_url)
        self.assertContains(detail, "待填写 ASIN / SKU")
        self.assertNotContains(detail, product_url)

        photo = self.client.get(image_url)
        self.assertEqual(photo.status_code, 200)
        self.assertEqual(photo["Content-Type"], "image/webp")
        self.assertEqual(photo["Cache-Control"], "private, no-store")
        with Image.open(BytesIO(b"".join(photo.streaming_content))) as decoded:
            self.assertEqual(decoded.size, (8, 8))
        customer = Client()
        customer.force_login(self.customer)
        self.assertEqual(customer.get(image_url).status_code, 403)
        anonymous_photo = Client().get(image_url)
        self.assertEqual(anonymous_photo.status_code, 302)
        self.assertTrue(anonymous_photo["Location"].startswith(reverse("factory_login")))

        edit_url = reverse("factory:incoming_edit", args=[item.pk])
        receive_url = reverse("factory:incoming_receive", args=[item.pk])
        self.assertContains(self.client.get(edit_url), expected.strftime("%Y-%m-%dT%H:%M"))
        revised = expected + timedelta(hours=2)
        self.assertRedirects(self.client.post(edit_url, {
            "expected_at": revised.strftime("%Y-%m-%dT%H:%M"), "note": "改到仓时间",
        }), detail_url)
        pending = self.client.get(list_url, {"status": "in_transit", "q": registration["name"]})
        self.assertContains(pending, revised.strftime("%Y-%m-%d %H:%M"))
        self.assertContains(pending, receive_url)
        self.assertContains(pending, image_url)
        self.assertNotContains(self.client.get(list_url, {"status": "received"}), registration["name"])

        receipt_page = self.client.get(receive_url)
        for field in ("asin", "sku", "received_at"):
            self.assertContains(receipt_page, f'name="{field}"')
        self.assertContains(receipt_page, registration["name"])
        self.assertContains(receipt_page, image_url)
        other_product = Product.objects.create(
            group=self.product.group, name=self.product.name, sku="OTHER-RECEIVING", asin="BARRIVE789",
            price=self.product.price, stock=15, option_values=["三盒"],
        )
        actual = timezone.localtime(timezone.now(), BEIJING).replace(second=0, microsecond=0) - timedelta(hours=1)
        data = {
            "asin": self.product.asin.lower(), "sku": self.product.sku.lower(),
            "received_at": actual.strftime("%Y-%m-%dT%H:%M"),
        }
        invalid = self.client.post(receive_url, {**data, "sku": other_product.sku})
        self.assertContains(invalid, "ASIN 和 SKU 必须对应同一个已登记的商品规格。")
        missing_sku = self.client.post(receive_url, {**data, "sku": ""})
        self.assertIn("sku", missing_sku.context["form"].errors)
        item.refresh_from_db()
        self.assertIsNone(item.received_at)
        self.assertIsNone(item.product_id)
        self.assertFalse(StockMovement.objects.exists())
        self.assertRedirects(self.client.post(receive_url, data), detail_url)
        self.assertRedirects(self.client.post(receive_url, data), detail_url)
        item.refresh_from_db()
        self.product.refresh_from_db()
        other_product.refresh_from_db()
        self.assertEqual(item.received_at, actual)
        self.assertEqual(item.received_by, self.operator)
        self.assertEqual(item.product, self.product)
        self.assertEqual((item.received_asin, item.received_sku), (self.product.asin, self.product.sku))
        self.assertEqual(item.status, "received")
        self.assertEqual(self.product.stock, 12)
        self.assertEqual(other_product.stock, 15)
        self.assertEqual(self.product.stock_movements.count(), 1)
        movement = StockMovement.objects.get(incoming_stock=item)
        self.assertEqual((movement.quantity_delta, movement.balance_after), (4, 12))
        self.assertRedirects(self.client.post(edit_url, {
            "expected_at": expected.strftime("%Y-%m-%dT%H:%M"),
        }), detail_url)
        item.refresh_from_db()
        self.assertEqual(item.expected_at, revised)
        received = self.client.get(list_url, {"status": "received", "q": self.product.sku})
        self.assertContains(received, actual.strftime("%Y-%m-%d %H:%M"))
        self.assertContains(received, image_url)
        received_detail = self.client.get(detail_url)
        for value in (self.product.asin, self.product.sku, image_url, product_url):
            self.assertContains(received_detail, value)
        self.assertContains(self.client.get(product_url), detail_url)

    def test_catalog_linked_incoming_can_use_group_photo_and_still_requires_sku(self):
        group = self.product.group
        group.image.save("catalog.png", ContentFile(self._photo()))
        now = timezone.localtime(timezone.now(), BEIJING).replace(second=0, microsecond=0)
        new_url = reverse("factory:incoming_new")
        response = self.client.post(new_url, {
            "product": self.product.pk, "quantity": 3, "expected_at": now.strftime("%Y-%m-%dT%H:%M"),
            "token": self.client.get(new_url).context["form"]["token"].value(),
        })
        item = IncomingStock.objects.get()
        detail_url = reverse("factory:incoming_detail", args=[item.pk])
        self.assertRedirects(response, detail_url)
        self.assertFalse(item.image)
        self.assertFalse(StockMovement.objects.exists())
        self.assertContains(self.client.get(detail_url), group.name)
        self.assertContains(self.client.get(detail_url), reverse("product_group_image", args=[group.pk]))
        receive_url = reverse("factory:incoming_receive", args=[item.pk])
        receipt_page = self.client.get(receive_url)
        self.assertEqual(receipt_page.context["form"]["asin"].value(), self.product.asin)
        self.assertIsNone(receipt_page.context["form"]["sku"].value())
        self.assertRedirects(self.client.post(receive_url, {
            "asin": self.product.asin, "sku": self.product.sku, "received_at": now.strftime("%Y-%m-%dT%H:%M"),
        }), detail_url)
        self.assertEqual(StockMovement.objects.get(incoming_stock=item).product, self.product)

    def test_customers_cannot_access_incoming_stock(self):
        client = Client()
        client.force_login(self.customer)
        for route in ("factory:incoming_list", "factory:incoming_new"):
            self.assertEqual(client.get(reverse(route)).status_code, 403)
