from html.parser import HTMLParser

from django.test import TestCase
from django.urls import reverse

from projects.tests.test_selection_document_viewer import SelectionDocumentViewerTests


class Labels(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = None
        self.labels = []

    def handle_starttag(self, tag, attrs):
        if tag == 'label':
            self.active = [dict(attrs), '']
        elif self.active and tag == 'a':
            raise AssertionError('Document links must not choose an option.')

    def handle_data(self, data):
        if self.active:
            self.active[1] += data

    def handle_endtag(self, tag):
        if tag == 'label' and self.active:
            self.labels.append(self.active)
            self.active = None


class SelectionChoiceControlTests(TestCase):
    setUpTestData = classmethod(SelectionDocumentViewerTests.setUpTestData.__func__)
    setUp = SelectionDocumentViewerTests.setUp
    upload = SelectionDocumentViewerTests.upload

    def test_client_can_open_document_separately_from_choosing(self):
        detail = reverse('projects:selection_detail', args=[self.project.pk, self.selection.pk])
        response = self.client.get(detail)
        self.assertContains(response, 'Choose this option')
        self.assertNotContains(response, 'selection-option__click-target')
        parser = Labels()
        parser.feed(response.content.decode())
        label = next(value for attrs, value in parser.labels if attrs.get('for') == f'option-{self.option.pk}')
        self.assertEqual(label, 'Choose this option')
        self.assertContains(response, f'href="{self.url}"')
        viewer = self.client.get(self.url)
        self.assertEqual(viewer['Content-Type'], 'application/pdf')
        self.assertTrue(viewer['Content-Disposition'].startswith('inline;'))
        viewer.close()
        self.selection.refresh_from_db()
        self.assertIsNone(self.selection.chosen_option_id)
        self.assertEqual(self.selection.status, 'open')
