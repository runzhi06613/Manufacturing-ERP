from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from PIL import Image

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.images import _product_thumbnail
from store.models import Order, OrderLine, Product, ProductGroup
from store.workspace_sessions import workspace_reverse


class FactoryOrderPhotoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = get_user_model().objects.create_user("buyer-photos")
        cls.worker = get_user_model().objects.create_user("worker-photos")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer)
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker)
        cls.order = Order.objects.create(customer=cls.buyer, total=165, checkout_token=uuid4())
        cls.url = reverse("factory:order_detail", args=[cls.order.pk])
        cls.group = ProductGroup.objects.create(name="外卖盒", image="example/main.png", option_names=["尺寸"])
        other = ProductGroup.objects.create(name="纸袋")
        cls.variant = cls.add_line("BOX-9", cls.group, "example/box.png")
        cls.standard = cls.add_line("BOX-7", cls.group)
        cls.blank = cls.add_line("BAG", other)

    @classmethod
    def add_line(cls, sku, group, image=""):
        item = Product.objects.create(
            name=group.name, group=group, sku=sku, option_values=[sku], image=image, price=65, stock=10,
        )
        OrderLine.objects.create(
            order=cls.order, product=item, name="下单时" + item.name, sku="OLD-" + sku,
            quantity=1, unit_price=55, warehouse_note="检查包装", variant_label="原规格" + sku,
        )
        return item

    def setUp(self):
        self.client.force_login(self.worker)

    def test_variant_first_group_fallback_and_empty_row_do_not_change_snapshot(self):
        response = self.client.get(self.url)
        variant = workspace_reverse("product_image", "factory", args=[self.variant.pk])
        group = workspace_reverse("product_group_image", "factory", args=[self.group.pk])
        self.assertContains(response, f'<img class="factory-order-thumb" src="{variant}?thumb=1"', count=1)
        self.assertContains(response, f'<img class="factory-order-thumb" src="{group}?thumb=1"', count=1)
        products = self.client.get(reverse("factory:products"))
        for url in (variant, group):
            self.assertContains(products, f'src="{url}?thumb=1"')
            self.assertNotContains(products, f'src="{url}"')
        self.assertContains(response, 'class="factory-order-preview"', count=2)
        self.assertContains(response, '<span class="factory-order-thumb"', count=1)
        self.assertNotContains(response, 'example/')
        self.assertContains(response, 'data-order-line-sku="OLD-BOX-9"')
        self.assertContains(response, f'href="{reverse("factory:product_detail", args=[self.variant.pk])}">下单时外卖盒</a>')
        for text in ("55.00", "165.00", "原规格BOX-9", "检查包装"):
            self.assertContains(response, text)

    def test_no_extra_queries_for_more_order_photos(self):
        self.client.get(self.url)
        with CaptureQueriesContext(connection) as initial:
            self.client.get(self.url)
        for n in range(10):
            self.add_line(f"OTHER-{n}", ProductGroup.objects.create(name=f"Box {n}", image=f"example/{n}.png"))
        with self.assertNumQueries(len(initial)):
            response = self.client.get(self.url)
        self.assertContains(response, '<img class="factory-order-thumb"', count=12)

    def test_previews_still_mount_when_the_order_no_longer_needs_scanning(self):
        self.order.status = Order.Status.CANCELLED
        self.order.save(update_fields=["status"])
        response = self.client.get(self.url)
        self.assertNotContains(response, "data-order-sku-scan")
        self.assertContains(response, "store/order-sku-scan")
        self.assertContains(response, "data-order-photo-src=", count=2)

    @override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=True)
    def test_factory_session_urls_require_factory_access(self):
        cookie = settings.SESSION_COOKIE_NAME + "_factory"
        self.client.cookies[cookie] = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        response = self.client.get(self.url)
        buyer = Client()
        buyer.force_login(self.buyer)
        buyer.cookies[cookie] = buyer.cookies[settings.SESSION_COOKIE_NAME].value
        self.assertEqual(buyer.get(self.url).status_code, 403)
        for route, pk in (("product_image", self.variant.pk), ("product_group_image", self.group.pk)):
            url = reverse("factory_" + route, args=[pk])
            self.assertContains(response, f'data-order-photo-src="{url}"')
            self.assertNotContains(response, f' src="{url}"')
            self.assertContains(response, f'src="{url}?thumb=1"')
            for suffix in ("", "?thumb=1"):
                self.assertEqual(buyer.get(url + suffix).status_code, 403)
                self.assertEqual(Client().get(url + suffix).status_code, 302)

    def test_private_derivative_preserves_original_and_handles_replacements_and_missing_files(self):
        url = workspace_reverse("product_image", "factory", args=[self.variant.pk])
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            path = Path(self.variant.image.path)
            path.parent.mkdir()
            Image.new("RGB", (960, 540), "blue").save(path)
            original = path.read_bytes()
            small = self.client.get(url, {"thumb": 1})
            self.assertEqual(small["Content-Type"], "image/webp")
            self.assertIn("no-store", small["Cache-Control"])
            self.assertLess(len(small.content), len(original))
            with Image.open(BytesIO(small.content)) as thumb:
                self.assertEqual((thumb.size, thumb.format), ((112, 63), "WEBP"))
            self.assertEqual(b"".join(self.client.get(url).streaming_content), original)
            self.assertEqual(path.read_bytes(), original)
            Image.new("RGB", (360, 720), "red").save(path)
            with Image.open(BytesIO(self.client.get(url, {"thumb": 1}).content)) as thumb:
                self.assertEqual(thumb.size, (56, 112))
            path.unlink()
            self.assertEqual(self.client.get(url, {"thumb": 1})["Content-Type"], "image/svg+xml")
            self.assertEqual(self.client.get(url).status_code, 404)
            path.write_bytes(b"corrupt")
            self.assertEqual(self.client.get(url, {"thumb": 1})["Content-Type"], "image/svg+xml")

    @override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
    def test_warm_thumbnail_cache_does_not_skip_product_or_group_authorization(self):
        _product_thumbnail.cache_clear()
        self.addCleanup(_product_thumbnail.cache_clear)
        buyer = Client()
        buyer.force_login(self.buyer)
        self.variant.is_listed = True
        self.variant.save(update_fields=["is_listed"])
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            Path(media, "example").mkdir()
            urls = []
            for route, item in (("product_image", self.variant), ("product_group_image", self.group)):
                Image.new("RGB", (220, 220), "green").save(item.image.path)
                url = reverse(route, args=[item.pk], query={"thumb": 1})
                urls.append(url)
                self.assertEqual(self.client.get(url)["Content-Type"], "image/webp")
                self.assertEqual(buyer.get(url)["Content-Type"], "image/webp")
            warmed = _product_thumbnail.cache_info()
            self.assertEqual((warmed.hits, warmed.currsize, warmed.maxsize), (2, 2, 128))
            self.group.variants.update(is_listed=False)
            for url in urls:
                self.assertEqual(buyer.get(url).status_code, 404)
                self.assertEqual(Client().get(url).status_code, 302)
            self.assertEqual(_product_thumbnail.cache_info(), warmed)
