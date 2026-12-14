import hashlib
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from projects.forms import ProjectDocumentCreateForm
from projects.models import (
    ActivityEvent,
    DocumentDecision,
    DocumentGroup,
    DocumentSignatureEvent,
    DocumentSignatureRequest,
    InAppNotification,
    NotificationPreference,
    Organization,
    OrganizationMembership,
    Project,
    ProjectDocument,
    ProjectDocumentVersion,
    ProjectInternalAccess,
    ProjectMembership,
)
from projects.storage import private_document_storage
from projects.tests import grant_internal_access


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ProjectDocumentTests(TestCase):
    def test_new_staff_upload_defaults_to_internal_only(self):
        self.assertFalse(ProjectDocument().client_visible)
        self.assertFalse(ProjectDocumentCreateForm()['client_visible'].value())

    def test_private_file_boundary_for_clients_signers_unassigned_and_revoked_users(self):
        document, version = self.create_document(client_visible=False, approval=False)
        urls = (
            reverse('projects:document_detail', args=(self.project.pk, document.pk)),
            reverse('projects:document_download', args=(self.project.pk, document.pk, version.pk)),
        )
        for access_type in ProjectMembership.ClientAccessType.values:
            ProjectMembership.objects.filter(user=self.client_user).update(client_access_type=access_type)
            self.client.force_login(self.client_user)
            for url in urls:
                with self.subTest(access_type=access_type, url=url):
                    self.assertEqual(self.client.get(url).status_code, 404)
        outsider = get_user_model().objects.create_user('outsider@example.com', 'password')
        self.client.force_login(outsider)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404)
        # Revocation takes effect in an existing session, including shared files.
        document.client_visible = True
        document.save(update_fields=['client_visible'])
        self.client.force_login(self.client_user)
        ProjectMembership.objects.filter(user=self.client_user).update(is_active=False)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404)
        self.client.logout()
        for url in urls:
            self.assertIn(self.client.get(url).status_code, (302, 404))

    @classmethod
    def setUpClass(cls):
        cls.private_media_directory = Path(tempfile.mkdtemp(prefix='project-documents-'))
        cls.private_media_override = override_settings(
            PRIVATE_MEDIA_ROOT=cls.private_media_directory
        )
        cls.private_media_override.enable()
        for attribute in ('base_location', 'location', 'base_url'):
            private_document_storage.__dict__.pop(attribute, None)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.private_media_override.disable()
        for attribute in ('base_location', 'location', 'base_url'):
            private_document_storage.__dict__.pop(attribute, None)
        shutil.rmtree(cls.private_media_directory, ignore_errors=True)

    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(
            name='Example Builders', slug='example-builders'
        )
        cls.project = Project.objects.create(
            organization=cls.organization,
            name='Oak Street',
            status=Project.Status.ACTIVE,
        )
        cls.other_project = Project.objects.create(
            organization=cls.organization, name='Pine Street'
        )
        cls.admin_user = get_user_model().objects.create_user(
            'admin@example.com', 'password'
        )
        cls.staff_user = get_user_model().objects.create_user(
            'staff@example.com', 'password'
        )
        cls.accountant = get_user_model().objects.create_user(
            'accountant@example.com', 'password'
        )
        cls.client_user = get_user_model().objects.create_user(
            'client@example.com', 'password'
        )
        cls.subcontractor = get_user_model().objects.create_user(
            'sub@example.com', 'password'
        )
        for user, role in (
            (cls.admin_user, OrganizationMembership.Role.ADMIN),
            (cls.staff_user, OrganizationMembership.Role.STAFF),
            (cls.accountant, OrganizationMembership.Role.ACCOUNTANT),
            (cls.client_user, OrganizationMembership.Role.CLIENT),
            (cls.subcontractor, OrganizationMembership.Role.SUBCONTRACTOR),
        ):
            OrganizationMembership.objects.create(
                organization=cls.organization, user=user, role=role
            )
        for user, role in (
            (cls.client_user, OrganizationMembership.Role.CLIENT),
            (cls.subcontractor, OrganizationMembership.Role.SUBCONTRACTOR),
        ):
            ProjectMembership.objects.create(
                project=cls.project, user=user, role=role
            )
        grant_internal_access(cls.staff_user, cls.project, cls.other_project, is_project_manager=True)
        grant_internal_access(
            cls.accountant,
            cls.project,
            cls.other_project,
            can_manage=False,
            can_invite_clients=False,
        )

    def upload(self, name='plan.pdf', content=b'%PDF-1.4 test'):
        return SimpleUploadedFile(name, content, content_type='application/pdf')

    def create_document(
        self,
        *,
        client_visible=True,
        approval=True,
        title='Foundation plan',
        description='',
        category=ProjectDocument.Category.PLAN,
        filename='plan.pdf',
        project=None,
    ):
        document = ProjectDocument.objects.create(
            project=project or self.project,
            title=title,
            description=description,
            category=category,
            client_visible=client_visible,
            requires_client_approval=approval,
            created_by=self.admin_user,
        )
        version = ProjectDocumentVersion.objects.create(
            document=document,
            version_number=1,
            file=self.upload(filename),
            original_filename=filename,
            uploaded_by=self.admin_user,
        )
        return document, version

    def test_document_list_searches_title_description_and_filename(self):
        target, _ = self.create_document(
            title='Second floor elevations',
            description='Issued for millwork coordination.',
            filename='elevation-set.pdf',
        )
        self.create_document(title='Foundation details')
        self.client.force_login(self.staff_user)
        url = reverse('projects:document_list', args=(self.project.pk,))

        for search in ('Second floor', 'millwork coordination', 'elevation-set'):
            with self.subTest(search=search):
                response = self.client.get(url, {'q': search})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(list(response.context['documents']), [target])
                self.assertContains(response, 'Issued for millwork coordination')

    def test_document_list_filters_category_and_internal_visibility(self):
        shared_plan, _ = self.create_document(title='Shared plan')
        internal_contract, _ = self.create_document(
            title='Internal contract',
            category=ProjectDocument.Category.CONTRACT,
            client_visible=False,
            approval=False,
        )
        self.client.force_login(self.admin_user)
        url = reverse('projects:document_list', args=(self.project.pk,))

        category_response = self.client.get(
            url,
            {'category': ProjectDocument.Category.CONTRACT},
        )
        self.assertEqual(
            list(category_response.context['documents']),
            [internal_contract],
        )

        visibility_response = self.client.get(url, {'visibility': 'shared'})
        self.assertEqual(
            list(visibility_response.context['documents']),
            [shared_plan],
        )

    def test_client_search_cannot_reveal_internal_document(self):
        self.create_document(
            title='Internal bid comparison',
            description='Confidential vendor analysis blue-spruce.',
            client_visible=False,
            approval=False,
        )
        self.client.force_login(self.client_user)
        response = self.client.get(
            reverse('projects:document_list', args=(self.project.pk,)),
            {'q': 'blue-spruce', 'visibility': 'internal'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context['documents']), [])
        self.assertEqual(response.context['document_visibility'], '')
        self.assertContains(response, 'No documents match these filters')

    def test_document_list_paginates_and_keeps_filters(self):
        for number in range(21):
            self.create_document(
                title=f'Permit drawing {number:02d}',
                approval=False,
            )
        self.client.force_login(self.staff_user)
        url = reverse('projects:document_list', args=(self.project.pk,))

        first_page = self.client.get(
            url,
            {'q': 'Permit', 'category': ProjectDocument.Category.PLAN},
        )
        self.assertEqual(len(first_page.context['documents']), 20)
        self.assertContains(first_page, 'Page 1 of 2')
        self.assertContains(first_page, 'q=Permit&amp;category=plan&amp;page=2')

        second_page = self.client.get(
            url,
            {
                'q': 'Permit',
                'category': ProjectDocument.Category.PLAN,
                'page': 2,
            },
        )
        self.assertEqual(len(second_page.context['documents']), 1)

    def test_admin_uploads_private_document_and_notifies_client(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse('projects:document_create', args=(self.project.pk,)),
            {
                'title': 'Foundation plan',
                'category': ProjectDocument.Category.PLAN,
                'client_visible': 'on',
                'requires_client_approval': 'on',
                'file': self.upload(),
                'version_notes': 'Issued for client review.',
            },
        )

        document = ProjectDocument.objects.get()
        version = document.versions.get()
        self.assertRedirects(
            response,
            reverse(
                'projects:document_detail', args=(self.project.pk, document.pk)
            ),
        )
        self.assertEqual(version.version_number, 1)
        self.assertTrue(Path(version.file.path).is_file())
        self.assertTrue(
            str(Path(version.file.path).resolve()).startswith(
                str(self.private_media_directory.resolve())
            )
        )
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual({address for message in mail.outbox for address in message.to},
                         {self.client_user.email, self.staff_user.email})
        self.assertTrue(
            ActivityEvent.objects.filter(
                project=self.project,
                event_type=ActivityEvent.Type.DOCUMENT_CREATED,
            ).exists()
        )

    def test_client_uploads_project_file_and_notifies_assigned_internal_users(self):
        self.client.force_login(self.client_user)
        response = self.client.post(
            reverse('projects:client_upload', args=(self.project.pk,)),
            {
                'title': 'Existing kitchen condition',
                'description': 'Photo before demolition.',
                'file': SimpleUploadedFile(
                    'kitchen.webp', b'webp image data', content_type='image/webp'
                ),
            },
        )

        document = ProjectDocument.objects.get()
        self.assertRedirects(
            response,
            reverse(
                'projects:document_detail', args=(self.project.pk, document.pk)
            ),
        )
        self.assertEqual(document.category, ProjectDocument.Category.CLIENT_UPLOAD)
        self.assertTrue(document.client_visible)
        self.assertFalse(document.requires_client_approval)
        self.assertEqual(document.created_by, self.client_user)
        self.assertEqual(
            mail.outbox[0].to,
            ['staff@example.com'],
        )
        self.assertTrue(
            ActivityEvent.objects.filter(
                project=self.project,
                event_type=ActivityEvent.Type.CLIENT_UPLOAD_CREATED,
                actor=self.client_user,
            ).exists()
        )

    def test_internal_user_cannot_use_client_upload_endpoint(self):
        self.client.force_login(self.staff_user)
        response = self.client.get(
            reverse('projects:client_upload', args=(self.project.pk,))
        )

        self.assertEqual(response.status_code, 403)

    def test_internal_document_is_hidden_from_client(self):
        document, version = self.create_document(
            client_visible=False, approval=False
        )
        self.client.force_login(self.client_user)

        list_response = self.client.get(
            reverse('projects:document_list', args=(self.project.pk,))
        )
        detail_response = self.client.get(
            reverse(
                'projects:document_detail', args=(self.project.pk, document.pk)
            )
        )
        download_response = self.client.get(
            reverse(
                'projects:document_download',
                args=(self.project.pk, document.pk, version.pk),
            )
        )

        self.assertNotContains(list_response, document.title)
        self.assertEqual(detail_response.status_code, 404)
        self.assertEqual(download_response.status_code, 404)

    def test_authorized_client_can_download_shared_document(self):
        document, version = self.create_document()
        self.client.force_login(self.client_user)

        detail_response = self.client.get(
            reverse(
                'projects:document_detail', args=(self.project.pk, document.pk)
            )
        )
        response = self.client.get(
            reverse(
                'projects:document_download',
                args=(self.project.pk, document.pk, version.pk),
            )
        )

        self.assertContains(detail_response, document.title)
        self.assertContains(detail_response, 'Record decision')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'%PDF-1.4 test')
        self.assertIn('attachment;', response['Content-Disposition'])

    def test_accountant_and_subcontractor_cannot_access_documents(self):
        url = reverse('projects:document_list', args=(self.project.pk,))
        for user in (self.accountant, self.subcontractor):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_client_decision_is_audited_and_notifies_admin_and_staff(self):
        document, version = self.create_document()
        self.client.force_login(self.client_user)
        response = self.client.post(
            reverse(
                'projects:document_decision', args=(self.project.pk, document.pk)
            ),
            {
                'decision': DocumentDecision.Decision.APPROVED,
                'comment': 'Approved as shown.',
                'version_id': version.pk,
            },
        )

        decision = DocumentDecision.objects.get()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(decision.version, version)
        self.assertEqual(decision.decided_by, self.client_user)
        self.assertEqual(
            mail.outbox[0].to, ['staff@example.com']
        )
        self.assertTrue(
            ActivityEvent.objects.filter(
                project=self.project,
                event_type=ActivityEvent.Type.DOCUMENT_DECISION_RECORDED,
                actor=self.client_user,
            ).exists()
        )

        self.client.post(
            reverse(
                'projects:document_decision', args=(self.project.pk, document.pk)
            ),
            {'decision': DocumentDecision.Decision.DECLINED, 'version_id': version.pk},
        )
        self.assertEqual(DocumentDecision.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_required_approvals_threshold_needs_multiple_distinct_clients(self):
        second_client = get_user_model().objects.create_user(
            'second-client@example.com', 'password'
        )
        OrganizationMembership.objects.create(
            organization=self.organization,
            user=second_client,
            role=OrganizationMembership.Role.CLIENT,
        )
        ProjectMembership.objects.create(
            project=self.project,
            user=second_client,
            role=OrganizationMembership.Role.CLIENT,
        )
        document, version = self.create_document()
        document.required_approvals = 2
        document.save(update_fields=['required_approvals'])
        decision_url = reverse(
            'projects:document_decision', args=(self.project.pk, document.pk)
        )
        list_url = reverse('projects:document_list', args=(self.project.pk,))

        self.client.force_login(self.client_user)
        self.client.post(decision_url, {'decision': DocumentDecision.Decision.APPROVED, 'version_id': version.pk})
        self.client.force_login(self.staff_user)
        listed = next(
            d for d in self.client.get(list_url).context['documents']
            if d.pk == document.pk
        )
        self.assertIn('1 of 2', listed.approval_status)

        self.client.force_login(second_client)
        self.client.post(decision_url, {'decision': DocumentDecision.Decision.APPROVED, 'version_id': version.pk})
        self.client.force_login(self.staff_user)
        listed = next(
            d for d in self.client.get(list_url).context['documents']
            if d.pk == document.pk
        )
        self.assertEqual(listed.approval_status, 'Approved')

    def test_stale_page_cannot_approve_an_unseen_replacement(self):
        document, first_version = self.create_document()
        self.client.force_login(self.client_user)
        detail_url = reverse('projects:document_detail', args=(self.project.pk, document.pk))
        page = self.client.get(detail_url)
        self.assertContains(page, f'name="version_id" value="{first_version.pk}"')
        replacement = ProjectDocumentVersion.objects.create(
            document=document, version_number=2, file=self.upload('replacement.pdf'),
            original_filename='replacement.pdf', uploaded_by=self.admin_user,
        )
        decision_url = reverse('projects:document_decision', args=(self.project.pk, document.pk))
        for decision in DocumentDecision.Decision.values:
            response = self.client.post(decision_url, {
                'decision': decision, 'version_id': first_version.pk,
            }, follow=True)
            self.assertContains(response, 'No decision was saved.')
            self.assertFalse(DocumentDecision.objects.exists())
        self.assertFalse(ActivityEvent.objects.filter(event_type=ActivityEvent.Type.DOCUMENT_DECISION_RECORDED).exists())
        self.assertEqual(len(mail.outbox), 0)
        self.client.post(decision_url, {'decision': 'approved', 'version_id': replacement.pk})
        self.assertEqual(DocumentDecision.objects.get().version_id, replacement.pk)
        self.assertEqual(len(mail.outbox), 1)

    def test_missing_malformed_and_foreign_versions_cannot_record_decisions(self):
        document, version = self.create_document()
        _, other_version = self.create_document(project=self.other_project)
        self.client.force_login(self.client_user)
        url = reverse('projects:document_decision', args=(self.project.pk, document.pk))
        for version_id in (None, '', 'invalid', -1, 0, other_version.pk, 999999999999999999999999):
            with self.subTest(version_id=version_id):
                data = {'decision': 'approved'}
                if version_id is not None:
                    data['version_id'] = version_id
                self.assertEqual(self.client.post(url, data).status_code, 302)
                self.assertFalse(version.decisions.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_authorized_signer_can_record_the_decision_shown_in_portal(self):
        ProjectMembership.objects.filter(project=self.project, user=self.client_user).update(
            client_access_type=ProjectMembership.ClientAccessType.SIGNER,
        )
        document, version = self.create_document()
        self.client.force_login(self.client_user)
        detail = self.client.get(reverse('projects:document_detail', args=(self.project.pk, document.pk)))
        self.assertContains(detail, 'Record decision for version 1')
        response = self.client.post(reverse('projects:document_decision', args=(self.project.pk, document.pk)), {
            'decision': 'declined', 'version_id': version.pk,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(DocumentDecision.objects.get().decision, 'declined')

    def test_internal_and_revoked_documents_cannot_receive_client_decisions(self):
        document, version = self.create_document()
        self.client.force_login(self.client_user)
        url = reverse('projects:document_decision', args=(self.project.pk, document.pk))
        data = {'decision': 'approved', 'version_id': version.pk}
        ProjectDocument.objects.filter(pk=document.pk).update(client_visible=False)
        self.assertEqual(self.client.post(url, data).status_code, 404)
        ProjectDocument.objects.filter(pk=document.pk).update(client_visible=True)
        ProjectMembership.objects.filter(project=self.project, user=self.client_user).update(is_active=False)
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertFalse(DocumentDecision.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_internal_document_signature_links_do_not_bypass_visibility(self):
        document, version = self.create_document(approval=False)
        signature = DocumentSignatureRequest.objects.create(
            version=version, signer=self.client_user, requested_by=self.admin_user,
            document_sha256=hashlib.sha256(b'%PDF-1.4 test').hexdigest(),
        )
        self.client.force_login(self.client_user)
        ProjectDocument.objects.filter(pk=document.pk).update(client_visible=False)
        args = (self.project.pk, document.pk, signature.pk)
        review_url = reverse('projects:document_signature_review', args=args)
        self.assertEqual(self.client.get(review_url).status_code, 404)
        self.assertEqual(self.client.post(review_url, {'action': 'decline', 'decline_reason': 'No'}).status_code, 404)
        self.assertEqual(self.client.get(reverse('projects:document_signature_certificate', args=args)).status_code, 404)
        signature.refresh_from_db()
        self.assertEqual(signature.status, DocumentSignatureRequest.Status.PENDING)
        self.assertFalse(signature.events.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_internal_user_cannot_record_client_decision(self):
        document, _ = self.create_document()
        self.client.force_login(self.staff_user)
        response = self.client.post(
            reverse(
                'projects:document_decision', args=(self.project.pk, document.pk)
            ),
            {'decision': DocumentDecision.Decision.APPROVED},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(DocumentDecision.objects.exists())

    def test_new_version_requires_a_new_client_decision(self):
        document, first_version = self.create_document()
        DocumentDecision.objects.create(
            version=first_version,
            decided_by=self.client_user,
            decision=DocumentDecision.Decision.APPROVED,
        )
        self.client.force_login(self.staff_user)
        response = self.client.post(
            reverse(
                'projects:document_version_create',
                args=(self.project.pk, document.pk),
            ),
            {'file': self.upload('revised-plan.pdf'), 'notes': 'Revised dimensions.'},
        )

        new_version = document.versions.first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(new_version.version_number, 2)
        self.assertFalse(new_version.decisions.exists())
        self.assertEqual(first_version.decisions.count(), 1)

    def test_manager_requests_authenticated_client_signature(self):
        document, version = self.create_document(approval=False)
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse(
                'projects:document_signature_request',
                args=(self.project.pk, document.pk, version.pk),
            ),
            {
                'signer': self.client_user.pk,
                'message': 'Please sign before work begins.',
            },
            REMOTE_ADDR='203.0.113.10',
            HTTP_USER_AGENT='Signature test browser',
        )

        signature_request = DocumentSignatureRequest.objects.get()
        self.assertRedirects(
            response,
            reverse(
                'projects:document_detail', args=(self.project.pk, document.pk)
            ),
        )
        self.assertEqual(signature_request.signer, self.client_user)
        self.assertEqual(
            signature_request.document_sha256,
            hashlib.sha256(b'%PDF-1.4 test').hexdigest(),
        )
        self.assertEqual(signature_request.events.count(), 1)
        event = signature_request.events.get()
        self.assertEqual(event.event_type, DocumentSignatureEvent.Type.REQUESTED)
        self.assertEqual(event.ip_address, '203.0.113.10')
        self.assertEqual(mail.outbox[0].to, ['client@example.com'])
        self.assertIn('Please sign before work begins.', mail.outbox[0].body)
        self.assertTrue(
            ActivityEvent.objects.filter(
                project=self.project,
                event_type=ActivityEvent.Type.DOCUMENT_SIGNATURE_REQUESTED,
            ).exists()
        )

    def test_named_client_can_review_sign_and_download_certificate(self):
        document, version = self.create_document(approval=False)
        signature_request = DocumentSignatureRequest.objects.create(
            version=version,
            signer=self.client_user,
            requested_by=self.admin_user,
            document_sha256=hashlib.sha256(b'%PDF-1.4 test').hexdigest(),
            consent_text='Test consent text.',
        )
        review_url = reverse(
            'projects:document_signature_review',
            args=(self.project.pk, document.pk, signature_request.pk),
        )
        self.client.force_login(self.client_user)

        get_response = self.client.get(
            review_url,
            REMOTE_ADDR='198.51.100.20',
            HTTP_USER_AGENT='Client browser',
        )
        self.assertContains(get_response, 'Review the complete PDF')
        self.assertTrue(
            signature_request.events.filter(
                event_type=DocumentSignatureEvent.Type.VIEWED
            ).exists()
        )

        response = self.client.post(
            review_url,
            {
                'action': 'sign',
                'typed_name': 'Jane Homeowner',
                'consent': 'on',
            },
            REMOTE_ADDR='198.51.100.20',
            HTTP_USER_AGENT='Client browser',
        )
        signature_request.refresh_from_db()
        self.assertRedirects(
            response,
            reverse(
                'projects:document_detail', args=(self.project.pk, document.pk)
            ),
        )
        self.assertEqual(
            signature_request.status, DocumentSignatureRequest.Status.SIGNED
        )
        self.assertEqual(signature_request.typed_name, 'Jane Homeowner')
        self.assertIsNotNone(signature_request.signed_at)
        self.assertEqual(signature_request.completed_ip, '198.51.100.20')
        self.assertTrue(
            signature_request.events.filter(
                event_type=DocumentSignatureEvent.Type.SIGNED
            ).exists()
        )
        self.assertTrue(
            ActivityEvent.objects.filter(
                event_type=ActivityEvent.Type.DOCUMENT_SIGNED,
                project=self.project,
            ).exists()
        )

        certificate_response = self.client.get(
            reverse(
                'projects:document_signature_certificate',
                args=(self.project.pk, document.pk, signature_request.pk),
            )
        )
        self.assertEqual(certificate_response.status_code, 200)
        self.assertEqual(certificate_response['Content-Type'], 'application/pdf')
        self.assertTrue(certificate_response.content.startswith(b'%PDF'))

    def test_client_cannot_open_another_clients_signature_request(self):
        other_client = get_user_model().objects.create_user(
            'other-client@example.com', 'password'
        )
        OrganizationMembership.objects.create(
            organization=self.organization,
            user=other_client,
            role=OrganizationMembership.Role.CLIENT,
        )
        ProjectMembership.objects.create(
            project=self.project,
            user=other_client,
            role=OrganizationMembership.Role.CLIENT,
        )
        document, version = self.create_document(approval=False)
        signature_request = DocumentSignatureRequest.objects.create(
            version=version,
            signer=self.client_user,
            requested_by=self.admin_user,
            document_sha256=hashlib.sha256(b'%PDF-1.4 test').hexdigest(),
            consent_text='Test consent text.',
        )
        self.client.force_login(other_client)
        response = self.client.get(
            reverse(
                'projects:document_signature_review',
                args=(self.project.pk, document.pk, signature_request.pk),
            )
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(signature_request.events.exists())

    def test_signature_is_blocked_if_stored_document_bytes_change(self):
        document, version = self.create_document(approval=False)
        signature_request = DocumentSignatureRequest.objects.create(
            version=version,
            signer=self.client_user,
            requested_by=self.admin_user,
            document_sha256=hashlib.sha256(b'%PDF-1.4 test').hexdigest(),
            consent_text='Test consent text.',
        )
        Path(version.file.path).write_bytes(b'%PDF-1.4 altered')
        self.client.force_login(self.client_user)
        response = self.client.post(
            reverse(
                'projects:document_signature_review',
                args=(self.project.pk, document.pk, signature_request.pk),
            ),
            {
                'action': 'sign',
                'typed_name': 'Jane Homeowner',
                'consent': 'on',
            },
        )
        signature_request.refresh_from_db()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            signature_request.status, DocumentSignatureRequest.Status.PENDING
        )

    def test_manager_can_cancel_pending_signature_request(self):
        document, version = self.create_document(approval=False)
        signature_request = DocumentSignatureRequest.objects.create(
            version=version,
            signer=self.client_user,
            requested_by=self.admin_user,
            document_sha256=hashlib.sha256(b'%PDF-1.4 test').hexdigest(),
            consent_text='Test consent text.',
        )
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse(
                'projects:document_signature_cancel',
                args=(self.project.pk, document.pk, signature_request.pk),
            )
        )
        signature_request.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            signature_request.status, DocumentSignatureRequest.Status.CANCELLED
        )
        self.assertTrue(
            signature_request.events.filter(
                event_type=DocumentSignatureEvent.Type.CANCELLED
            ).exists()
        )

    def test_cross_project_download_is_not_found(self):
        document, version = self.create_document()
        self.client.force_login(self.admin_user)
        response = self.client.get(
            reverse(
                'projects:document_download',
                args=(self.other_project.pk, document.pk, version.pk),
            )
        )
        self.assertEqual(response.status_code, 404)

    def test_unsupported_file_type_is_rejected(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse('projects:document_create', args=(self.project.pk,)),
            {
                'title': 'Executable',
                'category': ProjectDocument.Category.OTHER,
                'client_visible': 'on',
                'file': self.upload('malware.exe', b'not executable'),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Unsupported file type')
        self.assertFalse(ProjectDocument.objects.exists())

    def test_pm_uploads_three_separate_internal_documents_with_filenames(self):
        self.client.force_login(self.staff_user)
        url = reverse('projects:document_create', args=(self.project.pk,))
        page = self.client.get(url)
        self.assertContains(page, 'multiple')
        response = self.client.post(url, {
            'category': ProjectDocument.Category.PLAN,
            'description': 'Coordination set', 'version_notes': 'Initial issue',
            'file': [self.upload('floor.pdf'), self.upload('roof.pdf'), self.upload('site.pdf')],
        })
        self.assertRedirects(response, reverse('projects:document_list', args=(self.project.pk,)))
        self.assertEqual(ProjectDocument.objects.count(), 3)
        self.assertEqual(ProjectDocumentVersion.objects.count(), 3)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(ActivityEvent.objects.filter(event_type=ActivityEvent.Type.DOCUMENT_CREATED).count(), 3)
        self.client.force_login(self.client_user)
        for document in ProjectDocument.objects.all():
            version = document.versions.get()
            self.assertEqual(document.title, version.original_filename)
            self.assertFalse(document.client_visible)
            self.assertFalse(version.public_qr_enabled)
            self.assertEqual(document.created_by, self.staff_user)
            self.assertEqual(document.description, 'Coordination set')
            self.assertEqual(version.notes, 'Initial issue')
            with version.file.open('rb') as stored:
                self.assertEqual(stored.read(), b'%PDF-1.4 test')
            self.assertEqual(self.client.get(reverse('projects:document_detail', args=(self.project.pk, document.pk))).status_code, 404)

    def test_batch_sharing_preserves_separate_approvals_and_notifications(self):
        self.client.force_login(self.staff_user)
        response = self.client.post(reverse('projects:document_create', args=(self.project.pk,)), {
            'title': 'Review set', 'category': 'plan', 'client_visible': 'on',
            'requires_client_approval': 'on', 'required_approvals': 2,
            'file': [self.upload('first.pdf'), self.upload('second.pdf')],
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(set(ProjectDocument.objects.values_list('title', flat=True)),
                         {'Review set — first.pdf', 'Review set — second.pdf'})
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('first.pdf', mail.outbox[0].body)
        self.assertIn('second.pdf', mail.outbox[0].body)
        for document in ProjectDocument.objects.all():
            self.assertTrue(document.client_visible)
            self.assertTrue(document.requires_client_approval)
            self.assertEqual(document.required_approvals, 2)
            self.assertEqual(document.versions.get().version_number, 1)
            self.assertFalse(document.versions.get().decisions.exists())
        self.assertTrue(all(message.to == ['client@example.com'] for message in mail.outbox))

    def test_invalid_file_anywhere_in_batch_saves_nothing(self):
        self.client.force_login(self.staff_user)
        for invalid_first in (True, False):
            files = [self.upload('bad.exe'), self.upload('valid.pdf')]
            if not invalid_first:
                files.reverse()
            response = self.client.post(reverse('projects:document_create', args=(self.project.pk,)), {
                'category': 'plan', 'client_visible': 'on', 'file': files,
            })
            self.assertContains(response, 'bad.exe: Unsupported file type')
            self.assertFalse(ProjectDocument.objects.exists())
            self.assertFalse(ProjectDocumentVersion.objects.exists())
            self.assertEqual(len(mail.outbox), 0)

    def test_batch_limits_and_missing_files(self):
        from projects.document_uploads import MAX_DOCUMENT_BATCH_BYTES
        for files, expected in (
            ([], 'required'),
            ([self.upload(f'{n}.pdf') for n in range(11)], 'up to 10'),
            ([self.upload('empty.pdf', b'')], 'empty'),
        ):
            form = ProjectDocumentCreateForm({'category': 'plan'}, {'file': files})
            self.assertFalse(form.is_valid())
            self.assertIn(expected, str(form.errors['file']))
        combined = [self.upload(f'large-{n}.pdf') for n in range(4)]
        for upload in combined:
            upload.size = 20 * 1024 * 1024
        form = ProjectDocumentCreateForm({'category': 'plan'}, {'file': combined})
        self.assertFalse(form.is_valid())
        self.assertIn('75 MB', str(form.errors['file']))
        oversized = self.upload()
        oversized.size = MAX_DOCUMENT_BATCH_BYTES + 1
        form = ProjectDocumentCreateForm({'category': 'plan'}, {'file': [oversized]})
        self.assertFalse(form.is_valid())
        self.assertIn('75 MB', str(form.errors['file']))
        with override_settings(DOCUMENT_MAX_UPLOAD_SIZE=10):
            form = ProjectDocumentCreateForm({'category': 'plan'},
                                            {'file': [self.upload('small.pdf', b'a'), self.upload('large.pdf', b'a' * 11)]})
            self.assertFalse(form.is_valid())
            self.assertIn('large.pdf:', str(form.errors['file']))

    def test_batch_cannot_bypass_project_permissions(self):
        url = reverse('projects:document_create', args=(self.project.pk,))
        for user in (self.client_user, self.accountant, self.subcontractor):
            self.client.force_login(user)
            response = self.client.post(url, {'category': 'plan', 'file': [self.upload(), self.upload()]})
            self.assertIn(response.status_code, (403, 404))
        self.assertFalse(ProjectDocument.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_batch_failure_rolls_back_documents_and_private_files(self):
        self.client.force_login(self.staff_user)
        # Preserve unrelated existing files, even while removing failed batch files.
        existing, existing_version = self.create_document(client_visible=False)
        for failed_save in ('storage', 'database'):
            with self.subTest(failed_save=failed_save):
                if failed_save == 'storage':
                    target = 'projects.storage.PrivateDocumentStorage.save'
                    original = private_document_storage.save
                    calls = []

                    def fail_second(*args, **kwargs):
                        calls.append(1)
                        if len(calls) == 2:
                            raise OSError('Simulated storage failure')
                        return original(*args, **kwargs)
                    mock = patch(target, side_effect=fail_second)
                else:
                    mock = patch('projects.document_uploads.record_activity', side_effect=RuntimeError('Simulated database failure'))
                before = {path for path in self.private_media_directory.rglob('*') if path.is_file()}
                with mock:
                    response = self.client.post(reverse('projects:document_create', args=(self.project.pk,)), {
                        'category': 'plan', 'client_visible': 'on',
                        'file': [self.upload('one.pdf'), self.upload('two.pdf')],
                    })
                self.assertContains(response, 'No documents were added')
                self.assertEqual(list(ProjectDocument.objects.all()), [existing])
                self.assertEqual(ProjectDocumentVersion.objects.count(), 1)
                self.assertTrue(Path(existing_version.file.path).exists())
                after = {path for path in self.private_media_directory.rglob('*') if path.is_file()}
                self.assertEqual(before, after)
                self.assertEqual(len(mail.outbox), 0)

    def test_batch_long_titles_and_single_file_fallback(self):
        self.client.force_login(self.staff_user)
        url = reverse('projects:document_create', args=(self.project.pk,))
        response = self.client.post(url, {'category': 'plan', 'file': self.upload('named.pdf')})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ProjectDocument.objects.get().title, 'named.pdf')
        response = self.client.post(url, {'title': 'x' * 200, 'category': 'plan',
                                         'file': [self.upload('y' * 220 + '.pdf'), self.upload('z.pdf')]})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ProjectDocument.objects.count(), 3)
        self.assertTrue(all(len(title) <= 200 for title in ProjectDocument.objects.values_list('title', flat=True)))

    def test_upload_can_create_or_join_a_related_document_group(self):
        self.client.force_login(self.staff_user)
        url = reverse('projects:document_create', args=(self.project.pk,))
        response = self.client.post(url, {'category': 'plan', 'new_group_name': 'Initial HERS Report',
                                         'file': [self.upload('specs.pdf'), self.upload('certificate.pdf')],
                                         'client_visible': 'on', 'notification_audience': 'clients'})
        self.assertEqual(response.status_code, 302)
        group = DocumentGroup.objects.get()
        self.assertEqual(group.project, self.project)
        self.assertEqual(group.documents.count(), 2)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f'?group={group.pk}', mail.outbox[0].body)
        self.assertEqual(InAppNotification.objects.filter(user=self.client_user).count(), 1)
        response = self.client.post(url, {'category': 'plan', 'document_group': group.pk,
                                         'file': self.upload('concrete.pdf'), 'notification_audience': 'none'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(group.documents.count(), 3)
        self.assertEqual(len(mail.outbox), 1)
        page = self.client.get(reverse('projects:document_list', args=(self.project.pk,)))
        self.assertEqual(len(page.context['document_boxes']), 1)
        self.assertEqual(len(page.context['document_boxes'][0]['documents']), 3)

    def test_manage_group_existing_files_preserves_versions_and_decisions(self):
        first, version = self.create_document()
        second, _ = self.create_document(title='Related file')
        decision = DocumentDecision.objects.create(version=version, decided_by=self.client_user,
                                                   decision=DocumentDecision.Decision.APPROVED)
        self.client.force_login(self.staff_user)
        response = self.client.post(reverse('projects:document_group_create', args=(self.project.pk,)),
                                    {'name': 'Plan package', 'documents': [first.pk, second.pk]})
        self.assertEqual(response.status_code, 302)
        group = DocumentGroup.objects.get()
        edit = reverse('projects:document_group_edit', args=(self.project.pk, group.pk))
        revision = self.client.get(edit).context['form'].initial['revision']
        response = self.client.post(edit, {'name': 'Reviewed plans', 'documents': [first.pk], 'revision': revision})
        self.assertEqual(response.status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        group.refresh_from_db()
        self.assertEqual(first.group, group)
        self.assertIsNone(second.group)
        self.assertEqual(group.name, 'Reviewed plans')
        self.assertTrue(first.client_visible)
        self.assertTrue(first.requires_client_approval)
        self.assertEqual(first.versions.get().pk, version.pk)
        self.assertTrue(DocumentDecision.objects.filter(pk=decision.pk).exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(InAppNotification.objects.exists())
        response = self.client.post(edit, {'name': 'Stale name', 'documents': [], 'revision': revision})
        self.assertContains(response, 'changed while you were editing')
        self.assertEqual(group.documents.count(), 1)

    def test_group_visibility_search_counts_and_pagination_are_client_safe(self):
        group = DocumentGroup.objects.create(project=self.project, name='Shared package', created_by=self.staff_user)
        hidden_group = DocumentGroup.objects.create(project=self.project, name='Secret pricing package', created_by=self.staff_user)
        visible, _ = self.create_document(title='Visible drawing')
        hidden, _ = self.create_document(title='Secret bid', client_visible=False, approval=False)
        hidden_only, _ = self.create_document(title='Confidential costing', client_visible=False, approval=False)
        visible.group = group
        visible.save()
        hidden.group = group
        hidden.save()
        hidden_only.group = hidden_group
        hidden_only.save()
        self.client.force_login(self.client_user)
        url = reverse('projects:document_list', args=(self.project.pk,))
        page = self.client.get(url)
        self.assertEqual(page.context['document_count'], 1)
        self.assertEqual(len(page.context['document_boxes']), 1)
        self.assertContains(page, 'Shared package')
        self.assertNotContains(page, 'Secret bid')
        self.assertNotContains(page, hidden_group.name)
        self.assertNotContains(page, 'Edit group')
        self.assertEqual(self.client.get(url, {'q': 'Secret'}).context['document_count'], 0)
        self.assertEqual(self.client.get(url, {'group': hidden_group.pk}).context['document_count'], 0)
        self.assertEqual(self.client.get(url, {'q': 'Shared package'}).context['document_count'], 1)
        # A group stays together even when it contains more than one page of files.
        for number in range(22):
            doc, _ = self.create_document(title=f'Drawing {number}')
            doc.group = group
            doc.save()
        page = self.client.get(url)
        self.assertEqual(page.context['page_obj'].paginator.num_pages, 1)
        self.assertEqual(len(page.context['document_boxes'][0]['documents']), 23)

    def test_group_forms_reject_other_project_documents_and_groups(self):
        other_group = DocumentGroup.objects.create(project=self.other_project, name='Other project', created_by=self.staff_user)
        other_doc, _ = self.create_document(project=self.other_project)
        self.client.force_login(self.staff_user)
        url = reverse('projects:document_group_create', args=(self.project.pk,))
        response = self.client.post(url, {'name': 'Wrong documents', 'documents': [other_doc.pk]})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.project.document_groups.exists())
        upload_url = reverse('projects:document_create', args=(self.project.pk,))
        response = self.client.post(upload_url, {'category': 'plan', 'document_group': other_group.pk,
                                                'file': self.upload()})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.project.documents.exists())
        group = DocumentGroup.objects.create(project=self.project, name='Existing', created_by=self.staff_user)
        response = self.client.post(upload_url, {'category': 'plan', 'document_group': group.pk,
                                                'new_group_name': 'Conflicting', 'file': self.upload()})
        self.assertContains(response, 'not both')
        for user in (self.client_user, self.accountant, self.subcontractor):
            self.client.force_login(user)
            self.assertIn(self.client.post(url, {'name': 'Unauthorized', 'documents': []}).status_code, (403, 404))
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_upload_alert_audiences_and_preferences(self):
        assigned = get_user_model().objects.create_user('assigned@example.com', 'password')
        membership = OrganizationMembership.objects.create(organization=self.organization, user=assigned,
                                                           role=OrganizationMembership.Role.STAFF)
        grant_internal_access(assigned, self.project, can_manage=False, can_invite_clients=False)
        self.client.force_login(self.staff_user)
        url = reverse('projects:document_create', args=(self.project.pk,))
        for audience, visible, expected in (
            ('staff', False, {assigned.pk}),
            ('clients', True, {self.client_user.pk}),
            ('everyone', True, {assigned.pk, self.client_user.pk}),
            ('none', True, set()),
            ('auto', True, {self.client_user.pk}),
            ('auto', False, {assigned.pk}),
        ):
            with self.subTest(audience=audience, visible=visible):
                mail.outbox.clear()
                InAppNotification.objects.all().delete()
                response = self.client.post(url, {'category': 'plan', 'client_visible': visible,
                                                 'notification_audience': audience, 'file': self.upload()})
                self.assertEqual(response.status_code, 302)
                self.assertEqual(set(InAppNotification.objects.values_list('user_id', flat=True)), expected)
                self.assertEqual(len(mail.outbox), len(expected))
                self.assertTrue(all(len(message.to) == 1 for message in mail.outbox))
        # Email opt-out still allows in-app delivery
        # Inactive assignments receive neither.
        NotificationPreference.objects.create(project=self.project, user=assigned, event_type='documents',
                                              email_enabled=False, in_app_enabled=True)
        mail.outbox.clear()
        InAppNotification.objects.all().delete()
        self.client.post(url, {'category': 'plan', 'notification_audience': 'staff', 'file': self.upload()})
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(list(InAppNotification.objects.values_list('user_id', flat=True)), [assigned.pk])
        ProjectInternalAccess.objects.filter(membership=membership).update(is_active=False)
        InAppNotification.objects.all().delete()
        self.client.post(url, {'category': 'plan', 'notification_audience': 'staff', 'file': self.upload()})
        self.assertFalse(InAppNotification.objects.exists())

    def test_private_files_cannot_be_announced_to_clients_even_with_forged_audience(self):
        self.client.force_login(self.staff_user)
        url = reverse('projects:document_create', args=(self.project.pk,))
        for audience in ('clients', 'everyone'):
            response = self.client.post(url, {'category': 'plan', 'notification_audience': audience,
                                             'file': self.upload('private.pdf')})
            self.assertContains(response, 'To notify clients')
        self.assertFalse(ProjectDocument.objects.exists())
        self.assertFalse(InAppNotification.objects.exists())
        self.assertEqual(len(mail.outbox), 0)
        # The delivery service independently filters internal files from client summaries.
        from django.test import RequestFactory

        from projects.document_alerts import send_document_batch_notification
        public, public_version = self.create_document(title='Shared plans')
        private, private_version = self.create_document(title='Secret bid', client_visible=False, approval=False)
        request = RequestFactory().get('/')
        request.user = self.staff_user
        send_document_batch_notification(request, [public_version, private_version], 'clients')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(public.title, mail.outbox[0].body)
        self.assertNotIn(private.title, mail.outbox[0].body)
        self.assertNotIn(private.title, InAppNotification.objects.get().message)

    def test_version_upload_uses_audience_controls(self):
        document, _ = self.create_document(client_visible=False, approval=False)
        self.client.force_login(self.staff_user)
        url = reverse('projects:document_version_create', args=(self.project.pk, document.pk))
        response = self.client.post(url, {'file': self.upload('version.pdf'), 'notification_audience': 'clients'})
        self.assertContains(response, 'To notify clients')
        self.assertEqual(document.versions.count(), 1)
        response = self.client.post(url, {'file': self.upload('version.pdf'), 'notification_audience': 'none'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(document.versions.count(), 2)
        self.assertEqual(len(mail.outbox), 0)

    def test_failed_group_upload_rolls_back_new_group_too(self):
        self.client.force_login(self.staff_user)
        with patch('projects.document_uploads.record_activity', side_effect=RuntimeError('Simulated failure')):
            response = self.client.post(reverse('projects:document_create', args=(self.project.pk,)),
                                        {'category': 'plan', 'new_group_name': 'Failed group',
                                         'file': self.upload(), 'notification_audience': 'none'})
        self.assertContains(response, 'No documents were added')
        self.assertFalse(DocumentGroup.objects.exists())
        self.assertFalse(ProjectDocument.objects.exists())

