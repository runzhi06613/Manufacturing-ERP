from hashlib import sha256
from json import dumps
from uuid import uuid4, uuid5

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, Q, Window
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from .access import factory_required
from .catalog_codes import asin_match
from .factory_forms import MAX_VARIANTS, validate_asin
from .images import clean_uploaded_image
from .models import IncomingStock, MAX_QUANTITY, Product
from .reminder_watch import watched_ids
from .report_dates import BEIJING, US_EASTERN, US_PACIFIC
from .services import receive_incoming_stock
from .views import _render_image


class BeijingDateTimeField(forms.DateTimeField):
    def __init__(self, **kwargs):
        super().__init__(
            widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
            help_text=_("北京时间"),
            **kwargs,
        )

    def clean(self, value):
        with timezone.override(BEIJING):
            return super().clean(value)

    def prepare_value(self, value):
        with timezone.override(BEIJING):
            return super().prepare_value(value)


class IncomingEditForm(forms.ModelForm):
    expected_at = BeijingDateTimeField(label=_("预计到仓时间"))

    class Meta:
        model = IncomingStock
        fields = ("expected_at", "note")


class IncomingProductField(forms.ModelChoiceField):
    def label_from_instance(self, product):
        return " · ".join(value for value in (product.group.name, product.variant_label, product.sku) if value)


