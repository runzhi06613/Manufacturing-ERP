"""Administrator-confirmed statements, one recipient and one SMTP attempt per ticket."""
from datetime import date
from hashlib import sha256
import json
from smtplib import SMTPRecipientsRefused, SMTPResponseException
from uuid import uuid4

from django import forms
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage, get_connection
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.views.decorators.debug import sensitive_post_parameters
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from .access import admin_required
from .customer_statements import _balance_rows, _export
from .factory import _customer_accounts
from .finance_reporting import statement_currency
from .templatetags.money import money
from .models import Currency, Order, StatementDispatch
from .settlements import with_shipped_at
from .report_dates import BEIJING, ReportDateRangeForm

SALT = "store.statement_mail.v1"


def _accounts():
    return _customer_accounts().filter(is_active=True).select_related("customerordering", "customerbillingprofile")


class CustomerSelection(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        return f"{obj.username} · {obj.first_name or _('未填写')} · {obj.email or _('未设置邮箱')}"


class RecipientsForm(ReportDateRangeForm):
    billing_group = forms.ChoiceField(label=gettext_lazy("账单客户组"), required=False)
    customers = CustomerSelection(label=gettext_lazy("客户账号"), queryset=None, required=False,
                                  widget=forms.CheckboxSelectMultiple)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("start_date", "end_date"):
            self.fields[name].required = True
        self.fields["customers"].queryset = _accounts()
        groups = (_accounts().exclude(customerordering__billing_group="").filter(customerordering__isnull=False)
                  .order_by("customerordering__billing_group").values_list("customerordering__billing_group", flat=True)
                  .distinct())
        self.fields["billing_group"].choices = [("", _("不选客户组")), *((g, g) for g in groups)]

    def clean(self):
        data = super().clean()
        data["currency"] = statement_currency(self.data)
        if not self.errors and not (data["billing_group"] or data["customers"]):
            raise ValidationError(_("请选择客户组或勾选客户。"))
        return data

    def recipients(self):
        selected = Q(pk__in=self.cleaned_data["customers"].values("pk"))
        if group := self.cleaned_data["billing_group"]:
            selected |= Q(customerordering__billing_group=group)
        return _accounts().filter(selected)


def _smtp():
    options = dict(settings.ERP_STATEMENT_SMTP)
    sender = options.pop("sender")
    try:
        validate_email(sender)
        options["port"] = int(options["port"] or (465 if options["use_ssl"] else 587))
    except (TypeError, ValueError, ValidationError):
        return None
    if not all(options[x] for x in ("host", "username", "password")) or not 0 < options["port"] <= 65535:
        return None
    options.update(use_tls=not options["use_ssl"], timeout=8)
    return sender, options


def _personal(request):
    # A dedicated application password is only used for this HTTPS request.
    if not request.is_secure():
        return None
    sender = request.POST.get("sender", "").strip()
    try:
        validate_email(sender)
    except ValidationError:
        return None
    host = {"gmail.com": "smtp.gmail.com", "qq.com": "smtp.qq.com"}.get(sender.rpartition("@")[2].lower())
    key = request.POST.get("app_password", "").strip().replace(" ", "")
    if not host or not key or len(key) > 128 or not key.isascii() or not key.isprintable():
        return None
    return sender, dict(host=host, username=sender, password=key, port=465, use_ssl=True, use_tls=False, timeout=8)


def _snapshot(statement):
    account = statement["customer"]
    address = statement["billing_address"]
    group = getattr(account, "customerordering", None)
    # Exclude account objects; include every displayed or mailed mutable value.
    content = {key: value for key, value in statement.items() if key not in ("customer", "billing_address")}
    ids = {row["pk"] for row in statement["rows"]}
    if ids:
        content["versions"] = list(Order.objects.filter(customer=account, pk__in=ids)
                                   .order_by("pk").values_list("pk", "status", "warehouse_revision", "total",
                                                               "tax_amount", "discount_amount", "closed_at"))
    content.update(name=account.first_name, login=account.username, email=account.email,
                   address=address.address if address else "", group=group.billing_group if group else "",
                   sender=settings.ERP_STATEMENT_SMTP["sender"])
    return sha256(json.dumps(content, cls=DjangoJSONEncoder, sort_keys=True).encode()).hexdigest()


def _ticket(actor, account, statement):
    try:
        validate_email(account.email)
    except ValidationError:
        return "", _("请先设置有效的账单邮箱。")
    if not statement["rows"] and not statement["opening"]:
        return "", _("无账目及欠款，已跳过。")
    payload = {"actor": actor.pk, "customer": account.pk, "currency": statement["currency"],
               "start": statement["month"].isoformat(), "end": statement["through"].isoformat(),
               "digest": _snapshot(statement), "token": str(uuid4())}
    return signing.dumps(payload, salt=SALT), ""


@admin_required
@never_cache
@require_http_methods(["GET", "POST"])
def statements(request):
    today = timezone.localdate(timezone=BEIJING)
    form = RecipientsForm(
        request.POST if request.method == "POST" else None,
        initial={"start_date": today.replace(day=1), "end_date": today},
    )
    previews = []
    if form.is_valid():
        data = form.cleaned_data
        for customer in form.recipients():
            statement = _balance_rows(customer, data["currency"], data["start_date"], through=data["end_date"])
            ticket, issue = _ticket(request.user, customer, statement)
            choices = {row["pk"]: row["number"] for row in statement["rows"]}
            previews.append({"statement": statement, "ticket": ticket, "issue": issue, "orders": choices})
    recent = StatementDispatch.objects.select_related("customer", "actor").order_by("-created_at")[:30]
    smtp = _smtp()
    return render(request, "factory/statement_mail.html", {
        "form": form, "previews": previews, "send_count": sum(bool(x["ticket"]) for x in previews),
        "sender": smtp[0] if smtp else "", "recent": recent, "personal": not smtp and request.is_secure(),
    })


def _message(statement, sender, options, orders=(), pdf_only=False):
    period = f"{statement['month']:%Y-%m-%d} – {statement['through']:%Y-%m-%d}"
    customer = statement["customer"]
    subject = (_("订单账单") if pdf_only else _("客户对账单")) + " · " + period
    body = f"{customer.first_name or customer.username} ({customer.username})\n{subject}\n"
    if not pdf_only:
        body += (f"{_('期末欠款')}  {money(statement['closing'], statement['currency'])}\n"
                 f"{_('详细账目见随信附上的 Excel 对账单。')}")
    if orders:
        body += "\n" + _("随附订单账单") + " " + ", ".join(o.number for o in orders)
    connection = get_connection("django.core.mail.backends.smtp.EmailBackend", **options) if options else None
    message = EmailMessage(subject, body, sender, [customer.email], connection=connection)
    if not pdf_only:
        response = _export(statement)
        try:
            message.attach(f"statement-{period.replace(' – ', '_')}-{statement['currency']}.xlsx",
                           b"".join(response.streaming_content), response["Content-Type"])
        finally:
            response.close()
    if orders:
        from .mail_invoice_pdf import invoice_pdf
        total = 0
        for order in orders:
            pdf = invoice_pdf(order)
            total += len(pdf)
            if total > 12 * 1024 * 1024:
                raise ValueError("Attachments too large")
            message.attach(f"{order.number}.pdf", pdf, "application/pdf")
    return message


def _result(text, status=200):
    return JsonResponse({"message": str(text)}, status=status)


@admin_required
@never_cache
@require_POST
@sensitive_post_parameters("app_password")
def send(request):
    draft = request.POST.get("draft") == "1"
    smtp = _smtp()
    if not draft and not smtp:
        smtp = _personal(request)
        if not smtp:
            return _result(_("请配置发件邮箱，或下载邮件草稿。"), 503)
    expired = _("预览已失效，请刷新并重新核对。")
    try:
        payload = signing.loads(request.POST.get("ticket", ""), salt=SALT, max_age=900)
    except signing.BadSignature:
        return _result(expired, 409)
    if payload.get("currency") != Currency.USD:
        return _result(expired, 409)
    if payload["actor"] != request.user.pk or request.POST.get("confirm") != "1":
        return _result(expired, 403)
    start, end = date.fromisoformat(payload["start"]), date.fromisoformat(payload["end"])
    selected = set(request.POST.getlist("invoice"))
    pdf_only = request.POST.get("pdf_only") == "1"
    if len(selected) > 10 or (pdf_only and not selected):
        return _result(_("每封最多勾选 10 笔订单，只发 PDF 时至少勾选一笔。"), 400)
    orders = []
    with transaction.atomic():
        account = _accounts().select_for_update(of=("self",)).filter(pk=payload["customer"]).first()
        if not account:
            return _result(expired, 409)
        if selected:
            if any(not v.isascii() or not v.isdigit() or len(v) > 18 for v in selected):
                return _result(expired, 409)
            orders = list(with_shipped_at(Order.objects.select_for_update(of=("self",)).filter(
                customer=account, currency=payload["currency"], pk__in=selected,
                status__in=(Order.Status.TRANSIT, Order.Status.CLOSED)
            )).order_by("pk").select_related("delivery_receipt").prefetch_related("lines"))
            if len(orders) != len(selected):
                return _result(expired, 409)
            # Use the same preloaded billing profile as the signed statement for every PDF.
            for order in orders:
                order.customer = account
        statement = _balance_rows(account, payload["currency"], start, through=end)
        if not selected <= {str(row["pk"]) for row in statement["rows"]} or payload["digest"] != _snapshot(statement):
            return _result(expired, 409)
        if not draft:
            delivery, created = StatementDispatch.objects.get_or_create(token=payload["token"], defaults={
                "actor": request.user, "customer": account, "recipient": account.email, "start_date": start,
                "end_date": end, "currency": payload["currency"],
            })
            if not created:
                return _result(_("本次发送已处理，请查看发送记录。"), 409)
    # Rendering PDF can take time. Recheck the account and invoice after rendering,
    # without holding order or inventory locks across a file export or SMTP connection.
    try:
        source = smtp if not draft else (smtp[0] if smtp else "", None)
        message = _message(statement, *source, orders, pdf_only)
        current = _accounts().filter(pk=account.pk).first()
        fresh = current and payload["digest"] == _snapshot(_balance_rows(
            current, payload["currency"], start, through=end))
    except Exception:
        if not draft:
            delivery.status = "failed"
            delivery.save(update_fields=["status"])
        return _result(_("生成附件失败，请减少订单或检查服务器字体。"), 422)
    if not fresh:
        if not draft:
            delivery.status = "failed"
            delivery.save(update_fields=["status"])
        return _result(expired, 409)
    if draft:
        message.extra_headers["X-Unsent"] = "1"
        mime = message.message()
        if not smtp:
            del mime["From"]
        response = HttpResponse(mime.as_bytes(linesep="\r\n"), content_type="message/rfc822")
        response["Content-Disposition"] = f'attachment; filename="statement-{account.pk}-{end}.eml"'
        return response
    try:
        delivery.status = "accepted" if message.send() == 1 else "failed"
    except (SMTPRecipientsRefused, SMTPResponseException):
        delivery.status = "failed"
    except Exception:
        # A disconnect after DATA may have occurred after acceptance. No automatic retry.
        delivery.status = "unknown"
    delivery.save(update_fields=["status"])
    if delivery.status == "accepted":
        return _result(_("发件服务器已接受，实际送达待确认。"))
    if delivery.status == "unknown":
        return _result(_("发送结果未知，请先核对发件记录。"), 502)
    return _result(_("发送失败，请检查发件配置和客户邮箱。"), 502)
