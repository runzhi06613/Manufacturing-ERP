from django.conf import settings
from django.urls import reverse


WORKSPACE_PREFIXES = {"factory", "shop", "finance"}


def workspace_prefix(path):
    part = path.split("/", 2)[1] if path.startswith("/") else ""
    return part if part in WORKSPACE_PREFIXES else ""


def workspace_route(name, prefix):
    if prefix == "finance" or (settings.ERP_SEPARATE_WORKSPACE_SESSIONS and prefix in WORKSPACE_PREFIXES):
        return f"{prefix}_{name}"
    return name


def workspace_reverse(name, prefix, *, args=None):
    return reverse(workspace_route(name, prefix), args=args)


class WorkspaceCookieMiddleware:
    """Give each portal its own browser session, CSRF token and flash messages."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        prefix = workspace_prefix(request.path_info) or "public"
        if prefix != "finance" and not settings.ERP_SEPARATE_WORKSPACE_SESSIONS:
            return self.get_response(request)
        cookies = {
            name: f"{name}_{prefix}"
            for name in (settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME, "messages")
        }
        for name, alias in cookies.items():
            request.COOKIES.pop(name, None)
            if alias in request.COOKIES:
                request.COOKIES[name] = request.COOKIES[alias]

        response = self.get_response(request)
        for name, alias in cookies.items():
            morsel = response.cookies.pop(name, None)
            if morsel is not None:
                morsel.set(alias, morsel.value, morsel.coded_value)
                response.cookies[alias] = morsel
        return response
