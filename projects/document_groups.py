"""Project-scoped document grouping without changing file visibility or decisions."""
import hashlib
import json

from django import forms
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect
from django.views.generic import FormView

from .models import ActivityEvent, DocumentGroup, Project
from .services import record_activity


def group_revision(group):
    if not group:
        return ''
    return hashlib.sha256(json.dumps([group.name, list(group.documents.order_by('pk').values_list('pk', flat=True))]).encode()).hexdigest()


class GroupForm(forms.Form):
    name = forms.CharField(max_length=200, label='Group name',
                          help_text='Clients who can see any included document will also see this name.')
    revision = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, project, group=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['documents'] = forms.ModelMultipleChoiceField(
            queryset=project.documents.select_related('group'), required=False,
            widget=forms.CheckboxSelectMultiple, label='Documents in this group',
            help_text='Checked documents move into this group. Unchecked documents currently in this group become ungrouped. '
                      'Files, client visibility, and approvals stay unchanged. No alerts are sent when organizing files.',
        )
        self.fields['documents'].label_from_instance = lambda doc: (
            f'{doc.title} — {"Client visible" if doc.client_visible else "Staff only"}'
            + (f' · {doc.group.name}' if doc.group else '')
        )
        if group:
            self.initial.update(name=group.name, documents=list(group.documents.values_list('pk', flat=True)),
                                revision=group_revision(group))


class DocumentGroupManageView(LoginRequiredMixin, FormView):
    form_class = GroupForm
    template_name = 'projects/document_group_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        from .views import managed_project_or_404
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.group = get_object_or_404(DocumentGroup, project=self.project, pk=kwargs['group_pk']) if kwargs.get('group_pk') else None
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), 'project': self.project, 'group': self.group}

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), 'project': self.project, 'group': self.group,
                'groups': self.project.document_groups.all()}

    def form_valid(self, form):
        with transaction.atomic():
            Project.objects.select_for_update().get(pk=self.project.pk)
            if self.group:
                self.group.refresh_from_db()
                if form.cleaned_data['revision'] != group_revision(self.group):
                    form.add_error(None, 'This group changed while you were editing. Reload the page and try again.')
                    return self.form_invalid(form)
                group = self.group
                group.name = form.cleaned_data['name']
                group.save(update_fields=['name'])
            else:
                group = DocumentGroup.objects.create(project=self.project, created_by=self.request.user,
                                                     name=form.cleaned_data['name'])
            selected = form.cleaned_data['documents']
            group.documents.exclude(pk__in=selected).update(group=None)
            self.project.documents.filter(pk__in=selected).update(group=group)
            record_activity(organization=self.project.organization, project=self.project, actor=self.request.user,
                            event_type=ActivityEvent.Type.DOCUMENT_GROUP_UPDATED,
                            summary=f'Updated document group "{group.name}".',
                            metadata={'group_id': group.pk, 'document_ids': list(selected.values_list('pk', flat=True))})
        messages.success(self.request, 'Document group saved. File visibility and approvals are unchanged.')
        return redirect('projects:document_list', pk=self.project.pk)


def paginate_document_groups(queryset, page, per_page):
    # Build boxes only from already-authorized, filtered documents. Hidden files
    # must not contribute titles, counts, group names, or pagination to clients.
    boxes = {}
    for pk, group_id, title, name in queryset.values_list('pk', 'group_id', 'title', 'group__name'):
        key = ('group', group_id) if group_id else ('document', pk)
        box = boxes.setdefault(key, {'group_id': group_id, 'name': name or title, 'ids': [], 'documents': []})
        box['ids'].append(pk)
    ordered = sorted(boxes.values(), key=lambda box: (box['name'].casefold(), box['ids'][0]))
    page_obj = Paginator(ordered, per_page).get_page(page)
    current_boxes = list(page_obj.object_list)
    ids = [pk for box in current_boxes for pk in box['ids']]
    documents = list(queryset.filter(pk__in=ids).select_related('group').prefetch_related('versions__decisions'))
    by_id = {doc.pk: doc for doc in documents}
    for box in current_boxes:
        box['documents'] = [by_id[pk] for pk in box['ids']]
    return page_obj, current_boxes, documents, sum(len(box['ids']) for box in ordered)
