import hashlib
import tempfile
from decimal import Decimal
from io import StringIO

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from projects.models import ActivityEvent, FinishSelection, ProjectDocument, ProjectDocumentVersion
from projects.tests import test_selections


class ImportedSelectionDocumentTests(TestCase):
    setUpTestData = classmethod(test_selections.FinishSelectionTests.setUpTestData.__func__)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        setting = override_settings(PRIVATE_MEDIA_ROOT=directory.name)
        setting.enable()
        self.addCleanup(setting.disable)
        self.selection = FinishSelection.objects.create(project=self.project, number=1, title='Blueprints',
            created_by=self.admin_user, status='imported', imported_total='1400.00', import_source={'source_key': 'original'})
        self.document = ProjectDocument.objects.create(project=self.project, title='Recovered plans', created_by=self.admin_user)
        data = b'%PDF-1.4\noriginal approved source'
        self.sha256 = hashlib.sha256(data).hexdigest()
        self.version = ProjectDocumentVersion.objects.create(document=self.document, version_number=1,
            file=SimpleUploadedFile('approved.pdf', data), original_filename='approved.pdf', uploaded_by=self.admin_user)

    def run_attach(self, **kwargs):
        options = dict(selection=self.selection.pk, document=self.document.pk, organization=self.organization.slug,
            actor=self.admin_user.email, sha256=self.sha256, name='Previously approved blueprints', price=Decimal('1400'), stdout=StringIO())
        options.update(kwargs)
        call_command('attach_imported_selection_document', **options)

    def test_verified_attachment_is_repeat_safe_and_preserves_original_history(self):
        self.run_attach()
        self.assertFalse(self.selection.options.exists())
        self.run_attach(apply=True)
        self.run_attach(apply=True)
        self.assertEqual(self.selection.options.count(), 1)
        self.assertEqual(ActivityEvent.objects.filter(metadata__selection_id=self.selection.pk).count(), 1)
        self.selection.refresh_from_db()
        self.assertEqual(str(self.selection.imported_total), '1400.00')
        self.assertEqual(self.selection.import_source, {'source_key': 'original'})
        self.assertIsNone(self.selection.selected_at)
        self.assertIsNone(self.selection.chosen_option_id)
        self.assertEqual(len(mail.outbox), 0)
        option = self.selection.options.get()
        self.assertNotEqual(option.attachment.name, self.version.file.name)
        self.client.force_login(self.client_user)
        url = reverse('projects:selection_option_attachment', args=[self.project.pk, self.selection.pk, option.pk])
        response = self.client.get(url)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertEqual(hashlib.sha256(b''.join(response.streaming_content)).hexdigest(), self.sha256)
        response.close()
        self.document.refresh_from_db()
        self.assertFalse(self.document.client_visible)

    def test_rejects_wrong_file_project_actor_and_nonhistorical_selection(self):
        for kwargs in ({'sha256': '0' * 64}, {'actor': self.staff_user.email}, {'document': -1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(CommandError):
                self.run_attach(apply=True, **kwargs)
        self.document.project = self.other_project
        self.document.save()
        with self.assertRaises(CommandError):
            self.run_attach(apply=True)
        self.document.project = self.project
        self.document.save()
        self.selection.status = 'draft'
        self.selection.import_source = {}
        self.selection.imported_total = None
        self.selection.save()
        with self.assertRaises(CommandError):
            self.run_attach(apply=True)
        self.assertFalse(self.selection.options.exists())
