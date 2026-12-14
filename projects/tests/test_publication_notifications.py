import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from projects.document_alerts import send_document_batch_notification
from projects.models import (
    InAppNotification,
    NotificationPreference,
    OrganizationMembership,
)
from projects.services import (
    send_document_available_notification,
    send_selection_review_notification,
)
from projects.storage import private_document_storage
from projects.tests import grant_internal_access, test_documents, test_selections


class PublicationNotificationTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        directory = Path(tempfile.mkdtemp(prefix="publication-alerts-"))
        cls.addClassCleanup(shutil.rmtree, directory, ignore_errors=True)
        cls.enterClassContext(override_settings(PRIVATE_MEDIA_ROOT=directory))
        for name in ("base_location", "location", "base_url"):
            private_document_storage.__dict__.pop(name, None)

    @classmethod
    def setUpTestData(cls):
        test_selections.FinishSelectionTests.setUpTestData.__func__(cls)

    create_selection = test_selections.FinishSelectionTests.create_selection
    upload = test_documents.ProjectDocumentTests.upload
    create_document = test_documents.ProjectDocumentTests.create_document

    def setUp(self):
        self.pm = get_user_model().objects.create_user(
            "other-pm@example.com", "password"
        )
        OrganizationMembership.objects.create(
            organization=self.organization, user=self.pm, role="staff"
        )
        grant_internal_access(self.pm, self.project, is_project_manager=True)
        grant_internal_access(self.admin_user, self.project, is_project_manager=True)
        self.viewer = get_user_model().objects.create_user(
            "assigned-staff@example.com", "password"
        )
        OrganizationMembership.objects.create(
            organization=self.organization, user=self.viewer, role="staff"
        )
        grant_internal_access(
            self.viewer, self.project, can_manage=False, can_invite_clients=False
        )
        self.client.force_login(self.staff_user)
        self.request = RequestFactory().get("/")
        self.request.user = self.staff_user

    def recipients(self):
        return {address for message in mail.outbox for address in message.to}

    def clear_alerts(self):
        mail.outbox.clear()
        InAppNotification.objects.all().delete()

    def test_publish_notifies_both_other_managers_and_keeps_client_email_separate(self):
        selection, _ = self.create_selection()
        url = reverse(
            "projects:selection_publish", args=[self.project.pk, selection.pk]
        )
        note = "Please review the marked-up cabinet layout."
        self.assertEqual(
            self.client.post(url, {"message_to_client": note}).status_code, 302
        )
        expected = {
            self.client_user.email,
            self.second_client.email,
            self.pm.email,
            self.admin_user.email,
        }
        self.assertEqual(self.recipients(), expected)
        self.assertEqual(InAppNotification.objects.count(), 4)
        for pm in (self.pm, self.admin_user):
            alert = InAppNotification.objects.get(user=pm)
            self.assertIn("Selection sent to client", alert.title)
            self.assertIn(note, alert.message)
            self.assertIn(f"/selections/{selection.pk}/", alert.url_path)
        for message in mail.outbox:
            if self.client_user.email in message.to:
                self.assertNotIn(self.pm.email, message.to)
                self.assertNotIn(self.admin_user.email, message.to)
        before = len(mail.outbox)
        self.assertEqual(self.client.post(url, {}).status_code, 403)
        self.assertEqual(len(mail.outbox), before)

    def test_publish_respects_channels_and_assignment_opt_out(self):
        NotificationPreference.objects.create(
            project=self.project,
            user=self.pm,
            event_type="selections",
            email_enabled=False,
        )
        NotificationPreference.objects.create(
            project=self.project,
            user=self.admin_user,
            event_type="selections",
            in_app_enabled=False,
        )
        selection, _ = self.create_selection()
        send_selection_review_notification(self.request, selection)
        self.assertNotIn(self.pm.email, self.recipients())
        self.assertIn(self.admin_user.email, self.recipients())
        self.assertTrue(InAppNotification.objects.filter(user=self.pm).exists())
        self.assertFalse(
            InAppNotification.objects.filter(user=self.admin_user).exists()
        )
        self.clear_alerts()
        self.project.internal_access.filter(
            membership__user__in=[self.pm, self.admin_user]
        ).update(receives_notifications=False)
        send_selection_review_notification(self.request, selection)
        self.assertFalse(
            InAppNotification.objects.filter(
                user__in=[self.pm, self.admin_user]
            ).exists()
        )

    def test_unassigned_inactive_and_other_project_managers_are_excluded(self):
        selection, _ = self.create_selection()
        pm_access = self.project.internal_access.get(membership__user=self.pm)
        self.project.internal_access.filter(membership__user=self.admin_user).delete()
        grant_internal_access(
            self.admin_user, self.other_project, is_project_manager=True
        )
        for field, target in [
            ("is_active", pm_access),
            ("is_active", pm_access.membership),
            ("is_active", self.pm),
            ("is_project_manager", pm_access),
        ]:
            with self.subTest(target=type(target).__name__, field=field):
                setattr(target, field, False)
                target.save()
                self.clear_alerts()
                send_selection_review_notification(self.request, selection)
                self.assertEqual(
                    self.recipients(),
                    {self.client_user.email, self.second_client.email},
                )
                setattr(target, field, True)
                target.save()

    def test_document_batch_audiences_notify_managers_once_and_preserve_no_alerts(self):
        url = reverse("projects:document_create", args=[self.project.pk])
        managers = {self.pm.email, self.admin_user.email}
        clients = {self.client_user.email, self.second_client.email}
        for audience, visible, expected in [
            ("auto", True, managers | clients),
            ("clients", True, managers | clients),
            ("everyone", True, managers | clients | {self.viewer.email}),
            ("none", True, set()),
            ("staff", True, managers | {self.viewer.email}),
            ("auto", False, managers | {self.viewer.email}),
        ]:
            with self.subTest(audience=audience, visible=visible):
                self.clear_alerts()
                response = self.client.post(
                    url,
                    {
                        "category": "plan",
                        "client_visible": visible,
                        "notification_audience": audience,
                        "file": [self.upload("layout.pdf"), self.upload("details.pdf")],
                    },
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.recipients(), expected)
                self.assertEqual(len(mail.outbox), len(expected))
                self.assertEqual(InAppNotification.objects.count(), len(expected))
                self.assertTrue(all(len(message.to) == 1 for message in mail.outbox))
                for message in mail.outbox:
                    self.assertIn("layout", message.body)
                    self.assertIn("details", message.body)

    def test_document_version_notifies_managers_with_correct_link_and_preferences(self):
        document, _ = self.create_document()
        NotificationPreference.objects.create(
            project=self.project,
            user=self.pm,
            event_type="documents",
            email_enabled=False,
        )
        NotificationPreference.objects.create(
            project=self.project,
            user=self.admin_user,
            event_type="documents",
            in_app_enabled=False,
        )
        url = reverse(
            "projects:document_version_create", args=[self.project.pk, document.pk]
        )
        self.assertEqual(
            self.client.post(
                url,
                {"file": self.upload("revised.pdf"), "notification_audience": "auto"},
            ).status_code,
            302,
        )
        self.assertNotIn(self.pm.email, self.recipients())
        self.assertIn(self.admin_user.email, self.recipients())
        alert = InAppNotification.objects.get(user=self.pm)
        self.assertIn("Documents sent to client", alert.title)
        self.assertIn("version 2", alert.message)
        self.assertEqual(
            alert.url_path,
            reverse("projects:document_detail", args=[self.project.pk, document.pk]),
        )
        self.assertFalse(
            InAppNotification.objects.filter(user=self.admin_user).exists()
        )

    def test_shared_document_summary_does_not_include_private_files_or_unassigned_admins(
        self,
    ):
        public, public_version = self.create_document(title="Shared plan")
        private, private_version = self.create_document(
            title="Private supplier pricing", client_visible=False, approval=False
        )
        self.project.internal_access.filter(membership__user=self.admin_user).delete()
        send_document_batch_notification(
            self.request, [public_version, private_version], "clients"
        )
        self.assertEqual(
            self.recipients(),
            {self.client_user.email, self.second_client.email, self.pm.email},
        )
        self.assertTrue(
            all(private.title not in message.body for message in mail.outbox)
        )
        self.assertTrue(all(public.title in message.body for message in mail.outbox))

    def test_legacy_document_notification_routes_shared_files_to_managers(self):
        _, version = self.create_document()
        send_document_available_notification(self.request, version)
        self.assertIn(self.pm.email, self.recipients())
        self.assertIn(self.admin_user.email, self.recipients())

    def test_signature_request_notifies_managers_without_giving_them_signer_links(self):
        document, version = self.create_document(approval=False)
        response = self.client.post(
            reverse(
                "projects:document_signature_request",
                args=[
                    self.project.pk,
                    document.pk,
                    version.pk,
                ],
            ),
            {"signer": self.client_user.pk, "message": "Please sign the revised plan."},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            self.recipients(),
            {self.client_user.email, self.pm.email, self.admin_user.email},
        )
        for user in (self.pm, self.admin_user):
            alert = InAppNotification.objects.get(user=user)
            self.assertIn("Document sent for client signature", alert.title)
            self.assertEqual(
                alert.url_path,
                reverse(
                    "projects:document_detail", args=[self.project.pk, document.pk]
                ),
            )

    def test_client_email_failure_does_not_suppress_manager_awareness(self):
        selection, _ = self.create_selection()
        with patch("projects.services.send_notification_email", side_effect=[None, 1]):
            result = send_selection_review_notification(self.request, selection)
        self.assertIsNone(result)
        self.assertTrue(InAppNotification.objects.filter(user=self.pm).exists())
