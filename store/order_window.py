from datetime import time
from zoneinfo import ZoneInfo

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from .access import admin_required
from .audit import record, snapshot
from .models import CustomerOrdering, OrderWindow

ZONES = [
    ("America/Los_Angeles", gettext_lazy("美国太平洋时间（洛杉矶）")),
    ("America/Denver", gettext_lazy("美国山地时间（丹佛）")),
    ("America/Phoenix", gettext_lazy("亚利桑那时间（凤凰城）")),
    ("America/Chicago", gettext_lazy("美国中部时间（芝加哥）")),
    ("America/New_York", gettext_lazy("美国东部时间（纽约）")),
    ("Pacific/Honolulu", gettext_lazy("夏威夷时间")),
    ("Asia/Shanghai", gettext_lazy("北京时间")),
    ("Asia/Tokyo", gettext_lazy("东京时间")),
]
FIELDS = ("enabled", "zone", "opens", "cutoff")


def current_window(customer=None):
    if customer is not None and customer.is_authenticated:
        specific = CustomerOrdering.objects.filter(customer=customer, override=True).first()
        if specific:
            return specific
    return OrderWindow.objects.filter(pk=1).first() or OrderWindow(pk=1, opens=time.min, cutoff=time(17))


def window_status(window, now=None):
    if not window.enabled:
        return True, ""
    clock = timezone.localtime(now or timezone.now(), ZoneInfo(window.zone)).time()
    start, end = window.opens, window.cutoff
    overnight = start > end
    allowed = (clock >= start or clock < end) if overnight else start <= clock < end
    period = _("%(zone)s 每日 %(start)s 至 %(end)s") % {
        "zone": dict(ZONES)[window.zone], "start": start.strftime("%H:%M"),
        "end": (_("次日") if overnight else "") + end.strftime("%H:%M"),
    }
    if allowed:
        return True, _("下单时段 · %(period)s") % {"period": period}
    return False, _("当前暂停接单。下单时段为 %(period)s，购物车已保留。") % {"period": period}


def require_open(customer=None):
    allowed, message = window_status(current_window(customer))
    if not allowed:
        raise ValidationError(message, code="outside_order_window")


def clock_field(label):
    return forms.TimeField(label=label, input_formats=["%H:%M"],
                           widget=forms.TimeInput(format="%H:%M", attrs={"type": "time", "step": 60}))


class WindowForm(forms.Form):
    enabled = forms.BooleanField(label=gettext_lazy("启用下单时段"), required=False)
    zone = forms.ChoiceField(label=gettext_lazy("工厂时区"), choices=ZONES)
    opens = clock_field(gettext_lazy("每日开始时间"))
    cutoff = clock_field(gettext_lazy("每日截止时间"))
    revision = forms.IntegerField(widget=forms.HiddenInput, min_value=0)

    def clean(self):
        values = super().clean()
        if values.get("opens") is not None and values["opens"] == values.get("cutoff"):
            self.add_error("cutoff", _("开始和截止不能相同。全天接单请取消启用。"))
        return values


@admin_required
@never_cache
@require_http_methods(["GET", "POST"])
def configure(request):
    window = current_window()
    form = WindowForm(request.POST if request.method == "POST" else None,
                      initial={key: getattr(window, key) for key in (*FIELDS, "revision")})
    if form.is_valid():
        with transaction.atomic():
            saved, _created = OrderWindow.objects.select_for_update().get_or_create(
                pk=1, defaults={"opens": time.min, "cutoff": time(17)})
            if saved.revision != form.cleaned_data["revision"]:
                form.add_error(None, _("设置已被其他管理员修改，请重新打开后核对。"))
            else:
                before = snapshot(saved, FIELDS)
                for key in FIELDS:
                    setattr(saved, key, form.cleaned_data[key])
                saved.revision += 1
                saved.save()
                record(request.user, "update", saved, before, snapshot(saved, FIELDS))
                messages.success(request, _("下单时段已保存。"))
                return redirect("factory:order_window")
    return render(request, "factory/order_window.html", {
        "form": form, "status": window_status(window)[1],
    }, status=409 if form.non_field_errors() else 400 if form.errors else 200)


