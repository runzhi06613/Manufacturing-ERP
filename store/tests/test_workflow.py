from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import CartItem, IncomingStock, Order, OrderEvent, OrderLine, Product, ProductGroup, StockMovement
from store.services import change_stock, checkout, receive_incoming_stock, transition_order

TEST_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
PASSWORD = "Trial-Safe-583761!"
NEW_PASSWORD = "Another-Safe-83125!"
User = get_user_model()


def customer(username):
    user = User.objects.create_user(username, password=PASSWORD)
    group, _created = Group.objects.get_or_create(name=CUSTOMER_GROUP)
    user.groups.add(group)
    return user


def product(code="A", *, stock=3, price="12.00", listed=True):
    name = f"试用商品 {code}"
    return Product.objects.create(
        group=ProductGroup.objects.create(name=name), name=name, sku=f"SKU-{code}", asin=f"B00000000{code}",
        price=Decimal(price), stock=stock, is_listed=listed,
    )


@override_settings(PASSWORD_HASHERS=TEST_HASHERS)
class StoreWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser("factory-root", password=PASSWORD)
        cls.buyer = customer("buyer-one")
        cls.other = customer("buyer-two")

    def setUp(self):
        self.factory = Client()
        self.factory.force_login(self.admin)
        self.shop = Client()
        self.shop.force_login(self.buyer)

    def login_data(self, user, password=PASSWORD):
        return {"username": user.username, "password": password}

    def test_selected_language_persists_across_workspaces_and_sign_in(self):
        browser = Client()
        login = browser.get("/factory/login/", HTTP_ACCEPT_LANGUAGE="zh-CN")
        self.assertContains(login, 'value="zh-hans" lang="zh-hans" aria-current="true"')
        self.assertContains(login, 'value="zh-hant" lang="zh-hant">繁體中文</button>')
        self.assertContains(login, 'value="en" lang="en">English</button>')

        login_url = "/factory/login/?next=/factory/sales/%3Fdays%3D14"
        selection = browser.post("/language/", {"language": "en", "next": login_url})
        self.assertRedirects(selection, login_url, fetch_redirect_response=False)
        choice = selection.cookies[settings.LANGUAGE_COOKIE_NAME]
        self.assertEqual(choice.value, "en")
        self.assertEqual(int(choice["max-age"]), settings.LANGUAGE_COOKIE_AGE)
        english_login = browser.get(login_url)
        self.assertContains(english_login, "Sign in to Factory")
        self.assertContains(english_login, 'value="zh-hans" lang="zh-hans">简体中文</button>')
        self.assertContains(browser.get("/shop/login/"), "Sign in to the customer shop")

        browser.post("/factory/login/", {**self.login_data(self.admin), "next": "/factory/sales/?days=14"})
        self.assertContains(browser.get("/factory/sales/?days=14"), "Sales reports")
        self.assertContains(browser.get("/factory/products/new/"), "Options and variants")
        sales_url = "/factory/sales/?days=14&sort=asc&q=SKU"
        traditional = browser.post("/language/", {"language": "zh-hant", "next": sales_url}, follow=True)
        self.assertRedirects(traditional, sales_url)
        self.assertEqual(browser.cookies[settings.LANGUAGE_COOKIE_NAME].value, "zh-hant")
        self.assertContains(traditional, '<html lang="zh-hant">')
        self.assertContains(traditional, "銷量統計")
        self.assertContains(traditional, 'value="zh-hant" lang="zh-hant" aria-current="true">繁體中文</button>')
        self.assertContains(browser.get("/factory/products/new/"), "規格與變體")

        browser.post("/logout/")
        self.assertContains(browser.get("/shop/login/"), "登入客戶端")
        browser.post("/shop/login/", self.login_data(self.buyer))
        self.assertContains(browser.get("/shop/cart/"), "歷史訂單")

        english_cart = browser.post("/language/", {"language": "en", "next": "/shop/cart/"}, follow=True)
        self.assertContains(english_cart, "Order history")
        response = browser.post("/language/", {"language": "zh-hans", "next": "/shop/cart/?page=1"}, follow=True)
        self.assertContains(response, "购物车")
        self.assertContains(response, 'value="zh-hans" lang="zh-hans" aria-current="true"')

    def test_workspace_and_account_lifecycle(self):
        anonymous = Client()
        self.assertRedirects(anonymous.get("/shop/"), "/shop/login/?next=/shop/", fetch_redirect_response=False)
        self.assertRedirects(anonymous.get("/factory/"), "/factory/login/?next=/factory/", fetch_redirect_response=False)
        self.assertEqual(anonymous.post("/shop/login/", self.login_data(self.admin)).status_code, 200)
        self.assertEqual(anonymous.post("/factory/login/", self.login_data(self.buyer)).status_code, 200)
        inactive = User.objects.create_user("unassigned", password=PASSWORD)
        self.assertEqual(anonymous.post("/shop/login/", self.login_data(inactive)).status_code, 200)
        self.assertEqual(self.shop.get("/factory/").status_code, 403)
        self.assertEqual(self.factory.get("/shop/cart/").status_code, 403)

        warehouse = User.objects.create_user("warehouse-only")
        group = Group.objects.create(name=WAREHOUSE_GROUP)
        warehouse.groups.add(group)
        operator = Client()
        operator.force_login(warehouse)
        self.assertEqual(operator.get("/factory/orders/").status_code, 200)
        self.assertEqual(operator.post("/factory/customers/new/", self.login_data(self.other)).status_code, 403)

        response = self.factory.post("/factory/customers/new/", {"username": "new-customer", "password": PASSWORD, "password_confirm": PASSWORD})
        new = User.objects.get(username="new-customer")
        self.assertRedirects(response, f"/factory/customers/{new.pk}/")
        ready = Client()
        change_url = reverse("change_password")
        self.assertRedirects(ready.post("/shop/login/", self.login_data(new)), change_url)
        self.assertRedirects(ready.get("/shop/cart/"), change_url)
        self.assertRedirects(ready.post(change_url, {
            "old_password": PASSWORD, "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD,
        }), "/shop/")
        self.assertIn("no-store", ready.get("/shop/")["Cache-Control"])
        self.assertRedirects(self.factory.post(f"/factory/customers/{new.pk}/status/", {"active": "0"}), f"/factory/customers/{new.pk}/")
        self.assertEqual(ready.get("/shop/").status_code, 302)
        self.assertEqual(Client().post("/shop/login/", self.login_data(new)).status_code, 200)
        self.factory.post(f"/factory/customers/{new.pk}/status/", {"active": "1"})
        self.factory.post(f"/factory/customers/{new.pk}/password/", {
            "password": PASSWORD, "password_confirm": PASSWORD,
        })
        self.assertEqual(ready.get("/shop/").status_code, 302)
        self.assertEqual(Client().post("/shop/login/", self.login_data(new, NEW_PASSWORD)).status_code, 200)
        self.assertRedirects(Client().post("/shop/login/", self.login_data(new)), change_url)

    def test_factory_upload_and_protected_sales_catalog(self):
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            image = BytesIO()
            Image.new("RGB", (24, 18), "#0d5af2").save(image, "PNG")
            upload = SimpleUploadedFile("factory-sample.png", image.getvalue(), content_type="image/png")
            values = {"name": "蓝色示例产品", "sku": "goods-01", "asin": "b00000test", "price": "12.50", "is_listed": "on", "initial_stock": "4"}
            response = self.factory.post("/factory/products/new/", {**values, "image": upload})
            item = Product.objects.get(sku="GOODS-01")
            self.assertRedirects(response, f"/factory/products/{item.pk}/")
            self.assertEqual((item.asin, item.stock), ("B00000TEST", 4))
            self.assertEqual(item.stock_movements.get().quantity_delta, 4)
            media_url = reverse("product_image", args=[item.pk])
            self.assertContains(self.shop.get("/shop/"), media_url)
            self.assertEqual(Client().get(media_url).status_code, 302)
            response = self.shop.get(media_url)
            self.assertEqual(response["Content-Type"], "image/webp")
            self.assertTrue(b"WEBP" in b"".join(response.streaming_content)[:16])
            values.pop("is_listed")
            self.factory.post(f"/factory/products/{item.pk}/edit/", values)
            self.assertNotContains(self.shop.get("/shop/"), "蓝色示例产品")
            self.assertEqual(self.shop.get(media_url).status_code, 404)
            response = self.factory.get(media_url)
            self.assertEqual(response.status_code, 200)
            b"".join(response.streaming_content)
            payload = {**values, "sku": "different", "asin": "B00000NEW1"}
            invalid = SimpleUploadedFile("invalid.png", b"invalid", content_type="image/png")
            self.assertEqual(self.factory.post("/factory/products/new/", {**payload, "image": invalid}).status_code, 200)
            self.assertFalse(Product.objects.filter(sku="DIFFERENT").exists())

    def test_cart_reprice_out_of_stock_and_frozen_order_through_closure(self):
        item = product("A")
        unavailable = product("B", stock=1)
        self.shop.post(f"/shop/cart/{item.pk}/add/", {"quantity": 2})
        self.shop.post(f"/shop/cart/{unavailable.pk}/add/", {"quantity": 1})
        review = self.shop.post("/shop/checkout/", {"selected": [item.pk]})
        confirm = "/shop/checkout/confirm/"
        stale = {"quote": review.context["quote"]}
        Product.objects.filter(pk=item.pk).update(price=Decimal("15.00"))
        change_stock(self.admin, unavailable.pk, StockMovement.Kind.COUNT, 0)
        response = self.shop.post(confirm, stale)
        self.assertContains(response, "价格已更新", status_code=409)
        self.assertContains(self.shop.get("/shop/cart/"), "暂不可下单")
        self.assertEqual(Order.objects.count(), 0)

        fresh = {"quote": response.context["quote"]}
        response = self.shop.post(confirm, fresh)
        order = Order.objects.get()
        self.assertRedirects(response, f"/shop/orders/{order.pk}/")
        self.assertRedirects(self.shop.post(confirm, fresh), f"/shop/orders/{order.pk}/")
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(CartItem.objects.get(customer=self.buyer).product, unavailable)
        self.assertEqual(order.total, Decimal("30.00"))
        self.assertContains(self.factory.get("/factory/orders/"), order.number)
        item.refresh_from_db()
        self.assertEqual((item.stock, item.reserved, item.available_stock), (3, 2, 1))

        changed = self.factory.post(f"/factory/products/{item.pk}/edit/", {
            "name": "新名称", "sku": item.sku, "asin": item.asin, "price": "18.50", "is_listed": "on",
        })
        self.assertEqual(changed.status_code, 302)
        self.assertContains(self.shop.get(f"/shop/orders/{order.pk}/"), "30.00")
        self.assertEqual(order.lines.get().unit_price, Decimal("15.00"))
        self.assertEqual(order.lines.get().name, "试用商品 A")
        outside = Client()
        outside.force_login(self.other)
        self.assertEqual(outside.get(f"/shop/orders/{order.pk}/").status_code, 404)
        ship_url = reverse("factory:order_action", args=[order.pk, "transit"])
        self.assertEqual(self.shop.post(ship_url, {}).status_code, 403)

        stock_url = reverse("factory:product_stock", args=[item.pk])
        count_form = self.factory.get(stock_url).context["form"]
        self.factory.post(stock_url, {"kind": "count", "quantity": 1, "note": "实地盘点",
                                      "token": count_form["token"].value(),
                                      "count_version": count_form["count_version"].value()})
        pending_detail = self.factory.get(f"/factory/orders/{order.pk}/")
        self.assertContains(pending_detail, "待出库")
        self.assertNotContains(pending_detail, "待补货")
        self.assertContains(self.factory.post(ship_url, {}), "实物库存")
        self.assertFalse(StockMovement.objects.filter(order=order).exists())
        receipt_form = self.factory.get(stock_url).context["form"]
        self.factory.post(stock_url, {"kind": "receipt", "quantity": 2, "note": "补货",
                                      "token": receipt_form["token"].value()})
        ship_page = self.factory.get(reverse("factory:order_detail", args=[order.pk]))
        self.assertContains(ship_page, ">发货</button>")
        self.assertNotContains(ship_page, "预计到仓时间")
        for _attempt in range(2):
            self.assertEqual(self.factory.post(ship_url, {"note": "操作验收"}).status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.TRANSIT)
        self.assertContains(self.shop.get(reverse("shop:order_detail", args=[order.pk])), "已发货")
        item.refresh_from_db()
        self.assertEqual((item.stock, item.reserved), (1, 0))
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)
        self.assertEqual(self.factory.get("/factory/sales/?days=1").context["total_units"], 0)
        self.assertEqual(self.factory.post(f"/factory/orders/{order.pk}/close/", {}).status_code, 302)
        self.assertEqual(self.factory.post(f"/factory/orders/{order.pk}/close/", {}).status_code, 302)
        self.assertEqual(self.factory.get("/factory/sales/?days=1").context["total_units"], 2)
        self.assertEqual(list(order.events.values_list("kind", flat=True)), ["submitted", "transit", "closed"])
        self.assertEqual(order.events.get(kind=OrderEvent.Kind.CLOSED).actor, self.admin)

    def test_shipping_a_legacy_dispatched_order_does_not_deduct_again(self):
        item = product(stock=6)
        order = Order.objects.create(customer=self.buyer, status=Order.Status.DISPATCHED,
                                     total=item.price * 3, checkout_token=uuid4())
        OrderLine.objects.create(order=order, product=item, sku=item.sku, asin=item.asin,
                                 name=item.name, quantity=3, unit_price=item.price)
        earlier = StockMovement.objects.create(product=item, actor=self.admin, order=order,
                                                kind=StockMovement.Kind.SHIPMENT,
                                                quantity_delta=-3, balance_after=6)
        OrderEvent.objects.create(order=order, actor=self.admin, kind=OrderEvent.Kind.DISPATCHED)

        ship_url = reverse("factory:order_action", args=[order.pk, "transit"])
        self.assertContains(self.factory.get(reverse("factory:order_detail", args=[order.pk])), ">发货</button>")
        self.assertEqual(self.factory.post(ship_url).status_code, 302)
        self.assertEqual(self.factory.post(ship_url).status_code, 302)
        item.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual((item.stock, item.reserved, order.status), (6, 0, Order.Status.TRANSIT))
        self.assertEqual(StockMovement.objects.get(order=order).pk, earlier.pk)
        self.assertEqual(list(order.events.values_list("kind", flat=True)), ["dispatched", "transit"])

    def test_cancel_returns_availability_without_physical_movement(self):
        item = product(stock=2)
        CartItem.objects.create(customer=self.buyer, product=item, quantity=2)
        order = checkout(self.buyer, {item.pk: (2, item.price)}, uuid4())
        with self.assertRaises(ValidationError):
            change_stock(self.admin, item.pk, StockMovement.Kind.ISSUE, 1)
        transition_order(self.admin, order.pk, "cancel")
        transition_order(self.admin, order.pk, "cancel")
        item.refresh_from_db()
        self.assertEqual((item.stock, item.reserved, item.available_stock), (2, 0, 2))
        self.assertFalse(item.stock_movements.exists())
        self.assertEqual(order.events.filter(kind=OrderEvent.Kind.CANCELLED).count(), 1)
        self.assertEqual(self.factory.get("/factory/sales/?days=365").context["total_units"], 0)

    def test_sales_windows_use_beijing_midnight_and_sort_in_both_directions(self):
        a = product("A")
        b = product("B")
        shanghai = ZoneInfo("Asia/Shanghai")
        midnight = datetime.combine(timezone.localdate(timezone=shanghai), time.min, shanghai)
        sales = [
            (a, 7, midnight), (a, 11, midnight - timedelta(seconds=1)), (b, 5, midnight),
            (b, 20, midnight - timedelta(days=365, seconds=1)),
        ]
        for item, quantity, when in sales:
            order = Order.objects.create(
                customer=self.buyer, status=Order.Status.CLOSED, total=item.price * quantity,
                checkout_token=uuid4(), closed_at=when,
            )
            OrderLine.objects.create(order=order, product=item, sku=item.sku, asin=item.asin, name=item.name, unit_price=item.price, quantity=quantity)
        desc = self.factory.get("/factory/sales/?days=1&sort=desc").context["page"].object_list
        self.assertEqual([(row["sku"], row["units"], row["prior"]) for row in desc], [(a.sku, 7, 11), (b.sku, 5, 0)])
        asc = self.factory.get("/factory/sales/?days=1&sort=asc").context["page"].object_list
        self.assertEqual([row["sku"] for row in asc], [b.sku, a.sku])
        for days in (1, 3, 7, 14, 30, 365):
            report = self.factory.get(f"/factory/sales/?days={days}&q={a.asin}")
            self.assertEqual(len(report.context["page"].object_list), 1)
        self.assertFalse(self.factory.get("/factory/sales/?days=366").context["results_available"])

    def test_csrf_and_login_rate_limit_are_enforced(self):
        session = Client(enforce_csrf_checks=True)
        session.force_login(self.buyer)
        self.assertEqual(session.post("/shop/checkout/", {}).status_code, 403)
        invalid = Client()
        for _ in range(12):
            self.assertEqual(invalid.post("/shop/login/", self.login_data(self.buyer, "invalid")).status_code, 200)
        self.assertEqual(invalid.post("/shop/login/", self.login_data(self.buyer)).status_code, 429)


