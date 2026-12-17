"""Restore a verified supporting PDF without creating a new client decision."""
import hashlib
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from projects.models import ActivityEvent, FinishSelection, OrganizationMembership, ProjectDocumentVersion, SelectionOption


class Command(BaseCommand):
    help = 'Attach an existing verified project PDF to imported history. Dry run unless --apply.'

    def add_arguments(self, parser):
        for name in ('selection', 'document'):
            parser.add_argument('--' + name, type=int, required=True)
        for name in ('organization', 'actor', 'sha256', 'name'):
            parser.add_argument('--' + name, required=True)
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--price', type=Decimal, required=True)

    def handle(self, *args, **options):
        with transaction.atomic():
            member = OrganizationMembership.objects.filter(organization__slug=options['organization'],
                user__email__iexact=options['actor'], role='admin', is_active=True, user__is_active=True).first()
            if not member:
                raise CommandError('An active company administrator is required.')
            selection = FinishSelection.objects.select_for_update().filter(pk=options['selection'],
                project__organization=member.organization, status='imported').first()
            if not selection:
                raise CommandError('An active imported selection in this company is required.')
            version = ProjectDocumentVersion.objects.filter(document_id=options['document'],
                document__project=selection.project).order_by('-version_number').first()
            if not version or not version.original_filename.lower().endswith('.pdf'):
                raise CommandError('A PDF from the same project is required.')
            digest = hashlib.sha256()
            with version.file.open('rb') as source:
                header = source.read(5)
                if header != b'%PDF-':
                    raise CommandError('The file is not a PDF.')
                digest.update(header)
                for chunk in iter(lambda: source.read(64 * 1024), b''):
                    digest.update(chunk)
            if digest.hexdigest() != options['sha256'].lower():
                raise CommandError('File fingerprint does not match the reviewed PDF.')
            key = f'imported-selection-document:{selection.pk}:{digest.hexdigest()}'
            receipt = ActivityEvent.objects.filter(project=selection.project,
                metadata__supporting_document_key=key).first()
            if receipt:
                option = SelectionOption.objects.filter(pk=receipt.metadata['option_id'], selection=selection).first()
                if not option or not option.attachment:
                    raise CommandError('Previously restored attachment is missing; review manually.')
                self.stdout.write(f'Already attached to {selection.display_number}; option {option.pk}.')
                return
            if selection.options.exists():
                raise CommandError('This history already has choices; review before attaching another.')
            option = SelectionOption(selection=selection, name=options['name'], price=options['price'], cost=0)
            option.full_clean()
            if not options['apply']:
                self.stdout.write(f'Validated PDF for project {selection.project_id}, {selection.display_number}; no changes.')
                return
            with version.file.open('rb') as source:
                option.attachment.save(version.original_filename, source, save=False)
            try:
                option.save()
                ActivityEvent.objects.create(organization=member.organization, project=selection.project,
                    actor=member.user, event_type=ActivityEvent.Type.HISTORY_IMPORTED,
                    summary=f'Restored the approved supporting PDF for {selection.display_number}; original decision and totals preserved.',
                    metadata={'supporting_document_key': key, 'selection_id': selection.pk,
                        'option_id': option.pk, 'source_document_version_id': version.pk, 'sha256': digest.hexdigest()})
            except Exception:
                option.attachment.delete(save=False)
                raise
            self.stdout.write(f'Attached PDF to {selection.display_number}; option {option.pk}. No approval or financial change.')
