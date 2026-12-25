from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.ai_actions import build_preview, execute_existing
from store.models import AuditEvent, FeedbackReply, FeedbackThread, Order, Product, ProductGroup, StockMovement, SupportNotification


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class AssistantActionServicesTests(TestCase):
    local_password = "Breeze-19-Preview-Test"

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser(username="ai-actions-admin")
        cls.warehouse = users.create_user("ai-actions-warehouse")
        cls.finance = users.create_user("ai-actions-finance", password=cls.local_password)
        cls.customer = users.create_user("ai-actions-customer")
        for user, name in ((cls.customer, CUSTOMER_GROUP), (cls.warehouse, WAREHOUSE_GROUP), (cls.finance, FINANCE_GROUP)):
            user.groups.add(Group.objects.create(name=name))
        group = ProductGroup.objects.create(name="牛肉酱")
        cls.product = Product.objects.create(name=group.name, group=group, sku="BEEF-01", price=8,
                                             stock=12, reserved=2, is_listed=True, sold_by_case=True)
        cls.thread = FeedbackThread.objects.create(
            author=cls.customer, origin=FeedbackThread.Origin.CUSTOMER, subject="到货时间", body="几点送达？",
        )
        cls.internal = FeedbackThread.objects.create(
            author=cls.warehouse, origin=FeedbackThread.Origin.FACTORY, subject="工厂内部联系", body="内部",
        )
        cls.order = Order.objects.create(
            customer=cls.customer, status=Order.Status.TRANSIT, total=24, checkout_token=uuid4(),
        )

    def test_stock_preview_is_read_only_uses_exact_sku_and_preserves_reserved_stock(self):
        request = {"sku": "beef-01", "direction": "subtract", "quantity": "3", "note": "破损"}
        preview = build_preview(self.warehouse, "factory", "adjust_stock", request)
        self.assertEqual(preview["args"]["product_id"], self.product.pk)
        self.assertEqual(preview["changes"][0]["before"], "12 箱")
        self.assertEqual(preview["changes"][0]["after"], "9 箱")
        self.assertEqual(preview["changes"][1]["after"], "破损")
        self.assertFalse(StockMovement.objects.exists())
        for invalid in ({"quantity": "0"}, {"quantity": True}, {"sku": "BEEF"}, {"quantity": 11}, {"unit": "件"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                build_preview(self.warehouse, "factory", "adjust_stock", {**request, **invalid})
        token = uuid4()
        execute_existing(self.warehouse, "factory", "adjust_stock", preview["args"], token=token)
        execute_existing(self.warehouse, "factory", "adjust_stock", preview["args"], token=token)
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (9, 2))
        self.assertEqual(StockMovement.objects.get().quantity_delta, -3)

    def test_only_factory_admin_can_prepare_customer_feedback_and_reply_uses_notification(self):
        args = {"thread_id": self.thread.pk, "body": "预计周五送达。"}
        with self.assertRaises(PermissionDenied):
            build_preview(self.warehouse, "factory", "reply_support", args)
        with self.assertRaises(ValidationError):
            build_preview(self.admin, "factory", "reply_support", {**args, "thread_id": self.internal.pk})
        preview = build_preview(self.admin, "factory", "reply_support", args)
        self.assertFalse(FeedbackReply.objects.exists())
        execute_existing(self.admin, "factory", "reply_support", preview["args"], token=uuid4())
        self.assertEqual(FeedbackReply.objects.get().body, args["body"])
        notice = SupportNotification.objects.get()
        self.assertEqual(notice.recipient_id, self.customer.pk)
        self.assertEqual(notice.channel, SupportNotification.Channel.CUSTOMER_SUPPORT)
        self.assertNotEqual(preview["version"], build_preview(self.admin, "factory", "reply_support", args)["version"])

    def test_finance_note_honors_order_scope_and_does_not_change_receivable(self):
        args = {"order_number": self.order.number, "note": "预计下周核对支票。"}
        with self.assertRaises(PermissionDenied):
            build_preview(self.warehouse, "finance", "finance_note", args)
        with self.assertRaises(PermissionDenied):
            build_preview(self.finance, "factory", "adjust_stock", {})
        preview = build_preview(self.finance, "finance", "finance_note", args)
        self.assertEqual(preview["changes"][0]["before"], "")
        self.assertFalse(AuditEvent.objects.exists())
        execute_existing(self.finance, "finance", "finance_note", preview["args"], token=uuid4())
        self.order.refresh_from_db()
        self.assertEqual((self.order.finance_note, self.order.status, self.order.total), (args["note"], Order.Status.TRANSIT, 24))
        self.assertEqual(AuditEvent.objects.get().after, {"finance_note": args["note"]})
        self.assertRedirects(self.client.post(reverse("finance_login"), {
            "username": self.finance.username, "password": self.local_password,
        }), reverse("finance:dashboard"))
        self.assertContains(self.client.get(reverse("finance:order_detail", args=[self.order.pk])), args["note"])
        self.client.force_login(self.customer)
        self.assertNotContains(self.client.get(reverse("shop:order_detail", args=[self.order.pk])), args["note"])
