"""Persistent client selection notes; unread state belongs to each notification recipient."""
from django.db.models import Exists, OuterRef, Subquery

from .access import can_use_selections, is_project_client
from .models import InAppNotification, SelectionClientNote


def unread_note_alerts(user, project):
    if not is_project_client(user, project) or not can_use_selections(user, project) or getattr(user, '_client_preview_project_id', None):
        return InAppNotification.objects.none()
    return user.in_app_notifications.filter(
        project=project, read_at__isnull=True, selection_note__isnull=False,
        selection_note__selection__project=project, selection_note__selection__archived_at__isnull=True,
    ).exclude(selection_note__selection__status='draft').select_related('selection_note__selection')


def note_context(user, selection):
    alerts = InAppNotification.objects.filter(user=user, selection_note=OuterRef('pk'), read_at__isnull=True)
    if getattr(user, '_client_preview_project_id', None):
        alerts = alerts.none()
    return {'selection_notes': SelectionClientNote.objects.filter(selection=selection).select_related('created_by').annotate(
        is_unread=Exists(alerts), unread_alert_id=Subquery(alerts.values('pk')[:1]),
    )}
