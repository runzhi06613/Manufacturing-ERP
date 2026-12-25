import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import get_language, gettext as _, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from .access import customer_required, factory_required, finance_required, is_admin
from .ai_action_review import finish_review, looks_like_action, open_review, parse_action, preview_card
from .ai_assistant import MAX_QUESTION_LENGTH, AssistantError, answer_question
from .ai_role_focus import pending_support, sections
from .ai_usage import UsageLimit, track_usage
from .cart_batch import assistant_cart_review
from .cart_instructions import MAX_INPUT_LENGTH, is_cart_instruction
from .customer_catalog import customer_catalog
from .models import AssistantConversation, AssistantHistoryEntry, OrderLine
from .report_dates import ReportDateRangeForm


MAX_CONVERSATION_TURNS = 8
MAX_HISTORY_ENTRIES = 100
HISTORY_PAGE_SIZE = 10
CODE_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9._/-]{1,62}[A-Za-z0-9](?![A-Za-z0-9])")


class AssistantRevisionForm(forms.Form):
    revision = forms.IntegerField(min_value=0, max_value=2**63 - 1, widget=forms.HiddenInput)


class AssistantQuestionForm(AssistantRevisionForm):
    question = forms.CharField(
        label=gettext_lazy("你的问题"),
        max_length=MAX_QUESTION_LENGTH,
        help_text=gettext_lazy("AI 助手会处理本次问题、相关对话上下文及回答所需的 ERP 数据。"),
        widget=forms.Textarea(attrs={"rows": 4}),
    )


class AssistantHistoryForm(ReportDateRangeForm):
    def __init__(self, data):
        super().__init__(data)
        self.fields["q"] = forms.CharField(
            label=gettext_lazy("关键词"),
            max_length=160,
            required=False,
            widget=forms.TextInput(attrs={"type": "search"}),
        )


def _examples(user, focus):
    if focus == "customer":
        return (
            _("搜索 牛肉"),
            _("我的购物车一共多少钱？"),
            _("把牛奶 2 盒加入购物车"),
            _("我的订单现在是什么状态？"),
            _("我一共买过哪些商品？"),
        )
    if focus == "finance":
        return (
            _("近 7 天已结单的订单金额是多少？"),
            _("现在哪些货款已到期？按美元汇总。"),
            _("给订单 SO-000012 记录对账备注：已联系客户核对"),
        )
    if focus == "support":
        return (
            _("哪些客户会话待回复？"),
            _("回复客服会话 #12：预计周五发货"),
            _("在哪里给客户回复图片和文字？"),
        )
    examples = (
        _("给 SKU ABC-001 增加库存 10"),
        _("最近卖得最好的是哪个商品？"),
        _("近 7 天和 30 天的销售额排行"),
        _("今天一共出了多少货？"),
    )
    if is_admin(user):
        return (*examples, _("怎么开通客户账号？"))
    return examples


def _conversation_state(scope):
    conversation = AssistantConversation.objects.filter(**scope).values_list("turns", "revision").first()
    return conversation if conversation else ([], 0)


@transaction.atomic
def _replace_turns(scope, revision, turns, *, archived_turn=None):
    conversation, _created = AssistantConversation.objects.get_or_create(**scope)
    updated = AssistantConversation.objects.filter(pk=conversation.pk, revision=revision).update(
        turns=turns, revision=F("revision") + 1,
    )
    if not updated:
        return False
    if archived_turn is not None:
        # The revision update locks the conversation while its archive changes.
        history = conversation.history_entries
        history.create(question=archived_turn["question"], answer=archived_turn["answer"], sources=archived_turn["sources"])
        expired_ids = list(history.values_list("pk", flat=True)[MAX_HISTORY_ENTRIES:])
        history.filter(pk__in=expired_ids).delete()
    return True


def _assistant_history(request, scope):
    if request.GET.get("history") != "1":
        return {"assistant_history_open": False}

    form = AssistantHistoryForm(request.GET)
    history = AssistantHistoryEntry.objects.none()
    if form.is_valid():
        history = AssistantHistoryEntry.objects.filter(
            conversation__user=scope["user"],
            conversation__workspace=scope["workspace"],
        )
        if query := form.cleaned_data["q"]:
            history = history.filter(Q(question__icontains=query) | Q(answer__icontains=query))
        if window := form.window:
            history = history.filter(answered_at__gte=window[0], answered_at__lt=window[1])
    page = Paginator(history, HISTORY_PAGE_SIZE).get_page(request.GET.get("page"))
    return {
        "assistant_history_open": True,
        "assistant_history_form": form,
        "assistant_history_page": page,
        "assistant_history_limit": MAX_HISTORY_ENTRIES,
    }


