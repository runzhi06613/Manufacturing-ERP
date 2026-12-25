from datetime import timedelta

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Count, Sum
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import finance_required
from .customer_identity import CustomerChoice
from .finance_reporting import closed_orders, statement_currency
from .models import Order
from .order_exports import usd_column
from .report_dates import BEIJING, date_window
from .xlsx_exports import xlsx_workbook_download


class StatementForm(forms.Form):
    month = forms.DateField(label=_("结单月份"), input_formats=("%Y-%m",), widget=forms.DateInput(
        format="%Y-%m", attrs={"type": "month", "min": "1900-01"},
    ))
    customer = CustomerChoice(
        label=_("客户"), queryset=get_user_model().objects.none(), required=False, empty_label=_("全部客户"),
    )

    def __init__(self, *args, today, **kwargs):
        super().__init__(*args, **kwargs)
        self.today = today
        self.fields["month"].widget.attrs["max"] = today.strftime("%Y-%m")
        customers = Order.objects.filter(status=Order.Status.CLOSED).order_by().values("customer_id")
        self.fields["customer"].queryset = get_user_model().objects.filter(pk__in=customers).order_by("username")

    def clean(self):
        data = super().clean()
        data["currency"] = statement_currency(self.data)
        return data

    def clean_month(self):
        month = self.cleaned_data["month"]
        if month.year < 1900 or month > self.today:
            raise forms.ValidationError(_("请选择有效的结单月份。"))
        return month


def _export(month, summaries, orders):
    amount_cols = [usd_column(label) for label in (_("商品小计"), _("订单折扣金额"), _("结单总额"), _("实收税金"))]
    summary_columns = [
        (_("客户"), 28), (_("币种"), 10), (_("结单数"), 12), *amount_cols,
    ]
    summary_rows = (
        (row["customer__first_name"] or row["customer__username"], row["currency"], row["orders"],
         row["merchandise"], row["discount"], row["total"], row["tax"])
        for row in summaries
    )
    order_columns = [
        (_("订单号"), 16), (_("客户"), 28), (_("结单时间（北京时间）"), 24), (_("币种"), 10),
        *amount_cols,
    ]
    order_rows = (
        (order.number, order.customer.first_name or order.customer.username,
         timezone.localtime(order.closed_at, BEIJING).replace(tzinfo=None), order.currency,
         order.merchandise_total, order.discount_amount, order.total, order.tax_amount)
        for order in orders.select_related("customer").iterator()
    )
    return xlsx_workbook_download(
        ((_("月结汇总"), summary_columns, summary_rows), (_("结单明细"), order_columns, order_rows)),
        filename=f"monthly-statement-{month:%Y-%m}.xlsx",
    )


@finance_required
@require_GET
@never_cache
def monthly_statements(request):
    today = timezone.localdate(timezone=BEIJING)
    data = request.GET.copy()
    data.setdefault("month", today.strftime("%Y-%m"))
    form = StatementForm(data, today=today)
    summaries = []
    if form.is_valid():
        month = form.cleaned_data["month"]
        last_day = (month + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        orders = closed_orders(*date_window(month, last_day))
        if customer := form.cleaned_data["customer"]:
            orders = orders.filter(customer=customer)
        summaries = list(orders.order_by().values("customer__first_name", "customer__username", "currency").annotate(
            orders=Count("pk"), discount=Sum("discount_amount"), tax=Sum("tax_amount"), total=Sum("total"),
        ).order_by("customer__username", "currency"))
        for row in summaries:
            row["merchandise"] = row["total"] + row["discount"] - row["tax"]
        if request.GET.get("export") == "xlsx":
            return _export(month, summaries, orders)
    return render(request, "finance/monthly_statements.html", {"form": form, "summaries": summaries})
