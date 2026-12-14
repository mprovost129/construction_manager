"""Separate staff awareness alerts when material is published to a client."""

from .models import OrganizationMembership


def publication_manager_recipients(project, *, actor=None, client_recipients=()):
    assignments = project.internal_access.filter(
        is_active=True,
        is_project_manager=True,
        receives_notifications=True,
        membership__organization=project.organization,
        membership__is_active=True,
        membership__role__in=OrganizationMembership.INTERNAL_ROLES,
        membership__user__is_active=True,
    )
    if actor is not None:
        assignments = assignments.exclude(membership__user_id=actor.pk)
    client_emails = {email.casefold() for email in client_recipients}
    return sorted(
        {
            email
            for email in assignments.values_list("membership__user__email", flat=True)
            if email.casefold() not in client_emails
        }
    )


def notify_publication_managers(
    *,
    request,
    project,
    event_type,
    title,
    message,
    url_path,
    client_recipients=(),
    selection_note=None,
):
    from .services import deliver_project_notification

    recipients = publication_manager_recipients(
        project,
        actor=getattr(request, "user", None),
        client_recipients=client_recipients,
    )
    if not recipients:
        return 0
    return deliver_project_notification(
        request=request,
        project=project,
        event_type=event_type,
        title=title,
        message=message,
        url_path=url_path,
        recipient_list=recipients,
        selection_note=selection_note,
    )