def _hide_customer_reply_codes(user, turns, history):
    # Filter links at display time only. Re-enabling history restores the original sources.
    if not settings.ERP_CUSTOMER_RESTOCK_ENABLED:
        restock_path = reverse("shop:restock_board")

        def visible(sources):
            return [source for source in sources if not urlsplit(source["url"]).path.startswith(restock_path)]

        turns = [{**turn, "sources": visible(turn["sources"])} for turn in turns]
        for entry in history:
            entry.sources = visible(entry.sources)

    # Old replies stored rendered identifiers in plain text. Only check exact tokens from
    # the visible page against the customer's current catalog and their own order snapshots.
    replies = [(turn["answer"], turn["sources"]) for turn in turns]
    replies.extend((entry.answer, entry.sources) for entry in history)
    tokens = {token for answer, sources in replies for text in
              (answer, *(source["label"] + " " + unquote(source["url"]) for source in sources))
              for token in CODE_TOKEN.findall(text)}
    if not tokens:
        return turns
    visible_codes = customer_catalog(user).filter(
        Q(sku__in=tokens) | Q(legacy_asin__in=tokens) | Q(group__asin__in=tokens),
    ).values_list("sku", "legacy_asin", "group__asin")
    purchased_codes = OrderLine.objects.filter(order__customer=user).filter(
        Q(sku__in=tokens) | Q(asin__in=tokens),
    ).values_list("sku", "asin")
    codes = tokens.intersection(code for rows in (visible_codes, purchased_codes) for row in rows for code in row)
    if not codes:
        return turns

    def clean_text(value):
        def replace(match):
            prefix = value[:match.start()].rstrip()
            if match[0] in codes and (not match[0].isdigit() or prefix.endswith(("·", "SKU", "ASIN"))):
                return ""
            return match[0]

        return CODE_TOKEN.sub(replace, value)

    def clean_sources(sources):
        cleaned = []
        for source in sources:
            url = urlsplit(source["url"])
            query = [(name, clean_text(value).strip()) for name, value in parse_qsl(url.query) if value not in codes]
            label = clean_text(source["label"]).strip(" ·")
            cleaned.append({**source, "label": label or _("商品详情"),
                            "url": urlunsplit(url._replace(query=urlencode([(name, value) for name, value in query if value])))})
        return cleaned

    for entry in history:
        entry.answer = clean_text(entry.answer)
        entry.sources = clean_sources(entry.sources)
    return [{**turn, "answer": clean_text(turn["answer"]), "sources": clean_sources(turn["sources"])} for turn in turns]


