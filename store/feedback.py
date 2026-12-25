from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, Max, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from .access import is_admin
from .images import IMAGE_ACCEPT, clean_uploaded_image
from .support_inbox import mark_read, most_recent_unread, notify_feedback, thread_counts
from .models import FeedbackImage, FeedbackReply, FeedbackThread
from .views import _render_image


MAX_IMAGES = 4


class ImagePicker(forms.FileInput):
    allow_multiple_selected = True


class FeedbackImagesField(forms.FileField):
    def clean(self, data, initial=None):
        if not data:
            return []
        if len(data) > MAX_IMAGES:
            raise forms.ValidationError(_("每条消息最多 4 张图片。"))
        clean_file = super().clean
        return [clean_uploaded_image(clean_file(upload)) for upload in data]


class FeedbackMessageForm(forms.ModelForm):
    images = FeedbackImagesField(
        label=_("添加图片"), required=False, widget=ImagePicker(attrs={"accept": IMAGE_ACCEPT}),
        help_text=_("可从手机相册或电脑选图。每条最多 4 张，单张最多 5 MB，支持 JPG、PNG、WebP。"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["body"].required = False

    def clean(self):
        data = super().clean()
        if "body" in data and "images" in data and not (data["body"] or data["images"]):
            self.add_error("body", _("请填写文字或添加图片。"))
        return data


class FeedbackThreadForm(FeedbackMessageForm):
    class Meta:
        model = FeedbackThread
        fields = ("subject", "body", "images")
        widgets = {"body": forms.Textarea(attrs={"rows": 7})}


class FeedbackReplyForm(FeedbackMessageForm):
    class Meta:
        model = FeedbackReply
        fields = ("body", "images")
        widgets = {"body": forms.Textarea(attrs={"rows": 4})}


def _context(request, origin, *, reception=False):
    namespace = "factory" if origin == FeedbackThread.Origin.FACTORY else "shop"
    internal = namespace == "factory" and not reception
    return {
        "feedback_base": f"{namespace}/base.html",
        "feedback_list_route": "factory:feedback_internal" if internal else f"{namespace}:feedback",
        "feedback_title": _("客户接待") if reception else _("问题反馈") if internal else _("客服部"),
        "feedback_back_label": _("返回客户接待") if reception else _("返回问题反馈") if internal else _("返回客服部"),
        "feedback_new_route": f"{namespace}:feedback_new",
        "feedback_detail_route": f"{namespace}:feedback_detail",
        "feedback_image_route": f"{namespace}:feedback_image",
        "feedback_reception": reception,
        "feedback_internal": internal,
        "can_manage_feedback": is_admin(request.user),
    }


def _visible_threads(user):
    threads = FeedbackThread.objects.select_related("author")
    return threads if is_admin(user) else threads.filter(author=user)


def _save_message(message, images, *, parent_field):
    saved = []
    try:
        with transaction.atomic():
            message.save()
            for upload in images:
                entry = FeedbackImage(**{parent_field: message})
                entry.image.save(f"{uuid4().hex}.webp", upload, save=False)
                saved.append(entry.image)
                entry.save()
            notify_feedback(message)
    except Exception:
        for image in saved:
            image.delete(save=False)
        raise


@transaction.atomic
def send_feedback_reply(user, thread_id, reply, images=()):
    thread = get_object_or_404(FeedbackThread.objects.select_for_update(), pk=thread_id)
    if not is_admin(user) and thread.author_id != user.pk:
        raise PermissionDenied
    reply.thread = thread
    reply.author = user
    _save_message(reply, images, parent_field="reply")
    return reply


@never_cache
@require_GET
def board(request, origin, *, reception=False):
    thread_origin = FeedbackThread.Origin.CUSTOMER if reception else origin
    threads = _visible_threads(request.user).filter(origin=thread_origin).annotate(
        last_activity_at=Coalesce(Max("replies__created_at"), "created_at"),
        reply_count=Count("replies"),
        latest_reply_by=Subquery(
            FeedbackReply.objects.filter(thread_id=OuterRef("pk")).order_by("-created_at", "-pk").values("author_id")[:1],
        ),
    )
    unread_order, latest_unread = most_recent_unread(request.user, "feedback_id")
    threads = threads.alias(latest_unread=latest_unread).order_by(unread_order, "-last_activity_at", "-pk")
    pending_only = reception and request.GET.get("status") == "pending"
    if pending_only:
        threads = threads.filter(Q(latest_reply_by__isnull=True) | Q(latest_reply_by=F("author_id")))
    page = Paginator(threads, 24).get_page(request.GET.get("page"))
    unread = thread_counts(request.user, "feedback_id", [thread.pk for thread in page])
    for thread in page:
        thread.unread_count = unread.get(thread.pk, 0)
    return render(request, "store/feedback_list.html", {
        **_context(request, origin, reception=reception), "page": page, "page_obj": page,
        "pending_only": pending_only,
    })


@never_cache
@require_http_methods(["GET", "POST"])
def new_thread(request, origin):
    context = _context(request, origin)
    form = FeedbackThreadForm(request.POST, request.FILES) if request.method == "POST" else FeedbackThreadForm()
    if form.is_valid():
        thread = form.save(commit=False)
        thread.author = request.user
        thread.origin = origin
        _save_message(thread, form.cleaned_data["images"], parent_field="thread")
        messages.success(request, _("留言已提交。"))
        return redirect(context["feedback_detail_route"], pk=thread.pk)
    return render(request, "store/feedback_form.html", {**context, "form": form})


@never_cache
@require_http_methods(["GET", "POST"])
def detail(request, origin, pk):
    threads = _visible_threads(request.user).prefetch_related("images")
    if not is_admin(request.user):
        threads = threads.filter(origin=origin)
    thread = get_object_or_404(threads, pk=pk)
    if request.method == "GET":
        mark_read(request.user, feedback=thread)
    reception = origin == FeedbackThread.Origin.FACTORY and thread.origin == FeedbackThread.Origin.CUSTOMER
    context = _context(request, origin, reception=reception)
    form = FeedbackReplyForm(request.POST, request.FILES) if request.method == "POST" else FeedbackReplyForm()
    if form.is_valid():
        send_feedback_reply(request.user, thread.pk, form.save(commit=False), form.cleaned_data["images"])
        messages.success(request, _("回复已发送。"))
        return redirect(context["feedback_detail_route"], pk=thread.pk)
    return render(request, "store/feedback_detail.html", {
        **context,
        "thread": thread,
        "replies": thread.replies.select_related("author").prefetch_related("images"),
        "form": form,
    })


@never_cache
@require_GET
def image(request, pk):
    images = FeedbackImage.objects.all()
    if not is_admin(request.user):
        images = images.filter(Q(thread__author=request.user) | Q(reply__thread__author=request.user))
    return _render_image(get_object_or_404(images, pk=pk).image)
