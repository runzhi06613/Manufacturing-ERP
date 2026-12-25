from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import Product, ProductGroup, StockAlertMode


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class InventoryShortageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.warehouse = users.objects.create_user("shortage-warehouse")
        cls.warehouse.groups.add(Group.objects.create(name=WAREHOUSE_GROUP))
        cls.buyer = users.objects.create_user("shortage-buyer")
        cls.buyer.groups.add(Group.objects.create(name=CUSTOMER_GROUP))
        cls.sku_by_stock = {}
        for stock, reserved in [(0, 0), (1, 0), (100, 0), (101, 0), (102, 2)]:
            group = ProductGroup.objects.create(name=f"测试库存 {stock}", asin=f"ALERT{stock:05d}")
            cls.sku_by_stock[stock] = Product.objects.create(
                group=group, name=group.name, sku=f"ALERT-{stock}", price=10,
                stock=stock, reserved=reserved, is_listed=True,
            )
        archived = ProductGroup.objects.create(name="归档", asin="ALERT00099", deleted_at=timezone.now())
        Product.objects.create(group=archived, name=archived.name, sku="ALERT-ARCHIVED", price=10)

    def setUp(self):
        self.board = reverse("factory:inventory_shortages")
        self.client.force_login(self.warehouse)

    def test_shortages_use_available_inventory_and_include_100(self):
        out = self.client.get(self.board)
        self.assertContains(out, "ALERT-0")
        self.assertNotContains(out, "ALERT-ARCHIVED")
        low = self.client.get(self.board, {"status": "low"})
        for stock in (1, 100, 102):
            self.assertContains(low, f'ALERT-{stock}</span>')
        self.assertNotContains(low, 'ALERT-101</span>')
        self.assertNotContains(low, 'ALERT-0</span>')

    def test_manual_mode_is_persistent_and_zero_is_still_a_shortage(self):
        available = self.sku_by_stock[101]
        route = reverse("factory:product_stock_alert", args=[available.pk])
        detail = reverse("factory:product_detail", args=[available.pk])
        self.assertContains(self.client.get(detail), route)
        self.assertRedirects(self.client.post(route, {"mode": "mark"}), detail)
        low = self.client.get(self.board, {"status": "low"})
        self.assertContains(low, 'ALERT-101</span>')
        self.client.post(route, {"mode": "ignore"})
        self.assertNotContains(self.client.get(self.board, {"status": "low"}), 'ALERT-101</span>')
        self.assertContains(self.client.get(self.board, {"status": "ignored"}), 'ALERT-101</span>')
        self.client.post(route, {"mode": "auto"})
        available.refresh_from_db()
        self.assertEqual(available.stock_alert_mode, StockAlertMode.AUTO)

        out = self.sku_by_stock[0]
        self.client.post(reverse("factory:product_stock_alert", args=[out.pk]), {"mode": "ignore"})
        self.assertContains(self.client.get(self.board), 'ALERT-0</span>')

    def test_stock_entry_returns_to_the_filtered_queue_and_reclassifies(self):
        item = self.sku_by_stock[0]
        back = reverse("factory:inventory_shortages", query={"status": "out", "q": item.sku})
        stock_page = reverse("factory:product_stock", args=[item.pk], query={"return_to": back})
        self.assertContains(self.client.get(stock_page), "返回缺货与临近缺货")
        token = self.client.get(stock_page).context["form"]["token"].value()
        saved = self.client.post(stock_page, {"kind": "receipt", "quantity": 100, "token": token})
        self.assertRedirects(saved, back)
        self.assertNotContains(self.client.get(back), 'ALERT-0</span>')
        self.assertContains(self.client.get(self.board, {"status": "low"}), 'ALERT-0</span>')
        self.assertEqual(item.stock_movements.count(), 1)

    def test_customer_cannot_access_the_board_or_change_marks(self):
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(self.board).status_code, 403)
        route = reverse("factory:product_stock_alert", args=[self.sku_by_stock[100].pk])
        self.assertEqual(self.client.post(route, {"mode": "ignore"}).status_code, 403)
