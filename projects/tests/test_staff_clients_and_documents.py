from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from projects.access import (
    can_manage_organization,
    can_manage_project,
    can_view_project_budget,
)
from projects.models import (
    ActivityEvent,
    ChoiceDocument,
    OrganizationMembership,
    ProjectInvitation,
    ProjectMembership,
    SelectionTemplateReplacement,
)
from projects.selection_template_updates import undo_replacement
from projects.selection_templates import copy_template, load_template
from projects.staff_access import staff_projects
from projects.tests import test_selection_templates as fixtures
from projects.tests import test_template_updates


def pdf(name):
    return SimpleUploadedFile(
        name, b"%PDF-1.4 " + name.encode(), content_type="application/pdf"
    )


class StaffClientTests(TestCase):
    def setUp(self):
        fixtures.SelectionTemplateTests.setUp(self)
        self.owner = get_user_model().objects.create_user(
            "owner@example.test", "password"
        )
        self.member = OrganizationMembership.objects.create(
            organization=self.org, user=self.owner, role="admin"
        )
        self.people = reverse("projects:people", args=[self.project.pk])
        self.assign = reverse("projects:assign_staff_client", args=[self.project.pk])
        self.payload = {"member": self.member.pk, "confirm": "on"}
        self.detail = reverse(
            "projects:selection_detail", args=[self.project.pk, self.selection.pk]
        )
        self.publish = reverse(
            "projects:selection_publish", args=[self.project.pk, self.selection.pk]
        )
        self.choose = reverse(
            "projects:selection_choose", args=[self.project.pk, self.selection.pk]
        )

    def test_owner_uses_existing_login_and_records_client_decision(self):
        self.assertContains(self.client.get(self.people), "Assign staff as client")
        self.assertRedirects(self.client.post(self.assign, self.payload), self.people)
        self.assertTrue(can_manage_organization(self.owner, self.org))
        self.assertTrue(can_manage_project(self.owner, self.target))
        self.assertFalse(can_manage_project(self.owner, self.project))
        self.assertFalse(can_view_project_budget(self.owner, self.project))
        self.assertFalse(staff_projects(self.owner).filter(pk=self.project.pk).exists())
        self.assertFalse(ProjectInvitation.objects.exists())
        self.assertTrue(
            ActivityEvent.objects.filter(
                project=self.project, actor=self.admin, event_type="client_joined"
            ).exists()
        )
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        self.assertEqual(self.client.post(self.publish, {}).status_code, 403)
        self.client.force_login(self.manager)
        self.assertEqual(self.client.post(self.publish, {}).status_code, 302)
        self.assertIn(
            self.owner.email,
            [address for message in mail.outbox for address in message.to],
        )
        self.client.force_login(self.owner)
        response = self.client.get(self.detail)
        self.assertContains(response, "choosing as the primary client")
        self.assertNotContains(response, "Estimated cost")
        self.assertNotContains(response, "Void request")
        self.assertEqual(
            self.client.post(self.choose, {"option": self.option.pk}).status_code, 302
        )
        self.selection.refresh_from_db()
        self.assertEqual(self.selection.selected_by, self.owner)
        self.assertEqual(self.selection.status, "selected")
        self.assertEqual(self.selection.chosen_option, self.option)
        self.assertTrue(
            ActivityEvent.objects.filter(
                actor=self.owner, event_type=ActivityEvent.Type.SELECTION_CHOSEN
            ).exists()
        )

    def test_assignment_requires_another_admin_and_active_same_company_member(self):
        self.client.force_login(self.manager)
        self.assertNotContains(self.client.get(self.people), "Assign staff as client")
        self.assertEqual(self.client.post(self.assign, self.payload).status_code, 403)
        response = self.client.post(
            reverse("projects:invite_client", args=[self.project.pk]),
            {"email": self.owner.email},
        )
        self.assertContains(response, "team member")
        self.assertFalse(ProjectInvitation.objects.exists())
        self.client.force_login(self.admin)
        self.client.post(self.assign, {"member": self.member.pk})
        for user in [self.admin, self.outsider, self.manager, self.customer]:
            self.client.post(
                self.assign,
                {"member": user.organization_memberships.get().pk, "confirm": "on"},
            )
        self.member.is_active = False
        self.member.save()
        self.client.post(self.assign, self.payload)
        self.assertFalse(self.project.project_memberships.exists())

    def test_staff_customer_has_no_internal_project_access(self):
        self.member.role = "staff"
        self.member.save()
        self.client.post(self.assign, self.payload)
        self.project.description = "Secret project description"
        self.project.save()
        self.client.force_login(self.owner)
        landing = self.client.get(reverse("projects:detail", args=[self.project.pk]))
        self.assertContains(landing, "Primary client access")
        for text in [
            "Secret project description",
            "People &amp; access",
            "Project financials",
            "Delete project",
        ]:
            self.assertNotContains(landing, text)
        self.assertEqual(self.client.get(self.people).status_code, 403)
        self.assertEqual(
            self.client.get(
                reverse("projects:detail", args=[self.target.pk])
            ).status_code,
            404,
        )
        self.assertFalse(staff_projects(self.owner).exists())
        self.assertNotContains(
            self.client.get(
                reverse("projects:notification_settings", args=[self.project.pk])
            ),
            "Project assignments",
        )
        self.client.force_login(self.admin)
        self.assertEqual(
            self.client.post(
                reverse("projects:internal_access_update", args=[self.project.pk]),
                {"membership": self.member.pk, "is_project_manager": "on"},
            ).status_code,
            302,
        )
        self.assertFalse(
            self.project.internal_access.filter(
                membership=self.member, is_active=True
            ).exists()
        )

    def test_pending_or_existing_primary_cannot_be_replaced(self):
        ProjectInvitation.objects.create(
            project=self.project, invited_by=self.admin, email="other@example.test"
        )
        self.client.post(self.assign, self.payload)
        self.assertFalse(self.project.project_memberships.exists())
        self.client.post(
            reverse("projects:assign_staff_client", args=[self.target.pk]), self.payload
        )
        self.assertEqual(self.target.project_memberships.get().user, self.customer)

    def test_revocation_and_restore_do_not_change_company_role(self):
        self.client.post(self.assign, self.payload)
        assignment = self.project.project_memberships.get()

        def toggle(action):
            return self.client.post(
                reverse(
                    "projects:project_member_access",
                    args=[self.project.pk, assignment.pk, action],
                )
            )

        toggle("revoke")
        self.assertTrue(can_manage_project(self.owner, self.project))
        self.client.force_login(self.manager)
        self.assertEqual(toggle("restore").status_code, 403)
        self.client.force_login(self.owner)
        self.assertEqual(toggle("restore").status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(toggle("restore").status_code, 302)
        assignment.refresh_from_db()
        self.assertTrue(assignment.is_active)
        self.member.refresh_from_db()
        self.assertEqual(self.member.role, "admin")


class MultipleChoiceDocumentTests(TestCase):
    setUp = fixtures.SelectionTemplateTests.setUp
    make_template = fixtures.SelectionTemplateTests.make_template
    url = fixtures.SelectionTemplateTests.url
    replace = test_template_updates.TemplateUpdateTests.replace

    def edit(self, **fields):
        url = reverse(
            "projects:selection_option_edit",
            args=[self.project.pk, self.selection.pk, self.option.pk],
        )
        return self.client.post(
            url,
            {"name": "Oak", "price": "600", "cost": "123", "sort_order": 0, **fields},
        )

    def test_append_view_download_and_remove_individual_documents(self):
        before = self.option.attachment.name
        self.assertEqual(
            self.edit(attachment=[pdf("layout.pdf"), pdf("handles.pdf")]).status_code,
            302,
        )
        self.option.refresh_from_db()
        self.assertEqual(self.option.attachment.name, before)
        first, second = self.option.documents.all()
        self.assertEqual(
            self.edit(
                **{f"remove_document_{first.pk}": "on", "remove_attachment": "on"}
            ).status_code,
            302,
        )
        self.option.refresh_from_db()
        self.assertFalse(self.option.attachment)
        self.assertEqual(self.option.documents.get(), second)
        args = [self.project.pk, self.selection.pk, self.option.pk, second.pk]
        url = reverse("projects:selection_choice_document", args=args)
        ProjectMembership.objects.create(
            user=self.customer, project=self.project, role="client"
        )
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.admin)
        self.client.post(reverse("projects:selection_publish", args=args[:2]), {})
        self.client.force_login(self.customer)
        detail = self.client.get(reverse("projects:selection_detail", args=args[:2]))
        self.assertContains(detail, "handles.pdf")
        self.assertContains(detail, url)
        self.assertNotContains(detail, "layout.pdf")
        self.assertContains(
            self.client.get(reverse("projects:selection_list", args=args[:1])), url
        )
        for query, disposition in [("", "inline"), ("?download=1", "attachment")]:
            result = self.client.get(url + query)
            self.assertTrue(result["Content-Disposition"].startswith(disposition))
            self.assertIn("no-store", result["Cache-Control"])
            self.assertEqual(
                b"".join(result.streaming_content), b"%PDF-1.4 handles.pdf"
            )
            result.close()
        self.selection.refresh_from_db()
        self.assertIsNone(self.selection.chosen_option_id)
        self.project.project_memberships.update(is_active=False)
        self.assertIn(self.client.get(url).status_code, (403, 404))
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url + "?download=1").status_code, 404)

    def test_create_multiple_validate_all_and_rollback_failed_uploads(self):
        url = reverse(
            "projects:selection_option_create",
            args=[self.project.pk, self.selection.pk],
        )
        self.assertContains(self.client.get(url), 'name="attachment" multiple')
        self.assertEqual(
            self.client.post(
                url,
                dict(
                    name="Birch",
                    price=1,
                    cost=1,
                    sort_order=1,
                    attachment=[pdf("first.pdf"), pdf("second.pdf")],
                ),
            ).status_code,
            302,
        )
        other = self.selection.options.get(name="Birch")
        self.assertTrue(other.attachment)
        self.assertEqual(other.documents.get().filename, "second.pdf")
        mismatch = reverse(
            "projects:selection_choice_document",
            args=[
                self.project.pk,
                self.selection.pk,
                self.option.pk,
                other.documents.get().pk,
            ],
        )
        self.assertEqual(self.client.get(mismatch).status_code, 404)
        self.assertContains(
            self.edit(attachment=[pdf("good.pdf"), pdf("bad.exe")]),
            "Unsupported file type",
        )
        self.assertContains(
            self.edit(attachment=[pdf(f"{n}.pdf") for n in range(11)]), "up to 10"
        )
        self.assertFalse(self.option.documents.exists())
        before = {p for p in Path(self.media_dir.name).rglob("*") if p.is_file()}
        with patch.object(
            ChoiceDocument, "save", side_effect=RuntimeError("test failure")
        ):
            with self.assertRaises(RuntimeError):
                self.edit(attachment=[pdf("rollback.pdf")])
        self.assertEqual(
            before, {p for p in Path(self.media_dir.name).rglob("*") if p.is_file()}
        )

    def test_template_copy_load_and_replacement_undo(self):
        self.edit(attachment=[pdf("layout.pdf"), pdf("colors.pdf")])
        template = self.make_template()
        row = template.rows.get()
        option = row.options.get()
        edit = self.url("option_edit", "builder", template.pk, row.pk, option.pk)
        self.assertEqual(
            self.client.post(
                edit,
                dict(
                    name="Oak",
                    price=600,
                    sort_order=0,
                    attachment=[pdf("trim.pdf"), pdf("hardware.pdf")],
                ),
            ).status_code,
            302,
        )
        self.assertEqual(option.documents.count(), 4)
        media = self.url(
            "media",
            "builder",
            template.pk,
            row.pk,
            option.pk,
            option.documents.first().media_kind,
        )
        self.assertContains(
            self.client.get(self.url("detail", "builder", template.pk)), media
        )
        response = self.client.get(media)
        self.assertEqual(response.status_code, 200)
        response.close()
        clone = copy_template(template, self.admin, "New copy")
        load_template(clone, self.target, self.admin, clone.rows.all())
        loaded = self.target.finish_selections.get().options.get()
        self.assertEqual(loaded.documents.count(), 4)
        self.assertNotEqual(
            loaded.documents.first().file.name, option.documents.first().file.name
        )
        loaded.documents.first().delete()
        template.refresh_from_db()
        result = self.replace(template)
        undo_replacement(
            SelectionTemplateReplacement.objects.get(pk=result.backup_id), self.admin
        )
        self.assertEqual(
            self.target.finish_selections.get().options.get().documents.count(), 3
        )
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(media).status_code, 404)
