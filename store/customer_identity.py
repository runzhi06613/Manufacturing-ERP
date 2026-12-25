"""Explicitly label account identifiers, including for customers with no display name."""
from django import forms
from django.utils.translation import gettext as _


class CustomerChoice(forms.ModelChoiceField):
    def label_from_instance(self, user):
        name = user.first_name.strip() or _("未填写")
        label = _("登录账号 %(login)s · 客户名称 %(name)s") % {"login": user.username, "name": name}
        return label if user.is_active else f"{label} · {_('已停用')}"
