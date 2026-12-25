from django import template

from ..workspace_sessions import workspace_prefix, workspace_reverse

register = template.Library()


@register.simple_tag(takes_context=True)
def portal_url(context, name, *args, prefix=""):
    if not prefix:
        request = getattr(context, "request", None)
        prefix = workspace_prefix(request.path_info) if request else ""
    return workspace_reverse(name, prefix, args=args)
