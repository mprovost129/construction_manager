"""Read receipts are scoped to intended recipients and visible, signed messages."""

import json

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import ConversationThread, MessageReceipt
from .staff_access import staff_threads

SALT = "heritage-message-visible-v1"


def record_project_delivery(message):
    from .services import message_notification_recipients

    emails = message_notification_recipients(message.thread.project, message.author)
    users = (
        get_user_model()
        .objects.filter(is_active=True, email__in=emails)
        .exclude(pk=message.author_id)
    )
    MessageReceipt.objects.bulk_create(
        [MessageReceipt(project_message=message, recipient=user) for user in users],
        ignore_conflicts=True,
    )


def receipt_summary(message):
    receipts = list(message.receipts.all())
    seen = sum(row.seen_at is not None for row in receipts)
    total = len(receipts)
    label = "Sent"
    if total:
        label = (
            "Delivered"
            if not seen
            else ("Seen" if seen == total else f"Seen by {seen} of {total}")
        )
    recipients = []
    for row in receipts:
        at = row.seen_at or row.delivered_at
        name = row.recipient.get_full_name() or row.recipient.email
        when = timezone.localtime(at).strftime("%b %d, %Y %I:%M %p %Z")
        recipients.append(
            f"{name} — {'Seen' if row.seen_at else 'Delivered in Heritage'} · {when}"
        )
    return {"label": label, "recipients": recipients}


def prepare_messages(messages, request):
    messages = list(messages)
    # Preview must never impersonate a client for tracking, or expose receipts.
    if getattr(request, "client_preview_active", False):
        return messages
    for message in messages:
        if message.author_id == request.user.pk:
            message.receipt_summary = receipt_summary(message)
        else:
            row = next(
                (
                    r
                    for r in message.receipts.all()
                    if r.recipient_id == request.user.pk and not r.seen_at
                ),
                None,
            )
            if row:
                message.seen_token = signing.dumps(
                    {"receipt": row.pk, "user": request.user.pk}, salt=SALT
                )
    return messages


def exchange(request, thread, field):
    if getattr(request, "client_preview_active", False):
        return JsonResponse({"error": "Preview is read-only."}, status=403)
    if len(request.body) > 32768:
        return JsonResponse({"error": "Request too large."}, status=400)
    try:
        data = json.loads(request.body)
        tokens, ids = data.get("seen", []), data.get("messages", [])
        if (
            not isinstance(tokens, list)
            or not isinstance(ids, list)
            or len(tokens) > 100
            or len(ids) > 100
        ):
            raise ValueError
        if any(not isinstance(t, str) or len(t) > 1000 for t in tokens):
            raise ValueError
        if any(type(i) is not int or not 0 < i <= 9223372036854775807 for i in ids):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({"error": "Invalid receipt request."}, status=400)
    receipt_ids = []
    for token in tokens:
        try:
            payload = signing.loads(token, salt=SALT, max_age=86400)
            if payload["user"] == request.user.pk:
                receipt_ids.append(payload["receipt"])
        except (signing.BadSignature, KeyError, TypeError):
            continue
    # Scope on every request: revocation or project deletion takes effect immediately.
    MessageReceipt.objects.filter(
        **{f"{field}__thread": thread},
        pk__in=receipt_ids,
        recipient=request.user,
        seen_at__isnull=True,
    ).update(seen_at=timezone.now())
    own = thread.messages.filter(pk__in=ids, author=request.user).prefetch_related(
        "receipts__recipient"
    )
    return JsonResponse({"messages": {str(m.pk): receipt_summary(m) for m in own}})


@login_required
@require_POST
def project_receipts(request, pk, thread_pk):
    from .views import messaging_project_or_404
    from .selection_messaging import visible_conversations

    project = messaging_project_or_404(request.user, pk)
    thread = get_object_or_404(visible_conversations(ConversationThread.objects.all()), project=project, pk=thread_pk)
    return exchange(request, thread, "project_message")


@login_required
@require_POST
def staff_receipts(request, thread_pk):
    thread = get_object_or_404(staff_threads(request.user), pk=thread_pk)
    return exchange(request, thread, "staff_message")
