"""Private attachment previews; callers must authorize the parent object first."""

from pathlib import Path

from django.http import FileResponse, Http404


def preview_type(file):
    """Inspect a bounded header, never decode a PDF or image on the web worker."""
    extension = Path(file.name).suffix.lower()
    if extension not in {'.pdf', '.png', '.jpg', '.jpeg', '.webp'}:
        return None
    with file.open('rb') as source:
        header = source.read(16)
    if extension == '.pdf' and header.startswith(b'%PDF-'):
        return 'application/pdf'
    if extension == '.png' and header.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if extension in {'.jpg', '.jpeg'} and header.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if extension == '.webp' and header[:4] == b'RIFF' and header[8:12] == b'WEBP':
        return 'image/webp'
    return None


def inline_document_response(file, *, filename=None):
    content_type = preview_type(file)
    if not content_type:
        raise Http404('Preview unavailable for this file.')
    response = FileResponse(
        file.open('rb'), as_attachment=False,
        filename=filename or Path(file.name).name, content_type=content_type,
    )
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    # Only this authorized binary response can be embedded by our own viewer.
    response['X-Frame-Options'] = 'SAMEORIGIN'
    response['Content-Security-Policy'] = "default-src 'none'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
    return response
