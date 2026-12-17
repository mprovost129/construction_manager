"""Authenticated viewing of an exact project document version."""
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.views import View

from .document_viewer import inline_document_response, preview_type
from .models import ProjectDocumentVersion


class ProjectDocumentPreviewView(LoginRequiredMixin, View):
    def get(self, request, pk, document_pk, version_pk):
        # Reuse the same access boundary as document details and downloads.
        from .views import documents_project_or_404, visible_document_or_404

        project = documents_project_or_404(request.user, pk)
        document = visible_document_or_404(request.user, project, document_pk)
        version = get_object_or_404(
            ProjectDocumentVersion, pk=version_pk, document=document,
        )
        try:
            kind = preview_type(version.file)
            # Top-level PDFs use the browser's viewer, with download/print controls.
            # This avoids embedded PDF failures on mobile and in some browsers.
            if kind == 'application/pdf' or request.GET.get('inline') == '1':
                return inline_document_response(
                    version.file, filename=version.original_filename,
                )
        except (OSError, ValueError):
            raise Http404('The document file is unavailable.') from None
        response = render(request, 'projects/document_viewer.html', {
            'project': project, 'document': document, 'version': version,
            'preview_type': kind,
        })
        response['Cache-Control'] = 'private, no-store'
        return response
