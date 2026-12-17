"""Internal conversations require current company, project and participant access."""
from django.contrib.auth import get_user_model
from django.db.models import Q

from .access import internal_organizations_for_user, projects_for_user
from .models import InAppNotification, OrganizationMembership, StaffThread


def staff_projects(user):
    projects = projects_for_user(user).filter(organization__in=internal_organizations_for_user(user)).exclude(
        pk__in=user.project_memberships.filter(role='client', is_active=True).values('project_id')
    )
    if user.is_superuser:
        return projects
    admins = OrganizationMembership.objects.filter(user=user, is_active=True, role='admin').values('organization_id')
    return projects.filter(Q(organization_id__in=admins) | Q(
        internal_access__membership__user=user, internal_access__membership__is_active=True,
        internal_access__membership__role__in=OrganizationMembership.INTERNAL_ROLES,
        internal_access__is_active=True)).distinct()


def staff_recipients(organization, project=None):
    memberships = OrganizationMembership.objects.filter(
        organization=organization, is_active=True, role__in=OrganizationMembership.INTERNAL_ROLES)
    if project:
        memberships = memberships.exclude(
            user_id__in=project.project_memberships.filter(role='client', is_active=True).values('user_id')
        ).filter(
            Q(role=OrganizationMembership.Role.ADMIN)
            | Q(project_access__project=project, project_access__is_active=True))
    return get_user_model().objects.filter(is_active=True, pk__in=memberships.values('user_id')).order_by('first_name', 'last_name', 'email')


def staff_threads(user):
    if not user.is_authenticated or not user.is_active or getattr(user, '_client_preview_project_id', None):
        return StaffThread.objects.none()
    return StaffThread.objects.filter(
        organization__in=internal_organizations_for_user(user), participants__user=user,
    ).filter(Q(project__isnull=True) | Q(project__in=staff_projects(user)))


def visible_notifications(user):
    from .selection_messaging import visible_conversations
    from .models import ConversationThread
    if not user.is_authenticated or not user.is_active or getattr(user, '_client_preview_project_id', None):
        return InAppNotification.objects.none()
    # These alerts were sent only to primary clients or assigned PMs. Recheck
    # their current project role as well as selection visibility on every read.
    messaging_projects = projects_for_user(user)
    if not user.is_superuser:
        messaging_projects = messaging_projects.filter(
            Q(project_memberships__user=user, project_memberships__is_active=True,
              project_memberships__role='client', project_memberships__client_access_type='primary')
            | Q(organization__memberships__user=user, organization__memberships__is_active=True,
                organization__memberships__role__in=tuple(r for r in OrganizationMembership.INTERNAL_ROLES if r != 'accountant'))
            | Q(internal_access__membership__user=user, internal_access__membership__is_active=True,
                internal_access__is_active=True, internal_access__is_project_manager=True)
        )
    return user.in_app_notifications.filter(
        Q(conversation_thread__isnull=True) | Q(conversation_thread__in=visible_conversations(
            ConversationThread.objects.filter(project__in=messaging_projects)
        ))).filter(
        Q(staff_thread__isnull=True) | Q(staff_thread__in=staff_threads(user))).filter(
        Q(project__isnull=True) | Q(project__deleted_at__isnull=True)).filter(
        Q(selection_note__isnull=True) | Q(
            selection_note__selection__project__in=projects_for_user(user),
            selection_note__selection__archived_at__isnull=True,
        )).exclude(selection_note__selection__status='draft')
