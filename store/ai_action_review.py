import re
from uuid import uuid4

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext as _

from .ai_actions import build_preview, execute_existing
from .models import AssistantConversation


REVIEW_SALT = "store.ai_action_review"
REVIEW_AGE = 10 * 60
COMMANDS = (
    ("adjust_stock", re.compile(
        r"(?:请|請|帮我|幫我)?\s*(?:(?:给|給|把)\s*)?(?:SKU\s*[:：]?\s*)?"
        r"(?P<sku>[A-Za-z0-9_.-]+)\s*(?:(?:的)?库存\s*|(?:的)?庫存\s*)?"
        r"(?P<direction>增加|加|减少|減少|扣减|扣減|扣|减|減)\s*(?:库存|庫存)?\s*"
        r"(?P<quantity>[0-9]{1,10})\s*(?P<unit>件|箱|个|個)?\s*(?:[，,；;]\s*(?:备注|備註)\s*[:：]?\s*(?P<note>.+))?",
        re.IGNORECASE,
    )),
    ("reply_support", re.compile(
        r"(?:请|請|帮我|幫我)?\s*(?:回复|回覆)\s*(?:客户|客戶|客服)?\s*(?:会话|會話|留言)?"
        r"\s*#?\s*(?P<thread_id>[0-9]{1,18})\s*[:：]\s*(?P<body>.+)", re.DOTALL,
    )),
    ("finance_note", re.compile(
        r"(?:请|請|帮我|幫我)?\s*(?:(?:给|給|为|為|把)\s*)?(?:订单|訂單)?\s*"
        r"(?P<order_number>SO\s*-?\s*[0-9]{1,18})\s*(?:记录|記錄|添加|设置|設定|更新|改|写|寫)?"
        r"\s*(?:对账|對帳|财务|財務)\s*(?:备注|備註)\s*[:：]\s*(?P<note>.+)",
        re.IGNORECASE | re.DOTALL,
    )),
    ("adjust_stock", re.compile(
        r"(?:please\s+)?(?P<direction>add|subtract|remove)\s+(?P<quantity>[0-9]{1,10})"
        r"(?:\s+(?P<unit>cases?|units?|pieces?))?\s+(?:to|from)\s+(?:the\s+)?stock\s+"
        r"(?:of|for)\s+(?:SKU\s+)?(?P<sku>[A-Za-z0-9_.-]+)", re.IGNORECASE,
    )),
    ("reply_support", re.compile(
        r"(?:please\s+)?reply\s+to\s+(?:support\s+)?(?:conversation|thread)\s+#?(?P<thread_id>[0-9]{1,18})"
        r"\s*[:：]\s*(?P<body>.+)", re.IGNORECASE | re.DOTALL,
    )),
    ("finance_note", re.compile(
        r"(?:please\s+)?(?:add|set|update|record)\s+(?:a\s+)?(?:reconciliation|finance)\s+note\s+"
        r"(?:to|for|on)\s+(?P<order_number>SO\s*-?\s*[0-9]{1,18})\s*[:：]\s*(?P<note>.+)",
        re.IGNORECASE | re.DOTALL,
    )),
)
ACTION_FOCUSES = {"adjust_stock": "factory", "reply_support": "support", "finance_note": "finance"}
WRITE_COMMAND = re.compile(
    r"^\s*(?:(?:请|請|帮我|幫我|please)\s*)?(?:(?:回复|回覆)\s*(?:(?:客服|客户|客戶)?\s*(?:会话|會話|留言)|#)"
    r"|reply\s+to\s+(?:(?:support\s+)?(?:conversation|thread))|(?:给|給|为|為|把).*?"
    r"(?:对账备注|對帳備註|(?:增加|减少|減少|扣减|扣減)\s*(?:库存|庫存))"
    r"|(?:add|set|update|record)\s+(?:a\s+)?(?:reconciliation|finance)\s+note)",
    re.IGNORECASE,
)


