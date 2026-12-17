"""Admin approval for an existing employee acting as a customer on one project."""

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.http import require_POST

from .access import can_manage_organization
from .models import ActivityEvent, OrganizationMembership, Project, ProjectMembership
from .services import record_activity


def team(project):
    return project.organization.memberships.filter(
        role__in=OrganizationMembership.INTERNAL_ROLES,
    )


def check_assignment(actor, project, member):
    if (
        not can_manage_organization(actor, project.organization)
        or member.user_id == actor.pk
    ):
        raise PermissionDenied(
            "Another company administrator must approve staff client access."
        )
    if not member.is_active or not member.user.is_active or member.user.is_superuser:
        return "Choose an active team member."
    if project.internal_access.filter(membership=member, is_active=True).exists():
        return "Revoke this person's internal assignment on this job before making them the client."
    if project.project_memberships.filter(
        role="client", client_access_type="primary", is_active=True
    ).exists():
        return "This project already has a primary client."
    if (
        project.invitations.filter(
            accepted_at__isnull=True,
            revoked_at__isnull=True,
            expires_at__gt=timezone.now(),
        )
        .filter(
            Q(role="client", client_access_type="primary")
            | Q(email__iexact=member.user.email)
        )
        .exists()
    ):
        return "Revoke the pending client invitation before assigning this team member."
    return None


class StaffClientForm(forms.Form):
    member = forms.ModelChoiceField(
        queryset=None, label="Team member", empty_label="Choose a team member"
    )
    confirm = forms.BooleanField(
        label="Approve this person as the primary client for this project"
    )

    def __init__(self, *args, project, actor, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["member"].queryset = (
            team(project)
            .filter(is_active=True, user__is_active=True, user__is_superuser=False)
            .exclude(user=actor)
            .select_related("user")
        )
        self.fields["member"].label_from_instance = lambda m: (
            f"{m.user.get_full_name()} ({m.user.email})"
            if m.user.get_full_name()
            else m.user.email
        )


@login_required
@require_POST
@transaction.atomic
def assign(request, pk):
    from .views import people_project_or_404

    project = people_project_or_404(request.user, pk)
    if not can_manage_organization(request.user, project.organization):
        raise PermissionDenied
    project = Project.objects.select_for_update().get(pk=project.pk)
    form = StaffClientForm(request.POST, project=project, actor=request.user)
    if not form.is_valid():
        messages.error(
            request,
            "Choose another active team member and confirm primary client access.",
        )
        return redirect("projects:people", pk=pk)
    member = (
        team(project)
        .select_for_update()
        .select_related("user")
        .get(pk=form.cleaned_data["member"].pk)
    )
    error = check_assignment(request.user, project, member)
    if project.project_memberships.filter(user=member.user).exists():
        error = "This person already has a project record. Review or restore their access below."
    if error:
        messages.error(request, error)
        return redirect("projects:people", pk=pk)
    membership = ProjectMembership.objects.create(
        project=project,
        user=member.user,
        role="client",
        client_access_type="primary",
        invited_by=request.user,
    )
    record_activity(
        organization=project.organization,
        project=project,
        actor=request.user,
        event_type=ActivityEvent.Type.CLIENT_JOINED,
        summary=f"{request.user.email} approved {member.user.email} as primary client using their team login.",
        metadata={
            "membership_id": membership.pk,
            "staff_client_id": member.user_id,
            "client_access_type": "primary",
        },
    )
    messages.success(
        request,
        f"{member.user.email} can now make client decisions on this project using their existing login.",
    )
    return redirect("projects:people", pk=pk)