class IncomingLineForm(forms.Form):
    sku_mode = forms.ChoiceField(
        label=_("是否新增 SKU"),
        choices=(("existing", _("否，使用已有 SKU")), ("new", _("是，新增 SKU"))),
        required=False, initial="existing",
        widget=forms.HiddenInput(attrs={"data-incoming-sku-mode": ""}),
    )
    product = IncomingProductField(
        label=_("商品规格"), required=False,
        queryset=Product.objects.filter(group__deleted_at__isnull=True, stock_source_id__isnull=True).select_related("group").order_by("group__name", "sku", "pk"),
        widget=forms.Select(attrs={"data-incoming-product": ""}),
    )
    name = forms.CharField(label=_("商品名称"), max_length=160, required=False)
    image = forms.FileField(
        label=_("商品图片"),
        required=False,
        help_text=_("支持 JPG、PNG 或 WebP，文件大小最多 5 MB。"),
        widget=forms.FileInput(attrs={"accept": "image/jpeg,image/png,image/webp"}),
    )
    quantity = forms.IntegerField(label=_("数量"), min_value=1, max_value=MAX_QUANTITY)

    def __init__(self, *args, shared_name="", shared_image=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.shared_name = shared_name
        self.shared_image = shared_image

    def clean_image(self):
        return clean_uploaded_image(self.cleaned_data["image"])

    def clean(self):
        data = super().clean()
        if "product" not in data:
            return data
        product = data["product"]
        if data.get("sku_mode") == "new" and product is None:
            self.add_error("product", _("请先创建并选择新的 SKU。"))
            return data
        if "name" in data:
            data["entered_name"] = data["name"]
            if not data["name"]:
                data["name"] = product.group.name if product else self.shared_name
                if not data["name"]:
                    self.add_error("name", self.fields["name"].error_messages["required"])
        if "image" in data:
            data["entered_image"] = data["image"]
            if not data["image"] and not (product and (product.image or product.group.image)):
                if self.shared_image:
                    data["image"] = self.shared_image
                else:
                    self.add_error("image", self.fields["image"].error_messages["required"])
        return data


class IncomingNewForm(IncomingLineForm):
    token = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    expected_at = BeijingDateTimeField(label=_("预计到仓时间"))
    note = forms.CharField(label=_("备注"), max_length=500, required=False)


IncomingLinesFormSet = forms.formset_factory(
    IncomingLineForm, extra=0, can_delete=True, max_num=MAX_VARIANTS - 1, validate_max=True,
    absolute_max=MAX_VARIANTS - 1,
)


class IncomingReceiveForm(forms.Form):
    asin = forms.CharField(label="ASIN", max_length=10, widget=forms.TextInput(attrs={"spellcheck": "false"}))
    sku = forms.CharField(label="SKU", max_length=64, widget=forms.TextInput(attrs={"spellcheck": "false"}))
    received_at = BeijingDateTimeField(label=_("实际到仓时间"))

    def clean_asin(self):
        value = self.cleaned_data["asin"].upper()
        validate_asin(value)
        return value

    def clean_sku(self):
        return self.cleaned_data["sku"].upper()


def _incoming():
    return IncomingStock.objects.select_related("product__group")


def _due_incoming(rows, now):
    return rows.filter(received_at__isnull=True, expected_at__lte=now)


@factory_required
@require_GET
def incoming_list(request):
    q = request.GET.get("q", "").strip()[:160]
    status = request.GET.get("status", "")
    if status not in (*IncomingStock.Status.values, "due"):
        status = ""
    now = timezone.now()
    rows = _incoming().order_by(F("received_at").desc(nulls_first=True), "expected_at", "-pk")
    if q:
        rows = rows.filter(
            Q(name__icontains=q) | Q(product__group__name__icontains=q) |
            Q(received_sku__icontains=q) | Q(received_asin__icontains=q) |
            Q(product__sku__icontains=q) | asin_match(q, prefix="product__"),
        )
    if status == "due":
        rows = _due_incoming(rows, now)
    elif status:
        rows = rows.filter(received_at__isnull=status == IncomingStock.Status.IN_TRANSIT)
    page = Paginator(rows, 24).get_page(request.GET.get("page"))
    return render(request, "factory/incoming_list.html", {
        "page": page, "q": q, "status": status, "arrival_now": now,
        "statuses": [*IncomingStock.Status.choices, ("due", _("已到预计时间"))],
    })


@factory_required
@require_GET
@never_cache
def incoming_reminders(request):
    now = timezone.now()
    due = list(
        _due_incoming(_incoming(), now)
        .annotate(total_due=Window(Count("pk")))
        .order_by("-expected_at", "-pk")[:12]
    )
    next_at = (
        IncomingStock.objects.filter(received_at__isnull=True, expected_at__gt=now)
        .order_by("expected_at")
        .values_list("expected_at", flat=True)
        .first()
    )
    watched = IncomingStock.objects.filter(pk__in=watched_ids(request.GET.get("watch", ""))).values_list(
        "pk", "expected_at", "received_at",
    )
    return JsonResponse({
        "server_now": now.isoformat(),
        "next_at": next_at.isoformat() if next_at is not None else None,
        "due_count": due[0].total_due if due else 0,
        "due": [{
            "id": item.pk,
            "name": item.display_name,
            "url": reverse("factory:incoming_detail", args=[item.pk]),
            "expected_at": item.expected_at.isoformat(),
        } for item in due],
        "watched": {
            str(pk): {
                "expected_at": expected_at.isoformat(),
                "expected_text": timezone.localtime(expected_at, BEIJING).strftime("%Y-%m-%d %H:%M"),
                "expected_eastern_text": timezone.localtime(expected_at, US_EASTERN).strftime("%Y-%m-%d %H:%M"),
                "expected_pacific_text": timezone.localtime(expected_at, US_PACIFIC).strftime("%Y-%m-%d %H:%M"),
                "received_at": received_at.isoformat() if received_at is not None else None,
            }
            for pk, expected_at, received_at in watched
        },
    })


def _registration_row(line, shared):
    registration = {
        "name": line["name"],
        "quantity": line["quantity"],
        "product_id": line["product"].pk if line["product"] else None,
        "expected_at": shared["expected_at"],
        "note": shared["note"],
    }
    upload = line["image"]
    # The primary row already fingerprints the shared photo.
    entered_image = line["entered_image"]
    image_digest = None
    if entered_image:
        image_digest = sha256(entered_image.read()).hexdigest()
        entered_image.seek(0)
    contents = {
        **registration,
        "name": line["entered_name"],
        "expected_at": registration["expected_at"].isoformat(),
        "image": image_digest,
    }
    return registration, upload, contents


class RegistrationConflict(Exception):
    pass


def _save_registration(user, data, additional_lines=()):
    registrations = [_registration_row(line, data) for line in (data, *additional_lines)]
    contents = [row[2] for row in registrations]
    # Keep the original fingerprint for single-row submissions so existing retries still match.
    payload = contents[0] if len(contents) == 1 else {"lines": contents}
    fingerprint = sha256(dumps(payload, sort_keys=True).encode()).hexdigest()
    token = data["token"]
    saved_images = []
    try:
        with transaction.atomic():
            ids = {row["product_id"] for row in contents if row["product_id"]}
            sources = Product.objects.select_for_update().filter(pk__in=ids).order_by("pk")
            if any(item.stock_source_id for item in sources):
                raise RegistrationConflict
            for index, (registration, upload, _) in enumerate(registrations):
                line_token = uuid5(token, f"incoming-stock-line:{index}") if index else token
                shipment, created = IncomingStock.objects.get_or_create(
                    created_by=user,
                    registration_token=line_token,
                    defaults={**registration, "registration_fingerprint": fingerprint},
                )
                if not created:
                    if index == 0 and shipment.registration_fingerprint == fingerprint:
                        return shipment
                    raise RegistrationConflict
                if index == 0:
                    first_shipment = shipment
                if upload:
                    upload.seek(0)
                    shipment.image.save(upload.name, upload, save=False)
                    saved_images.append(shipment.image)
                    shipment.save(update_fields=("image",))
    except Exception as error:
        for image in saved_images:
            image.delete(save=False)
        if isinstance(error, RegistrationConflict):
            return None
        raise
    return first_shipment


@factory_required
@require_http_methods(["GET", "POST"])
def incoming_new(request):
    submitted = request.method == "POST"
    form = IncomingNewForm(request.POST if submitted else None, request.FILES if submitted else None)
    has_lines = submitted and any(key.startswith("lines-") for key in (*request.POST, *request.FILES))
    valid_primary = form.is_valid()
    primary_data = form.cleaned_data if submitted else {}
    lines = IncomingLinesFormSet(
        request.POST if has_lines else None, request.FILES if has_lines else None, prefix="lines",
        form_kwargs={"shared_name": primary_data.get("entered_name", ""), "shared_image": primary_data.get("image")},
    )
    if (not has_lines or lines.is_valid()) and valid_primary:
        additional_lines = [line.cleaned_data for line in lines if line.cleaned_data and not line.cleaned_data.get("DELETE")]
        if shipment := _save_registration(request.user, form.cleaned_data, additional_lines):
            count = len(additional_lines) + 1
            if count == 1:
                messages.success(request, _("已登记入库在途。"))
                return redirect("factory:incoming_detail", pk=shipment.pk)
            messages.success(request, _("已登记 %(count)d 条在途明细。") % {"count": count})
            return redirect(reverse("factory:incoming_list", query={"status": IncomingStock.Status.IN_TRANSIT}))
        form.add_error(None, _("这次入库登记已提交，请刷新后重试。"))

    product_choices = list(form.fields["product"].choices)
    form.fields["product"].choices = product_choices
    for line in lines:
        line.fields["product"].choices = product_choices
    return render(request, "factory/incoming_form.html", {
        "form": form, "lines": lines, "page_title": _("登记入库在途"), "button_label": _("登记入库在途"),
        "is_registration": True,
    })


@factory_required
@require_GET
def incoming_detail(request, pk):
    item = get_object_or_404(_incoming(), pk=pk)
    return render(request, "factory/incoming_detail.html", {"item": item, "arrival_now": timezone.now()})


@factory_required
@require_GET
def incoming_image(request, pk):
    item = get_object_or_404(IncomingStock.objects.exclude(image=""), pk=pk)
    return _render_image(item.image)


@factory_required
@require_http_methods(["GET", "POST"])
def incoming_edit(request, pk):
    if request.method == "POST":
        with transaction.atomic():
            item = get_object_or_404(IncomingStock.objects.select_for_update(), pk=pk)
            if item.received_at is not None:
                messages.error(request, _("已入库的记录无法修改预计到仓时间。"))
                return redirect("factory:incoming_detail", pk=pk)
            form = IncomingEditForm(request.POST, instance=item)
            if form.is_valid():
                form.save()
                messages.success(request, _("预计到仓时间已更新。"))
                return redirect("factory:incoming_detail", pk=pk)
    else:
        item = get_object_or_404(_incoming(), pk=pk)
        if item.received_at is not None:
            return redirect("factory:incoming_detail", pk=pk)
        form = IncomingEditForm(instance=item)
    return render(request, "factory/incoming_form.html", {
        "item": item, "form": form, "page_title": _("修改预计到仓时间"), "button_label": _("保存"),
    })


@factory_required
@require_http_methods(["GET", "POST"])
def incoming_receive(request, pk):
    item = get_object_or_404(_incoming(), pk=pk)
    if request.method == "GET" and item.received_at is not None:
        return redirect("factory:incoming_detail", pk=pk)
    form = IncomingReceiveForm(
        request.POST if request.method == "POST" else None,
        initial={"asin": item.display_asin},
    )
    if form.is_valid():
        try:
            receive_incoming_stock(request.user, item.pk, **form.cleaned_data)
        except ValidationError as error:
            item.refresh_from_db(fields=("received_at",))
            if item.received_at is not None:
                messages.error(request, error.messages[0])
                return redirect("factory:incoming_detail", pk=pk)
            form.add_error(None, error)
        else:
            messages.success(request, _("已确认入库并更新实物库存。"))
            return redirect("factory:incoming_detail", pk=pk)
    return render(request, "factory/incoming_form.html", {
        "item": item, "form": form, "page_title": _("按 ASIN / SKU 入库"), "button_label": _("确认入库"),
        "confirm_receipt": True,
    })