def parse_action(question):
    for action, pattern in COMMANDS:
        if match := pattern.fullmatch(question):
            args = {name: value.strip() for name, value in match.groupdict().items() if value is not None}
            if action == "adjust_stock":
                args["direction"] = "add" if args["direction"].lower() in {"加", "增加", "add"} else "subtract"
                args["quantity"] = int(args["quantity"])
                if (unit := args.get("unit", "").lower()) == "case" or unit == "cases":
                    args["unit"] = "箱"
                elif unit in {"unit", "units", "piece", "pieces"}:
                    args["unit"] = "件"
            elif action == "reply_support":
                args["thread_id"] = int(args["thread_id"])
            else:
                args["order_number"] = "SO-" + re.search(r"[0-9]+", args["order_number"])[0]
            return action, args
    return None


def looks_like_action(question):
    return bool(WRITE_COMMAND.search(question))


def open_review(scope, focus, action, args):
    if ACTION_FOCUSES[action] != focus:
        raise ValidationError(_("请先切换到与这项操作对应的 AI 助手板块。"))
    draft = build_preview(scope["user"], scope["workspace"], action, args)
    nonce = uuid4()
    token = signing.dumps(
        [scope["user"].pk, str(scope["workspace"]), focus, nonce.hex], salt=REVIEW_SALT,
    )
    return {"state": "pending", "token": token, "data": draft}


def _verified_nonce(scope, focus, token):
    if not token or len(token) > 400:
        return None
    try:
        owner, workspace, signed_focus, nonce = signing.loads(token, salt=REVIEW_SALT, max_age=REVIEW_AGE)
    except (signing.BadSignature, TypeError, ValueError):
        return None
    if (owner, workspace, signed_focus) == (scope["user"].pk, scope["workspace"], focus):
        return nonce
    return None


def preview_card(scope, focus, turns):
    if not turns:
        return None
    draft = turns[-1].get("draft")
    if not draft or draft["state"] != "pending" or not _verified_nonce(scope, focus, draft["token"]):
        return None
    source = draft["data"]
    title = {
        "adjust_stock": _("库存调整"),
        "reply_support": _("发送客服回复"),
        "finance_note": _("财务跟进备注"),
    }[source["action"]]
    return {
        "title": title, "target": source["subject"], "changes": source["changes"],
        "token": draft["token"],
    }


@transaction.atomic
def finish_review(scope, focus, token, *, confirm):
    if not (nonce := _verified_nonce(scope, focus, token)):
        raise ValidationError(_("这项操作已失效，请重新发起。"))
    conversation = AssistantConversation.objects.select_for_update().filter(**scope).first()
    if conversation is None:
        raise ValidationError(_("这项操作已失效，请重新发起。"))
    latest = next((turn for turn in reversed(conversation.turns) if turn.get("focus", scope["workspace"]) == focus), {})
    draft = latest.get("draft")
    if not draft or token != draft["token"]:
        raise ValidationError(_("这项操作已失效，请重新发起。"))
    if draft["state"] != "pending":
        return draft["state"]
    if confirm:
        old = draft["data"]
        if ACTION_FOCUSES.get(old["action"]) != focus:
            raise ValidationError(_("这项操作已失效，请重新发起。"))
        current = build_preview(scope["user"], scope["workspace"], old["action"], old["args"], lock=True)
        if current["version"] != old["version"] or current["args"] != old["args"]:
            latest["answer"] = _("数据已变化。请重新发起操作，并核对最新内容。")
            draft["state"] = "stale"
        else:
            result = execute_existing(scope["user"], scope["workspace"], old["action"], old["args"], token=nonce)
            latest["answer"] = _("已确认并完成 %(target)s 的操作。") % {"target": result["subject"]}
            latest["sources"] = [{"label": _("查看操作结果"), "url": result["url"]}]
            draft["state"] = "applied"
    else:
        latest["answer"] = _("这项操作已取消。")
        draft["state"] = "cancelled"
    conversation.revision += 1
    conversation.save(update_fields=("turns", "revision"))
    return draft["state"]
