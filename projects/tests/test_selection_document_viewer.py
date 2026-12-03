import tempfile
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from projects.models import ProjectMembership
from projects.tests import test_selections


class SelectionDocumentViewerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        test_selections.FinishSelectionTests.setUpTestData.__func__(cls)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        setting = override_settings(PRIVATE_MEDIA_ROOT=directory.name)
        setting.enable()
        self.addCleanup(setting.disable)
        self.selection, self.option = test_selections.FinishSelectionTests.create_selection(self, status='open')
        self.url = reverse('projects:selection_option_attachment', args=[self.project.pk, self.selection.pk, self.option.pk])
        self.client.force_login(self.client_user)
        self.upload('plan.pdf', b'%PDF-1.4\npreview test')

    def upload(self, name, data):
        self.option.attachment = SimpleUploadedFile(name, data)
        self.option.save(update_fields=['attachment'])

    def test_pdf_viewer_and_private_stream_with_optional_download(self):
        response = self.client.get(self.url)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response['Content-Disposition'].startswith('inline;'))
        self.assertTrue(b''.join(response.streaming_content).startswith(b'%PDF-'))
        response.close()
        inline = self.client.get(self.url + '?inline=1')
        self.assertTrue(inline.streaming)
        self.assertEqual(inline['Content-Type'], 'application/pdf')
        self.assertTrue(inline['Content-Disposition'].startswith('inline;'))
        self.assertEqual(inline['X-Frame-Options'], 'SAMEORIGIN')
        self.assertIn('no-store', inline['Cache-Control'])
        self.assertEqual(inline['X-Content-Type-Options'], 'nosniff')
        self.assertIn("frame-ancestors 'self'", inline['Content-Security-Policy'])
        self.assertTrue(b''.join(inline.streaming_content).startswith(b'%PDF-'))
        inline.close()
        download = self.client.get(self.url + '?download=1')
        self.assertTrue(download['Content-Disposition'].startswith('attachment;'))
        download.close()

    def test_image_attachment_displays_without_server_image_decoding(self):
        data = BytesIO()
        Image.new('RGB', (2, 2)).save(data, 'PNG')
        self.upload('product.png', data.getvalue())
        self.assertContains(self.client.get(self.url), 'document-viewer__image')
        response = self.client.get(self.url + '?inline=1')
        self.assertEqual(response['Content-Type'], 'image/png')
        self.assertEqual(b''.join(response.streaming_content), data.getvalue())
        response.close()

    def test_unsupported_and_disguised_active_content_never_embedded(self):
        for filename in ('schedule.xlsx', 'unsafe.pdf', 'unsafe.png', 'unsafe.svg'):
            with self.subTest(filename=filename):
                self.upload(filename, b'<html><script>alert(1)</script></html>')
                response = self.client.get(self.url)
                self.assertContains(response, 'Preview unavailable')
                self.assertNotContains(response, '<iframe')
                self.assertEqual(self.client.get(self.url + '?inline=1').status_code, 404)
                response = self.client.get(self.url + '?download=1')
                self.assertTrue(response['Content-Disposition'].startswith('attachment;'))
                response.close()

    def test_all_modes_require_current_project_and_selection_access(self):
        other, other_option = test_selections.FinishSelectionTests.create_selection(self, project=self.other_project, status='open')
        mixed = reverse('projects:selection_option_attachment', args=[self.project.pk, self.selection.pk, other_option.pk])
        for suffix in ('', '?inline=1', '?download=1'):
            self.assertEqual(self.client.get(mixed + suffix).status_code, 404)
        self.selection.status = 'draft'
        self.selection.opened_by = None
        self.selection.opened_at = None
        self.selection.save(update_fields=['status', 'opened_by', 'opened_at'])
        for suffix in ('', '?inline=1', '?download=1'):
            self.assertEqual(self.client.get(self.url + suffix).status_code, 404)
        self.selection.status = 'open'
        self.selection.opened_by = self.staff_user
        self.selection.opened_at = timezone.now()
        self.selection.save(update_fields=['status', 'opened_by', 'opened_at'])
        ProjectMembership.objects.filter(project=self.project, user=self.client_user).update(is_active=False)
        for suffix in ('', '?inline=1', '?download=1'):
            self.assertIn(self.client.get(self.url + suffix).status_code, (403, 404))
        self.client.force_login(self.staff_user)
        response = self.client.get(self.url)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        response.close()
        self.selection.archived_at = timezone.now()
        self.selection.save(update_fields=['archived_at'])
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_signed_out_returns_through_login_and_missing_file_is_404(self):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/?next=', response.url)
        self.client.force_login(self.staff_user)
        self.option.attachment = ''
        self.option.save(update_fields=['attachment'])
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_imported_history_exposes_supporting_document_without_new_approval(self):
        self.selection.status = 'imported'
        self.selection.opened_by = None
        self.selection.opened_at = None
        self.selection.import_source = {'source_key': 'blueprint-source'}
        self.selection.imported_total = '1400.00'
        self.selection.description = 'Internal source evidence: private builder cost'
        self.selection.full_clean()
        self.selection.save()
        detail = reverse('projects:selection_detail', args=[self.project.pk, self.selection.pk])
        for user in (self.staff_user, self.client_user):
            self.client.force_login(user)
            response = self.client.get(detail)
            self.assertContains(response, 'View document')
            self.assertContains(response, self.url)
            self.assertNotContains(response, 'name="option"')
            viewer = self.client.get(self.url)
            self.assertEqual(viewer['Content-Type'], 'application/pdf')
            viewer.close()
        self.assertNotContains(response, 'private builder cost')
        self.selection.refresh_from_db()
        self.assertIsNone(self.selection.chosen_option_id)
        self.assertIsNone(self.selection.selected_at)
        self.assertEqual(str(self.selection.imported_total), '1400.00')
        ProjectMembership.objects.filter(project=self.project, user=self.client_user).update(is_active=False)
        for suffix in ('', '?inline=1', '?download=1'):
            self.assertIn(self.client.get(self.url + suffix).status_code, (403, 404))
