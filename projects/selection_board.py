from collections import OrderedDict

from django.db.models import Exists, OuterRef, Q

from .access import can_manage_project, can_view_reconciliation, is_project_client
from .allowances import pool_members, recorded_price
from .models import ConversationMessage, FinishSelection, InAppNotification, MessageReceipt, SelectionClientNote
from .selection_templates import can_use_templates


def selection_totals(rows, *, complete_pool_ids=None):
    from .allowances import allowance_totals
    return allowance_totals(rows, complete_pool_ids=complete_pool_ids)


def board_context(project, user, params):
    selections = project.finish_selections.select_related('chosen_option', 'package').prefetch_related('options__gallery_images', 'options__documents', 'reference_photos')
    if is_project_client(user, project):
        selections = selections.exclude(status=FinishSelection.Status.DRAFT)
    note_alerts = InAppNotification.objects.filter(user=user, read_at__isnull=True, selection_note__selection_id=OuterRef('pk'))
    if getattr(user, '_client_preview_project_id', None):
        note_alerts = note_alerts.none()
    unread_messages = MessageReceipt.objects.filter(
        recipient=user, seen_at__isnull=True, project_message__thread__selection_id=OuterRef('pk'),
    )
    if getattr(user, '_client_preview_project_id', None):
        unread_messages = unread_messages.none()
    selections = selections.annotate(
        has_selection_messages=Exists(ConversationMessage.objects.filter(thread__selection_id=OuterRef('pk'))),
        has_unread_selection_message=Exists(unread_messages),
        has_client_notes=Exists(SelectionClientNote.objects.filter(selection_id=OuterRef('pk'))),
        has_unread_note=Exists(note_alerts),
    )
    complete_pool_ids = pool_members(list(selections))
    query = params.get('q', '').strip()[:200]
    status = params.get('status', '')
    group = params.get('group', 'category')
    group = group if group in ('category', 'location', 'none') else 'category'
    order = params.get('sort', 'title')
    order = order if order in ('title', '-title', 'due_date', 'status', 'number') else 'title'
    if query:
        selections = selections.filter(Q(title__icontains=query) | Q(location__icontains=query) | Q(package__title__icontains=query))
    if status in FinishSelection.Status.values:
        selections = selections.filter(status=status)
    elif status == 'overdue':
        from django.utils import timezone
        selections = selections.filter(status='open', due_date__lt=timezone.localdate())
    else:
        status = ''
    selections = list(selections.order_by(*((['package__title'] if group == 'category' else ['location'] if group == 'location' else []) + [order, 'pk'])))
    groups, packages, standalone = OrderedDict(), {}, []
    for selection in selections:
        options = list(selection.options.all())
        selection.board_options = options
        selection.board_photos = [photo for photo in selection.reference_photos.all()
                                  if photo.client_visible or can_manage_project(user, project)]
        selection.board_price = recorded_price(selection)
        selection.board_remaining = selection.allowance_amount - selection.board_price if selection.board_price is not None and selection.has_individual_allowance else None
        selection.board_files = sum(bool(o.image) + bool(o.attachment) + len(o.documents.all()) + len(o.gallery_images.all()) for o in options) + len(selection.board_photos)
        selection.board_image = next((o for o in options if o.image), None)
        label = ((selection.package.title if selection.package_id else 'Uncategorized') if group == 'category'
                 else (selection.location or 'No location') if group == 'location' else 'All selections')
        groups.setdefault(label, []).append(selection)
        if selection.package_id:
            packages.setdefault(selection.package, []).append(selection)
        else:
            standalone.append(selection)
    return {'can_view_reconciliation': can_view_reconciliation(user, project), 'project': project, 'selections': selections, 'board_groups': list(groups.items()),
            'total_groups': [(label, rows, selection_totals(rows, complete_pool_ids=complete_pool_ids)) for label, rows in groups.items()],
            'board_totals': selection_totals(selections, complete_pool_ids=complete_pool_ids), 'totals_filtered': bool(query or status),
            'package_groups': list(packages.items()), 'standalone_selections': standalone,
            'can_manage_project': can_manage_project(user, project),
            'can_use_templates': can_manage_project(user, project) and can_use_templates(user, project.organization),
            'query': query, 'status_filter': status, 'group_filter': group, 'sort_filter': order,
            'status_choices': [(key, label) for key, label in FinishSelection.Status.choices if key != 'draft' or not is_project_client(user, project)],
            'view_mode': 'cards' if params.get('view') == 'cards' else 'list'}


def remembered_view(request, project):
    """Keep display preferences in the authenticated session, separate for preview."""
    key = f'selection-view:{request.user.pk}:{project.pk}:{bool(getattr(request, "client_preview_active", False))}'
    if request.GET.get('reset') == '1':
        request.session.pop(key, None)
        return {}
    allowed = {'group': ('category', 'location', 'none'), 'sort': ('title', '-title', 'due_date', 'status', 'number'),
               'view': ('list', 'cards'), 'status': ('', 'overdue', *FinishSelection.Status.values)}
    if request.GET:
        prefs = {k: request.GET[k] for k, values in allowed.items() if request.GET.get(k) in values}
        if prefs.get('status') == 'draft' and is_project_client(request.user, project):
            prefs.pop('status')
        request.session[key] = prefs
        return request.GET
    return request.session.get(key, {})