class AccountWindowForm(forms.Form):
    email = forms.EmailField(label=gettext_lazy("账单邮箱"), required=False, max_length=254)
    billing_group = forms.CharField(
        label=gettext_lazy("账单客户组"), required=False, max_length=64,
        widget=forms.TextInput(attrs={"list": "billing-groups", "autocomplete": "off"}),
        help_text=gettext_lazy("可输入新组名或选择已有分组。分组仅用于发送账单。"),
    )
    policy = forms.ChoiceField(label=gettext_lazy("下单时段"), choices=[
        ("default", gettext_lazy("跟随工厂设置")),
        ("custom", gettext_lazy("单独设定时段")),
        ("always", gettext_lazy("全天接单")),
    ])
    zone = forms.ChoiceField(label=gettext_lazy("时区"), choices=ZONES)
    opens = clock_field(gettext_lazy("每日开始时间"))
    cutoff = clock_field(gettext_lazy("每日截止时间"))
    revision = forms.IntegerField(widget=forms.HiddenInput, min_value=0)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound and self.data.get("policy") != "custom":
            for name in ("zone", "opens", "cutoff"):
                self.fields.pop(name)

    def clean(self):
        values = super().clean()
        if values.get("policy") == "custom" and values.get("opens") is not None and values["opens"] == values.get("cutoff"):
            self.add_error("cutoff", _("开始和截止不能相同。全天接单请选择全天接单。"))
        return values


def account_context(customer):
    factory_window = current_window()
    config = getattr(customer, "customerordering", None)
    window = config if config and config.override else factory_window
    policy = "default" if window is factory_window else "custom" if window.enabled else "always"
    form = AccountWindowForm(initial={
        "email": customer.email, "policy": policy, "billing_group": config.billing_group if config else "",
        "revision": config.revision if config else 0, "zone": window.zone, "opens": window.opens, "cutoff": window.cutoff,
    })
    return {
        "personal_window": form, "individual_status": window_status(window)[1],
        "billing_groups": CustomerOrdering.objects.exclude(billing_group="").order_by("billing_group")
                                            .values_list("billing_group", flat=True).distinct(),
    }


@admin_required
@require_POST
@transaction.atomic
def configure_customer(request, pk):
    from .factory import _customer_accounts
    # Same lock as checkout. A concurrent submit observes exactly one version of the schedule.
    customer = get_object_or_404(_customer_accounts().select_for_update(of=("self",)), pk=pk)
    data = AccountWindowForm(request.POST)
    if not data.is_valid():
        messages.error(request, " ".join(str(error) for errors in data.errors.values() for error in errors))
        return redirect("factory:customer_detail", pk=pk)
    values = data.cleaned_data
    config, _created = CustomerOrdering.objects.get_or_create(customer=customer)
    if config.revision != values["revision"]:
        messages.error(request, _("设置已被其他管理员修改，请重新打开后核对。"))
        return redirect("factory:customer_detail", pk=pk)
    fields = ("billing_group", "override", *FIELDS)
    before = {**snapshot(config, fields), "email": customer.email}
    config.billing_group = values["billing_group"]
    config.override = values["policy"] != "default"
    config.enabled = values["policy"] == "custom"
    if config.enabled:
        config.zone, config.opens, config.cutoff = values["zone"], values["opens"], values["cutoff"]
    config.revision += 1
    config.save()
    customer.email = values["email"]
    customer.save(update_fields=["email"])
    record(request.user, "update", customer, before, {**snapshot(config, fields), "email": customer.email})
    messages.success(request, _("已保存客户下单时段和账单收件信息。"))
    return redirect("factory:customer_detail", pk=pk)
