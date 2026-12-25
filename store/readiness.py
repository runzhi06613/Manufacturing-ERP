"""Coarse public health only. No exception details, versions, file names or business data."""
import json
import os
import time
from pathlib import Path

from django.db import DatabaseError, connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET


@never_cache
@require_GET
def status(request):
    from .models import CartReceipt
    now = time.time()
    try:
        CartReceipt.objects.exists()
    except DatabaseError:
        connection.close()
        return JsonResponse({"ok": False, "database": False}, status=503)
    try:
        folder = Path(os.environ["ERP_OPS_STATE"])
        values = json.loads((folder / "monitor.json").read_text("utf8"))
        checks = {
            "database": True,
            "monitor": 0 <= now-values["time"] < 165,
            "site": bool(values["site"]),
            "closing": 0 <= now-(folder / "close.beat").stat().st_mtime < 125,
            "ai": bool(values["ai"]),
            "backup": bool(values["backup"]),
            "restore": bool(values["restore"]),
        }
        ok = all(checks.values())
        return JsonResponse({"ok": ok, **checks, "soak": values["soak"]}, status=200 if ok else 503)
    except (OSError, KeyError, ValueError, TypeError):
        return JsonResponse({"ok": False, "monitor": False}, status=503)
