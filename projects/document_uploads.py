"""Validated batch uploads, with private file cleanup on database rollback."""
import logging

from django import forms
from django.db import transaction

from .document_alerts import ALERT_CHOICES
from .models import (
    ActivityEvent,
    DocumentGroup,
    Project,
    ProjectDocument,
    ProjectDocumentVersion,
)
from .services import record_activity

logger = logging.getLogger(__name__)
MAX_DOCUMENTS_PER_UPLOAD = 10
MAX_DOCUMENT_BATCH_BYTES = 75 * 1024 * 1024


class DocumentAlertMixin:
    def add_alert_field(self):
        self.fields['notification_audience'] = forms.ChoiceField(
            choices=ALERT_CHOICES, required=False, initial='auto', label='Notify about this upload',
            help_text='Sends an in-app alert and email, subject to each recipient’s notification preferences. '
                      'The uploader is excluded. Alerts never grant access to a file.',
        )

    def clean_notification_audience(self):
        return self.cleaned_data.get('notification_audience') or 'auto'

    def validate_alert_visibility(self, cleaned, client_visible):
        if cleaned.get('notification_audience') in ('clients', 'everyone') and not client_visible:
            self.add_error('notification_audience',
                           'To notify clients, make the document client visible, or choose assigned staff only.')


class MultipleDocumentInput(forms.FileInput):
    allow_multiple_selected = True


class MultipleDocumentField(forms.FileField):
    widget = MultipleDocumentInput

    def clean(self, data, initial=None):
        files = list(data) if isinstance(data, (list, tuple)) else [data] if data else []
        if not files:
            super().clean(None, initial)
            return []
        if len(files) > MAX_DOCUMENTS_PER_UPLOAD:
            raise forms.ValidationError('Select up to 10 documents at a time.')
        if sum(getattr(upload, 'size', 0) for upload in files) > MAX_DOCUMENT_BATCH_BYTES:
            raise forms.ValidationError('Keep the total upload at 75 MB or smaller.')
        cleaned, errors = [], []
        for upload in files:
            try:
                cleaned.append(super().clean(upload, initial))
            except forms.ValidationError as error:
                errors.extend(f'{upload.name}: {message}' for message in error.messages)
        if errors:
            raise forms.ValidationError(errors)
        return cleaned


def document_upload_title(title, upload, multiple):
    filename = upload.name[:200]
    if not title:
        return filename
    if not multiple:
        return title
    # Preserve the filename as far as possible within the document title limit.
    prefix_length = max(0, 200 - len(filename) - 3)
    return f'{title[:prefix_length]} — {filename}' if prefix_length else filename


def save_document_batch(*, project, user, data):
    versions = []
    stored_files = []
    try:
        with transaction.atomic():
            Project.objects.select_for_update().get(pk=project.pk)
            group = data.get('document_group')
            if group and group.project_id != project.pk:
                raise ValueError('Document group belongs to another project.')
            if data.get('new_group_name'):
                group = DocumentGroup.objects.create(project=project, name=data['new_group_name'], created_by=user)
            for upload in data['file']:
                document = ProjectDocument(
                    project=project, group=group,
                    created_by=user,
                    title=document_upload_title(data['title'], upload, len(data['file']) > 1),
                    description=data['description'],
                    category=data['category'],
                    client_visible=data['client_visible'],
                    requires_client_approval=data['requires_client_approval'],
                    required_approvals=data['required_approvals'],
                )
                document.full_clean()
                document.save()
                version = ProjectDocumentVersion(
                    document=document, version_number=1,
                    original_filename=upload.name,
                    notes=data['version_notes'], uploaded_by=user,
                )
                # Track the file before saving the row so a row/transaction failure
                # can remove only the private objects created by this attempt.
                version.file.save(upload.name, upload, save=False)
                stored_files.append((version.file.storage, version.file.name))
                version.save()
                record_activity(
                    organization=project.organization, project=project, actor=user,
                    event_type=ActivityEvent.Type.DOCUMENT_CREATED,
                    summary=f'{user.email} added "{document.title}".',
                    metadata={'document_id': document.pk, 'version_id': version.pk,
                              'version_number': version.version_number},
                )
                versions.append(version)
    except Exception:
        for storage, name in stored_files:
            try:
                storage.delete(name)
            except Exception:
                logger.exception('Could not remove a rolled-back document upload.')
        raise
    return versions
