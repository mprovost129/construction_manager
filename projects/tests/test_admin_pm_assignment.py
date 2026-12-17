from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.urls import reverse

from projects.access import can_manage_organization
from projects.forms import ProjectInternalAccessForm
from projects.models import (
    NotificationPreference,
    Organization,
    OrganizationMembership,
    ProjectInternalAccess,
)
from projects.services import document_internal_recipients
from projects.tests import test_messaging


class AdminProjectManagerAssignmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        test_messaging.ProjectMessagingTests.setUpTestData.__func__(cls)

    create_thread = test_messaging.ProjectMessagingTests.create_thread

    def test_checkbox_assigns_admin_and_routes_only_assigned_project_email(self):
        membership = self.organization.memberships.get(user=self.admin_user)
        url = reverse("projects:internal_access_update", args=[self.project.pk])
        self.client.force_login(self.staff_user)
        page = self.client.get(reverse("projects:people", args=[self.project.pk]))
        self.assertContains(page, "Assign as a project manager")
        self.assertIn(
            membership,
            page.context["internal_access_form"].fields["membership"].queryset,
        )
        response = self.client.post(
            url, {"membership": membership.pk, "is_project_manager": "on"}
        )
        self.assertEqual(response.status_code, 302)
        membership.refresh_from_db()
        self.assertEqual(membership.role, OrganizationMembership.Role.ADMIN)
        entry = ProjectInternalAccess.objects.get(
            project=self.project, membership=membership
        )
        self.assertTrue(
            entry.is_project_manager and entry.can_manage and entry.can_invite_clients
        )
        self.assertEqual([email.to for email in mail.outbox], [["admin@example.com"]])
        mail.outbox.clear()
        # Re-saving the same assignment does not resend the assignment email.
        self.client.post(url, {"membership": membership.pk, "is_project_manager": "on"})
        self.assertEqual(len(mail.outbox), 0)
        thread = self.create_thread()
        self.client.force_login(self.client_user)
        self.client.post(
            reverse("projects:message_thread", args=[self.project.pk, thread.pk]),
            {"body": "Please review our cabinet choice."},
        )
        recipients = {address for email in mail.outbox for address in email.to}
        self.assertEqual(recipients, {"admin@example.com", "staff@example.com"})
        self.assertIn("admin@example.com", document_internal_recipients(self.project))
        self.assertNotIn(
            "admin@example.com", document_internal_recipients(self.other_project)
        )
        # Clearing the PM checkbox removes routing, without demoting the admin.
        self.client.force_login(self.admin_user)
        self.client.post(url, {"membership": membership.pk})
        entry.refresh_from_db()
        self.assertFalse(entry.is_project_manager)
        self.assertNotIn(
            "admin@example.com", document_internal_recipients(self.project)
        )
        self.assertTrue(can_manage_organization(self.admin_user, self.organization))

    def test_inactive_external_and_other_company_members_cannot_be_assigned(self):
        other = Organization.objects.create(name="Other builder", slug="other-builder")
        outsider = get_user_model().objects.create_user(
            "outsider@example.com", "password"
        )
        foreign = OrganizationMembership.objects.create(
            organization=other, user=outsider, role="admin"
        )
        admin = self.organization.memberships.get(user=self.admin_user)
        admin.is_active = False
        admin.save()
        for membership in (
            foreign,
            admin,
            self.organization.memberships.get(user=self.client_user),
            self.organization.memberships.get(user=self.subcontractor),
        ):
            form = ProjectInternalAccessForm(
                {"membership": membership.pk, "is_project_manager": "on"},
                project=self.project,
            )
            self.assertFalse(form.is_valid())
            self.assertIn("membership", form.errors)

    def test_admin_pm_assignment_preserves_opt_out(self):
        membership = self.organization.memberships.get(user=self.admin_user)
        entry = ProjectInternalAccess.objects.create(
            project=self.project, membership=membership, receives_notifications=False
        )
        NotificationPreference.objects.create(
            project=self.project,
            user=self.admin_user,
            event_type=NotificationPreference.Event.PROJECT_ASSIGNMENTS,
            email_enabled=False,
        )
        self.client.force_login(self.admin_user)
        self.client.post(
            reverse("projects:internal_access_update", args=[self.project.pk]),
            {"membership": membership.pk, "is_project_manager": "on"},
        )
        entry.refresh_from_db()
        self.assertTrue(entry.is_project_manager)
        self.assertFalse(entry.receives_notifications)
        self.assertEqual(len(mail.outbox), 0)
