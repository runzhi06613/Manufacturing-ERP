import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from .models import AssistantUsage

logger = logging.getLogger(__name__)
_usage_id = ContextVar("assistant_usage_id", default=None)


class UsageLimit(Exception):
    pass


@contextmanager
def track_usage(user):
    with transaction.atomic():
        get_user_model().objects.select_for_update().only("pk").get(pk=user.pk)
        now = timezone.now()
        day = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
        counts = AssistantUsage.objects.filter(user=user, requested_at__gte=min(day, now - timedelta(hours=1))).aggregate(
            hour=Count("pk", filter=Q(requested_at__gte=now - timedelta(hours=1))),
            day=Count("pk", filter=Q(requested_at__gte=day)),
        )
        if counts["hour"] >= settings.ERP_AI_PER_HOUR or counts["day"] >= settings.ERP_AI_PER_DAY:
            raise UsageLimit(_("AI 查询已达到使用上限，请稍后重试。"))
        usage = AssistantUsage.objects.create(user=user)
    token = _usage_id.set(usage.pk)
    try:
        yield
    finally:
        _usage_id.reset(token)
        limit = settings.ERP_AI_DAILY_TOKEN_ALERT
        if limit:
            # Log only a threshold crossing, including when concurrent requests finish.
            with transaction.atomic():
                # Serialize the threshold decision without holding a lock during the external request.
                rows = AssistantUsage.objects.filter(requested_at__gte=day)
                previous = rows.filter(alerted=True).exists()
                total = rows.aggregate(total=Sum("tokens", default=0))["total"]
                if not previous and total >= limit:
                    first_id = rows.order_by("pk").values_list("pk", flat=True).first()
                    if AssistantUsage.objects.filter(pk=first_id, alerted=False).update(alerted=True):
                        logger.warning("ERP AI daily token threshold reached: %s tokens (threshold %s)", total, limit)


def record_tokens(usage):
    usage_id = _usage_id.get()
    total = usage.get("total_tokens") if isinstance(usage, dict) else None
    if usage_id is not None and type(total) is int and 0 < total <= 1_000_000:
        AssistantUsage.objects.filter(pk=usage_id).update(tokens=F("tokens") + total)
