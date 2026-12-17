import json
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from projects.client_preview import SESSION_KEY
from projects.message_receipts import record_project_delivery
from projects.models import MessageReceipt, ProjectInternalAccess, StaffMessage
from projects.tests import test_messaging, test_staff_messaging


class ProjectReceiptTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        test_messaging.ProjectMessagingTests.setUpTestData.__func__(cls)

    create_thread = test_messaging.ProjectMessagingTests.create_thread

    def setUp(self):
        self.thread = self.create_thread(author=self.staff_user)
        self.message = self.thread.messages.get()
        record_project_delivery(self.message)
        self.detail = reverse(
            "projects:message_thread", args=[self.project.pk, self.thread.pk]
        )
        self.url = reverse(
            "projects:message_receipts", args=[self.project.pk, self.thread.pk]
        )

    def token(self):
        response = self.client.get(self.detail)
        return list(response.context["thread_messages"])[0].seen_token

    def exchange(self, tokens=(), ids=()):
        return self.client.post(
            self.url,
            json.dumps({"seen": list(tokens), "messages": list(ids)}),
            content_type="application/json",
        )

    def test_actual_send_creates_receipt_and_email_failure_does_not_mean_app_failure(
        self,
    ):
        self.client.force_login(self.staff_user)
        with patch("projects.services.send_notification_email", return_value=None):
            response = self.client.post(self.detail, {"body": "New reply"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            MessageReceipt.objects.filter(project_message__thread=self.thread).count(),
            2,
        )
        receipt = MessageReceipt.objects.latest("pk")
        self.assertEqual(receipt.recipient, self.client_user)
        self.assertIsNone(receipt.seen_at)
        self.assertContains(self.client.get(self.detail), "Delivered")

    def test_login_get_and_notification_reads_do_not_mark_seen(self):
        self.client.force_login(self.client_user)
        token = self.token()
        self.client.post(reverse("projects:notification_mark_all_read"))
        receipt = MessageReceipt.objects.get(project_message=self.message)
        self.assertIsNone(receipt.seen_at)
        self.assertEqual(self.exchange([token]).status_code, 200)
        receipt.refresh_from_db()
        first_seen = receipt.seen_at
        self.assertIsNotNone(first_seen)
        self.exchange([token])
        receipt.refresh_from_db()
        self.assertEqual(receipt.seen_at, first_seen)
        self.client.force_login(self.staff_user)
        data = self.exchange(ids=[self.message.pk]).json()["messages"][
            str(self.message.pk)
        ]
        self.assertEqual(data["label"], "Seen")
        self.assertIn(self.client_user.email, data["recipients"][0])

    def test_only_author_can_poll_receipts_and_only_recipient_can_acknowledge(self):
        self.client.force_login(self.client_user)
        token = self.token()
        self.assertEqual(self.exchange(ids=[self.message.pk]).json()["messages"], {})
        self.client.force_login(self.admin_user)
        self.assertEqual(
            self.exchange([token], [self.message.pk]).json()["messages"], {}
        )
        self.assertIsNone(MessageReceipt.objects.get().seen_at)
        self.client.force_login(self.client_user)
        self.exchange([token + "invalid"])
        self.assertIsNone(MessageReceipt.objects.get().seen_at)
        wrong_thread = self.create_thread(
            author=self.staff_user, subject="Other thread"
        )
        self.url = reverse(
            "projects:message_receipts", args=[self.project.pk, wrong_thread.pk]
        )
        self.exchange([token])
        self.assertIsNone(MessageReceipt.objects.get().seen_at)

    def test_revoked_client_preview_and_unauthenticated_requests_cannot_record_seen(
        self,
    ):
        self.client.force_login(self.client_user)
        token = self.token()
        self.project.project_memberships.filter(user=self.client_user).update(
            is_active=False
        )
        self.assertEqual(self.exchange([token]).status_code, 404)
        self.client.force_login(self.admin_user)
        session = self.client.session
        session[SESSION_KEY] = self.project.pk
        session.save()
        self.assertNotContains(self.client.get(self.detail), "data-message-receipts")
        self.assertEqual(self.exchange([token]).status_code, 403)
        self.client.logout()
        self.assertEqual(self.exchange([token]).status_code, 302)
        self.assertIsNone(MessageReceipt.objects.get().seen_at)

    @override_settings(TURNSTILE_FORMS_ENABLED=True)
    def test_receipt_endpoint_keeps_csrf_without_interactive_captcha(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.client_user)
        response = browser.get(self.detail)
        token = list(response.context["thread_messages"])[0].seen_token
        body = json.dumps({"seen": [token]})
        self.assertEqual(
            browser.post(self.url, body, content_type="application/json").status_code,
            403,
        )
        response = browser.post(
            self.url,
            body,
            content_type="application/json",
            HTTP_X_CSRFTOKEN=browser.cookies["csrftoken"].value,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(MessageReceipt.objects.get().seen_at)
        # Actual reply forms still require their existing CAPTCHA.
        self.assertEqual(
            browser.post(
                self.detail,
                {"body": "Blocked"},
                HTTP_X_CSRFTOKEN=browser.cookies["csrftoken"].value,
            ).status_code,
            403,
        )

    def test_historical_message_not_retroactively_claimed_seen_and_payload_bounded(
        self,
    ):
        MessageReceipt.objects.all().delete()
        self.client.force_login(self.client_user)
        response = self.client.get(self.detail)
        self.assertFalse(
            hasattr(list(response.context["thread_messages"])[0], "seen_token")
        )
        self.client.force_login(self.staff_user)
        self.assertEqual(
            self.exchange(ids=[self.message.pk]).json()["messages"][
                str(self.message.pk)
            ]["label"],
            "Sent",
        )
        for data in (
            {"seen": ["x"] * 101},
            {"messages": [True]},
            {"messages": [2**64]},
            [],
        ):
            self.assertEqual(
                self.client.post(
                    self.url, json.dumps(data), content_type="application/json"
                ).status_code,
                400,
            )


class StaffReceiptTests(TestCase):
    def setUp(self):
        test_staff_messaging.StaffMessagingTests.setUp(self)

    user = test_staff_messaging.StaffMessagingTests.user
    compose_url = test_staff_messaging.StaffMessagingTests.compose_url
    data = test_staff_messaging.StaffMessagingTests.data
    create_thread = test_staff_messaging.StaffMessagingTests.create_thread
    detail_url = test_staff_messaging.StaffMessagingTests.detail_url

    def test_general_and_project_chats_track_individual_recipients(self):
        for project in (False, True):
            self.client.force_login(self.sender)
            thread = self.create_thread(
                project=project, recipients=[self.receiver.pk, self.admin.pk]
            )
            message = thread.messages.get()
            self.assertEqual(message.receipts.count(), 2)
            url = reverse("projects:staff_message_receipts", args=[thread.pk])
            self.client.force_login(self.receiver)
            page = self.client.get(self.detail_url(thread))
            token = list(page.context["thread_messages"])[0].seen_token
            self.assertFalse(message.receipts.filter(seen_at__isnull=False).exists())
            self.client.post(
                url, json.dumps({"seen": [token]}), content_type="application/json"
            )
            self.client.force_login(self.sender)
            response = self.client.post(
                url,
                json.dumps({"messages": [message.pk]}),
                content_type="application/json",
            )
            self.assertEqual(
                response.json()["messages"][str(message.pk)]["label"], "Seen by 1 of 2"
            )
            self.client.force_login(self.admin)
            token = list(
                self.client.get(self.detail_url(thread)).context["thread_messages"]
            )[0].seen_token
            self.client.post(
                url, json.dumps({"seen": [token]}), content_type="application/json"
            )
            self.client.force_login(self.sender)
            response = self.client.post(
                url,
                json.dumps({"messages": [message.pk]}),
                content_type="application/json",
            )
            self.assertEqual(
                response.json()["messages"][str(message.pk)]["label"], "Seen"
            )

    def test_private_receipts_deny_nonparticipants_and_revoked_staff(self):
        thread = self.create_thread(project=True)
        message = thread.messages.get()
        url = reverse("projects:staff_message_receipts", args=[thread.pk])
        self.client.force_login(self.receiver)
        token = list(
            self.client.get(self.detail_url(thread)).context["thread_messages"]
        )[0].seen_token
        for user in (self.admin, self.customer, self.outsider):
            self.client.force_login(user)
            self.assertEqual(
                self.client.post(
                    url, "{}", content_type="application/json"
                ).status_code,
                404,
            )
        ProjectInternalAccess.objects.filter(
            project=self.project, membership__user=self.receiver
        ).update(is_active=False)
        self.client.force_login(self.receiver)
        self.assertEqual(
            self.client.post(
                url, json.dumps({"seen": [token]}), content_type="application/json"
            ).status_code,
            404,
        )
        self.assertIsNone(message.receipts.get().seen_at)

    def test_paginated_and_new_messages_are_not_marked_by_an_older_page_token(self):
        thread = self.create_thread()
        original = thread.messages.get()
        from projects.staff_messaging import queue_notifications

        for index in range(51):
            message = StaffMessage.objects.create(
                thread=thread, author=self.sender, body=f"Later {index}"
            )
            queue_notifications(message)
        self.client.force_login(self.receiver)
        page = self.client.get(self.detail_url(thread))
        rendered = list(page.context["thread_messages"])
        self.assertEqual(len(rendered), 50)
        self.assertNotIn(original.pk, [m.pk for m in rendered])
        url = reverse("projects:staff_message_receipts", args=[thread.pk])
        self.client.post(
            url,
            json.dumps({"seen": [rendered[0].seen_token]}),
            content_type="application/json",
        )
        self.assertEqual(
            MessageReceipt.objects.filter(seen_at__isnull=False).count(), 1
        )
        self.assertIsNone(original.receipts.get().seen_at)
