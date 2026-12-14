"""Document upload summaries, limited to each recipient's project access."""
from django.contrib.auth import get_user_model
from django.urls import reverse

from .access import can_approve_for_project, can_use_project_documents
from .models import NotificationPreference, OrganizationMembership, ProjectMembership
from .services import deliver_project_notification

ALERT_CHOICES = (
    ('auto', 'Automatic — clients and project managers for shared files, assigned staff for internal files'),
    ('clients', 'Clients and assigned project managers'),
    ('staff', 'Assigned staff only'),
    ('everyone', 'Everyone on this project — clients and assigned staff'),
    ('none', 'No alerts'),
)


def send_document_batch_notification(request, versions, audience='auto'):
    versions = list(versions)
    if not versions or audience == 'none':
        return 0
    project = versions[0].document.project
    if any(v.document.project_id != project.pk for v in versions):
        raise ValueError('Document alerts must belong to one project.')
    if audience not in dict(ALERT_CHOICES):
        raise ValueError('Invalid document notification audience.')
    actor_id = request.user.pk if request and request.user.is_authenticated else None
    clients = get_user_model().objects.filter(
        project_memberships__project=project, project_memberships__is_active=True,
        project_memberships__role=OrganizationMembership.Role.CLIENT,
        project_memberships__client_access_type__in=(ProjectMembership.ClientAccessType.PRIMARY,
                                                   ProjectMembership.ClientAccessType.SIGNER),
        is_active=True,
    )
    staff = get_user_model().objects.filter(
        organization_memberships__organization=project.organization,
        organization_memberships__is_active=True,
        organization_memberships__role__in=OrganizationMembership.INTERNAL_ROLES,
        organization_memberships__project_access__project=project,
        organization_memberships__project_access__is_active=True,
        organization_memberships__project_access__receives_notifications=True,
        is_active=True,
    )
    manager_ids = set(project.internal_access.filter(
        is_active=True, is_project_manager=True, receives_notifications=True,
        membership__is_active=True,
        membership__role__in=OrganizationMembership.INTERNAL_ROLES,
        membership__organization=project.organization,
        membership__user__is_active=True,
    ).values_list('membership__user_id', flat=True))
    recipients = {}
    if audience in ('auto', 'clients', 'everyone'):
        recipients.update({u.pk: (u, True) for u in clients.distinct()})
    if audience in ('auto', 'staff', 'everyone'):
        recipients.update({u.pk: (u, can_approve_for_project(u, project)) for u in staff.distinct()})
    elif audience == 'clients':
        recipients.update({u.pk: (u, can_approve_for_project(u, project))
                           for u in staff.filter(pk__in=manager_ids).distinct()})
    results = []
    for user_id, (user, client_view) in recipients.items():
        if user_id == actor_id or not can_use_project_documents(user, project):
            continue
        visible = [v for v in versions if not client_view or v.document.client_visible]
        if audience == 'auto' and not client_view and user_id not in manager_ids:
            visible = [v for v in visible if not v.document.client_visible]
        if audience == 'clients':
            visible = [v for v in visible if v.document.client_visible]
        if not visible:
            continue
        group = visible[0].document.group
        same_group = group and all(v.document.group_id == group.pk for v in visible)
        if len(visible) == 1:
            path = reverse('projects:document_detail', args=(project.pk, visible[0].document_id))
            label = visible[0].document.title
        else:
            path = reverse('projects:document_list', args=(project.pk,))
            if same_group:
                path += f'?group={group.pk}'
            label = group.name if same_group else f'{len(visible)} documents'
        review = any(v.document.requires_client_approval for v in visible)
        title = f'{"Document review requested" if review else "Documents uploaded"} — {project.name}: {label}'
        message = 'The following documents are available in ' + project.name + ':\n\n'
        shared_with_client = (not client_view and user_id in manager_ids
                              and audience in ('auto', 'clients', 'everyone')
                              and all(v.document.client_visible for v in visible))
        if shared_with_client:
            title = f'Documents sent to client — {project.name}: {label}'
            message = 'The following documents were shared in the client portal for ' + project.name + ':\n\n'
        message += '\n'.join(f'• {v.document.title} (version {v.version_number})' for v in visible)
        if review:
            message += '\n\nOpen each document to review its approval request.'
        # Separate delivery prevents client emails from exposing staff addresses.
        results.append(deliver_project_notification(
            request=request, project=project, event_type=NotificationPreference.Event.DOCUMENTS,
            title=title, message=message, url_path=path, recipient_list=[user.email],
        ))
    return None if any(result is None for result in results) else sum(results)
