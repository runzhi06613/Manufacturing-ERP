from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import MAX_QUANTITY, CartItem, Order, Product, StockMovement


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class MerchantOrderLimitsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("limit-factory")
        cls.buyer = users.create_user("limit-customer")
        Group.objects.get_or_create(name=CUSTOMER_GROUP)[0].user_set.add(cls.buyer)
        cls.new = reverse("factory:product_new")

    def setUp(self):
        self.client.force_login(self.admin)
        self.shop = Client()
        self.shop.force_login(self.buyer)

    def create_pair(self):
        payload = {
            "name": "纸碗", "asin": "BOWL000001", "listing_mode": "multiple", "option_name_1": "型号",
            "variants-TOTAL_FORMS": 2, "variants-INITIAL_FORMS": 0,
        }
        for i, cap in enumerate((3, 7)):
            payload.update({f"variants-{i}-{k}": v for k, v in {
                "option_value_1": f"#{i + 1}00", "sku": f"BOWL-{i}", "price": "9.25",
                "initial_stock": 12, "is_listed": "on", "max_order_quantity": cap,
            }.items()})
        self.assertEqual(self.client.post(self.new, payload).status_code, 302)
        pair = Product.objects.filter(sku__startswith="BOWL-").order_by("pk")
        self.assertEqual(list(pair.values_list("max_order_quantity", flat=True)), [3, 7])
        self.a, self.b = pair
        self.edit = reverse("factory:product_group_edit", args=[self.a.group_id])
        self.detail = reverse("shop:product_detail", args=[self.a.group_id])
        payload["variants-INITIAL_FORMS"] = 2
        for i, product in enumerate(pair):
            payload.pop(f"variants-{i}-initial_stock")
            payload[f"variants-{i}-variant_id"] = product.pk
        return payload

    def test_new_and_existing_limits_apply_to_the_selected_sku_only(self):
        self.assertContains(self.client.get(self.new), 'name="variants-0-max_order_quantity"')
        payload = self.create_pair()
        fields = self.client.get(self.edit).context["formset"].forms
        self.assertEqual([row["max_order_quantity"].value() for row in fields], [3, 7])
        self.assertIn('min="1"', str(fields[0]["max_order_quantity"]))
        payload["variants-0-max_order_quantity"] = 2
        del payload["variants-1-max_order_quantity"]
        self.assertEqual(self.shop.post(self.edit, payload).status_code, 403)
        self.assertEqual(self.client.post(self.edit, payload).status_code, 302)
        for product, cap in ((self.a, 2), (self.b, 7)):
            page = self.shop.get(self.detail, {"variant": product.pk})
            self.assertEqual(page.context["limit_label"], f"每单限购 {cap} 件")
            self.assertContains(page, f"每单限购 {cap} 件")
        for product, delta, status in ((self.a, 2, 200), (self.a, 1, 409), (self.b, 7, 200)):
            response = self.shop.post(reverse("shop:live_cart"), {"product": product.pk, "delta": delta},
                                      headers={"Idempotency-Key": str(uuid4())})
            self.assertEqual(response.status_code, status)
        self.assertEqual(list(CartItem.objects.order_by("product_id").values_list("quantity", flat=True)), [2, 7])
        payload["variants-0-max_order_quantity"] = ""
        self.assertEqual(self.client.post(self.edit, payload).status_code, 302)
        self.assertEqual(list(Product.objects.filter(group=self.a.group).order_by("pk").values_list(
            "pk", "sku", "stock", "reserved", "max_order_quantity",
        )), [(self.a.pk, "BOWL-0", 12, 0, None), (self.b.pk, "BOWL-1", 12, 0, 7)])
        self.assertEqual(StockMovement.objects.filter(product__group=self.a.group).count(), 2)
        self.assertFalse(Order.objects.exists())

    def test_invalid_limits_never_partially_apply(self):
        payload = self.create_pair()
        payload["variants-0-max_order_quantity"] = 1
        for invalid in (0, -2, "1.5", MAX_QUANTITY + 1):
            with self.subTest(invalid=invalid):
                payload["variants-1-max_order_quantity"] = invalid
                response = self.client.post(self.edit, payload)
                self.assertEqual(response.status_code, 200)
                self.assertIn("max_order_quantity", response.context["formset"].forms[1].errors)
                self.assertEqual(list(self.a.group.variants.order_by("pk").values_list(
                    "max_order_quantity", flat=True,
                )), [3, 7])

    def test_single_variant_and_legacy_editor_preserve_omitted_limit(self):
        payload = {
            "name": "单规格", "asin": "BOWL000002", "sku": "BOWL-ONE", "price": "6.00",
            "is_listed": "on", "max_order_quantity": 5,
        }
        self.assertEqual(self.client.post(self.new, payload).status_code, 302)
        product = Product.objects.get(sku="BOWL-ONE")
        self.assertEqual(product.max_order_quantity, 5)
        edit = reverse("factory:product_edit", args=[product.pk])
        self.assertIn('min="1"', str(self.client.get(edit).context["form"]["max_order_quantity"]))
        payload.pop("max_order_quantity")
        payload["ordering_preferences"] = "1"
        for change, expected in (({}, 5), ({"max_order_quantity": MAX_QUANTITY}, MAX_QUANTITY),
                                 ({"max_order_quantity": ""}, None)):
            self.assertEqual(self.client.post(edit, {**payload, **change}).status_code, 302)
            product.refresh_from_db()
            self.assertEqual(product.max_order_quantity, expected)
