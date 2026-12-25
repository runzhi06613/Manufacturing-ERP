from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme


def redirect_after_edit(request, default, **kwargs):
    target = request.POST.get("return_to", "")
    if target.startswith("/") and url_has_allowed_host_and_scheme(target, allowed_hosts=set()):
        return redirect(target)
    return redirect(default, **kwargs)
