from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django import forms
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


BEIJING = ZoneInfo("Asia/Shanghai")
US_EASTERN = ZoneInfo("America/New_York")
US_PACIFIC = ZoneInfo("America/Los_Angeles")

MIN_REPORT_DATE = date(1900, 1, 1)
MAX_REPORT_DAYS = 365

REPORT_PERIODS = {
    "all": (_("全部时间"), None),
    "today": (_("今日"), (0, 1)),
    "yesterday": (_("昨日"), (-1, 0)),
    "7d": (_("近 7 天"), (-6, 1)),
    "30d": (_("近 30 天"), (-29, 1)),
}


def date_window(start, end):
    return (
        datetime.combine(start, time.min, BEIJING),
        datetime.combine(end + timedelta(days=1), time.min, BEIJING),
    )


def report_window(period):
    days = REPORT_PERIODS[period][1]
    if days is None:
        return None

    today = timezone.localdate(timezone=BEIJING)
    start_days, end_days = days
    return date_window(today + timedelta(days=start_days), today + timedelta(days=end_days - 1))


class ReportDateRangeForm(forms.Form):
    start_date = forms.DateField(
        label=_("开始日期"), required=False, input_formats=("%Y-%m-%d",),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        error_messages={"invalid": _("请输入有效的日期。")},
    )
    end_date = forms.DateField(
        label=_("结束日期"), required=False, input_formats=("%Y-%m-%d",),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        error_messages={"invalid": _("请输入有效的日期。")},
    )

    def __init__(self, data=None, *, today=None, **kwargs):
        super().__init__(data, **kwargs)
        self.today = today if today is not None else timezone.localdate(timezone=BEIJING)
        for field in self.fields.values():
            field.widget.attrs.update(min=MIN_REPORT_DATE.isoformat(), max=self.today.isoformat())

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        start, end = data["start_date"], data["end_date"]
        if start is None and end is None:
            return data
        if start is None or end is None:
            raise forms.ValidationError(_("请选择开始日期和结束日期。"))
        if start > end:
            raise forms.ValidationError(_("开始日期不能晚于结束日期。"))
        if start < MIN_REPORT_DATE or end > self.today:
            raise forms.ValidationError(_("日期须在 1900-01-01 至今天之间。"))
        if (end - start).days >= MAX_REPORT_DAYS:
            raise forms.ValidationError(_("查询时间范围最多 365 天。"))
        return data

    @property
    def window(self):
        if self.is_valid() and self.cleaned_data["start_date"] is not None:
            return date_window(self.cleaned_data["start_date"], self.cleaned_data["end_date"])
        return None
