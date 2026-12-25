from decimal import Decimal
from io import BytesIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import signing
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from store.access import CUSTOMER_GROUP
from store.ai_queries import run_tool
from store.cart_checkout import QUOTE_SALT
from store.models import CartItem, Currency, Order, OrderLine, Product, ProductGroup
from store.report_dates import BEIJING


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PriceCurrencyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.buyer = users.objects.create_user("price-currency-buyer")
        cls.admin = users.objects.create_superuser("price-currency-admin")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer)
        group = ProductGroup.objects.create(name="价格币种商品", option_names=["包装"])
        cls.default = Product.objects.create(
            group=group, name=group.name, option_values=["A"], sku="PRICE-DEFAULT",
            asin="PRICE00001", price=Decimal("8.00"), stock=20, is_listed=True,
        )
        cls.usd = Product.objects.create(
            group=group, name=group.name, option_values=["B"], sku="PRICE-USD",
            asin="PRICE00002", price=Decimal("5.50"), currency=Currency.USD, stock=20, is_listed=True,
        )
        cls.usd_two = Product.objects.create(
            group=group, name=group.name, option_values=["C"], sku="PRICE-USD-2",
            asin="PRICE00003", price=Decimal("4.25"), currency=Currency.USD, stock=20, is_listed=True,
        )

    def test_factory_currency_is_read_only_and_rejects_stale_values(self):
        self.client.force_login(self.admin)
        url = reverse("factory:product_edit", args=[self.default.pk])
        page = self.client.get(url)
        self.assertContains(page, 'name="currency" value="USD" readonly')
        self.assertNotContains(page, "CNY")
        data = {"price": "10.25", "sku": self.default.sku, "asin": self.default.asin, "is_listed": "on"}
        for invalid in ("CNY", "EUR"):
            response = self.client.post(url, {**data, "currency": invalid})
            self.assertContains(response, "币种已更新")
            self.default.refresh_from_db()
            self.assertEqual((self.default.price, self.default.currency), (Decimal("8.00"), Currency.USD))
        response = self.client.post(url, {**data, "currency": "USD"})
        self.assertEqual(response.status_code, 302)
        self.default.refresh_from_db()
        self.assertEqual((self.default.price, self.default.currency), (Decimal("10.25"), Currency.USD))

    def test_cart_combines_default_and_explicit_usd_without_conversion(self):
        quantities = [(self.default, 1), (self.usd, 2), (self.usd_two, 1)]
        for product, quantity in quantities:
            CartItem.objects.create(customer=self.buyer, product=product, quantity=quantity)
        self.client.force_login(self.buyer)
        page = self.client.get(reverse("shop:cart"))
        self.assertContains(page, "US$5.50")
        self.assertContains(page, "US$23.25")
        self.assertEqual([row["checked"] for row in page.context["rows"]], [True, True, True])
        selected = [product.pk for product, _ in quantities]
        review = self.client.post(reverse("shop:checkout"), {"selected": selected})
        self.assertContains(review, "US$23.25")
        accepted = self.client.post(reverse("shop:checkout_confirm"), {"quote": review.context["quote"]})
        order = Order.objects.get()
        self.assertEqual((order.currency, order.total), (Currency.USD, Decimal("23.25")))
        self.assertFalse(CartItem.objects.exists())
        self.assertRedirects(accepted, reverse("shop:order_detail", args=[order.pk]))
        self.assertContains(self.client.get(accepted.url), "US$23.25")

    def test_old_signed_quote_requires_review_and_retry_cannot_create_another_order(self):
        self.client.force_login(self.buyer)
        CartItem.objects.create(customer=self.buyer, product=self.default, quantity=1)
        review = self.client.post(reverse("shop:checkout"), {"selected": [self.default.pk]})
        terms = signing.loads(review.context["quote"], salt=QUOTE_SALT)
        quote = signing.dumps({**terms, "currency": "CNY"}, salt=QUOTE_SALT, compress=True)
        confirm_url = reverse("shop:checkout_confirm")
        refreshed = self.client.post(confirm_url, {"quote": quote})
        self.assertContains(refreshed, "US$8.00", status_code=409)
        self.assertContains(refreshed, "结算币种已统一为美元", status_code=409)
        self.assertFalse(Order.objects.exists())
        self.default.refresh_from_db()
        self.assertEqual(self.default.reserved, 0)
        new_quote = refreshed.context["quote"]
        self.assertEqual(signing.loads(new_quote, salt=QUOTE_SALT)["token"], terms["token"])
        result = self.client.post(confirm_url, {"quote": new_quote})
        self.assertEqual(result.status_code, 302)
        CartItem.objects.create(customer=self.buyer, product=self.default, quantity=1)
        for retry in [quote, new_quote, quote]:
            self.assertRedirects(self.client.post(confirm_url, {"quote": retry}), result.url)
        order = Order.objects.get()
        self.assertEqual((order.currency, order.total), (Currency.USD, Decimal("8.00")))
        self.default.refresh_from_db()
        self.assertEqual(self.default.reserved, 1)
        self.assertEqual(CartItem.objects.get().quantity, 1)

    def test_reports_exports_and_ai_agree_on_the_same_dollar_total(self):
        now = timezone.now()
        for product in (self.default, self.usd):
            order = Order.objects.create(customer=self.buyer, status=Order.Status.CLOSED, total=product.price,
                                         currency=product.currency, closed_at=now, checkout_token=uuid4())
            OrderLine.objects.create(order=order, product=product, sku=product.sku, asin=product.asin, quantity=1,
                                     name=product.name, unit_price=product.price)

        self.client.force_login(self.buyer)
        summary_url = reverse("shop:purchase_summary")
        summary = self.client.get(summary_url)
        self.assertContains(summary, "US$8.00")
        self.assertContains(summary, "US$5.50")
        self.assertEqual(summary.context["total_amounts"], {"USD": Decimal("13.50")})
        day = timezone.localdate(now, timezone=BEIJING)
        download = self.client.get(summary_url, {"start_date": day, "end_date": day, "export": "xlsx"})
        book = load_workbook(BytesIO(b"".join(download.streaming_content)))
        self.assertEqual(list(book.worksheets[0].values)[-1], ("合计", 2, 13.5))
        book.close()

        self.client.force_login(self.admin)
        dashboard = self.client.get(reverse("factory:dashboard"))
        self.assertEqual(dashboard.context["revenue_total_amount"], Decimal("13.50"))
        download = self.client.get(reverse("factory:orders"), {"export": "xlsx"})
        book = load_workbook(BytesIO(b"".join(download.streaming_content)))
        rows = list(book.active.values)
        amount_index = rows[0].index("订单货值 (USD)")
        self.assertEqual({row[amount_index] for row in rows[1:]}, {8, 5.5})
        book.close()

        totals, _ = run_tool(self.buyer, "purchase_totals", {})
        self.assertEqual(totals["totals"], {"units": 2, "amount_usd": "13.50"})
        ranking, _ = run_tool(self.admin, "sales_ranking", {"metric": "amount", "currency": "USD"})
        self.assertEqual([row["sku"] for row in ranking["rows"]], [self.default.sku, self.usd.sku])
