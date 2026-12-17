import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from projects.client_preview import SESSION_KEY
from projects.forms import ConversationReplyForm
from projects.message_attachments import MessageAttachmentField
from projects.models import (
    ConversationMessage,
    ConversationThread,
    MessageAttachment,
    ProjectMembership,
)
from projects.tests import (
    test_messaging,
    test_selection_messaging,
    test_staff_messaging,
)


def pdf(name="Marked-up plan.pdf"):
    return SimpleUploadedFile(
        name, b"%PDF-1.4\nmarked-up PDF", content_type="application/pdf"
    )


class PrivateMediaMixin:
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.media = Path(directory.name)
        override = override_settings(PRIVATE_MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)


class ProjectAttachmentTests(PrivateMediaMixin, TestCase):
    setUpTestData = classmethod(
        test_messaging.ProjectMessagingTests.setUpTestData.__func__
    )
    create_thread = test_messaging.ProjectMessagingTests.create_thread

    def send(self, thread=None, **overrides):
        data = {
            "subject": "Plan revisions",
            "body": "Please review my changes.",
            "submission_id": str(uuid.uuid4()),
            "attachments": [pdf()],
        }
        data.update(overrides)
        url = (
            reverse("projects:message_thread", args=[self.project.pk, thread.pk])
            if thread
            else reverse("projects:message_create", args=[self.project.pk])
        )
        return self.client.post(url, data)

    def test_client_uploads_multiple_pdfs_pm_opens_and_downloads(self):
        self.client.force_login(self.client_user)
        response = self.send(attachments=[pdf(), pdf("Notes.pdf")])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(MessageAttachment.objects.count(), 2)
        attachment = MessageAttachment.objects.first()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.staff_user.email])
        self.assertIn("Marked-up plan.pdf", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].attachments, [])
        for user in (self.client_user, self.staff_user):
            self.client.force_login(user)
            page = self.client.get(response.url)
            self.assertContains(page, "Marked-up plan.pdf")
            self.assertContains(page, "multipart/form-data")
            view = self.client.get(attachment.get_absolute_url())
            self.assertEqual(view.status_code, 200)
            self.assertEqual(view["Content-Type"], "application/pdf")
            self.assertTrue(view["Content-Disposition"].startswith("inline;"))
            self.assertEqual(
                b"".join(view.streaming_content), b"%PDF-1.4\nmarked-up PDF"
            )
            view.close()
            download = self.client.get(attachment.get_absolute_url() + "?download=1")
            self.assertTrue(download["Content-Disposition"].startswith("attachment;"))
            download.close()

    def test_attachment_only_reply_and_retry_are_exactly_once(self):
        self.client.force_login(self.client_user)
        thread = self.create_thread()
        token = str(uuid.uuid4())
        for _ in range(2):
            self.assertEqual(
                self.send(
                    thread, body="", body_html="<p><br></p>", submission_id=token
                ).status_code,
                302,
            )
        self.assertEqual(thread.messages.count(), 2)
        self.assertEqual(MessageAttachment.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_private_access_revoked_project_archived_and_signed_out(self):
        self.client.force_login(self.client_user)
        self.send()
        attachment = MessageAttachment.objects.get()
        url = attachment.get_absolute_url()
        mixed = reverse(
            "projects:message_attachment", args=[self.other_project.pk, attachment.pk]
        )
        self.assertEqual(self.client.get(mixed).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse("projects:staff_message_attachment", args=[attachment.pk])
            ).status_code,
            404,
        )
        self.client.force_login(self.subcontractor)
        self.assertIn(self.client.get(url).status_code, (403, 404))
        self.client.force_login(self.client_user)
        ProjectMembership.objects.filter(
            project=self.project, user=self.client_user
        ).update(is_active=False)
        for suffix in ("", "?download=1", "?inline=1"):
            self.assertEqual(self.client.get(url + suffix).status_code, 404)
        self.client.logout()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("next=", response.url)

    def test_invalid_batch_saves_nothing_and_keeps_text(self):
        self.client.force_login(self.client_user)
        for invalid in (
            SimpleUploadedFile("script.html", b"<script>unsafe</script>"),
            SimpleUploadedFile("fake.pdf", b"<html>not pdf</html>"),
        ):
            response = self.send(attachments=[pdf(), invalid])
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Please review my changes.")
            self.assertFalse(ConversationThread.objects.exists())
            self.assertFalse(MessageAttachment.objects.exists())
        self.assertFalse(list(self.media.rglob("*")))
        self.assertEqual(len(mail.outbox), 0)

    def test_count_and_size_limits_apply_to_every_file(self):
        field = MessageAttachmentField()
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            field.clean([pdf() for _ in range(6)])
        big = pdf()
        big.size = 26 * 1024 * 1024
        with self.assertRaises(ValidationError):
            field.clean([pdf(), big])
        files = [pdf() for _ in range(3)]
        for f in files:
            f.size = 20 * 1024 * 1024
        with self.assertRaises(ValidationError):
            field.clean(files)
        form = ConversationReplyForm({"body": ""})
        self.assertFalse(form.is_valid())

    def test_storage_failure_rolls_back_message_and_previously_saved_files(self):
        self.client.force_login(self.client_user)
        from projects.storage import PrivateDocumentStorage

        original = PrivateDocumentStorage._save
        calls = []

        def fail_second(storage, name, content):
            calls.append(name)
            if len(calls) == 2:
                raise OSError("Synthetic storage failure")
            return original(storage, name, content)

        with patch.object(PrivateDocumentStorage, "_save", fail_second):
            response = self.send(attachments=[pdf(), pdf("second.pdf")])
            self.assertContains(response, "Your message was not sent.")
        self.assertFalse(ConversationMessage.objects.exists())
        self.assertFalse(ConversationThread.objects.exists())
        self.assertFalse(MessageAttachment.objects.exists())
        self.assertFalse([p for p in self.media.rglob("*") if p.is_file()])
        self.assertEqual(len(mail.outbox), 0)

    def test_client_preview_can_view_but_cannot_upload(self):
        self.client.force_login(self.client_user)
        self.send()
        attachment = MessageAttachment.objects.get()
        self.client.force_login(self.staff_user)
        session = self.client.session
        session[SESSION_KEY] = self.project.pk
        session.save()
        response = self.client.get(attachment.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        response.close()
        self.assertEqual(self.send().status_code, 403)


class SelectionAttachmentTests(PrivateMediaMixin, TestCase):
    setUpTestData = test_selection_messaging.SelectionMessagingTests.__dict__[
        "setUpTestData"
    ]

    def setUp(self):
        super().setUp()
        test_selection_messaging.SelectionMessagingTests.setUp(self)

    def test_returned_pdf_stays_with_selection_and_hidden_selection_blocks_it(self):
        response = self.client.post(
            self.send_url, {"body": "My markup", "attachments": [pdf()]}
        )
        self.assertEqual(response.status_code, 302)
        attachment = MessageAttachment.objects.get()
        self.assertEqual(
            attachment.project_message.thread.selection_id, self.selection.pk
        )
        self.assertContains(self.client.get(self.detail), "Marked-up plan.pdf")
        self.selection.refresh_from_db()
        self.assertEqual(self.selection.status, "open")
        self.assertIsNone(self.selection.chosen_option_id)
        self.selection.status = "draft"
        self.selection.opened_at = None
        self.selection.opened_by = None
        self.selection.save()
        self.assertEqual(
            self.client.get(attachment.get_absolute_url()).status_code, 404
        )


class StaffAttachmentTests(PrivateMediaMixin, TestCase):
    user = test_staff_messaging.StaffMessagingTests.user
    compose_url = test_staff_messaging.StaffMessagingTests.compose_url
    data = test_staff_messaging.StaffMessagingTests.data
    create_thread = test_staff_messaging.StaffMessagingTests.create_thread
    detail_url = test_staff_messaging.StaffMessagingTests.detail_url

    def setUp(self):
        super().setUp()
        test_staff_messaging.StaffMessagingTests.setUp(self)

    def test_staff_files_only_for_current_conversation_participants(self):
        thread = self.create_thread(attachments=[pdf()])
        attachment = MessageAttachment.objects.get()
        self.client.force_login(self.receiver)
        response = self.client.get(attachment.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        response.close()
        self.client.post(
            self.detail_url(thread), self.data(attachments=[pdf("Reply.pdf")])
        )
        self.assertEqual(MessageAttachment.objects.count(), 2)
        for user in (self.customer, self.admin, self.unassigned, self.outsider):
            self.client.force_login(user)
            self.assertEqual(
                self.client.get(attachment.get_absolute_url()).status_code, 404
            )
        thread.participants.filter(user=self.receiver).delete()
        self.client.force_login(self.receiver)
        self.assertEqual(
            self.client.get(attachment.get_absolute_url()).status_code, 404
        )
