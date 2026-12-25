import re

from django.db.models import Count, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils.translation import gettext as _

from .access import is_admin
from .models import FeedbackReply, FeedbackThread


def sections(user, workspace):
    if workspace == "factory":
        items = [(workspace, _("工厂作业"), _("查商品库存、出入库和发货，核对后调整库存。"))]
        if is_admin(user):
            items.append(("support", _("客户接待"), _("查看待回复会话，核对后发送客户回复。")))
    elif workspace == "finance":
        items = [(workspace, _("财务对账"), _("查流水、到期货款和订单商品，核对后记录对账备注。"))]
    else:
        items = [(workspace, _("商品与订单"), _("搜商品、查自己的订单，核对后调整购物车。"))]
    return [{"value": value, "label": label, "description": description} for value, label, description in items]


PENDING_SUPPORT = re.compile(
    r"(?:待回复|待回覆|未回复|未回覆|unanswered|awaiting reply).{0,14}(?:会话|會話|客户|客戶|消息|對話|留言|conversations)?",
    re.IGNORECASE,
)


def pending_support(user, focus, question):
    if focus != "support" or not is_admin(user) or not PENDING_SUPPORT.search(question):
        return None
    latest = FeedbackReply.objects.filter(thread_id=OuterRef("pk")).order_by("-created_at", "-pk")
    queue = FeedbackThread.objects.filter(origin=FeedbackThread.Origin.CUSTOMER).annotate(
        latest_author=Subquery(latest.values("author_id")[:1]),
        latest_date=Coalesce(Subquery(latest.values("created_at")[:1]), F("created_at")),
    ).filter(Q(latest_author__isnull=True) | Q(latest_author=F("author_id")))
    total = queue.aggregate(total=Count("pk"))["total"]
    rows = list(queue.order_by("-latest_date", "-pk").values_list("pk", "subject")[:8])
    answer = _("有 %(count)s 条客户会话待回复。") % {"count": total}
    if rows:
        answer += "\n" + "\n".join(f"#{pk} · {subject}" for pk, subject in rows)
    return {
        "answer": answer,
        "sources": [
            {"label": _("查看待回复会话"), "url": reverse("factory:feedback", query={"status": "pending"})},
            *({"label": f"#{pk} · {subject}", "url": reverse("factory:feedback_detail", args=[pk])}
              for pk, subject in rows),
        ],
    }
