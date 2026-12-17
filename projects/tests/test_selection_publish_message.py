from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.core import mail
from django.db import connection
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from projects.deadlines import send_deadline
from projects.models import (
    FinishSelection,
    InAppNotification,
    NotificationPreference,
    SelectionClientNote,
)
from projects.services import send_selection_review_notification
from projects.tests import test_selections


class SelectionPublishMessageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        test_selections.FinishSelectionTests.setUpTestData.__func__(cls)

    def setUp(self):
        self.selection, self.option = (
            test_selections.FinishSelectionTests.create_selection(self)
        )
        self.url = reverse(
            "projects:selection_publish", args=[self.project.pk, self.selection.pk]
        )
        self.client.force_login(self.staff_user)

    def test_publish_preview_and_note_in_first_notification_only(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Message to client")
        self.assertContains(response, self.client_user.email)
        self.assertFalse(mail.outbox)
        note = "Please review the island finish.\nLet me know by Friday."
        description = self.selection.description
        response = self.client.post(self.url, {"message_to_client": note})
        self.assertEqual(response.status_code, 302)
        self.selection.refresh_from_db()
        self.assertEqual(self.selection.description, description)
        self.assertEqual(self.selection.status, FinishSelection.Status.OPEN)
        self.assertIn(note, mail.outbox[0].body)
        self.assertIn(
            reverse(
                "projects:selection_detail", args=[self.project.pk, self.selection.pk]
            ),
            mail.outbox[0].body,
        )
        alerts = InAppNotification.objects.filter(project=self.project)
        self.assertTrue(alerts.exists())
        self.assertTrue(all(note in item.message for item in alerts))
        count = len(mail.outbox)
        self.assertEqual(
            self.client.post(self.url, {"message_to_client": note}).status_code, 403
        )
        self.assertEqual(len(mail.outbox), count)
        # Both manual and scheduled reminders use this shared deadline sender.
        mail.outbox.clear()
        alerts.delete()
        self.assertGreater(send_deadline(self.selection, today=timezone.localdate()), 0)
        self.assertTrue(mail.outbox)
        self.assertTrue(all(note not in item.body for item in mail.outbox))
        self.assertFalse(
            InAppNotification.objects.filter(message__contains=note).exists()
        )
        # Reopen notifications cannot recover/replay the original publishing note.
        mail.outbox.clear()
        request = RequestFactory().get("/")
        request.user = self.staff_user
        send_selection_review_notification(request, self.selection)
        self.assertNotIn(note, mail.outbox[0].body)

    def test_blank_note_keeps_existing_publish_flow(self):
        response = self.client.post(self.url, {"message_to_client": "   "})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("Message to client:", mail.outbox[0].body)

    def test_invalid_note_preserved_without_publishing(self):
        note = "a" * 5001
        response = self.client.post(self.url, {"message_to_client": note})
        self.assertContains(response, "at most 5000 characters")
        self.assertEqual(response.context["form"]["message_to_client"].value(), note)
        self.selection.refresh_from_db()
        self.assertEqual(self.selection.status, FinishSelection.Status.DRAFT)
        self.assertFalse(mail.outbox)

    def test_missing_options_preserves_note(self):
        self.option.delete()
        response = self.client.post(
            self.url, {"message_to_client": "Keep this draft note"}
        )
        self.assertContains(response, "Add at least one option")
        self.assertContains(response, "Keep this draft note")
        self.assertFalse(mail.outbox)

    def test_client_cannot_open_or_submit_publish_form(self):
        self.client.force_login(self.client_user)
        for method in ("get", "post"):
            self.assertEqual(getattr(self.client, method)(self.url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_note_is_plain_text_and_escaped_in_notifications(self):
        note = '<script>alert("unsafe")</script>'
        self.client.post(self.url, {"message_to_client": note})
        self.assertIn(note, mail.outbox[0].body)
        self.client.force_login(self.client_user)
        response = self.client.get(reverse("projects:notification_list"))
        self.assertNotContains(response, note)
        self.assertContains(response, "&lt;script&gt;")

    def test_note_is_visible_on_selection_and_dashboard_without_opening_email(self):
        note = 'Please check the island edge before choosing.'
        self.client.post(self.url, {'message_to_client': note})
        saved = SelectionClientNote.objects.get(selection=self.selection)
        self.assertEqual(saved.body, note)
        self.assertEqual(saved.created_by, self.staff_user)
        self.client.force_login(self.client_user)
        dashboard = self.client.get(reverse('projects:detail', args=[self.project.pk]))
        self.assertContains(dashboard, 'Unread selection notes')
        detail = reverse('projects:selection_detail', args=[self.project.pk, self.selection.pk])
        response = self.client.get(detail)
        self.assertContains(response, note)
        self.assertContains(response, 'New note')
        self.assertContains(response, 'Mark note read')
        for view in ('list', 'cards'):
            response = self.client.get(reverse('projects:selection_list', args=[self.project.pk]), {'view': view})
            self.assertContains(response, 'New note')
        alert = InAppNotification.objects.get(user=self.client_user, selection_note=saved)
        # Looking at the project does not silently dismiss notes.
        self.assertIsNone(alert.read_at)
        self.client.post(reverse('projects:notification_mark_read', args=[alert.pk]))
        self.assertNotContains(self.client.get(reverse('projects:detail', args=[self.project.pk])), 'Unread selection notes')
        self.assertContains(self.client.get(detail), note)
        self.assertNotContains(self.client.get(detail), 'Mark note read')
        self.assertEqual(SelectionClientNote.objects.count(), 1)

    def test_note_persists_with_email_disabled_and_with_all_alerts_disabled(self):
        preference = NotificationPreference.objects.create(user=self.client_user, project=self.project, event_type='selections', email_enabled=False)
        self.client.post(self.url, {'message_to_client': 'Portal first'})
        self.assertFalse(any(self.client_user.email in message.to for message in mail.outbox))
        self.assertTrue(InAppNotification.objects.filter(user=self.client_user, selection_note__body='Portal first').exists())
        preference.in_app_enabled = False
        preference.save()
        selection, _ = test_selections.FinishSelectionTests.create_selection(self, number=2)
        self.client.post(reverse('projects:selection_publish', args=[self.project.pk, selection.pk]), {'message_to_client': 'Still saved on the selection'})
        self.assertFalse(InAppNotification.objects.filter(user=self.client_user, selection_note__selection=selection).exists())
        self.client.force_login(self.client_user)
        self.assertContains(self.client.get(reverse('projects:selection_detail', args=[self.project.pk, selection.pk])), 'Still saved on the selection')

    def test_email_failure_does_not_lose_note(self):
        with patch('projects.services.send_notification_email', return_value=None):
            response = self.client.post(self.url, {'message_to_client': 'Keep this in the portal'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(SelectionClientNote.objects.filter(body='Keep this in the portal').exists())
        self.assertTrue(InAppNotification.objects.filter(selection_note__body='Keep this in the portal').exists())

    def test_note_and_alert_hidden_after_revocation_or_selection_removal(self):
        self.client.post(self.url, {'message_to_client': 'Private selection note'})
        self.client.force_login(self.client_user)
        detail = reverse('projects:selection_detail', args=[self.project.pk, self.selection.pk])
        for field, value in [('status', 'draft'), ('archived_at', timezone.now())]:
            changes = {field: value}
            if field == 'status':
                changes.update(opened_by=None, opened_at=None)
            FinishSelection.all_objects.filter(pk=self.selection.pk).update(**changes)
            self.assertEqual(self.client.get(detail).status_code, 404)
            self.assertNotContains(self.client.get(reverse('projects:detail', args=[self.project.pk])), 'Read note')
            self.assertNotContains(self.client.get(reverse('projects:notification_list')), 'Private selection note')
            FinishSelection.all_objects.filter(pk=self.selection.pk).update(status='open', archived_at=None, opened_by=self.staff_user, opened_at=timezone.now())
        self.project.project_memberships.filter(user=self.client_user).update(is_active=False)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertNotContains(self.client.get(reverse('projects:notification_list')), 'Private selection note')

    def test_mark_read_is_private_and_staff_preview_cannot_dismiss_client_note(self):
        self.client.post(self.url, {'message_to_client': 'Private receipt'})
        alert = InAppNotification.objects.get(user=self.client_user, selection_note__isnull=False)
        url = reverse('projects:notification_mark_read', args=[alert.pk])
        self.client.force_login(self.second_client)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.client.force_login(self.staff_user)
        self.assertEqual(self.client.post(url).status_code, 404)
        from projects.selection_notes import note_context, unread_note_alerts
        self.staff_user._client_preview_project_id = self.project.pk
        self.assertFalse(unread_note_alerts(self.staff_user, self.project).exists())
        self.assertFalse(note_context(self.staff_user, self.selection)['selection_notes'].get().is_unread)
        alert.refresh_from_db()
        self.assertIsNone(alert.read_at)

    def test_saved_note_html_is_escaped_and_blank_does_not_create_note(self):
        self.client.post(self.url, {'message_to_client': '<script>alert(1)</script>'})
        self.client.force_login(self.client_user)
        response = self.client.get(reverse('projects:selection_detail', args=[self.project.pk, self.selection.pk]))
        self.assertNotContains(response, '<script>alert(1)</script>')
        self.assertContains(response, '&lt;script&gt;')
        self.client.force_login(self.staff_user)
        selection, _ = test_selections.FinishSelectionTests.create_selection(self, number=2)
        self.client.post(reverse('projects:selection_publish', args=[self.project.pk, selection.pk]), {'message_to_client': '   '})
        self.assertFalse(selection.client_notes.exists())

    def test_recover_historical_notes_deduplicates_and_preserves_read_state(self):
        path = reverse('projects:selection_detail', args=[self.project.pk, self.selection.pk])
        alerts = []
        for user in (self.client_user, self.second_client):
            alerts.append(InAppNotification.objects.create(user=user, project=self.project, event_type='selections', title='Selection requested', message='Selection ready\nMessage to client:\nEarlier note\n', url_path=path, read_at=timezone.now() if user == self.second_client else None))
        wrong = InAppNotification.objects.create(user=self.client_user, project=self.other_project, event_type='selections', title='Wrong project', message='Selection ready\nMessage to client:\nDo not recover\n', url_path=path)
        migration = import_module('projects.migrations.0058_selection_client_notes')
        from types import SimpleNamespace
        migration.recover_saved_notes(apps, SimpleNamespace(connection=connection))
        migration.recover_saved_notes(apps, SimpleNamespace(connection=connection))
        self.assertEqual(SelectionClientNote.objects.count(), 1)
        note = SelectionClientNote.objects.get()
        self.assertEqual(note.body, 'Earlier note')
        self.assertIsNone(note.created_by_id)
        for alert in alerts:
            alert.refresh_from_db()
            self.assertEqual(alert.selection_note_id, note.pk)
            self.assertEqual(alert.url_path, path + '#selection-notes')
        self.assertIsNone(alerts[0].read_at)
        self.assertIsNotNone(alerts[1].read_at)
        wrong.refresh_from_db()
        self.assertIsNone(wrong.selection_note_id)
        self.assertFalse(mail.outbox)
