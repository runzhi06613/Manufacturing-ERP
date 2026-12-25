from django.conf import settings
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import is_admin, is_customer, is_factory
from .models import FeedbackOrigin, FeedbackThread, Order, SupportNotification
from .order_reporting import awaiting_reshipment


Channel = SupportNotification.Channel


def _channels(user):
    if is_admin(user):
        return (Channel.FACTORY_RECEPTION, Channel.FACTORY_INTERNAL, Channel.FACTORY_RESTOCK)
    if is_factory(user):
        return (Channel.FACTORY_INTERNAL,)
    if is_customer(user):
        if not settings.ERP_CUSTOMER_RESTOCK_ENABLED:
            return (Channel.CUSTOMER_SUPPORT,)
        return (Channel.CUSTOMER_SUPPORT, Channel.CUSTOMER_RESTOCK)
    return ()


def _unread(user):
    audience = Q(recipient=user)
    if is_admin(user):
        audience |= Q(recipient__isnull=True)
    through = SupportNotification.readers.through
    already_read = through.objects.filter(user_id=user.pk, supportnotification_id=OuterRef("pk"))
    return SupportNotification.objects.filter(audience, channel__in=_channels(user)).exclude(
        sender=user,
    ).filter(~Exists(already_read))


def counts_for(user):
    channels = _channels(user)
    if not channels:
        return {}
    counts = dict(_unread(user).values("channel").annotate(total=Count("pk")).values_list("channel", "total"))
    result = {channel.value: counts.get(channel, 0) for channel in channels}
    if Channel.CUSTOMER_SUPPORT in channels:
        result["customer_shipment_reversal"] = Order.objects.filter(awaiting_reshipment(), customer=user).count()
    return result


def inbox_context(request):
    return {"support_counts": counts_for(request.user)}


@never_cache
@require_GET
def counts(request):
    return JsonResponse(counts_for(request.user))


def most_recent_unread(user, field):
    stream = _unread(user).filter(**{field: OuterRef("pk")}).order_by("-pk").values("pk")
    return F("latest_unread").desc(nulls_last=True), Subquery(stream[:1])


def thread_counts(user, field, ids):
    return dict(_unread(user).filter(**{f"{field}__in": ids}).values(field).annotate(
        total=Count("pk"),
    ).values_list(field, "total"))



def mark_read(user, **thread_filter):
    # A reply committed after this snapshot remains unread on the next check.
    ids = _unread(user).filter(**thread_filter).values_list("pk", flat=True)
    through = SupportNotification.readers.through
    through.objects.bulk_create(
        [through(supportnotification_id=notification_id, user_id=user.pk) for notification_id in ids],
        ignore_conflicts=True,
    )


def notify_feedback(message):
    thread = message if isinstance(message, FeedbackThread) else message.thread
    sender = message.author
    recipient_id = None if sender.pk == thread.author_id else thread.author_id
    if thread.origin == FeedbackOrigin.FACTORY:
        channel = Channel.FACTORY_INTERNAL
    else:
        channel = Channel.FACTORY_RECEPTION if recipient_id is None else Channel.CUSTOMER_SUPPORT
    SupportNotification.objects.create(channel=channel, feedback=thread, sender=sender, recipient_id=recipient_id)


def notify_restock(demand, sender, *, to_customer):
    SupportNotification.objects.create(
        channel=Channel.CUSTOMER_RESTOCK if to_customer else Channel.FACTORY_RESTOCK,
        restock=demand, sender=sender, recipient_id=demand.customer_id if to_customer else None,
    )
