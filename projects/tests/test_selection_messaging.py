import json
import uuid
from unittest.mock import patch

from django.core import mail
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from projects.client_preview import SESSION_KEY
from projects.models import (
    ConversationMessage,
    ConversationThread,
    FinishSelection,
    InAppNotification,
    MessageReceipt,
    NotificationPreference,
)
from projects.staff_access import visible_notifications
from projects.tests import test_selections


class SelectionMessagingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        test_selections.FinishSelectionTests.setUpTestData.__func__(cls)

    def setUp(self):
        self.selection, self.option = test_selections.FinishSelectionTests.create_selection(self, status='open')
        self.detail = reverse('projects:selection_detail', args=[self.project.pk, self.selection.pk])
        self.send_url = reverse('projects:selection_message_send', args=[self.project.pk, self.selection.pk])
        self.client.force_login(self.client_user)

    def send(self, body='Can this countertop have a rounded edge?', **extra):
        return self.client.post(self.send_url, {'body': body, 'submission_id': str(uuid.uuid4()), **extra})

    def test_client_question_pm_reply_one_thread_and_targeted_delivery(self):
        self.assertContains(self.client.get(self.detail), 'Questions &amp; answers')
        self.assertFalse(ConversationThread.objects.exists())
        response = self.send()
        self.assertRedirects(response, self.detail + '#selection-messages')
        thread = ConversationThread.objects.get(selection=self.selection)
        self.assertEqual(thread.project, self.project)
        self.assertEqual([e.to for e in mail.outbox], [[self.staff_user.email]])
        self.assertIn(self.detail + '#selection-messages', mail.outbox[0].body)
        self.assertEqual(set(InAppNotification.objects.values_list('user_id', flat=True)), {self.staff_user.pk})
        self.selection.refresh_from_db()
        self.assertEqual(self.selection.status, 'open')
        self.assertIsNone(self.selection.chosen_option_id)
        self.client.force_login(self.staff_user)
        self.assertContains(self.client.get(reverse('projects:selection_list', args=[self.project.pk])), 'New message')
        response = self.send('Yes, that edge is available.')
        self.assertRedirects(response, self.detail + '#selection-messages')
        self.assertEqual(ConversationThread.objects.count(), 1)
        self.assertEqual(thread.messages.count(), 2)
        self.assertEqual(set(mail.outbox[-1].to), {self.client_user.email, self.second_client.email})
        self.assertNotIn(self.admin_user.email, mail.outbox[-1].to)
        self.client.force_login(self.client_user)
        self.assertContains(self.client.get(self.detail), 'Yes, that edge is available.')
        self.assertContains(self.client.get(reverse('projects:message_list', args=[self.project.pk])), thread.subject)

    def test_repeat_submission_does_not_duplicate_or_renotify(self):
        token = str(uuid.uuid4())
        self.send(submission_id=token)
        self.send(submission_id=token)
        self.assertEqual(ConversationMessage.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        other, _ = test_selections.FinishSelectionTests.create_selection(self, status='open', number=2)
        url = reverse('projects:selection_message_send', args=[self.project.pk, other.pk])
        self.assertEqual(self.client.post(url, {'body': 'Wrong row', 'submission_id': token}).status_code, 403)
        self.assertEqual(ConversationThread.objects.count(), 1)

    def test_invalid_and_unsafe_input_is_not_published(self):
        response = self.send(' ')
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'Message cannot be blank', status_code=400)
        self.assertFalse(ConversationThread.objects.exists())
        self.send(body_html='<p><strong>Safe question</strong></p><script>alert(1)</script><img src=x onerror=alert(1)>')
        message = ConversationMessage.objects.get()
        self.assertIn('<strong>Safe question</strong>', message.body_html)
        self.assertNotIn('script', message.body_html)
        self.assertNotIn('onerror', message.body_html)

    def test_authorization_draft_cross_project_and_csrf(self):
        draft, _ = test_selections.FinishSelectionTests.create_selection(self, number=2)
        draft_url = reverse('projects:selection_message_send', args=[self.project.pk, draft.pk])
        self.assertEqual(self.client.post(draft_url, {'body': 'Hidden draft'}).status_code, 404)
        other, _ = test_selections.FinishSelectionTests.create_selection(self, project=self.other_project, status='open')
        mixed = reverse('projects:selection_message_send', args=[self.project.pk, other.pk])
        self.assertEqual(self.client.post(mixed, {'body': 'Other project'}).status_code, 404)
        for user in (self.accountant, self.subcontractor):
            self.client.force_login(user)
            self.assertIn(self.send().status_code, (403, 404))
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.client_user)
        self.assertEqual(csrf.post(self.send_url, {'body': 'No CSRF'}).status_code, 403)
        self.assertFalse(ConversationMessage.objects.exists())

    def test_receipts_and_deep_links_return_to_selection(self):
        self.send()
        thread = ConversationThread.objects.get()
        thread_url = reverse('projects:message_thread', args=[self.project.pk, thread.pk])
        self.assertRedirects(self.client.get(thread_url), self.detail + '#selection-messages')
        self.client.force_login(self.staff_user)
        response = self.client.get(self.detail)
        token = response.context['selection_messages'][0].seen_token
        receipt_url = reverse('projects:message_receipts', args=[self.project.pk, thread.pk])
        self.assertEqual(self.client.post(receipt_url, json.dumps({'seen': [token], 'messages': []}), content_type='application/json').status_code, 200)
        self.assertIsNotNone(MessageReceipt.objects.get().seen_at)
        self.client.force_login(self.client_user)
        self.assertContains(self.client.get(self.detail), 'Seen')
        self.client.logout()
        response = self.client.get(self.detail)
        self.assertIn('next=', response.url)
        self.assertIn(self.detail, response.url)

    def test_archive_or_draft_hides_threads_receipts_and_notifications(self):
        self.send('PRIVATE SELECTION QUESTION')
        thread = ConversationThread.objects.get()
        self.client.force_login(self.staff_user)
        for changes in ({'archived_at': timezone.now()}, {'archived_at': None, 'status': 'draft', 'opened_at': None, 'opened_by': None}):
            FinishSelection.all_objects.filter(pk=self.selection.pk).update(**changes)
            self.assertFalse(visible_notifications(self.staff_user).filter(conversation_thread=thread).exists())
            self.assertNotContains(self.client.get(reverse('projects:message_list', args=[self.project.pk])), 'PRIVATE SELECTION QUESTION')
            self.assertEqual(self.client.get(reverse('projects:message_thread', args=[self.project.pk, thread.pk])).status_code, 404)
            self.assertEqual(self.client.post(reverse('projects:message_receipts', args=[self.project.pk, thread.pk]), '{}', content_type='application/json').status_code, 404)

    def test_revoked_client_and_preview_cannot_send_or_read_receipts(self):
        self.client.force_login(self.staff_user)
        self.send('Client reply requested')
        self.project.project_memberships.filter(user=self.client_user).update(is_active=False)
        self.client.force_login(self.client_user)
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        self.assertFalse(visible_notifications(self.client_user).exists())
        self.client.force_login(self.admin_user)
        session = self.client.session
        session[SESSION_KEY] = self.project.pk
        session.save()
        self.assertEqual(self.send().status_code, 403)
        self.assertNotContains(self.client.get(self.detail), 'data-seen-token=')

    def test_preferences_and_email_failure_preserve_conversation(self):
        NotificationPreference.objects.create(project=self.project, user=self.staff_user, event_type='messages', email_enabled=False, in_app_enabled=False)
        self.send()
        self.assertFalse(mail.outbox)
        self.assertFalse(InAppNotification.objects.exists())
        self.assertEqual(MessageReceipt.objects.count(), 1)
        self.client.force_login(self.staff_user)
        with patch('projects.services.send_notification_email', return_value=None):
            response = self.send('Saved even without email')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ConversationMessage.objects.count(), 2)
        self.assertEqual(InAppNotification.objects.count(), 2)

    def test_close_reopen_and_selected_selection_keep_history(self):
        self.send()
        thread = ConversationThread.objects.get()
        self.client.force_login(self.staff_user)
        close = reverse('projects:message_status', args=[self.project.pk, thread.pk, 'close'])
        self.client.post(close)
        self.assertEqual(self.send().status_code, 403)
        self.client.post(reverse('projects:message_status', args=[self.project.pk, thread.pk, 'reopen']))
        self.assertEqual(self.send().status_code, 302)
        selected, _ = test_selections.FinishSelectionTests.create_selection(self, status='selected', number=2)
        url = reverse('projects:selection_message_send', args=[self.project.pk, selected.pk])
        self.assertEqual(self.client.post(url, {'body': 'Follow-up after choosing'}).status_code, 302)

    def test_copy_selection_starts_without_customer_conversation(self):
        self.send()
        self.client.force_login(self.staff_user)
        response = self.client.post(reverse('projects:selection_copy', args=[self.project.pk, self.selection.pk]), {'title': 'New kitchen'})
        self.assertEqual(response.status_code, 302)
        copied = FinishSelection.objects.get(title='New kitchen')
        self.assertFalse(ConversationThread.objects.filter(selection=copied).exists())
        self.assertEqual(ConversationThread.objects.count(), 1)

    def test_message_history_is_paginated_with_latest_page_default(self):
        self.send()
        thread = ConversationThread.objects.get()
        ConversationMessage.objects.bulk_create([ConversationMessage(thread=thread, author=self.staff_user, body=f'Follow up {i}') for i in range(45)])
        response = self.client.get(self.detail)
        self.assertEqual(response.context['selection_message_page'].number, 2)
        self.assertEqual(len(response.context['selection_messages']), 6)
        response = self.client.get(self.detail, {'message_page': 1})
        self.assertEqual(len(response.context['selection_messages']), 40)
