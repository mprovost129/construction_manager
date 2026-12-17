"""Private, bounded message uploads and conversation-authorized viewing."""

import logging
from contextlib import contextmanager
from pathlib import Path

from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_GET

from .document_viewer import inline_document_response, preview_type

logger = logging.getLogger(__name__)
UPLOAD_ERROR = "The attachments could not be stored. Your message was not sent. Please select the files again and retry."


class MessageUploadError(Exception):
    pass


def attachment_summary(message):
    names = list(message.attachments.values_list("original_filename", flat=True))
    return (
        (
            "\n\nAttachments: "
            + ", ".join(names)
            + ". Open the conversation to view them."
        )
        if names
        else ""
    )


class AttachmentInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MessageAttachmentField(forms.FileField):
    widget = AttachmentInput

    def __init__(self, **kwargs):
        super().__init__(
            required=False,
            label="Attachments (optional)",
            help_text="Up to 5 files, 25 MB each and 50 MB total. PDFs, images and office documents. "
            "Files are shared with this conversation’s audience. Files must be selected again after a refresh or validation error.",
            **kwargs,
        )

    def clean(self, data, initial=None):
        from .forms import validate_document_file

        files = (
            list(data) if isinstance(data, (list, tuple)) else [data] if data else []
        )
        if len(files) > 5:
            raise forms.ValidationError("Attach up to 5 files per message.")
        if sum(getattr(f, "size", 0) for f in files) > 50 * 1024 * 1024:
            raise forms.ValidationError("Keep attachments under 50 MB in total.")
        for upload in files:
            super().clean(upload)
            validate_document_file(upload)
            if upload.size > min(settings.DOCUMENT_MAX_UPLOAD_SIZE, 25 * 1024 * 1024):
                raise forms.ValidationError("Each attachment must be 25 MB or smaller.")
            if Path(upload.name).suffix.lower() == ".pdf":
                header = upload.read(5)
                upload.seek(0)
                if header != b"%PDF-":
                    raise forms.ValidationError(
                        f"{upload.name}: This file is not a valid PDF."
                    )
        return files


@contextmanager
def message_upload_transaction():
    stored = []
    try:
        with transaction.atomic():
            yield stored
    except Exception:
        for storage, name in stored:
            try:
                storage.delete(name)
            except Exception:
                logger.exception("Could not remove a rolled-back message attachment.")
        raise


def save_message_attachments(message, uploads, stored):
    from .models import ConversationMessage, MessageAttachment

    relation = (
        "project_message"
        if isinstance(message, ConversationMessage)
        else "staff_message"
    )
    for upload in uploads:
        attachment = MessageAttachment(
            **{relation: message}, original_filename=upload.name, size=upload.size
        )
        try:
            attachment.file.save(upload.name, upload, save=False)
        except Exception as error:
            logger.exception("Message attachment storage failed.")
            raise MessageUploadError from error
        stored.append((attachment.file.storage, attachment.file.name))
        attachment.save()


@login_required
@require_GET
def attachment_view(request, attachment_pk, pk=None):
    from .models import ConversationThread, MessageAttachment
    from .selection_messaging import conversation_url, visible_conversations
    from .staff_access import staff_threads
    from .views import messaging_project_or_404

    attachment = get_object_or_404(
        MessageAttachment.objects.select_related(
            "project_message__thread__selection", "staff_message__thread"
        ),
        pk=attachment_pk,
    )
    if pk is not None:
        project = messaging_project_or_404(request.user, pk)
        message = attachment.project_message
        if not message:
            raise Http404
        thread = get_object_or_404(
            visible_conversations(ConversationThread.objects.all()),
            pk=message.thread_id,
            project=project,
        )
        back_url = conversation_url(thread)
    else:
        message = attachment.staff_message
        if not message:
            raise Http404
        thread = get_object_or_404(staff_threads(request.user), pk=message.thread_id)
        back_url = reverse("projects:staff_message_thread", args=[thread.pk])
    try:
        if request.GET.get("download") == "1":
            response = FileResponse(
                attachment.file.open("rb"),
                as_attachment=True,
                filename=attachment.original_filename,
                content_type="application/octet-stream",
            )
        else:
            kind = preview_type(attachment.file)
            if kind == "application/pdf" or request.GET.get("inline") == "1":
                return inline_document_response(
                    attachment.file, filename=attachment.original_filename
                )
            response = render(
                request,
                "projects/message_attachment_viewer.html",
                {
                    "attachment": attachment,
                    "preview_type": kind,
                    "back_url": back_url,
                },
            )
    except (OSError, ValueError):
        raise Http404("The attachment is unavailable.") from None
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
