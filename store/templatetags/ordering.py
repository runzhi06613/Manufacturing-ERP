from django import template

from store.order_window import current_window, window_status

register = template.Library()


@register.simple_tag(takes_context=True)
def order_hours(context):
    return window_status(current_window(getattr(context.get("request"), "user", None)))[1]
