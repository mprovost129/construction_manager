import tempfile
from io import BytesIO
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from projects.client_preview import SESSION_KEY
from projects.models import ProjectDocumentVersion, ProjectMembership
from projects.tests import test_documents


class ProjectDocumentPreviewTests(TestCase):
    upload = test_documents.ProjectDocumentTests.upload
    create_document = test_documents.ProjectDocumentTests.create_document

    @classmethod
    def setUpTestData(cls):
        test_documents.ProjectDocumentTests.setUpTestData.__func__(cls)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        setting = override_settings(PRIVATE_MEDIA_ROOT=Path(directory.name))
        setting.enable()
        self.addCleanup(setting.disable)
        self.document, self.version = self.create_document(filename='Signed spec sheet.pdf')
        self.url = reverse('projects:document_view', args=[self.project.pk, self.document.pk, self.version.pk])
        self.download = reverse('projects:document_download', args=[self.project.pk, self.document.pk, self.version.pk])
        self.client.force_login(self.client_user)

    def test_pdf_opens_inline_and_explicit_download_still_works(self):
        for user in (self.client_user, self.staff_user, self.admin_user):
            self.client.force_login(user)
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.streaming)
            self.assertEqual(response['Content-Type'], 'application/pdf')
            self.assertEqual(response['Content-Disposition'], 'inline; filename="Signed spec sheet.pdf"')
            self.assertIn('no-store', response['Cache-Control'])
            self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
            self.assertTrue(b''.join(response.streaming_content).startswith(b'%PDF-'))
            response.close()
            response = self.client.get(self.download)
            self.assertTrue(response['Content-Disposition'].startswith('attachment;'))
            response.close()

    def test_detail_and_signature_review_use_view_links(self):
        detail = self.client.get(reverse('projects:document_detail', args=[self.project.pk, self.document.pk]))
        self.assertContains(detail, self.url, count=2)
        self.assertContains(detail, 'View version 1')
        self.assertContains(detail, 'View document')
        self.assertNotContains(detail, 'Download and review')

    def test_images_have_preview_and_download_without_decoding_on_server(self):
        image = BytesIO()
        Image.new('RGB', (2, 2)).save(image, 'PNG')
        self.version.file = SimpleUploadedFile('plan.png', image.getvalue())
        self.version.original_filename = 'plan.png'
        self.version.save()
        response = self.client.get(self.url)
        self.assertContains(response, '<img src="?inline=1"')
        self.assertContains(response, self.download)
        response = self.client.get(self.url + '?inline=1')
        self.assertEqual(response['Content-Type'], 'image/png')
        response.close()

    def test_unsupported_or_disguised_files_are_never_rendered_inline(self):
        for name in ('sheet.xlsx', 'unsafe.html', 'disguised.pdf', 'diagram.svg'):
            with self.subTest(name=name):
                self.version.file = SimpleUploadedFile(name, b'<script>alert(1)</script>')
                self.version.original_filename = name
                self.version.save()
                response = self.client.get(self.url)
                self.assertContains(response, 'Preview unavailable')
                self.assertContains(response, self.download)
                self.assertNotContains(response, '<script>alert(1)</script>')
                self.assertEqual(self.client.get(self.url + '?inline=1').status_code, 404)

    def test_client_visibility_revocation_and_parent_ids_are_enforced(self):
        other_doc, other_version = self.create_document(project=self.other_project)
        mixed = reverse('projects:document_view', args=[self.project.pk, self.document.pk, other_version.pk])
        foreign = reverse('projects:document_view', args=[self.other_project.pk, other_doc.pk, other_version.pk])
        for url in (mixed, foreign):
            self.assertEqual(self.client.get(url).status_code, 404)
        self.document.client_visible = False
        self.document.save()
        for suffix in ('', '?inline=1'):
            self.assertEqual(self.client.get(self.url + suffix).status_code, 404)
        self.document.client_visible = True
        self.document.save()
        ProjectMembership.objects.filter(project=self.project, user=self.client_user).update(is_active=False)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_signed_out_redirects_to_login_with_document_return_path(self):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/?next=' + self.url, response.url)

    def test_exact_historical_version_is_preserved(self):
        ProjectDocumentVersion.objects.create(document=self.document, version_number=2,
            uploaded_by=self.staff_user, original_filename='new.pdf',
            file=SimpleUploadedFile('new.pdf', b'%PDF-1.4 newer'))
        response = self.client.get(self.url)
        self.assertEqual(b''.join(response.streaming_content), b'%PDF-1.4 test')
        response.close()

    def test_missing_pdf_returns_not_found(self):
        self.version.file.storage.delete(self.version.file.name)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_staff_client_preview_uses_same_document_privacy(self):
        self.client.force_login(self.staff_user)
        session = self.client.session
        session[SESSION_KEY] = self.project.pk
        session.save()
        response = self.client.get(self.url)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        response.close()
        self.document.client_visible = False
        self.document.save()
        self.assertEqual(self.client.get(self.url).status_code, 404)