@override_settings(PASSWORD_HASHERS=TEST_HASHERS)
class CheckoutConcurrencyTests(TransactionTestCase):
    def test_concurrent_receipt_and_shipping_retries_each_post_one_movement(self):
        admin = User.objects.create_superuser("stock-race-admin", password=PASSWORD)
        buyer = customer("stock-race-buyer")
        item = product(stock=4)
        CartItem.objects.create(customer=buyer, product=item, quantity=2)
        order = checkout(buyer, {item.pk: (2, item.price)}, uuid4())
        arrived_at = timezone.now()
        incoming = IncomingStock.objects.create(product=item, quantity=5, expected_at=arrived_at, created_by=admin)

        def receive_stock():
            return receive_incoming_stock(admin, incoming.pk, arrived_at).pk

        def ship_order():
            return transition_order(admin, order.pk, "transit").pk

        ready = Barrier(4, timeout=8)

        def attempt(action):
            try:
                ready.wait()
                return action()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(list(executor.map(attempt, (receive_stock, receive_stock, ship_order, ship_order))),
                             [incoming.pk, incoming.pk, order.pk, order.pk])
        item.refresh_from_db()
        self.assertEqual((item.stock, item.reserved), (7, 0))
        self.assertEqual(StockMovement.objects.filter(incoming_stock=incoming).count(), 1)
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)
        self.assertEqual(order.events.filter(kind=OrderEvent.Kind.TRANSIT).count(), 1)

    def test_only_one_checkout_can_reserve_the_last_unit(self):
        item = product(stock=1)
        buyers = [customer("race-first"), customer("race-second")]
        for buyer in buyers:
            CartItem.objects.create(customer=buyer, product=item, quantity=1)
        ready = Barrier(2, timeout=8)

        def place(buyer):
            try:
                ready.wait()
                return checkout(buyer, {item.pk: (1, item.price)}, uuid4()).pk
            except ValidationError:
                return None
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(place, buyers))
        self.assertEqual(sum(outcome is not None for outcome in outcomes), 1)
        self.assertEqual(Order.objects.count(), 1)
        item.refresh_from_db()
        self.assertEqual((item.stock, item.reserved, item.available_stock), (1, 1, 0))
