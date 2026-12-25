from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import BytesIO
from shutil import which
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from openpyxl import Workbook, load_workbook
from PIL import Image, ImageDraw, ImageFont, PngImagePlugin

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import MAX_QUANTITY, Product, ProductGroup, ReceiptDraft, StockMovement
from store.receipt_extraction import extract_receipt_rows
from store.services import confirm_receipt_draft


def receipt_xlsx(*rows):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return SimpleUploadedFile("delivery.xlsx", output.getvalue())


class ReceiptDraftTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        warehouse_group = Group.objects.create(name=WAREHOUSE_GROUP)
        users = get_user_model().objects
        cls.worker = users.create_user("receipt-warehouse")
        cls.other_worker = users.create_user("receipt-other-warehouse")
        warehouse_group.user_set.add(cls.worker, cls.other_worker)
        cls.customer = users.create_user("receipt-customer")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        group = ProductGroup.objects.create(name="椒盐饼", option_names=["口味"])
        cls.first = Product.objects.create(
            group=group, name=group.name, sku="BOX-001", asin="REC0000001", price=1, stock=11,
            option_values=["原味"],
        )
        cls.second = Product.objects.create(
            group=group, name=group.name, sku="PCS-002", asin="REC0000002", price=1, stock=10,
            option_values=["椒盐"],
        )

    def setUp(self):
        self.client.force_login(self.worker)
        self.board = reverse("factory:receipt_drafts")

    def make_draft(self, **post):
        response = self.client.post(self.board, post)
        draft = ReceiptDraft.objects.get(actor=self.worker)
        url = reverse("factory:receipt_draft", args=[draft.pk])
        self.assertRedirects(response, url)
        return draft, url

    def review_payload(self, first="BOX-001", second="PCS-002"):
        return {
            "rows-TOTAL_FORMS": "2", "rows-INITIAL_FORMS": "2",
            "rows-0-sku": first, "rows-0-quantity": "24", "rows-0-lot": "A123", "rows-0-expires_on": "2027-06-30",
            "rows-1-sku": second, "rows-1-quantity": "7",
        }

    def test_draft_does_not_change_stock_and_confirm_is_idempotent(self):
        self.assertContains(self.client.get(reverse("factory:dashboard")), "AI 入库草稿")
        draft, url = self.make_draft(document="原味 SKU BOX-001 2 箱，批号 A123，有效期 2027-06-30\n椒盐 SKU PCS-002 7 件")
        self.assertFalse(StockMovement.objects.exists())
        first, second = self.client.get(url).context["formset"].forms
        self.assertIsNone(first.initial["quantity"])
        self.assertEqual(first.initial["lot"], "A123")
        self.assertEqual(second.initial["quantity"], 7)
        for _ in range(2):
            self.assertRedirects(self.client.post(url, self.review_payload()), url)
        draft.refresh_from_db()
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertIsNotNone(draft.confirmed_at)
        self.assertEqual((self.first.stock, self.second.stock), (35, 17))
        self.assertEqual(StockMovement.objects.filter(kind=StockMovement.Kind.RECEIPT).count(), 2)
        line = draft.lines.get(sku=self.first.sku)
        self.assertEqual(line.expires_on.isoformat(), "2027-06-30")
        self.assertIn("A123", line.movement.note)

    def test_incorrect_or_overflowing_row_does_not_post_any_receipt(self):
        _draft, url = self.make_draft(document="SKU BOX-001 2 箱\nSKU PCS-002 7 件")
        self.assertContains(self.client.post(url, self.review_payload(second="UNKNOWN")), "未找到该 SKU")
        Product.objects.filter(pk=self.second.pk).update(stock=MAX_QUANTITY)
        self.assertContains(self.client.post(url, self.review_payload()), "请填写有效的数量")
        self.first.refresh_from_db()
        self.assertEqual(self.first.stock, 11)
        self.assertFalse(StockMovement.objects.exists())
        Product.objects.filter(pk=self.second.pk).update(stock=10)
        self.assertRedirects(self.client.post(url, self.review_payload()), url)

    def test_existing_draft_cannot_confirm_another_workers_already_received_note(self):
        draft, url = self.make_draft(document="SKU BOX-001 24 件\nSKU PCS-002 7 件")
        other = Client()
        other.force_login(self.other_worker)
        copy_source = "sku  box-001 24 件\nSKU PCS-002 7 件"
        second = other.post(self.board, {"document": copy_source})
        self.assertEqual(second.status_code, 302)
        self.assertRedirects(self.client.post(url, self.review_payload()), url)
        self.assertContains(other.post(second.url, self.review_payload()), "已经确认入库")
        self.assertContains(other.post(self.board, {"document": copy_source}), "已经确认入库")
        self.assertEqual(ReceiptDraft.objects.count(), 2)
        self.assertEqual(StockMovement.objects.count(), draft.lines.count())

    def test_receipt_number_matches_across_sources_and_allows_distinct_deliveries(self):
        source = "SKU BOX-001 24 件\nSKU PCS-002 7 件"
        _draft, url = self.make_draft(document=source, receipt_reference="DN-001")
        self.assertRedirects(self.client.post(url, self.review_payload()), url)
        receipt_sheet = SimpleUploadedFile("delivery.csv", "SKU,实际入库数量\nBOX-001,24".encode())
        self.assertContains(
            self.client.post(self.board, {"receipt_sheet": receipt_sheet, "receipt_reference": "dn-001"}),
            "已经确认入库",
        )
        another = self.client.post(self.board, {"document": source, "receipt_reference": "DN-002"})
        self.assertEqual(another.status_code, 302)
        self.assertRedirects(self.client.post(another.url, self.review_payload()), another.url)
        self.assertEqual(StockMovement.objects.count(), 4)

    def test_excel_csv_import_checks_and_deduplicates_same_rows_in_different_order(self):
        receipt_sheet = receipt_xlsx(
            ("SKU", "实际入库数量", "批号", "有效期"),
            ("BOX-001", 24, "A123", date(2027, 6, 30)),
            ("pcs-002", 7),
        )
        draft, url = self.make_draft(receipt_sheet=receipt_sheet)
        self.assertFalse(StockMovement.objects.exists())
        first, second = self.client.get(url).context["formset"].forms
        self.assertEqual((first.initial["quantity"], first.initial["lot"], first.initial["expires_on"]),
                         (24, "A123", "2027-06-30"))
        self.assertEqual((second.initial["sku"], second.initial["quantity"]), ("PCS-002", 7))
        self.assertRedirects(self.client.post(url, self.review_payload()), url)
        another = SimpleUploadedFile(
            "delivery.csv", "SKU,入庫數量,批號,有效期\nPCS-002,7\nBOX-001,24,A123,2027-06-30".encode("utf-8-sig"),
        )
        self.assertContains(self.client.post(self.board, {"receipt_sheet": another}), "已经确认入库")
        self.assertEqual(ReceiptDraft.objects.count(), 1)
        self.assertEqual(draft.lines.count(), 2)

    def test_rejects_malformed_spreadsheets_and_order_exports(self):
        cases = (
            (SimpleUploadedFile("report.csv", "订单号,SKU,数量\nSO-01,BOX-001,24".encode()), "第一行必须包含"),
            (SimpleUploadedFile("broken.xlsx", b"not a workbook"), "无法读取入库表格"),
            (receipt_xlsx(("SKU", "入库数量"), ("BOX-001", "=1+2")), "第 2 行含有公式"),
            (receipt_xlsx(("SKU", "入库数量"), ("MISSING", 1)), "第 2 行未找到 SKU"),
            (receipt_xlsx(("SKU", "入库数量", "有效期"), ("BOX-001", 1, "2027-02-29")), "第 2 行的有效期无效"),
            (receipt_xlsx(("SKU", "入库数量"), ("BOX-001", 1.5)), "第 2 行的实际入库数量必须是正整数"),
            (receipt_xlsx(("SKU", "入库数量"), *(("BOX-001", 1) for _ in range(41))), "一份入库表格最多 40 行"),
        )
        for upload, message in cases:
            with self.subTest(message=message):
                self.assertContains(self.client.post(self.board, {"receipt_sheet": upload}), message)
        self.assertFalse(ReceiptDraft.objects.exists())
        self.assertFalse(StockMovement.objects.exists())

    def test_downloads_receiving_templates(self):
        response = self.client.get(self.board, {"template": "xlsx"})
        with BytesIO(b"".join(response.streaming_content)) as output:
            workbook = load_workbook(output)
            self.assertEqual(list(workbook.active.values), [("SKU", "实际入库数量", "批号", "有效期")])
            workbook.close()
        response = self.client.get(self.board, {"template": "csv"})
        self.assertEqual(b"".join(response.streaming_content).decode("utf-8-sig").strip(), "SKU,实际入库数量,批号,有效期")

    def test_only_draft_owner_can_open_unconfirmed_receipt(self):
        _draft, url = self.make_draft(document="SKU BOX-001 2 箱")
        other = Client()
        other.force_login(self.other_worker)
        self.assertEqual(other.get(url).status_code, 404)
        self.assertEqual(other.post(url, self.review_payload()).status_code, 404)
        other.force_login(self.customer)
        self.assertEqual(other.get(self.board).status_code, 403)

    def test_unreadable_quantity_retains_the_item_for_manual_review(self):
        draft, url = self.make_draft(document="原味 SKU BOX-0012 箱，批号 A123，有效期 2027-06-30\n椒盐 SKU PCS-002 7 件")
        self.assertEqual(len(draft.suggestions), 2)
        first = self.client.get(url).context["formset"].forms[0]
        self.assertEqual(first.initial["sku"], "")
        self.assertIsNone(first.initial["quantity"])
        self.assertEqual(first.initial["lot"], "A123")

    @skipUnless(which("tesseract"), "OCR runtime is installed in the deployment image.")
    def test_photo_up_to_ten_mb_populates_review_without_writing_stock(self):
        image = Image.new("RGB", (920, 240), "white")
        ImageDraw.Draw(image).multiline_text(
            (25, 25), "SKU PCS-002   7 pcs\nLOT A123\nEXP 2027-12-31",
            fill="black", font=ImageFont.load_default(size=52), spacing=12,
        )
        output = BytesIO()
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("Fixture", "x" * (9 * 1024 * 1024))
        image.save(output, format="PNG", pnginfo=metadata)
        self.assertGreater(output.tell(), 9 * 1024 * 1024)
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            draft, url = self.make_draft(photo=SimpleUploadedFile("delivery.png", output.getvalue(), content_type="image/png"))
            self.assertIn("PCS-002", draft.source_text)
            detail = self.client.get(url)
            self.assertContains(detail, "data-saved-receipt-photo")
            line = detail.context["formset"].forms[0].initial
            self.assertEqual((line["quantity"], line["lot"], line["expires_on"]), (7, "A123", "2027-12-31"))
            preview = self.client.get(url, {"photo": "1"})
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview["Content-Type"], "image/webp")
            with Image.open(BytesIO(b"".join(preview.streaming_content))) as saved:
                self.assertEqual(saved.size, image.size)
            self.assertFalse(StockMovement.objects.exists())
            self.client.force_login(self.other_worker)
            self.assertEqual(self.client.get(url, {"photo": "1"}).status_code, 404)

    def test_unlisted_catalog_match_and_unmatched_asin_inventory_badge(self):
        Product.objects.filter(pk=self.first.pk).update(is_listed=False)
        draft, url = self.make_draft(
            document="ASIN REC0000001 7 pcs\nASIN NEW0000001 9 pcs", receipt_reference="DN-UNLINKED",
        )
        review = self.client.get(url)
        self.assertContains(review, "已建档，未上架")
        self.assertContains(review, "待关联商品")
        first, second = review.context["formset"].forms
        self.assertEqual(first.initial["sku"], self.first.sku)
        self.assertEqual(second.initial["sku"], "")

        inventory_url = reverse("factory:products")
        inventory = self.client.get(inventory_url)
        self.assertContains(inventory, "data-receipt-pending-count")
        self.assertContains(inventory, "data-receipt-link-issue", count=1)
        self.assertContains(inventory, "NEW0000001")
        self.assertContains(inventory, url + "#rows-1")
        self.assertFalse(StockMovement.objects.exists())

        self.client.force_login(self.other_worker)
        self.assertNotContains(self.client.get(inventory_url), "data-receipt-pending-count")
        self.client.force_login(self.worker)
        Product.objects.create(group=self.first.group, name="新商品", sku="NEW-001", asin="NEW0000001", price=1)
        self.assertNotContains(self.client.get(inventory_url), "data-receipt-pending-count")
        self.assertFalse(ReceiptDraft.objects.get(pk=draft.pk).confirmed_at)
        self.assertFalse(StockMovement.objects.exists())

    def test_expiry_applies_only_to_the_adjacent_item(self):
        rows, _ = extract_receipt_rows(
            "SKU BOX-001 24 pcs EXP 2027-10-01\nEXP 2028-06-30\nSKU PCS-002 7 pcs\n"
            "TOTAL 31 pcs\nEXP 2029-12-31", cloud=False,
        )
        self.assertEqual([row["expires_on"] for row in rows], ["2027-10-01", ""])

    def test_photo_over_ten_mb_is_rejected(self):
        photo = SimpleUploadedFile("too-large.png", b"x" * (10 * 1024 * 1024 + 1), content_type="image/png")
        response = self.client.post(self.board, {"photo": photo})
        self.assertContains(response, "图片不能超过 10 MB。")
        self.assertFalse(ReceiptDraft.objects.exists())

    @patch("store.receipt_extraction.is_configured", return_value=True)
    @patch("store.receipt_extraction._completion")
    def test_ai_code_not_in_document_does_not_select_inventory(self, completion, _configured):
        completion.return_value = {"content": '{"rows":[{"name":"椒盐饼","sku":"PCS-002","quantity":7,"unit":"件"}]}'}
        _draft, url = self.make_draft(document="椒盐饼 7 件")
        form = self.client.get(url).context["formset"].forms[0]
        self.assertEqual(form.initial["sku"], "")
        self.assertIsNone(form.initial["quantity"])


