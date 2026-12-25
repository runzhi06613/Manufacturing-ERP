import subprocess
from uuid import uuid4

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import Http404
from django.forms import formset_factory
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import factory_required, is_admin
from .ai_usage import UsageLimit, track_usage
from .images import IMAGE_ACCEPT, clean_uploaded_image
from .models import MAX_QUANTITY, Product, ReceiptDraft
from .receipt_catalog import match_receipt_products, visible_receipt_drafts
from .receipt_extraction import MAX_RECEIPT_LINES, MAX_SOURCE_CHARS, STOCK_COUNT_UNITS, extract_receipt_rows, read_receipt_photo
from .receipt_identity import receipt_key
from .receipt_spreadsheets import read_receipt_sheet, receipt_download, template_download
from .services import confirm_receipt_draft
from .views import _render_image


class ReceiptDraftSourceForm(forms.Form):
    document = forms.CharField(
        label=_("送货单文字"), required=False, max_length=MAX_SOURCE_CHARS,
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": _("例如 SKU ABC-001 2 箱，批号 A123，有效期 2027-06-30")}),
    )
    photo = forms.FileField(
        label=_("送货单照片"), required=False, help_text=_("JPG、PNG 或 WebP，最大 10 MB。"),
        widget=forms.FileInput(attrs={"accept": IMAGE_ACCEPT}),
    )
    receipt_sheet = forms.FileField(
        label=_("送货单表格"), required=False, help_text=_("Excel（.xlsx）或 CSV，最大 5 MB，每份最多 40 行。"),
        widget=forms.FileInput(attrs={"accept": ".xlsx,.csv"}),
    )
    receipt_reference = forms.CharField(
        label=_("送货单号（选填）"), required=False, max_length=120,
        help_text=_("有送货单号时请填写，换一张照片或换成表格时也能识别同一张送货单。"),
    )

    use_cloud_ai = forms.BooleanField(label=_("同意将送货单文字提交给 AI 整理"), required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not settings.ERP_AI_ENABLED or not settings.ERP_RECEIPT_CLOUD_AI or not settings.DEEPSEEK_API_KEY:
            self.fields.pop("use_cloud_ai")

    def clean_photo(self):
        return clean_uploaded_image(self.cleaned_data["photo"], max_mb=10)

    def clean(self):
        data = super().clean()
        if not self.errors and sum(bool(data[field]) for field in ("document", "photo", "receipt_sheet")) != 1:
            raise ValidationError(_("请选择一种来源：粘贴送货单文字、上传照片或上传表格。"))
        return data


class ReceiptDraftLineForm(forms.Form):
    sku = forms.CharField(label="SKU", max_length=64, widget=forms.TextInput(attrs={
        "list": "receipt-skus", "autocomplete": "off", "spellcheck": "false",
    }))
    quantity = forms.IntegerField(
        label=_("实际入库数量"), min_value=1, max_value=MAX_QUANTITY,
        widget=forms.TextInput(attrs={"inputmode": "numeric", "pattern": "[0-9]+", "autocomplete": "off"}),
    )
    lot = forms.CharField(label=_("批号"), max_length=64, required=False)
    expires_on = forms.DateField(
        label=_("有效期"), required=False, input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean_sku(self):
        return self.cleaned_data["sku"].upper()


ReceiptLinesFormSet = formset_factory(
    ReceiptDraftLineForm, extra=0, min_num=1, max_num=MAX_RECEIPT_LINES, absolute_max=MAX_RECEIPT_LINES,
    validate_min=True, validate_max=True, can_delete=True,
)


def _initial_rows(suggestions):
    initial = []
    for row, product in zip(suggestions, match_receipt_products(suggestions), strict=True):
        unit = row["unit"].casefold()
        quantity = row["quantity"] if product and unit in STOCK_COUNT_UNITS else None
        case_size = product.units_per_case if product and unit in {"箱", "case", "cases", "carton", "cartons"} else None
        if case_size and row["quantity"] and case_size * row["quantity"] <= MAX_QUANTITY:
            quantity = case_size * row["quantity"]
        initial.append({
            "sku": product.sku if product else "",
            "matched_product": product,
            "quantity": quantity,
            "case_size": case_size if quantity else None,
            "check_units": bool(unit and unit not in STOCK_COUNT_UNITS),
            "lot": row["lot"], "expires_on": row["expires_on"] or None,
        })
    return initial or [{}]


def _create_draft(actor, source, reference, suggestions, photo):
    draft = ReceiptDraft(actor=actor, source_text=source, receipt_reference=reference, suggestions=suggestions)
    if photo:
        photo.seek(0)
        draft.source_photo.save(f"{uuid4().hex}.webp", photo, save=False)
    try:
        draft.save()
    except Exception:
        if draft.source_photo:
            draft.source_photo.delete(save=False)
        raise
    return draft


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def board(request):
    if request.method == "GET" and request.GET.get("template") in {"xlsx", "csv"}:
        return template_download(request.GET["template"])
    form = ReceiptDraftSourceForm(request.POST, request.FILES) if request.method == "POST" else ReceiptDraftSourceForm()
    if form.is_valid():
        source = form.cleaned_data["document"]
        reference = form.cleaned_data["receipt_reference"]
        sheet = form.cleaned_data["receipt_sheet"]
        rows = []
        used_ai = False
        if photo := form.cleaned_data["photo"]:
            try:
                source = read_receipt_photo(photo)
            except (OSError, subprocess.SubprocessError):
                source = ""
            source = source.replace("\x00", "").strip()
            if not source:
                form.add_error("photo", _("没有读到清晰文字，请重拍送货单或直接粘贴文字。"))
            elif len(source) > MAX_SOURCE_CHARS:
                form.add_error("photo", _("送货单内容过长，请分段粘贴文字生成草稿。"))
        if sheet:
            try:
                source, rows = read_receipt_sheet(sheet)
            except ValidationError as error:
                form.add_error("receipt_sheet", error)
        key = receipt_key(source, reference)
        if not form.errors and key and ReceiptDraft.objects.filter(confirmed_receipt_key=key).exists():
            form.add_error(None, _("这张送货单已经确认入库，请勿重复入库。"))
        if not form.errors and not sheet:
            if form.cleaned_data.get("use_cloud_ai"):
                try:
                    with track_usage(request.user):
                        rows, used_ai = extract_receipt_rows(source)
                except UsageLimit:
                    rows, used_ai = extract_receipt_rows(source, cloud=False)
            else:
                rows, used_ai = extract_receipt_rows(source, cloud=False)
        if not form.errors:
            draft = _create_draft(request.user, source, reference, rows, photo)
            if sheet:
                messages.info(request, _("已读入表格，请核对明细后确认入库。"))
            elif not used_ai:
                messages.info(request, _("已保留送货单文字和基础识别结果，请逐行补全。"))
            if not sheet and len(rows) == MAX_RECEIPT_LINES:
                messages.warning(request, _("一份草稿最多 40 行，请核对送货单是否还有未列出的商品。"))
            return redirect("factory:receipt_draft", pk=draft.pk)
    page = Paginator(visible_receipt_drafts(request.user).select_related("actor"), 24).get_page(request.GET.get("page"))
    return render(request, "factory/receipt_drafts.html", {"receipt_source_form": form, "page": page})


def _export_detail(draft, format_name):
    if draft.confirmed_at:
        rows = [
            (line.sku, line.movement.quantity_delta, line.lot, line.expires_on)
            for line in draft.lines.select_related("movement")
        ]
        state, title = "confirmed", _("已确认收货明细")
    else:
        rows = [
            (row["sku"], row["quantity"], row["lot"], row["expires_on"])
            for row in _initial_rows(draft.suggestions)
            if row
        ]
        state, title = "draft", _("待核对收货草稿")
    return receipt_download(format_name, rows, name=f"receipt-{draft.pk}-{state}", title=title)


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def detail(request, pk):
    draft = get_object_or_404(visible_receipt_drafts(request.user).select_related("actor"), pk=pk)
    if request.method == "GET" and request.GET.get("photo") == "1":
        if not draft.source_photo:
            raise Http404
        return _render_image(draft.source_photo)
    if request.method == "GET" and request.GET.get("export") in {"xlsx", "csv"}:
        return _export_detail(draft, request.GET["export"])
    formset = None
    receipt_error = None
    owned = draft.actor_id == request.user.pk
    if request.method == "POST" and not owned:
        raise PermissionDenied
    if draft.confirmed_at is None and owned:
        data = request.POST if request.method == "POST" else None
        formset = ReceiptLinesFormSet(data, initial=_initial_rows(draft.suggestions), prefix="rows")
        if formset.is_valid():
            rows = [row.cleaned_data for row in formset if row.cleaned_data and not row.cleaned_data.get("DELETE")]
            codes = set(Product.objects.filter(
                sku__in={row["sku"] for row in rows}, group__deleted_at__isnull=True,
            ).values_list("sku", flat=True))
            for row_form in formset:
                row = row_form.cleaned_data
                if row and not row.get("DELETE") and row["sku"] not in codes:
                    row_form.add_error("sku", _("未找到该 SKU，请核对商品档案。"))
            if not any(formset.errors):
                try:
                    confirm_receipt_draft(request.user, draft.pk, rows)
                except ValidationError as error:
                    receipt_error = error.messages[0]
                else:
                    messages.success(request, _("已确认入库并更新实物库存。"))
                    return redirect("factory:receipt_draft", pk=pk)
        for row_form, suggestion in zip(formset, draft.suggestions):
            row_form.suggestion = suggestion
    elif request.method == "POST":
        return redirect("factory:receipt_draft", pk=pk)
    return render(request, "factory/receipt_draft.html", {
        "draft": draft, "formset": formset, "receipt_error": receipt_error, "max_rows": MAX_RECEIPT_LINES,
        "sku_options": Product.objects.filter(group__deleted_at__isnull=True).order_by("sku")[:300] if formset is not None else (),
        "receipt_lines": draft.lines.select_related("movement__product") if draft.confirmed_at else (),
        "can_view_source": draft.actor_id == request.user.pk or is_admin(request.user),
    })
