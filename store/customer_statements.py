from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import customer_required, finance_required
from .models import Order
from .monthly_statements import StatementForm
from .order_exports import usd_column
from .report_dates import BEIJING
from .settlements import with_shipped_at
from .xlsx_exports import xlsx_workbook_download


class CustomerStatementForm(StatementForm):
    def __init__(self, *args, own_account, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["month"].label = _("对账月份")
        if own_account:
            self.fields.pop("customer")
        else:
            owners = Order.objects.filter(status__in=(Order.Status.TRANSIT, Order.Status.CLOSED)).order_by().values("customer_id")
            self.fields["customer"].queryset = get_user_model().objects.filter(pk__in=owners).order_by("username")
            self.fields["customer"].required = True
            self.fields["customer"].empty_label = _("请选择客户")


def _balance_rows(customer, currency, month, *, through=None):
    start = datetime.combine(month, time.min, BEIJING)
    following = through + timedelta(days=1) if through else (month + timedelta(days=32)).replace(day=1)
    end = datetime.combine(following, time.min, BEIJING)
    orders = with_shipped_at(Order.objects.filter(
        customer=customer, currency=currency, status__in=(Order.Status.TRANSIT, Order.Status.CLOSED),
    )).filter(shipped_at__lt=end).order_by()
    opening = Decimal("0.00")
    entries = []
    for pk, shipped_at, paid_at, amount in orders.values_list("pk", "shipped_at", "closed_at", "total").iterator():
        if shipped_at < start:
            opening += amount
        else:
            entries.append((shipped_at, pk, 0, amount))
        if paid_at and paid_at < start:
            opening -= amount
        elif paid_at and paid_at < end:
            entries.append((paid_at, pk, 1, amount))
    rows = []
    sales = payments = Decimal("0.00")
    for moment, pk, is_payment, amount in sorted(entries):
        invoice, payment = (None, amount) if is_payment else (amount, None)
        sales += invoice or Decimal("0.00")
        payments += payment or Decimal("0.00")
        rows.append({
            "day": timezone.localtime(moment, BEIJING).date(), "pk": pk, "number": f"SO-{pk:06d}",
            "payment": payment, "invoice": invoice, "balance": opening + sales - payments,
        })
    return {
        "opening": opening, "sales": sales, "payments": payments, "closing": opening + sales - payments,
        "rows": rows, "month": month, "through": through, "currency": currency, "customer": customer,
        "billing_address": getattr(customer, "customerbillingprofile", None),
        "remit_to": settings.ERP_STATEMENT_REMIT_TO,
    }


def _export(data):
    info_columns = [(_("项目"), 35), (_("内容"), 58)]
    customer = data["customer"]
    ranged = data.get("through")
    period = f"{data['month']:%Y-%m-%d} – {ranged:%Y-%m-%d}" if ranged else data["month"].strftime("%Y-%m")
    summary = [
        ("Bill To / " + str(_("账单客户")), customer.first_name or customer.username),
        ("Customer ID / " + str(_("客户账号")), customer.username),
        (_("账单地址"), data["billing_address"].address if data["billing_address"] else ""),
        ("Remit To / " + str(_("收款方")), data["remit_to"]),
        (_("账单日期范围（北京时间）") if ranged else _("对账月份"), period), (_("币种"), data["currency"]),
        (_("期初欠款"), data["opening"]), (_("本期应收") if ranged else _("本月应收"), data["sales"]),
        (_("本期已收") if ranged else _("本月已收"), data["payments"]), (_("期末欠款"), data["closing"]),
    ]
    columns = [
        ("Date / " + str(_("日期")), 18), ("Order / " + str(_("订单号")), 18), (_("明细"), 20),
        usd_column("Invoice Amount / " + str(_("应收金额")), 40),
        usd_column("Payment / " + str(_("收款金额")), 32),
        usd_column("Running Balance / " + str(_("累计欠款")), 42),
    ]
    activity = ((row["day"], row["number"], _("已确认收款") if row["payment"] is not None else _("订单出货"),
                 row["invoice"], row["payment"], row["balance"]) for row in data["rows"])
    return xlsx_workbook_download(((_("客户对账单"), info_columns, summary), (_("账目明细"), columns, activity)),
                                  filename=f"account-statement-{data['month']:%Y-%m}-{data['currency']}.xlsx")


def _statement_view(request, *, own_account):
    today = timezone.localdate(timezone=BEIJING)
    choices = request.GET.copy()
    choices.setdefault("month", today.strftime("%Y-%m"))
    form = CustomerStatementForm(choices, today=today, own_account=own_account)
    statement = None
    if (own_account or choices.get("customer")) and form.is_valid():
        account = request.user if own_account else form.cleaned_data["customer"]
        statement = _balance_rows(account, form.cleaned_data["currency"], form.cleaned_data["month"])
        if request.GET.get("export") == "xlsx":
            return _export(statement)
    elif not own_account and not choices.get("customer"):
        form = CustomerStatementForm(initial=choices, today=today, own_account=False)
    template = "shop/account_statement.html" if own_account else "finance/account_statement.html"
    return render(request, template, {
        "form": form, "statement": statement, "invoice_route": "shop:invoice" if own_account else "finance:invoice",
    })


@customer_required
@require_GET
@never_cache
def own_statement(request):
    return _statement_view(request, own_account=True)


@finance_required
@require_GET
@never_cache
def finance_statement(request):
    return _statement_view(request, own_account=False)