class ReceiptDraftConcurrencyTests(TransactionTestCase):
    @skipUnless(connection.vendor == "postgresql", "The deployment uses PostgreSQL row locks.")
    def test_concurrent_confirmation_posts_one_stock_movement(self):
        warehouse = Group.objects.create(name=WAREHOUSE_GROUP)
        users = [get_user_model().objects.create_user(f"receiving-{number}") for number in range(2)]
        warehouse.user_set.add(*users)
        group = ProductGroup.objects.create(name="试收", option_names=[])
        product = Product.objects.create(group=group, name=group.name, sku="RACE-1", asin="RACE000001", price=1, stock=3)
        drafts = [ReceiptDraft.objects.create(actor=actor, source_text="SKU RACE-1 12 pcs") for actor in users]
        barrier = Barrier(len(drafts), timeout=10)

        def post(draft):
            try:
                barrier.wait()
                confirm_receipt_draft(draft.actor, draft.pk, [
                    {"sku": product.sku, "quantity": 12, "lot": "", "expires_on": None},
                ])
                return "confirmed"
            except ValidationError as error:
                return error.messages[0]
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(drafts)) as executor:
            outcomes = list(executor.map(post, drafts))
        self.assertCountEqual(outcomes, ["confirmed", "这张送货单已经确认入库，请勿重复入库。"])
        product.refresh_from_db()
        self.assertEqual(product.stock, 15)
        self.assertEqual(StockMovement.objects.count(), 1)