def _assistant_page(request, workspace, base_template):
    enabled = settings.ERP_AI_ENABLED
    section_list = sections(request.user, workspace)
    form_data = request.POST if request.method == "POST" else request.GET
    focus = form_data.get("focus") or workspace
    if focus not in {item["value"] for item in section_list}:
        raise PermissionDenied
    examples = _examples(request.user, focus)
    selected = request.GET.get("example", "") if enabled else ""
    scope = {"user": request.user, "workspace": workspace}
    turns, revision = _conversation_state(scope)
    section_url = request.path if focus == workspace else request.path + "?" + urlencode({"focus": focus})
    initial = {"revision": revision}
    if selected in examples:
        initial["question"] = selected
    form = AssistantQuestionForm(initial=initial)
    status = 200
    if request.method == "POST":
        action = request.POST.get("action", "ask")
        conflict = False
        if action in {"confirm_action", "cancel_action"} and enabled:
            confirmation = request.POST.get("confirmation_token", "")
            try:
                outcome = finish_review(scope, focus, confirmation, confirm=action == "confirm_action")
            except ValidationError as error:
                messages.error(request, error.messages[0])
                return redirect(section_url + "#assistant-composer")
            if outcome == "applied":
                messages.success(request, _("已完成经确认的操作。"))
            elif outcome == "stale":
                messages.error(request, _("数据已变化。请重新发起操作，并核对最新内容。"))
            else:
                messages.info(request, _("这项操作已取消。"))
            return redirect(section_url + "#assistant-latest")
        elif action == "reset":
            reset_form = AssistantRevisionForm(request.POST)
            if not reset_form.is_valid():
                messages.error(request, _("无法重置对话，请刷新后重试。"))
                status = 400
            elif reset_form.cleaned_data["revision"] == revision and _replace_turns(
                scope, revision, [turn for turn in turns if turn.get("focus", workspace) != focus],
            ):
                return redirect(section_url + "#assistant-composer")
            else:
                conflict = True
        elif action == "ask" and enabled:
            form = AssistantQuestionForm(request.POST)
            valid = form.is_valid()
            conflict = form.cleaned_data.get("revision") != revision
            if valid and not conflict:
                question = form.cleaned_data["question"]
                try:
                    draft = None
                    if parsed := parse_action(question):
                        draft = open_review(scope, focus, *parsed)
                        result = {"answer": _("已生成待确认操作，请核对后提交。"), "sources": []}
                    elif looks_like_action(question):
                        raise ValidationError(_("请按当前板块的示例填写操作对象和内容。"))
                    elif not (result := pending_support(request.user, focus, question)):
                        history = [
                            turn for turn in turns
                            if turn.get("focus", workspace) == focus and not turn.get("draft")
                            and not turn.get("local_only")
                        ]
                        with track_usage(request.user):
                            options = {"focus": focus} if focus != workspace else {}
                            result = answer_question(
                                request.user, question, language=get_language() or settings.LANGUAGE_CODE,
                                history=history, **options,
                            )
                    else:
                        result["local_only"] = True
                except UsageLimit as error:
                    form.add_error(None, str(error))
                    status = 429
                except AssistantError as error:
                    form.add_error(None, str(error))
                except ValidationError as error:
                    form.add_error(None, error)
                else:
                    turn = {"question": question, "answer": result["answer"], "sources": result["sources"], "focus": focus}
                    if draft:
                        turn["draft"] = draft
                    if result.get("local_only"):
                        turn["local_only"] = True
                    if result.get("query_context"):
                        turn["query_context"] = result["query_context"]
                    if _replace_turns(scope, revision, [*turns, turn][-MAX_CONVERSATION_TURNS:], archived_turn=turn):
                        return redirect(section_url + ("#assistant-confirmation" if draft else "#assistant-latest"))
                    conflict = True
        elif action != "ask":
            return HttpResponseBadRequest()

        if conflict:
            turns, revision = _conversation_state(scope)
            notice = _("对话已在其他页面更新，请核对后重试。")
            if action == "reset":
                form = AssistantQuestionForm(initial={"revision": revision})
                messages.warning(request, notice)
            else:
                form = AssistantQuestionForm({"question": request.POST.get("question"), "revision": revision})
                form.add_error(None, notice)
            status = 409

    turns = [turn for turn in turns if turn.get("focus", workspace) == focus]
    card = preview_card(scope, focus, turns) if enabled else None
    history_context = _assistant_history(request, scope)
    if workspace == AssistantConversation.Workspace.CUSTOMER:
        page = history_context.get("assistant_history_page")
        if page is not None:
            page.object_list = list(page.object_list)
        turns = _hide_customer_reply_codes(request.user, turns, page.object_list if page else ())
    return render(request, "store/ai_assistant.html", {
        "assistant_base": base_template,
        "assistant_enabled": enabled,
        "assistant_turns": turns,
        "assistant_revision": revision,
        "assistant_examples": examples,
        "assistant_focus": focus,
        "assistant_sections": section_list,
        "action_preview": card,
        "form": form,
        **history_context,
    }, status=status)


@factory_required
@never_cache
@sensitive_post_parameters("question", "confirmation_token")
@require_http_methods(["GET", "POST"])
def factory_assistant(request):
    return _assistant_page(request, AssistantConversation.Workspace.FACTORY, "factory/base.html")


@customer_required
@never_cache
@sensitive_post_parameters("question")
@require_http_methods(["GET", "POST"])
def shop_assistant(request):
    if request.method == "POST" and request.POST.get("action", "ask") == "ask":
        text = request.POST.get("question", "").strip()
        if len(text) <= MAX_INPUT_LENGTH and is_cart_instruction(text):
            return assistant_cart_review(request, text)
    return _assistant_page(request, AssistantConversation.Workspace.CUSTOMER, "shop/base.html")


@finance_required
@never_cache
@sensitive_post_parameters("question", "confirmation_token")
@require_http_methods(["GET", "POST"])
def finance_assistant(request):
    return _assistant_page(request, AssistantConversation.Workspace.FINANCE, "finance/base.html")
