from io import BytesIO
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from django.utils.html import escape
from PIL import Image

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import FeedbackImage, FeedbackReply, FeedbackThread


def upload_picture():
    with BytesIO() as output:
        Image.new("RGB", (24, 16), "blue").save(output, format="PNG")
        return SimpleUploadedFile("screenshot.png", output.getvalue(), content_type="image/png")


class FeedbackTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("feedback-admin")
        cls.warehouse = users.create_user("feedback-warehouse")
        cls.customer = users.create_user("feedback-customer")
        cls.other_customer = users.create_user("feedback-other")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer, cls.other_customer)

    def setUp(self):
        self.admin_browser = self.browser_for(self.admin)
        self.warehouse_browser = self.browser_for(self.warehouse)
        self.customer_browser = self.browser_for(self.customer)
        self.other_browser = self.browser_for(self.other_customer)

    def browser_for(self, user, *, enforce_csrf_checks=False):
        browser = Client(enforce_csrf_checks=enforce_csrf_checks)
        browser.force_login(user)
        return browser

    def create_thread(self, browser, workspace, subject, body):
        response = browser.post(reverse(f"{workspace}:feedback_new"), {"subject": subject, "body": body})
        thread = FeedbackThread.objects.get(subject=subject)
        self.assertRedirects(response, reverse(f"{workspace}:feedback_detail", args=[thread.pk]))
        return thread

    def test_header_links_open_reception_or_issue_reporting_for_each_role(self):
        mail_link = 'href="mailto:support@example.com'
        for board_name, home, browser in (
            ("factory:feedback_internal", "factory:dashboard", self.warehouse_browser),
            ("shop:feedback", "shop:catalog", self.customer_browser),
        ):
            with self.subTest(board_name=board_name):
                board = reverse(board_name)
                self.assertContains(browser.get(reverse(home)), f'href="{board}"')
                response = browser.get(board)
                self.assertContains(response, mail_link)
                self.assertIn("no-store", response.headers["Cache-Control"])
                workspace = board_name.split(":")[0]
                self.assertContains(browser.get(reverse(f"{workspace}:feedback_new")), mail_link)

        reception = reverse("factory:feedback")
        inbox = self.admin_browser.get(reception)
        self.assertContains(inbox, "客户接待")
        self.assertNotContains(inbox, mail_link)
        self.assertNotContains(inbox, f'href="{reverse("factory:feedback_new")}"')
        self.assertEqual(self.warehouse_browser.get(reception).status_code, 403)

    def test_warehouses_and_customers_submit_and_admin_replies_to_both(self):
        customer_thread = self.create_thread(self.customer_browser, "shop", "客户试用问题", "客户的商品问题")
        warehouse_thread = self.create_thread(self.warehouse_browser, "factory", "仓库试用问题", "仓库的入库问题")
        for thread, workspace, browser, expected_author, expected_origin in (
            (customer_thread, "shop", self.customer_browser, self.customer, FeedbackThread.Origin.CUSTOMER),
            (warehouse_thread, "factory", self.warehouse_browser, self.warehouse, FeedbackThread.Origin.FACTORY),
        ):
            with self.subTest(workspace=workspace):
                self.assertEqual(thread.author, expected_author)
                self.assertEqual(thread.origin, expected_origin)
                admin_url = reverse("factory:feedback_detail", args=[thread.pk])
                owner_url = reverse(f"{workspace}:feedback_detail", args=[thread.pk])
                reception = reverse("factory:feedback")
                internal = reverse("factory:feedback_internal")
                board, other_board = (reception, internal) if workspace == "shop" else (internal, reception)
                self.assertContains(self.admin_browser.get(board), thread.subject)
                self.assertNotContains(self.admin_browser.get(other_board), thread.subject)
                if workspace == "shop":
                    self.assertContains(self.admin_browser.get(reception, {"status": "pending"}), thread.subject)
                self.assertContains(self.admin_browser.get(admin_url), thread.body)
                reply_body = f"管理员答复 {workspace}"
                reply = self.admin_browser.post(admin_url, {"body": reply_body})
                self.assertRedirects(reply, admin_url)
                self.assertTrue(FeedbackReply.objects.filter(thread=thread, author=self.admin, body=reply_body).exists())
                self.assertContains(browser.get(owner_url), reply_body)
                if workspace == "shop":
                    self.assertNotContains(self.admin_browser.get(reception, {"status": "pending"}), thread.subject)
                followup_body = f"发起人补充 {workspace}"
                followup = browser.post(owner_url, {"body": followup_body})
                self.assertRedirects(followup, owner_url)
                self.assertContains(self.admin_browser.get(admin_url), followup_body)
                if workspace == "shop":
                    self.assertContains(self.admin_browser.get(reception, {"status": "pending"}), thread.subject)

    def test_foreign_threads_are_absent_and_unavailable_to_read_or_reply(self):
        customer_thread = self.create_thread(self.customer_browser, "shop", "客户保密主题", "客户保密留言")
        warehouse_thread = self.create_thread(self.warehouse_browser, "factory", "仓库保密主题", "仓库保密留言")
        for browser, workspace, foreign_thread in (
            (self.other_browser, "shop", customer_thread),
            (self.customer_browser, "shop", warehouse_thread),
            (self.warehouse_browser, "factory", customer_thread),
        ):
            with self.subTest(workspace=workspace, thread=foreign_thread.pk):
                board_name = "factory:feedback_internal" if workspace == "factory" else "shop:feedback"
                self.assertNotContains(browser.get(reverse(board_name)), foreign_thread.subject)
                detail = reverse(f"{workspace}:feedback_detail", args=[foreign_thread.pk])
                self.assertEqual(browser.get(detail).status_code, 404)
                self.assertEqual(browser.post(detail, {"body": "越权回复测试"}).status_code, 404)
        self.assertFalse(FeedbackReply.objects.exists())

    def test_feedback_requires_the_matching_workspace_and_csrf(self):
        for workspace, wrong_browser in (("shop", self.warehouse_browser), ("factory", self.customer_browser)):
            board = reverse(f"{workspace}:feedback")
            new = reverse(f"{workspace}:feedback_new")
            with self.subTest(workspace=workspace):
                self.assertEqual(Client().get(board).status_code, 302)
                self.assertEqual(Client().post(new, {"subject": "测试", "body": "文本"}).status_code, 302)
                self.assertEqual(wrong_browser.get(board).status_code, 403)
                self.assertEqual(wrong_browser.post(new, {"subject": "测试", "body": "文本"}).status_code, 403)
        browser = self.browser_for(self.customer, enforce_csrf_checks=True)
        created = browser.post(reverse("shop:feedback_new"), {"subject": "测试", "body": "无表单凭据"})
        self.assertEqual(created.status_code, 403)
        self.assertFalse(FeedbackThread.objects.exists())

    def test_invalid_messages_remain_unsaved_and_user_text_is_escaped(self):
        new = reverse("shop:feedback_new")
        for payload, field in (
            ({"subject": " ", "body": "有效内容"}, "subject"),
            ({"subject": "字" * 121, "body": "有效内容"}, "subject"),
            ({"subject": "有效主题", "body": "字" * 4001}, "body"),
        ):
            response = self.customer_browser.post(new, payload)
            self.assertEqual(response.status_code, 200)
            self.assertIn(field, response.context["form"].errors)
        self.assertFalse(FeedbackThread.objects.exists())

        subject = "<b>格式测试</b>"
        body = "<b>首行&第二行</b>"
        thread = self.create_thread(self.customer_browser, "shop", subject, body)
        detail = reverse("shop:feedback_detail", args=[thread.pk])
        response = self.customer_browser.get(detail)
        self.assertContains(response, escape(subject))
        self.assertContains(response, escape(body))
        self.assertNotContains(response, body)
        response = self.customer_browser.post(detail, {"body": " "})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(FeedbackReply.objects.exists())

    def test_images_are_shared_only_with_the_conversation_and_admin(self):
        with TemporaryDirectory() as media_root, self.settings(MEDIA_ROOT=media_root):
            response = self.customer_browser.post(reverse("shop:feedback_new"), {
                "subject": "图文咨询", "body": "请查看两张照片", "images": [upload_picture(), upload_picture()],
            })
            thread = FeedbackThread.objects.get(subject="图文咨询")
            owner_url = reverse("shop:feedback_detail", args=[thread.pk])
            staff_url = reverse("factory:feedback_detail", args=[thread.pk])
            self.assertRedirects(response, owner_url)
            self.assertContains(self.admin_browser.get(reverse("factory:feedback")), "待客服回复")
            self.assertEqual(thread.images.count(), 2)
            self.assertRedirects(self.admin_browser.post(staff_url, {"images": upload_picture()}), staff_url)
            self.assertEqual(thread.replies.get().body, "")
            attachment = thread.replies.get().images.get()
            owner_image = reverse("shop:feedback_image", args=[attachment.pk])
            staff_image = reverse("factory:feedback_image", args=[attachment.pk])
            self.assertContains(self.customer_browser.get(owner_url), owner_image)
            self.assertContains(self.admin_browser.get(staff_url), staff_image)
            self.assertContains(self.customer_browser.get(reverse("shop:feedback")), "已回复")
            for browser, image_url in ((self.customer_browser, owner_image), (self.admin_browser, staff_image)):
                image = browser.get(image_url)
                self.assertEqual(image.status_code, 200)
                payload = b"".join(image.streaming_content)
                self.assertEqual(image["Content-Type"], "image/webp")
                self.assertIn("no-store", image["Cache-Control"])
                self.assertIn(b"WEBP", payload[:12])
            self.assertEqual(self.other_browser.get(owner_image).status_code, 404)
            self.assertEqual(self.warehouse_browser.get(staff_image).status_code, 404)
            self.assertEqual(Client().get(owner_image).status_code, 302)

    def test_invalid_image_or_too_many_images_reject_the_whole_message(self):
        new = reverse("shop:feedback_new")
        fake = SimpleUploadedFile("fake.png", b"not an image", content_type="image/png")
        with TemporaryDirectory() as media_root, self.settings(MEDIA_ROOT=media_root):
            for uploads in ([upload_picture(), fake], [upload_picture() for _ in range(5)]):
                response = self.customer_browser.post(new, {
                    "subject": "图片校验", "body": "有效文字", "images": uploads,
                })
                self.assertIn("images", response.context["form"].errors)
            self.assertFalse(FeedbackThread.objects.exists())
            self.assertFalse(FeedbackImage.objects.exists())
