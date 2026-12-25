from datetime import datetime, time, timedelta

from django import forms
from django.core.paginator import Paginator
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import admin_required
from .models import AuditEvent
from .report_dates import MIN_REPORT_DATE, US_PACIFIC


class AuditFilters(forms.Form):
    operator = forms.CharField(
        label=_("操作者"), required=False, max_length=150, widget=forms.TextInput(attrs={"type": "search"}),
    )
    action = forms.ChoiceField(
        label=_("操作类型"), required=False, choices=[("", _("全部")), *AuditEvent.Action.choices],
    )
    target_type = forms.ChoiceField(
        label=_("对象类型"), required=False, choices=[("", _("全部")), *AuditEvent.Target.choices],
    )
    target_id = forms.IntegerField(label=_("对象编号"), required=False, min_value=1, max_value=2**63 - 1)
    start_date = forms.DateField(
        label=_("开始日期"), required=False, input_formats=("%Y-%m-%d",),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    end_date = forms.DateField(
        label=_("结束日期"), required=False, input_formats=("%Y-%m-%d",),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def __init__(self, data):
        super().__init__(data)
        self.today = timezone.localdate(timezone=US_PACIFIC)
        for name in ("start_date", "end_date"):
            self.fields[name].widget.attrs.update(min=MIN_REPORT_DATE.isoformat(), max=self.today.isoformat())

    def clean(self):
        data = super().clean()
        start, end = data.get("start_date"), data.get("end_date")
        for name, day in (("start_date", start), ("end_date", end)):
            if day and not MIN_REPORT_DATE <= day <= self.today:
                self.add_error(name, _("日期须在 1900-01-01 至今天之间。"))
        if start and end and start > end:
            self.add_error("end_date", _("开始日期不能晚于结束日期。"))
        return data

    def filter(self, entries):
        if not self.is_valid():
            return entries.none()
        keys = {"operator": "actor__username__icontains", "action": "action",
                "target_type": "target_type", "target_id": "target_id"}
        query = {field: self.cleaned_data[name] for name, field in keys.items() if self.cleaned_data[name]}
        start, end = self.cleaned_data["start_date"], self.cleaned_data["end_date"]
        if start:
            query["created_at__gte"] = datetime.combine(start, time.min, US_PACIFIC)
        if end:
            query["created_at__lt"] = datetime.combine(end + timedelta(days=1), time.min, US_PACIFIC)
        return entries.filter(**query)


def snapshot(instance, fields):
    return {name: str(getattr(instance, name)) for name in fields}


def record(actor, action, instance, before, after):
    if before == after:
        return
    AuditEvent.objects.create(
        actor=actor, action=action, target_type=instance._meta.model_name,
        target_id=instance.pk, before=before, after=after,
    )


@admin_required
@never_cache
@require_GET
def audit_log(request):
    filters = AuditFilters(request.GET)
    entries = filters.filter(AuditEvent.objects.select_related("actor"))
    page = Paginator(entries, 40).get_page(request.GET.get("page"))
    # In Django templates the saved order's "items" key hides dict.items.
    for event in page:
        event.before_fields = tuple(event.before.items())
        event.after_fields = tuple(event.after.items())
    return render(request, "factory/audit_log.html", {"page": page, "filters": filters})
