"""Check the markup and print rules shared by customer and finance statements."""
from pathlib import Path
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.staticfiles import finders
from django.test import TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP, FINANCE_GROUP
from store.models import Order, OrderEvent, OrderLine, Product, ProductGroup


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class PrintPaginationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer = users.create_user("print-buyer")
        cls.password = uuid4().hex
        cls.finance = users.create_user("print-finance", password=cls.password)
        for user, role in ((cls.buyer, CUSTOMER_GROUP), (cls.finance, FINANCE_GROUP)):
            Group.objects.get_or_create(name=role)[0].user_set.add(user)
        cls.order = Order.objects.create(
            customer=cls.buyer, total=15, status=Order.Status.TRANSIT, checkout_token=uuid4(),
            delivery_note="送到后门", warehouse_note="内部备注",
        )
        product = Product.objects.create(
            group=ProductGroup.objects.create(name="纸碗"), name="纸碗", sku="PRIVATE-SKU", price=15,
        )
        OrderLine.objects.create(
            order=cls.order, product=product, sku=product.sku, name=product.name, quantity=1, unit_price=15,
        )
        OrderEvent.objects.create(order=cls.order, actor=cls.finance, kind=OrderEvent.Kind.TRANSIT)

    def test_invoice_reference_spans_visible_columns_and_last_notes_stay_inside_table(self):
        for role, columns in (("shop", 5), ("finance", 6)):
            with self.subTest(role=role):
                if role == "shop":
                    self.client.force_login(self.buyer)
                else:
                    self.client.post(reverse("finance_login"), {
                        "username": self.finance.username, "password": self.password,
                    })
                response = self.client.get(reverse(f"{role}:invoice", args=[self.order.pk]))
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                head = html.split("<thead>")[1].split("</thead>")[0]
                self.assertInHTML(
                    f'<tr class="invoice-print-ref"><th colspan="{columns}">订单号 {self.order.number}</th></tr>',
                    head, count=1,
                )
                self.assertEqual(head.count('scope="col"'), columns)
                self.assertEqual("PRIVATE-SKU" in html, role == "finance")
                self.assertNotIn("内部备注", html)
                self.assertIn("送到后门", html.split("<tfoot>")[1].split("</tfoot>")[0])

    def test_print_styles_repeat_headers_but_not_totals(self):
        css = Path(finders.find("store/account-statement.css")).read_text(encoding="utf-8")
        print_css = css.split("@media print", 1)[1]
        self.assertRegex(print_css, r"\.account-statement-ledger thead\s*\{[^}]*display:\s*table-header-group")
        self.assertRegex(print_css, r"\.account-statement-ledger tfoot\s*\{[^}]*display:\s*table-row-group")
