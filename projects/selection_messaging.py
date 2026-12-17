"""Selection-specific conversations share project message delivery and privacy rules."""
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone

from .forms import ConversationReplyForm
from .message_attachments import message_upload_transaction, save_message_attachments
from .message_receipts import prepare_messages, record_project_delivery
from .models import (
    ActivityEvent,
    ConversationMessage,
    ConversationThread,
    FinishSelection,
)
from .services import record_activity


def visible_conversations(queryset):
    # Applies to generic message lists, deep links, receipts and action centers too.
    return queryset.filter(
        Q(selection__isnull=True)
        | Q(selection__project_id=F('project_id'), selection__archived_at__isnull=True)
    ).exclude(selection__status=FinishSelection.Status.DRAFT)


def conversation_url(thread):
    if thread.selection_id:
        return reverse('projects:selection_detail', args=(thread.project_id, thread.selection_id)) + '#selection-messages'
    return reverse('projects:message_thread', args=(thread.project_id, thread.pk))


def conversation_context(request, selection, form=None):
    if selection.status in (FinishSelection.Status.DRAFT, FinishSelection.Status.IMPORTED):
        return {}
    thread = ConversationThread.objects.filter(selection=selection, project=selection.project).first()
    page = None
    thread_messages = []
    if thread:
        paginator = Paginator(thread.messages.select_related('author').prefetch_related('receipts__recipient', 'attachments'), 40)
        page = paginator.get_page(request.GET.get('message_page', paginator.num_pages))
        thread_messages = prepare_messages(page.object_list, request)
    return {
        'show_selection_messages': True,
        'selection_thread': thread,
        'selection_messages': thread_messages,
        'selection_message_page': page,
        'selection_message_form': form or ConversationReplyForm(auto_id='selection_message_%s'),
        'can_send_selection_message': (
            not getattr(request, 'client_preview_active', False)
            and selection.status in (FinishSelection.Status.OPEN, FinishSelection.Status.SELECTED)
            and (not thread or thread.status == ConversationThread.Status.OPEN)
        ),
    }


def save_selection_message(request, selection, form):
    with message_upload_transaction() as stored_files:
        return _save_selection_message(request, selection, form, stored_files)


def _save_selection_message(request, selection, form, stored_files):
    if getattr(request, 'client_preview_active', False):
        raise PermissionDenied('Client preview is read-only.')
    # Match generic message lock order. The selection lock serializes first messages.
    get_user_model().objects.select_for_update().get(pk=request.user.pk)
    selection = get_object_or_404(FinishSelection.objects.select_for_update(), pk=selection.pk, project=selection.project)
    if selection.status not in (FinishSelection.Status.OPEN, FinishSelection.Status.SELECTED):
        raise PermissionDenied('Messages can only be sent for published, active selections.')
    existing = ConversationMessage.objects.filter(
        author=request.user, submission_id=form.cleaned_data['submission_id'],
    ).select_related('thread').first()
    if existing:
        if existing.thread.selection_id != selection.pk or existing.thread.project_id != selection.project_id:
            raise PermissionDenied('This message was already sent in another conversation.')
        return existing, False
    thread, created = ConversationThread.objects.get_or_create(
        selection=selection,
        defaults={'project': selection.project, 'created_by': request.user,
                  'subject': f'{selection.display_number} — {selection.title}'[:200]},
    )
    thread = ConversationThread.objects.select_for_update().get(pk=thread.pk)
    if thread.project_id != selection.project_id or thread.status != ConversationThread.Status.OPEN:
        raise PermissionDenied('This conversation is closed. Your message was not sent.')
    message = form.save(commit=False)
    message.thread = thread
    message.author = request.user
    message.full_clean()
    message.save()
    save_message_attachments(message, form.cleaned_data.get('attachments', []), stored_files)
    record_project_delivery(message)
    ConversationThread.objects.filter(pk=thread.pk).update(updated_at=timezone.now())
    record_activity(
        organization=selection.project.organization, project=selection.project, actor=request.user,
        event_type=ActivityEvent.Type.MESSAGE_THREAD_CREATED if created else ActivityEvent.Type.MESSAGE_SENT,
        summary=f'{request.user.email} sent a message about {selection.display_number}: {selection.title}.',
        metadata={'thread_id': thread.pk, 'selection_id': selection.pk},
    )
    return message, True
