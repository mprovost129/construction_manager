import logging
import mimetypes
from io import BytesIO
from pathlib import Path
from textwrap import wrap
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, Max, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import DetailView, FormView, TemplateView
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from billing.access import can_use_invoices

from .document_uploads import save_document_batch
from .document_alerts import send_document_batch_notification
from .document_groups import paginate_document_groups
from .selection_notes import note_context, unread_note_alerts
from .selection_messaging import conversation_context, conversation_url, save_selection_message, visible_conversations
from .models import SelectionClientNote

from .access import (
    can_approve_for_project,
    can_invite_clients,
    can_manage_daily_logs,
    can_manage_organization,
    can_manage_project,
    can_manage_schedule,
    can_use_action_center,
    can_use_change_orders,
    can_use_daily_logs,
    can_use_estimates,
    can_use_project_documents,
    can_use_project_messaging,
    can_use_schedule,
    can_use_selections,
    can_view_project_budget,
    can_view_reconciliation,
    internal_organizations_for_user,
    is_project_client,
    organization_membership_for,
    projects_for_user,
)
from .action_center import build_project_action_center
from .choice_images import saved_choice_files
from .financials import project_financial_summary
from .forms import (
    ChangeOrderDecisionForm,
    ChangeOrderForm,
    ChangeOrderLineItemForm,
    ChangeOrderVoidForm,
    ClientInvitationForm,
    ClientProjectUploadForm,
    ConversationReplyForm,
    ConversationThreadForm,
    CostCodeForm,
    DailyLogForm,
    DailyLogPhotoForm,
    DocumentDecisionForm,
    DocumentSignatureRequestForm,
    DocumentSignatureResponseForm,
    EstimateDecisionForm,
    EstimateForm,
    EstimateLineItemForm,
    EstimateVoidForm,
    FinishSelectionForm,
    InvitationSignupForm,
    OrganizationDisclosureForm,
    OrganizationTaxSettingsForm,
    ProjectCostEntryForm,
    ProjectDocumentCreateForm,
    ProjectDocumentVersionForm,
    ProjectForm,
    ProjectInternalAccessForm,
    ScheduleMilestoneForm,
    SelectionCreditDispositionForm,
    SelectionCustomRequestForm,
    SelectionDecisionForm,
    SelectionOptionForm,
    SelectionPackageForm,
    SelectionPublishForm,
    TeamInvitationForm,
    TeamMembershipForm,
)
from .image_previews import private_image_response
from .message_content import mark_message_sent
from .message_receipts import prepare_messages, record_project_delivery
from .models import (
    ActivityEvent,
    ChangeOrder,
    ChangeOrderDecision,
    ChangeOrderLineItem,
    ConversationMessage,
    ConversationThread,
    CostCode,
    DailyLog,
    DailyLogPhoto,
    DocumentSignatureEvent,
    DocumentSignatureRequest,
    Estimate,
    EstimateDecision,
    EstimateLineItem,
    FinishSelection,
    NotificationPreference,
    Organization,
    OrganizationDisclosure,
    OrganizationInvitation,
    OrganizationMembership,
    Project,
    ProjectCostEntry,
    ProjectDocument,
    ProjectDocumentVersion,
    ProjectInternalAccess,
    ProjectInvitation,
    ProjectMembership,
    ScheduleMilestone,
    SelectionCustomRequest,
    SelectionOption,
    SelectionPackage,
)
from .schedule_calendar import (
    build_month_calendar,
    choose_calendar_month,
    shift_month,
)
from .selection_deadline import DeadlineForm
from .services import (
    DOCUMENT_SIGNATURE_CONSENT,
    accept_organization_invitation,
    accept_project_invitation,
    delete_cost_entry,
    document_client_recipients,
    document_version_sha256,
    evaluate_approval_progress,
    record_activity,
    record_cost_entry,
    record_signature_event,
    send_change_order_decision_notification,
    send_change_order_review_notification,
    send_change_order_voided_notification,
    send_client_upload_notification,
    send_daily_log_published_notification,
    send_document_decision_notification,
    send_document_signature_request_notification,
    send_document_signature_result_notification,
    send_estimate_decision_notification,
    send_estimate_review_notification,
    send_estimate_voided_notification,
    send_message_notifications,
    send_project_assignment_notification,
    send_project_invitation,
    send_selection_chosen_notification,
    send_selection_custom_request_notification,
    send_selection_overdue_reminder,
    send_selection_review_notification,
    send_selection_voided_notification,
    send_team_invitation,
)
from .staff_access import staff_projects, visible_notifications
from .update_photos import PhotoUploadFormMixin, photo_batch, save_update_photos


def managed_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if not can_manage_project(user, project):
        raise PermissionDenied('You cannot manage this project.')
    return project


def people_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if not (can_manage_project(user, project) or can_invite_clients(user, project)):
        raise PermissionDenied('You cannot manage people for this project.')
    return project


def messaging_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if not can_use_project_messaging(user, project):
        raise PermissionDenied('You cannot access project messaging.')
    return project


def documents_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if not can_use_project_documents(user, project):
        raise PermissionDenied('You cannot access project documents.')
    return project


def visible_document_or_404(user, project, document_pk):
    queryset = ProjectDocument.objects.filter(project=project)
    if can_approve_for_project(user, project):
        queryset = queryset.filter(client_visible=True)
    return get_object_or_404(queryset, pk=document_pk)


def change_orders_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if not can_use_change_orders(user, project):
        raise PermissionDenied('You cannot access project change orders.')
    return project


def visible_change_order_or_404(user, project, change_order_pk):
    queryset = ChangeOrder.objects.filter(project=project)
    if can_approve_for_project(user, project):
        queryset = queryset.exclude(status=ChangeOrder.Status.DRAFT)
    return get_object_or_404(queryset, pk=change_order_pk)


def estimates_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if not can_use_estimates(user, project):
        raise PermissionDenied('You cannot access project estimates.')
    return project


def visible_estimate_or_404(user, project, estimate_pk):
    queryset = Estimate.objects.filter(project=project)
    if can_approve_for_project(user, project):
        queryset = queryset.exclude(status=Estimate.Status.DRAFT)
    return get_object_or_404(queryset, pk=estimate_pk)


def financials_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if is_project_client(user, project):
        raise PermissionDenied('Client access does not include company financials.')
    membership = organization_membership_for(user, project.organization)
    if not (user.is_superuser or (
        membership and membership.is_internal and membership.can_view_project_financials
    )):
        raise PermissionDenied('You cannot access project financials.')
    return project


def selections_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if not can_use_selections(user, project):
        raise PermissionDenied('You cannot access project selections.')
    return project


def visible_selection_or_404(user, project, selection_pk):
    queryset = FinishSelection.objects.filter(project=project)
    if is_project_client(user, project):
        queryset = queryset.exclude(status=FinishSelection.Status.DRAFT)
    return get_object_or_404(queryset, pk=selection_pk)


def resolve_selection_package(project, user, form):
    """Resolve the package chosen in a FinishSelectionForm, creating a new one if named."""
    new_package_title = form.cleaned_data.get('new_package_title', '')
    if not new_package_title:
        return form.cleaned_data.get('package')
    existing = project.selection_packages.filter(title__iexact=new_package_title).first()
    if existing:
        return existing
    package = SelectionPackage(project=project, title=new_package_title, created_by=user)
    package.full_clean()
    package.save()
    record_activity(
        organization=project.organization,
        project=project,
        actor=user,
        event_type=ActivityEvent.Type.SELECTION_PACKAGE_CREATED,
        summary=f'{user.email} created selection package "{package.title}".',
        metadata={'package_id': package.pk},
    )
    return package


def schedule_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if not can_use_schedule(user, project):
        raise PermissionDenied('You cannot access the project schedule.')
    return project


def daily_logs_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if not can_use_daily_logs(user, project):
        raise PermissionDenied('You cannot access project updates.')
    return project


def visible_daily_log_or_404(user, project, daily_log_pk):
    queryset = DailyLog.objects.filter(project=project)
    if is_project_client(user, project):
        queryset = queryset.filter(client_visible=True)
    return get_object_or_404(queryset, pk=daily_log_pk)


def action_center_project_or_404(user, pk):
    project = get_object_or_404(
        projects_for_user(user).select_related('organization'),
        pk=pk,
    )
    if not can_use_action_center(user, project):
        raise PermissionDenied('You cannot access the project action center.')
    return project


def internal_organization_or_404(user, slug):
    return get_object_or_404(internal_organizations_for_user(user), slug=slug)


def managed_organization_or_404(user, slug):
    organization = internal_organization_or_404(user, slug)
    if not can_manage_organization(user, organization):
        raise PermissionDenied('Only company administrators can manage the team.')
    return organization


def warn_if_notification_failed(request, delivery_result):
    if delivery_result is None:
        messages.warning(
            request,
            'Your update was saved, but the notification email could not be sent. '
            'Please try again later.',
        )


def add_invitation_delivery_message(request, delivery_result, email, *, resent=False):
    if delivery_result is None:
        messages.warning(
            request,
            f'The invitation for {email} was saved, but the email could not be '
            'sent. Use Resend to try again.',
        )
        return
    action = 'resent' if resent else 'sent'
    messages.success(request, f'Invitation {action} to {email}.')


class ProjectDetailView(LoginRequiredMixin, DetailView):
    model = Project
    template_name = 'projects/project_detail.html'
    context_object_name = 'project'

    def get_queryset(self):
        return projects_for_user(self.request.user).select_related('organization')

    def get_context_data(self, **kwargs):
        from .project_lifecycle import admin_organizations, can_copy_project
        context = super().get_context_data(**kwargs)
        organization_membership = organization_membership_for(
            self.request.user, self.object.organization
        )
        project_membership = self.object.project_memberships.filter(
            user=self.request.user,
            is_active=True,
        ).first()
        internal_access = self.object.internal_access.filter(
            membership__user=self.request.user,
            membership__is_active=True,
            is_active=True,
        ).select_related('membership').first()
        if project_membership and project_membership.role == 'client':
            organization_membership = None
        is_internal = bool(
            self.request.user.is_superuser
            or (organization_membership and organization_membership.is_internal)
        )
        action_center_allowed = can_use_action_center(
            self.request.user, self.object
        )
        action_center = (
            build_project_action_center(self.request.user, self.object)
            if action_center_allowed
            else None
        )
        context.update(
            {
                'organization_membership': organization_membership,
                'project_membership': project_membership,
                'internal_access': internal_access,
                'viewer_is_internal': is_internal,
                'can_use_staff_messages': staff_projects(self.request.user).filter(pk=self.object.pk).exists(),
                'can_manage_project': can_manage_project(
                    self.request.user, self.object
                ),
                'can_copy_project': can_copy_project(self.request.user, self.object),
                'can_delete_project': admin_organizations(self.request.user).filter(pk=self.object.organization_id).exists(),
                'can_invite_clients': can_invite_clients(
                    self.request.user, self.object
                ),
                'can_use_project_messaging': can_use_project_messaging(
                    self.request.user, self.object
                ),
                'can_use_project_documents': can_use_project_documents(
                    self.request.user, self.object
                ),
                'can_use_change_orders': can_use_change_orders(
                    self.request.user, self.object
                ),
                'selection_note_alerts': unread_note_alerts(self.request.user, self.object),
                'can_use_selections': can_use_selections(
                    self.request.user, self.object
                ),
                'can_use_schedule': can_use_schedule(
                    self.request.user, self.object
                ),
                'can_use_daily_logs': can_use_daily_logs(
                    self.request.user, self.object
                ),
                'can_use_action_center': action_center_allowed,
                'can_use_invoices': can_use_invoices(
                    self.request.user,
                    self.object,
                ),
                'can_use_estimates': can_use_estimates(
                    self.request.user, self.object
                ),
                'action_count': (
                    action_center['action_count'] if action_center else 0
                ),
                'can_view_reconciliation': can_view_reconciliation(self.request.user, self.object),
                'can_view_project_financials': bool(
                    self.request.user.is_superuser
                    or (
                        organization_membership
                        and organization_membership.can_view_project_financials
                    )
                ),
                'activity_events': (
                    self.object.activity_events.select_related('actor')[:10]
                    if is_internal
                    else ()
                ),
            }
        )
        return context


class ProjectFinancialSummaryView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/financial_summary.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = financials_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        viewer_is_client = is_project_client(self.request.user, self.project)
        can_view_budget = can_view_project_budget(self.request.user, self.project)
        summary = project_financial_summary(
            self.project, include_costs=can_view_budget
        )
        context.update(
            {
                'project': self.project,
                'summary': summary,
                'viewer_is_client': viewer_is_client,
                'can_view_budget': can_view_budget,
                'can_manage_project': can_manage_project(
                    self.request.user, self.project
                ),
                'cost_entries': (
                    self.project.cost_entries.select_related('cost_code', 'recorded_by')
                    if can_view_budget
                    else ()
                ),
            }
        )
        return context


class ProjectReconciliationView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/reconciliation.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = get_object_or_404(projects_for_user(request.user).select_related('organization'), pk=kwargs['pk'])
        if not can_view_reconciliation(request.user, self.project):
            raise PermissionDenied('You cannot access this project reconciliation.')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        from .reconciliation import project_reconciliation
        context = super().get_context_data(**kwargs)
        context.update(project=self.project, report=project_reconciliation(self.project, client_view=is_project_client(self.request.user, self.project)),
                       viewer_is_client=is_project_client(self.request.user, self.project),
                       generated_at=timezone.now())
        return context

    def get(self, request, *args, **kwargs):
        context = self.get_context_data(**kwargs)
        if request.GET.get('download') == 'csv':
            from .reconciliation_export import reconciliation_csv
            response = HttpResponse(reconciliation_csv(context['project'], context['report']),
                                    content_type='text/csv; charset=utf-8')
            response['Content-Disposition'] = f'attachment; filename="project-{self.project.pk}-reconciliation.csv"'
            response['Cache-Control'] = 'private, no-store'
            return response
        response = self.render_to_response(context)
        response['Cache-Control'] = 'private, no-store'
        return response


class ProjectCostEntryCreateView(LoginRequiredMixin, FormView):
    form_class = ProjectCostEntryForm
    template_name = 'projects/project_cost_entry_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        if not can_view_project_budget(request.user, self.project):
            raise PermissionDenied('Budget access is required to record costs.')
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['organization'] = self.project.organization
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = self.project
        return context

    def form_valid(self, form):
        record_cost_entry(
            project=self.project,
            actor=self.request.user,
            category=form.cleaned_data['category'],
            cost_code=form.cleaned_data['cost_code'],
            description=form.cleaned_data['description'],
            amount=form.cleaned_data['amount'],
            incurred_date=form.cleaned_data['incurred_date'],
            note=form.cleaned_data['note'],
        )
        messages.success(self.request, 'Actual cost recorded.')
        return redirect('projects:financial_summary', pk=self.project.pk)


class ProjectCostEntryDeleteView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, entry_pk):
        project = managed_project_or_404(request.user, pk)
        if not can_view_project_budget(request.user, project):
            raise PermissionDenied('Budget access is required to remove costs.')
        entry = get_object_or_404(ProjectCostEntry, project=project, pk=entry_pk)
        delete_cost_entry(entry_id=entry.pk, actor=request.user)
        messages.success(request, 'Cost entry removed.')
        return redirect('projects:financial_summary', pk=project.pk)


class ProjectActionCenterView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/action_center.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = action_center_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'project': self.project,
                **build_project_action_center(self.request.user, self.project),
            }
        )
        return context


class ProjectMessageListView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/message_list.html'
    paginate_by = 20

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = messaging_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        message_search = self.request.GET.get('q', '').strip()[:100]
        requested_status = self.request.GET.get('status', '').strip()
        message_status = (
            requested_status
            if requested_status in ConversationThread.Status.values
            else ''
        )
        threads = visible_conversations(self.project.conversation_threads.select_related('created_by', 'selection'))
        if message_search:
            threads = threads.filter(
                Q(subject__icontains=message_search)
                | Q(messages__body__icontains=message_search)
                | Q(messages__author__email__icontains=message_search)
                | Q(created_by__email__icontains=message_search)
            ).distinct()
        if message_status:
            threads = threads.filter(status=message_status)

        latest_message = ConversationMessage.objects.filter(
            thread=OuterRef('pk')
        ).order_by('-created_at', '-pk')
        message_count = (
            ConversationMessage.objects.filter(thread=OuterRef('pk'))
            .order_by()
            .values('thread')
            .annotate(total=Count('pk'))
            .values('total')
        )
        threads = threads.annotate(
            message_count=Coalesce(Subquery(message_count), Value(0)),
            latest_message_body=Subquery(latest_message.values('body')[:1]),
            latest_message_author=Subquery(
                latest_message.values('author__email')[:1]
            ),
            latest_message_at=Subquery(latest_message.values('created_at')[:1]),
        ).order_by('-updated_at', '-pk')
        page_obj = Paginator(threads, self.paginate_by).get_page(
            self.request.GET.get('page')
        )
        query_params = {}
        if message_search:
            query_params['q'] = message_search
        if message_status:
            query_params['status'] = message_status
        context.update(
            {
                'project': self.project,
                'threads': page_obj.object_list,
                'page_obj': page_obj,
                'message_search': message_search,
                'message_status': message_status,
                'message_status_choices': ConversationThread.Status.choices,
                'has_message_filters': bool(message_search or message_status),
                'message_querystring': urlencode(query_params),
                'can_manage_project': can_manage_project(
                    self.request.user, self.project
                ),
            }
        )
        return context


from .message_attachments import MessageUploadError, UPLOAD_ERROR, message_upload_transaction, save_message_attachments


class ProjectMessageCreateView(LoginRequiredMixin, FormView):
    form_class = ConversationThreadForm
    template_name = 'projects/message_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = messaging_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = self.project
        return context

    def get_initial(self):
        initial = super().get_initial()
        initial['subject'] = self.request.GET.get('subject', '').strip()[:200]
        initial['body'] = self.request.GET.get('body', '').strip()
        return initial

    def form_valid(self, form):
        try:
            with message_upload_transaction() as stored_files:
                get_user_model().objects.select_for_update().get(pk=self.request.user.pk)
                existing = ConversationMessage.objects.filter(author=self.request.user, submission_id=form.cleaned_data['submission_id']).select_related('thread').first()
                if existing:
                    if existing.thread.project_id != self.project.pk:
                        raise PermissionDenied('This message was already sent in another project.')
                    mark_message_sent(self.request, form.cleaned_data['submission_id'])
                    return redirect('projects:message_thread', pk=self.project.pk, thread_pk=existing.thread_id)
                thread = ConversationThread.objects.create(
                    project=self.project,
                    subject=form.cleaned_data['subject'].strip(),
                    created_by=self.request.user,
                )
                message = ConversationMessage(
                    thread=thread,
                    author=self.request.user,
                    body=form.cleaned_data['body'],
                    body_html=form.cleaned_data['body_html'],
                    submission_id=form.cleaned_data['submission_id'],
                )
                message.full_clean()
                message.save()
                save_message_attachments(message, form.cleaned_data.get('attachments', []), stored_files)
                record_project_delivery(message)
                record_activity(
                    organization=self.project.organization,
                    project=self.project,
                    actor=self.request.user,
                    event_type=ActivityEvent.Type.MESSAGE_THREAD_CREATED,
                    summary=(
                        f'{self.request.user.email} started the conversation '
                        f'"{thread.subject}".'
                    ),
                    metadata={'thread_id': thread.pk, 'subject': thread.subject},
                )
        except MessageUploadError:
            form.add_error('attachments', UPLOAD_ERROR)
            return self.form_invalid(form)
        delivery_result = send_message_notifications(
            self.request,
            message,
            new_thread=True,
        )
        warn_if_notification_failed(self.request, delivery_result)
        mark_message_sent(self.request, form.cleaned_data['submission_id'])
        messages.success(self.request, 'Conversation started.')
        return redirect(
            'projects:message_thread', pk=self.project.pk, thread_pk=thread.pk
        )


class ProjectMessageThreadView(LoginRequiredMixin, View):
    template_name = 'projects/message_thread.html'

    def get_objects(self, request, pk, thread_pk):
        project = messaging_project_or_404(request.user, pk)
        thread = get_object_or_404(
            visible_conversations(ConversationThread.objects.select_related('created_by', 'selection')),
            pk=thread_pk,
            project=project,
        )
        return project, thread

    def render_thread(self, request, project, thread, form=None):
        return render(
            request,
            self.template_name,
            {
                'project': project,
                'thread': thread,
                'thread_messages': prepare_messages(thread.messages.select_related('author').prefetch_related('receipts__recipient', 'attachments'), request),
                'form': form or ConversationReplyForm(),
                'can_manage_project': can_manage_project(request.user, project),
                'viewer_is_client': is_project_client(request.user, project),
            },
        )

    def get(self, request, pk, thread_pk):
        project, thread = self.get_objects(request, pk, thread_pk)
        if thread.selection_id:
            return redirect(conversation_url(thread))
        return self.render_thread(request, project, thread)

    def post(self, request, pk, thread_pk):
        project, thread = self.get_objects(request, pk, thread_pk)
        if thread.selection_id:
            raise PermissionDenied('Reply from the selection page for this conversation.')
        if thread.status == ConversationThread.Status.CLOSED:
            messages.error(request, 'This conversation is closed. It must be reopened before replying.')
            return redirect(
                'projects:message_thread', pk=project.pk, thread_pk=thread.pk
            )
        form = ConversationReplyForm(request.POST, request.FILES)
        if not form.is_valid():
            return self.render_thread(request, project, thread, form=form)
        try:
            with message_upload_transaction() as stored_files:
                get_user_model().objects.select_for_update().get(pk=request.user.pk)
                thread = get_object_or_404(ConversationThread.objects.select_for_update(), pk=thread.pk, project=project)
                if thread.status == ConversationThread.Status.CLOSED:
                    messages.error(request, 'This conversation was closed. Your reply was not sent.')
                    return self.render_thread(request, project, thread, form=form)
                existing = ConversationMessage.objects.filter(author=request.user, submission_id=form.cleaned_data['submission_id']).first()
                if existing:
                    if existing.thread_id != thread.pk:
                        raise PermissionDenied('This message was already sent in another conversation.')
                    mark_message_sent(request, form.cleaned_data['submission_id'])
                    return redirect('projects:message_thread', pk=project.pk, thread_pk=thread.pk)
                message = form.save(commit=False)
                message.thread = thread
                message.author = request.user
                message.full_clean()
                message.save()
                save_message_attachments(message, form.cleaned_data.get('attachments', []), stored_files)
                record_project_delivery(message)
                ConversationThread.objects.filter(pk=thread.pk).update(
                    updated_at=timezone.now()
                )
                record_activity(
                    organization=project.organization,
                    project=project,
                    actor=request.user,
                    event_type=ActivityEvent.Type.MESSAGE_SENT,
                    summary=f'{request.user.email} replied to "{thread.subject}".',
                    metadata={'thread_id': thread.pk, 'subject': thread.subject},
                )
        except MessageUploadError:
            form.add_error('attachments', UPLOAD_ERROR)
            return self.render_thread(request, project, thread, form=form)
        delivery_result = send_message_notifications(request, message)
        warn_if_notification_failed(request, delivery_result)
        mark_message_sent(request, form.cleaned_data['submission_id'])
        messages.success(request, 'Reply sent.')
        return redirect(
            'projects:message_thread', pk=project.pk, thread_pk=thread.pk
        )


class ProjectDocumentListView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/document_list.html'
    paginate_by = 20

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = documents_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        viewer_is_client = can_approve_for_project(self.request.user, self.project)
        can_manage = can_manage_project(self.request.user, self.project)
        document_search = self.request.GET.get('q', '').strip()[:100]
        requested_category = self.request.GET.get('category', '').strip()
        document_category = (
            requested_category
            if requested_category in ProjectDocument.Category.values
            else ''
        )
        requested_visibility = self.request.GET.get('visibility', '').strip()
        document_visibility = (
            requested_visibility
            if can_manage and requested_visibility in ('shared', 'internal')
            else ''
        )
        documents = self.project.documents.all()
        group_filter = self.request.GET.get('group', '')
        if group_filter.isdecimal() and len(group_filter) <= 10:
            documents = documents.filter(group_id=int(group_filter))
        else:
            group_filter = ''
        if viewer_is_client:
            documents = documents.filter(client_visible=True)
        if document_search:
            documents = documents.filter(
                Q(group__name__icontains=document_search)
                | Q(title__icontains=document_search)
                | Q(description__icontains=document_search)
                | Q(versions__original_filename__icontains=document_search)
            ).distinct()
        if document_category:
            documents = documents.filter(category=document_category)
        if document_visibility:
            documents = documents.filter(
                client_visible=document_visibility == 'shared'
            )

        page_obj, document_boxes, documents, document_count = paginate_document_groups(
            documents, self.request.GET.get('page'), self.paginate_by,
        )
        for document in documents:
            version = document.latest_version
            document.current_version = version
            document.current_decisions = list(version.decisions.all()) if version else []
            if not document.requires_client_approval:
                document.approval_status = 'Not required'
                document.approval_status_class = ''
            else:
                progress = evaluate_approval_progress(
                    document.current_decisions, document.required_approvals
                )
                if progress['outcome'] == 'declined':
                    document.approval_status = 'Declined'
                    document.approval_status_class = 'status-pill--declined'
                elif progress['outcome'] == 'approved':
                    document.approval_status = 'Approved'
                    document.approval_status_class = 'status-pill--active'
                elif progress['approved_count']:
                    document.approval_status = (
                        f"Awaiting decision ({progress['approved_count']} of "
                        f"{progress['required_approvals']} approvals)"
                    )
                    document.approval_status_class = 'status-pill--on_hold'
                else:
                    document.approval_status = 'Awaiting decision'
                    document.approval_status_class = 'status-pill--on_hold'
        query_params = {'group': group_filter} if group_filter else {}
        if document_search:
            query_params['q'] = document_search
        if document_category:
            query_params['category'] = document_category
        if document_visibility:
            query_params['visibility'] = document_visibility
        context.update(
            {
                'project': self.project,
                'documents': documents,
                'document_boxes': document_boxes,
                'document_count': document_count,
                'page_obj': page_obj,
                'document_search': document_search,
                'document_category': document_category,
                'document_category_choices': ProjectDocument.Category.choices,
                'document_visibility': document_visibility,
                'has_document_filters': bool(
                    document_search or document_category or document_visibility or group_filter
                ),
                'document_querystring': urlencode(query_params),
                'can_manage_project': can_manage,
                'can_upload_files': is_project_client(
                    self.request.user,
                    self.project,
                ),
            }
        )
        return context


class ProjectDocumentCreateView(LoginRequiredMixin, FormView):
    form_class = ProjectDocumentCreateForm
    template_name = 'projects/document_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), 'project': self.project}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = self.project
        return context

    def form_valid(self, form):
        try:
            versions = save_document_batch(
                project=self.project, user=self.request.user, data=form.cleaned_data,
            )
        except Exception:
            logging.getLogger(__name__).exception('Project document batch upload failed.')
            form.add_error(None, 'The documents could not be saved. No documents were added. '
                           'Please select the files again and retry.')
            return self.form_invalid(form)
        delivery_result = send_document_batch_notification(
            self.request, versions, form.cleaned_data['notification_audience'],
        )
        warn_if_notification_failed(self.request, delivery_result)
        if len(versions) == 1:
            document = versions[0].document
            messages.success(self.request, f'{document.title} was uploaded.')
            return redirect('projects:document_detail', pk=self.project.pk, document_pk=document.pk)
        messages.success(self.request, f'{len(versions)} documents were uploaded.')
        return redirect('projects:document_list', pk=self.project.pk)


class ClientProjectUploadView(LoginRequiredMixin, FormView):
    form_class = ClientProjectUploadForm
    template_name = 'projects/client_upload_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = documents_project_or_404(request.user, kwargs['pk'])
        if not is_project_client(request.user, self.project):
            raise PermissionDenied('Only assigned clients can use the client upload area.')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = self.project
        return context

    def form_valid(self, form):
        upload = form.cleaned_data['file']
        with transaction.atomic():
            document = ProjectDocument(
                project=self.project,
                title=form.cleaned_data['title'],
                description=form.cleaned_data['description'],
                category=ProjectDocument.Category.CLIENT_UPLOAD,
                client_visible=True,
                requires_client_approval=False,
                created_by=self.request.user,
            )
            document.full_clean()
            document.save()
            version = ProjectDocumentVersion.objects.create(
                document=document,
                version_number=1,
                file=upload,
                original_filename=upload.name,
                uploaded_by=self.request.user,
            )
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.CLIENT_UPLOAD_CREATED,
                summary=(
                    f'{self.request.user.email} uploaded "{document.title}" '
                    'through the client portal.'
                ),
                metadata={
                    'document_id': document.pk,
                    'version_id': version.pk,
                    'filename': version.original_filename,
                },
            )
        delivery_result = send_client_upload_notification(self.request, version)
        warn_if_notification_failed(self.request, delivery_result)
        messages.success(self.request, f'{document.title} was uploaded to the project.')
        return redirect(
            'projects:document_detail',
            pk=self.project.pk,
            document_pk=document.pk,
        )


class ProjectDocumentDetailView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/document_detail.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = documents_project_or_404(request.user, kwargs['pk'])
        self.document = visible_document_or_404(
            request.user, self.project, kwargs['document_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        versions = self.document.versions.prefetch_related(
            'decisions__decided_by',
            'signature_requests__signer',
            'signature_requests__requested_by',
            'signature_requests__events__actor',
        ).select_related('uploaded_by')
        current_version = versions.first()
        viewer_is_client = can_approve_for_project(self.request.user, self.project)
        viewer_decision = None
        viewer_signature_request = None
        if current_version:
            viewer_decision = current_version.decisions.filter(
                decided_by=self.request.user
            ).first()
            viewer_signature_request = current_version.signature_requests.filter(
                signer=self.request.user
            ).first()
        context.update(
            {
                'project': self.project,
                'document': self.document,
                'versions': versions,
                'current_version': current_version,
                'current_version_can_sign': bool(
                    current_version
                    and Path(current_version.original_filename).suffix.lower() == '.pdf'
                ),
                'viewer_decision': viewer_decision,
                'viewer_signature_request': viewer_signature_request,
                'can_manage_project': can_manage_project(
                    self.request.user, self.project
                ),
                'can_decide': bool(
                    viewer_is_client
                    and current_version
                    and self.document.requires_client_approval
                    and not viewer_decision
                ),
                'decision_form': DocumentDecisionForm(initial={
                    'version_id': current_version.pk if current_version else None,
                }),
            }
        )
        return context


class ProjectDocumentVersionCreateView(LoginRequiredMixin, FormView):
    form_class = ProjectDocumentVersionForm
    template_name = 'projects/document_version_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.document = get_object_or_404(
            ProjectDocument, project=self.project, pk=kwargs['document_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), 'document': self.document}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'document': self.document})
        return context

    def form_valid(self, form):
        upload = form.cleaned_data['file']
        with transaction.atomic():
            document = ProjectDocument.objects.select_for_update().get(
                pk=self.document.pk
            )
            latest = document.versions.first()
            version = ProjectDocumentVersion.objects.create(
                document=document,
                version_number=(latest.version_number + 1 if latest else 1),
                file=upload,
                original_filename=upload.name,
                notes=form.cleaned_data['notes'],
                uploaded_by=self.request.user,
            )
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.DOCUMENT_VERSION_ADDED,
                summary=(
                    f'{self.request.user.email} added version '
                    f'{version.version_number} of "{document.title}".'
                ),
                metadata={
                    'document_id': document.pk,
                    'version_id': version.pk,
                    'version_number': version.version_number,
                },
            )
        delivery_result = send_document_batch_notification(
            self.request, [version], form.cleaned_data['notification_audience'],
        )
        warn_if_notification_failed(self.request, delivery_result)
        messages.success(self.request, f'Version {version.version_number} uploaded.')
        return redirect(
            'projects:document_detail',
            pk=self.project.pk,
            document_pk=self.document.pk,
        )


class ProjectDocumentDownloadView(LoginRequiredMixin, View):
    def get(self, request, pk, document_pk, version_pk):
        project = documents_project_or_404(request.user, pk)
        document = visible_document_or_404(request.user, project, document_pk)
        version = get_object_or_404(
            ProjectDocumentVersion, pk=version_pk, document=document
        )
        content_type, _ = mimetypes.guess_type(version.original_filename)
        return FileResponse(
            version.file.open('rb'),
            as_attachment=True,
            filename=version.original_filename,
            content_type=content_type or 'application/octet-stream',
        )


class ProjectDocumentPublicShareView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, document_pk, version_pk):
        # Retire the old endpoint without allowing old links or admin POSTs to
        # reopen anonymous access. Downloads require project authorization.
        raise Http404


class PublicDocumentView(View):
    def get(self, request, token):
        raise Http404

    def post(self, request, token):
        raise Http404


class PublicDocumentDownloadView(PublicDocumentView):
    pass


class ProjectDocumentDecisionView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, document_pk):
        project = documents_project_or_404(request.user, pk)
        if not can_approve_for_project(request.user, project):
            raise PermissionDenied('Only project clients and authorized signers can record a decision.')
        with transaction.atomic():
            # Version uploads lock this same parent row. Keep the version check,
            # duplicate check and decision together so neither can race an upload.
            document = get_object_or_404(
                ProjectDocument.objects.select_for_update(),
                pk=document_pk, project=project, client_visible=True,
                requires_client_approval=True,
            )
            version = document.latest_version
            if not version:
                raise PermissionDenied('This document does not have a version to review.')
            form = DocumentDecisionForm(request.POST)
            if not form.is_valid():
                messages.error(request, (
                    'Refresh this page and review the current version before recording your decision.'
                    if 'version_id' in form.errors
                    else 'Choose approve or decline before submitting.'
                ))
                return redirect('projects:document_detail', pk=project.pk, document_pk=document.pk)
            if form.cleaned_data['version_id'] != version.pk:
                messages.warning(request, 'A newer document version is available. Review and download the current version before recording your decision. No decision was saved.')
                return redirect('projects:document_detail', pk=project.pk, document_pk=document.pk)
            if version.decisions.filter(decided_by=request.user).exists():
                messages.info(request, 'Your decision for this version is already recorded.')
                return redirect('projects:document_detail', pk=project.pk, document_pk=document.pk)
            decision = form.save(commit=False)
            decision.version = version
            decision.decided_by = request.user
            decision.full_clean()
            decision.save()
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.DOCUMENT_DECISION_RECORDED,
                summary=(
                    f'{request.user.email} {decision.get_decision_display().lower()} '
                    f'"{document.title}" version {version.version_number}.'
                ),
                metadata={
                    'document_id': document.pk,
                    'version_id': version.pk,
                    'version_number': version.version_number,
                    'decision': decision.decision,
                },
            )
        delivery_result = send_document_decision_notification(request, decision)
        warn_if_notification_failed(request, delivery_result)
        messages.success(request, 'Your document decision was recorded.')
        return redirect(
            'projects:document_detail', pk=project.pk, document_pk=document.pk
        )


class ProjectDocumentSignatureRequestCreateView(LoginRequiredMixin, FormView):
    form_class = DocumentSignatureRequestForm
    template_name = 'projects/document_signature_request_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.document = get_object_or_404(
            ProjectDocument,
            pk=kwargs['document_pk'],
            project=self.project,
            client_visible=True,
        )
        self.version = get_object_or_404(
            ProjectDocumentVersion,
            pk=kwargs['version_pk'],
            document=self.document,
        )
        if Path(self.version.original_filename).suffix.lower() != '.pdf':
            messages.error(
                request,
                'Electronic signature requests currently require a PDF document.',
            )
            return redirect(
                'projects:document_detail',
                pk=self.project.pk,
                document_pk=self.document.pk,
            )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update(project=self.project, version=self.version)
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'project': self.project,
                'document': self.document,
                'version': self.version,
            }
        )
        return context

    def form_valid(self, form):
        with transaction.atomic():
            signature_request = form.save(commit=False)
            signature_request.version = self.version
            signature_request.requested_by = self.request.user
            signature_request.document_sha256 = document_version_sha256(self.version)
            signature_request.consent_text = DOCUMENT_SIGNATURE_CONSENT
            signature_request.full_clean()
            signature_request.save()
            record_signature_event(
                signature_request,
                DocumentSignatureEvent.Type.REQUESTED,
                self.request,
                metadata={
                    'document_sha256': signature_request.document_sha256,
                    'version_number': self.version.version_number,
                },
            )
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.DOCUMENT_SIGNATURE_REQUESTED,
                summary=(
                    f'{self.request.user.email} requested '
                    f'{signature_request.signer.email}\'s signature on '
                    f'"{self.document.title}" version '
                    f'{self.version.version_number}.'
                ),
                metadata={
                    'document_id': self.document.pk,
                    'version_id': self.version.pk,
                    'signature_request_id': signature_request.pk,
                    'signer_id': signature_request.signer_id,
                },
            )
        delivery_result = send_document_signature_request_notification(
            self.request, signature_request
        )
        warn_if_notification_failed(self.request, delivery_result)
        messages.success(
            self.request,
            f'Signature request sent to {signature_request.signer.email}.',
        )
        return redirect(
            'projects:document_detail',
            pk=self.project.pk,
            document_pk=self.document.pk,
        )


class ProjectDocumentSignatureReviewView(LoginRequiredMixin, FormView):
    form_class = DocumentSignatureResponseForm
    template_name = 'projects/document_signature_review.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = documents_project_or_404(request.user, kwargs['pk'])
        visible_document_or_404(request.user, self.project, kwargs['document_pk'])
        self.signature_request = get_object_or_404(
            DocumentSignatureRequest.objects.select_related(
                'version__document', 'signer', 'requested_by'
            ),
            pk=kwargs['signature_request_pk'],
            version__document_id=kwargs['document_pk'],
            version__document__project=self.project,
        )
        if request.user != self.signature_request.signer or not can_approve_for_project(
            request.user, self.project
        ):
            raise PermissionDenied(
                'Only the client named on this request can review and sign it.'
            )
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        if not getattr(request, 'client_preview_active', False):
            record_signature_event(
                self.signature_request,
                DocumentSignatureEvent.Type.VIEWED,
                request,
            )
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'project': self.project,
                'document': self.signature_request.document,
                'version': self.signature_request.version,
                'signature_request': self.signature_request,
            }
        )
        return context

    def form_valid(self, form):
        with transaction.atomic():
            get_object_or_404(
                ProjectDocument.objects.select_for_update(),
                pk=self.signature_request.version.document_id,
                project=self.project, client_visible=True,
            )
            signature_request = DocumentSignatureRequest.objects.select_for_update().get(
                pk=self.signature_request.pk
            )
            if signature_request.status != DocumentSignatureRequest.Status.PENDING:
                messages.info(self.request, 'This signature request is already closed.')
                return redirect(
                    'projects:document_detail',
                    pk=self.project.pk,
                    document_pk=signature_request.document.pk,
                )
            current_hash = document_version_sha256(signature_request.version)
            if current_hash != signature_request.document_sha256:
                raise PermissionDenied(
                    'The stored document no longer matches the version sent for signature.'
                )
            now = timezone.now()
            request_metadata = {
                'ip_address': self.request.META.get('REMOTE_ADDR') or None,
                'user_agent': self.request.META.get('HTTP_USER_AGENT', '')[:500],
            }
            if form.cleaned_data['action'] == DocumentSignatureResponseForm.Action.SIGN:
                signature_request.status = DocumentSignatureRequest.Status.SIGNED
                signature_request.typed_name = form.cleaned_data['typed_name']
                signature_request.signed_at = now
                event_type = DocumentSignatureEvent.Type.SIGNED
                activity_type = ActivityEvent.Type.DOCUMENT_SIGNED
                verb = 'signed'
            else:
                signature_request.status = DocumentSignatureRequest.Status.DECLINED
                signature_request.declined_at = now
                signature_request.decline_reason = form.cleaned_data['decline_reason']
                event_type = DocumentSignatureEvent.Type.DECLINED
                activity_type = ActivityEvent.Type.DOCUMENT_SIGNATURE_DECLINED
                verb = 'declined to sign'
            signature_request.completed_ip = request_metadata['ip_address']
            signature_request.completed_user_agent = request_metadata['user_agent']
            signature_request.full_clean()
            signature_request.save()
            record_signature_event(
                signature_request,
                event_type,
                self.request,
                metadata={
                    'document_sha256': signature_request.document_sha256,
                    'typed_name': signature_request.typed_name,
                },
            )
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=activity_type,
                summary=(
                    f'{self.request.user.email} {verb} '
                    f'"{signature_request.document.title}" version '
                    f'{signature_request.version.version_number}.'
                ),
                metadata={
                    'document_id': signature_request.document.pk,
                    'version_id': signature_request.version.pk,
                    'signature_request_id': signature_request.pk,
                    'document_sha256': signature_request.document_sha256,
                },
            )
        delivery_result = send_document_signature_result_notification(
            self.request, signature_request
        )
        warn_if_notification_failed(self.request, delivery_result)
        messages.success(
            self.request,
            'Your electronic signature was recorded.'
            if signature_request.status == DocumentSignatureRequest.Status.SIGNED
            else 'Your decision not to sign was recorded.',
        )
        return redirect(
            'projects:document_detail',
            pk=self.project.pk,
            document_pk=signature_request.document.pk,
        )


class ProjectDocumentSignatureCancelView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, document_pk, signature_request_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            signature_request = get_object_or_404(
                DocumentSignatureRequest.objects.select_for_update(),
                pk=signature_request_pk,
                version__document_id=document_pk,
                version__document__project=project,
            )
            if signature_request.status != DocumentSignatureRequest.Status.PENDING:
                messages.info(request, 'Only an open signature request can be cancelled.')
                return redirect(
                    'projects:document_detail', pk=project.pk, document_pk=document_pk
                )
            signature_request.status = DocumentSignatureRequest.Status.CANCELLED
            signature_request.full_clean()
            signature_request.save(update_fields=('status', 'updated_at'))
            record_signature_event(
                signature_request,
                DocumentSignatureEvent.Type.CANCELLED,
                request,
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.DOCUMENT_SIGNATURE_CANCELLED,
                summary=(
                    f'{request.user.email} cancelled the signature request for '
                    f'{signature_request.signer.email} on '
                    f'"{signature_request.document.title}" version '
                    f'{signature_request.version.version_number}.'
                ),
                metadata={'signature_request_id': signature_request.pk},
            )
        messages.success(request, 'The signature request was cancelled.')
        return redirect(
            'projects:document_detail', pk=project.pk, document_pk=document_pk
        )


class ProjectDocumentSignatureCertificateView(LoginRequiredMixin, View):
    def get(self, request, pk, document_pk, signature_request_pk):
        project = documents_project_or_404(request.user, pk)
        visible_document_or_404(request.user, project, document_pk)
        signature_request = get_object_or_404(
            DocumentSignatureRequest.objects.select_related(
                'version__document', 'signer', 'requested_by'
            ).prefetch_related('events__actor'),
            pk=signature_request_pk,
            version__document_id=document_pk,
            version__document__project=project,
        )
        if not (
            can_manage_project(request.user, project)
            or request.user == signature_request.signer
        ):
            raise PermissionDenied('You cannot access this signature certificate.')
        if signature_request.status not in (
            DocumentSignatureRequest.Status.SIGNED,
            DocumentSignatureRequest.Status.DECLINED,
        ):
            raise PermissionDenied('A certificate is available after the response.')

        buffer = BytesIO()
        pdf = canvas.Canvas(buffer, pagesize=letter)
        _width, height = letter
        y = height - 54

        def draw_line(label, value, *, font='Helvetica', size=10, gap=16):
            nonlocal y
            if y < 72:
                pdf.showPage()
                y = height - 54
            pdf.setFont('Helvetica-Bold', size)
            pdf.drawString(54, y, label)
            pdf.setFont(font, size)
            value_lines = wrap(str(value or 'Not provided'), width=82) or ['']
            for index, line in enumerate(value_lines):
                pdf.drawString(180 if index == 0 else 54, y, line)
                y -= gap

        pdf.setTitle(f'Signature certificate - {signature_request.document.title}')
        pdf.setFont('Helvetica-Bold', 18)
        pdf.drawString(54, y, 'Electronic Signature Certificate')
        y -= 30
        draw_line('Project:', project.name)
        draw_line('Document:', signature_request.document.title)
        draw_line('File:', signature_request.version.original_filename)
        draw_line('Version:', signature_request.version.version_number)
        draw_line('SHA-256:', signature_request.document_sha256, size=8, gap=13)
        draw_line('Signer:', signature_request.signer.email)
        draw_line('Status:', signature_request.get_status_display())
        draw_line('Typed name:', signature_request.typed_name)
        draw_line('Signed at:', signature_request.signed_at)
        draw_line('Declined at:', signature_request.declined_at)
        draw_line('Decline reason:', signature_request.decline_reason)
        draw_line('IP address:', signature_request.completed_ip)
        draw_line(
            'Consent accepted:',
            'Yes'
            if signature_request.status == DocumentSignatureRequest.Status.SIGNED
            else 'No',
        )
        draw_line(
            'Consent presented:', signature_request.consent_text, size=9, gap=13
        )
        y -= 10
        pdf.setFont('Helvetica-Bold', 12)
        pdf.drawString(54, y, 'Audit trail')
        y -= 20
        for event in signature_request.events.all():
            actor = event.actor.email if event.actor else 'System'
            draw_line(
                event.get_event_type_display() + ':',
                f'{event.created_at:%Y-%m-%d %H:%M:%S %Z} by {actor} '
                f'(IP {event.ip_address or "not available"})',
                size=8,
                gap=12,
            )
        pdf.save()
        buffer.seek(0)
        response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
        response['Content-Disposition'] = (
            f'attachment; filename="signature-certificate-{signature_request.pk}.pdf"'
        )
        return response


class ChangeOrderListView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/change_order_list.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = change_orders_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        change_orders = self.project.change_orders.select_related(
            'created_by', 'decided_by'
        )
        if can_approve_for_project(self.request.user, self.project):
            change_orders = change_orders.exclude(status=ChangeOrder.Status.DRAFT)
        context.update(
            {
                'project': self.project,
                'change_orders': change_orders,
                'can_manage_project': can_manage_project(
                    self.request.user, self.project
                ),
            }
        )
        return context


class ChangeOrderCreateView(LoginRequiredMixin, FormView):
    form_class = ChangeOrderForm
    template_name = 'projects/change_order_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['project'] = self.project
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'change_order': None})
        return context

    def get_initial(self):
        initial = super().get_initial()
        selection_id = self.request.GET.get('selection')
        custom_request_id = self.request.GET.get('custom_request')
        credit_selection_id = self.request.GET.get('source_selection')
        if custom_request_id:
            custom_request = SelectionCustomRequest.objects.filter(
                pk=custom_request_id,
                selection__project=self.project,
            ).select_related('selection').first()
            if custom_request:
                initial.update(
                    {
                        'title': f'{custom_request.selection.title} custom option',
                        'description': custom_request.description,
                        'reason': (
                            'Client requested a custom option for '
                            f'{custom_request.selection.display_number}.'
                        ),
                        'price_delta': custom_request.target_price or 0,
                    }
                )
            return initial
        if credit_selection_id:
            selection = self.project.finish_selections.select_related(
                'chosen_option'
            ).filter(
                pk=credit_selection_id,
                status=FinishSelection.Status.SELECTED,
            ).first()
            if selection and selection.has_credit:
                initial.update(
                    {
                        'title': f'{selection.title} allowance credit',
                        'description': (
                            f'Credit from {selection.display_number}: '
                            f'{selection.chosen_option.name} came in under allowance.'
                        ),
                        'reason': 'Applying an unused allowance credit to another selection.',
                        'price_delta': selection.selected_variance,
                        'source_selection': selection.pk,
                    }
                )
            return initial
        if not selection_id:
            return initial
        selection = self.project.finish_selections.select_related(
            'chosen_option'
        ).filter(pk=selection_id, status=FinishSelection.Status.SELECTED).first()
        if not selection or not selection.requires_change_order:
            return initial
        initial.update(
            {
                'title': f'{selection.title} allowance overage',
                'description': (
                    f'Allowance overage for {selection.display_number}: '
                    f'{selection.chosen_option.name}.'
                ),
                'reason': 'Client finish selection exceeds the approved allowance.',
                'price_delta': selection.selected_variance,
            }
        )
        return initial

    def form_valid(self, form):
        with transaction.atomic():
            Project.objects.select_for_update().get(pk=self.project.pk)
            current_number = self.project.change_orders.aggregate(
                maximum=Max('number')
            )['maximum']
            change_order = form.save(commit=False)
            change_order.project = self.project
            change_order.number = (current_number or 0) + 1
            change_order.created_by = self.request.user
            change_order.full_clean()
            change_order.save()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.CHANGE_ORDER_CREATED,
                summary=(
                    f'{self.request.user.email} created '
                    f'{change_order.display_number} - "{change_order.title}".'
                ),
                metadata={
                    'change_order_id': change_order.pk,
                    'number': change_order.number,
                    'price_delta': str(change_order.price_delta),
                    'cost_delta': str(change_order.cost_delta),
                },
            )
        messages.success(self.request, f'{change_order.display_number} was created.')
        return redirect(
            'projects:change_order_detail',
            pk=self.project.pk,
            change_order_pk=change_order.pk,
        )


class ChangeOrderUpdateView(LoginRequiredMixin, FormView):
    form_class = ChangeOrderForm
    template_name = 'projects/change_order_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.change_order = get_object_or_404(
            ChangeOrder,
            project=self.project,
            pk=kwargs['change_order_pk'],
        )
        if self.change_order.status != ChangeOrder.Status.DRAFT:
            raise PermissionDenied('Only draft change orders can be edited.')
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.change_order
        kwargs['project'] = self.project
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {'project': self.project, 'change_order': self.change_order}
        )
        return context

    def form_valid(self, form):
        editable_fields = tuple(ChangeOrderForm.Meta.fields)
        with transaction.atomic():
            change_order = get_object_or_404(
                ChangeOrder.objects.select_for_update(),
                project=self.project,
                pk=self.change_order.pk,
            )
            if change_order.status != ChangeOrder.Status.DRAFT:
                raise PermissionDenied('Only draft change orders can be edited.')
            for field_name in editable_fields:
                setattr(change_order, field_name, form.cleaned_data[field_name])
            change_order.full_clean()
            change_order.save(update_fields=editable_fields + ('updated_at',))
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.CHANGE_ORDER_UPDATED,
                summary=(
                    f'{self.request.user.email} updated '
                    f'{change_order.display_number} - "{change_order.title}".'
                ),
                metadata={
                    'change_order_id': change_order.pk,
                    'number': change_order.number,
                    'price_delta': str(change_order.price_delta),
                    'cost_delta': str(change_order.cost_delta),
                },
            )
        messages.success(self.request, f'{change_order.display_number} was updated.')
        return redirect(
            'projects:change_order_detail',
            pk=self.project.pk,
            change_order_pk=change_order.pk,
        )


class ChangeOrderDetailView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/change_order_detail.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = change_orders_project_or_404(request.user, kwargs['pk'])
        self.change_order = visible_change_order_or_404(
            request.user, self.project, kwargs['change_order_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        viewer_is_client = can_approve_for_project(self.request.user, self.project)
        can_manage = can_manage_project(self.request.user, self.project)
        decisions = list(
            self.change_order.decisions.select_related('decided_by')
        )
        progress = evaluate_approval_progress(
            decisions, self.change_order.required_approvals
        )
        viewer_already_decided = any(
            decision.decided_by_id == self.request.user.pk for decision in decisions
        )
        context.update(
            {
                'project': self.project,
                'change_order': self.change_order,
                'can_manage_project': can_manage,
                'can_manage_disclosures': can_manage_organization(
                    self.request.user, self.project.organization
                ),
                'can_decide': bool(
                    viewer_is_client
                    and self.change_order.status == ChangeOrder.Status.PENDING
                    and not viewer_already_decided
                ),
                'decision_form': ChangeOrderDecisionForm(),
                'decisions': decisions,
                'approval_progress': progress,
                'line_items': self.change_order.line_items.all(),
                'replacement': getattr(self.change_order, 'replaced_by', None),
                'source_invoice': getattr(self.change_order, 'invoice', None),
                'credit_memo': getattr(self.change_order, 'credit_memo', None),
                'active_change_order_disclosures': (
                    self.project.organization.disclosures.filter(
                        is_active=True,
                        include_on_change_orders=True,
                    )
                    if can_manage and self.change_order.status == ChangeOrder.Status.DRAFT
                    else OrganizationDisclosure.objects.none()
                ),
                'void_form': (
                    ChangeOrderVoidForm()
                    if can_manage
                    and self.change_order.status
                    in (ChangeOrder.Status.PENDING, ChangeOrder.Status.APPROVED)
                    else None
                ),
            }
        )
        return context


class ChangeOrderSubmitView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, change_order_pk):
        project = managed_project_or_404(request.user, pk)
        if not document_client_recipients(project):
            messages.error(
                request,
                'Assign an active client to the project before requesting approval.',
            )
            return redirect(
                'projects:change_order_detail',
                pk=project.pk,
                change_order_pk=change_order_pk,
            )
        with transaction.atomic():
            change_order = get_object_or_404(
                ChangeOrder.objects.select_for_update(),
                project=project,
                pk=change_order_pk,
            )
            if change_order.status != ChangeOrder.Status.DRAFT:
                raise PermissionDenied('Only draft change orders can be submitted.')
            change_order.status = ChangeOrder.Status.PENDING
            change_order.submitted_by = request.user
            change_order.submitted_at = timezone.now()
            change_order.disclosure_snapshot = '\n\n'.join(
                f'{disclosure.title}\n{disclosure.body}'
                for disclosure in project.organization.disclosures.filter(
                    is_active=True,
                    include_on_change_orders=True,
                )
            )
            change_order.full_clean()
            change_order.save(
                update_fields=(
                    'status',
                    'submitted_by',
                    'submitted_at',
                    'disclosure_snapshot',
                    'updated_at',
                )
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.CHANGE_ORDER_SUBMITTED,
                summary=(
                    f'{request.user.email} sent {change_order.display_number} '
                    'to the client for a decision.'
                ),
                metadata={
                    'change_order_id': change_order.pk,
                    'number': change_order.number,
                },
            )
        delivery_result = send_change_order_review_notification(
            request,
            change_order,
        )
        warn_if_notification_failed(request, delivery_result)
        messages.success(request, 'The change order was sent to the client.')
        return redirect(
            'projects:change_order_detail',
            pk=project.pk,
            change_order_pk=change_order.pk,
        )


class ChangeOrderDecisionView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, change_order_pk):
        project = change_orders_project_or_404(request.user, pk)
        if not can_approve_for_project(request.user, project):
            raise PermissionDenied('Only assigned clients can record a decision.')
        form = ChangeOrderDecisionForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Choose approve or decline before submitting.')
            return redirect(
                'projects:change_order_detail',
                pk=project.pk,
                change_order_pk=change_order_pk,
            )
        with transaction.atomic():
            change_order = get_object_or_404(
                ChangeOrder.objects.select_for_update(),
                project=project,
                pk=change_order_pk,
            )
            if change_order.status != ChangeOrder.Status.PENDING:
                messages.info(request, 'This change order is no longer awaiting a decision.')
                return redirect(
                    'projects:change_order_detail',
                    pk=project.pk,
                    change_order_pk=change_order.pk,
                )
            if change_order.decisions.filter(decided_by=request.user).exists():
                messages.info(
                    request, 'Your decision for this change order is already recorded.'
                )
                return redirect(
                    'projects:change_order_detail',
                    pk=project.pk,
                    change_order_pk=change_order.pk,
                )
            decision = ChangeOrderDecision.objects.create(
                change_order=change_order,
                decided_by=request.user,
                decision=form.cleaned_data['decision'],
                comment=form.cleaned_data['comment'],
            )
            progress = evaluate_approval_progress(
                change_order.decisions.all(), change_order.required_approvals
            )
            resolved = progress['resolved']
            if resolved:
                change_order.status = (
                    ChangeOrder.Status.APPROVED
                    if progress['outcome'] == 'approved'
                    else ChangeOrder.Status.DECLINED
                )
                change_order.client_comment = decision.comment
                change_order.decided_by = decision.decided_by
                change_order.decided_at = decision.decided_at
                change_order.full_clean()
                change_order.save(
                    update_fields=(
                        'status',
                        'client_comment',
                        'decided_by',
                        'decided_at',
                        'updated_at',
                    )
                )
                summary = (
                    f'{request.user.email} {change_order.get_status_display().lower()} '
                    f'{change_order.display_number} - "{change_order.title}".'
                )
            else:
                summary = (
                    f'{request.user.email} {decision.get_decision_display().lower()} '
                    f'{change_order.display_number} - "{change_order.title}" '
                    f"({progress['approved_count']} of "
                    f"{progress['required_approvals']} approvals recorded)."
                )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.CHANGE_ORDER_DECIDED,
                summary=summary,
                metadata={
                    'change_order_id': change_order.pk,
                    'number': change_order.number,
                    'decision': decision.decision,
                    'resolved': resolved,
                    'approved_count': progress['approved_count'],
                    'required_approvals': progress['required_approvals'],
                },
            )
        if resolved:
            delivery_result = send_change_order_decision_notification(
                request,
                change_order,
            )
            warn_if_notification_failed(request, delivery_result)
            messages.success(request, 'Your change order decision was recorded.')
        else:
            remaining = progress['required_approvals'] - progress['approved_count']
            messages.success(
                request,
                f'Your approval was recorded. {remaining} more approval(s) needed.',
            )
        return redirect(
            'projects:change_order_detail',
            pk=project.pk,
            change_order_pk=change_order.pk,
        )


class ChangeOrderVoidView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, change_order_pk):
        project = managed_project_or_404(request.user, pk)
        form = ChangeOrderVoidForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Provide a reason before voiding this change order.')
            return redirect(
                'projects:change_order_detail',
                pk=project.pk,
                change_order_pk=change_order_pk,
            )
        with transaction.atomic():
            change_order = get_object_or_404(
                ChangeOrder.objects.select_for_update(),
                project=project,
                pk=change_order_pk,
            )
            if change_order.status not in (
                ChangeOrder.Status.PENDING,
                ChangeOrder.Status.APPROVED,
            ):
                raise PermissionDenied(
                    'Only pending or approved change orders can be voided.'
                )
            source_invoice = getattr(change_order, 'invoice', None)
            if source_invoice and source_invoice.status != 'voided':
                raise PermissionDenied(
                    'Discard the related invoice draft, or void the unpaid issued '
                    'invoice, before voiding this change order.'
                )
            was_approved = change_order.status == ChangeOrder.Status.APPROVED
            change_order.status = ChangeOrder.Status.VOIDED
            change_order.voided_by = request.user
            change_order.voided_at = timezone.now()
            change_order.void_reason = form.cleaned_data['reason']
            change_order.requires_financial_reversal = was_approved
            # The decision-matches-status constraint requires decided_by/at to be
            # null outside approved/declined; the full history stays on
            # ChangeOrderDecision rows and the change order's activity log.
            change_order.decided_by = None
            change_order.decided_at = None
            change_order.full_clean()
            change_order.save(
                update_fields=(
                    'status',
                    'voided_by',
                    'voided_at',
                    'void_reason',
                    'requires_financial_reversal',
                    'decided_by',
                    'decided_at',
                    'updated_at',
                )
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.CHANGE_ORDER_VOIDED,
                summary=(
                    f'{request.user.email} voided {change_order.display_number} '
                    f'- "{change_order.title}".'
                    + (
                        ' A manual QuickBooks reversal may be required.'
                        if was_approved
                        else ''
                    )
                ),
                metadata={
                    'change_order_id': change_order.pk,
                    'number': change_order.number,
                    'was_approved': was_approved,
                    'requires_financial_reversal': change_order.requires_financial_reversal,
                },
            )
        delivery_result = send_change_order_voided_notification(
            request,
            change_order,
        )
        warn_if_notification_failed(request, delivery_result)
        if was_approved:
            messages.warning(
                request,
                'The approved change order was voided. Confirm no invoice was issued, '
                'or record a manual reversal in QuickBooks.',
            )
        else:
            messages.success(request, 'The change order was voided.')
        return redirect(
            'projects:change_order_detail',
            pk=project.pk,
            change_order_pk=change_order.pk,
        )


class ChangeOrderReviseView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, change_order_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            change_order = get_object_or_404(
                ChangeOrder.objects.select_for_update(),
                project=project,
                pk=change_order_pk,
            )
            if change_order.status != ChangeOrder.Status.DECLINED:
                raise PermissionDenied('Only declined change orders can be revised.')
            change_order.status = ChangeOrder.Status.DRAFT
            change_order.submitted_by = None
            change_order.submitted_at = None
            change_order.decided_by = None
            change_order.decided_at = None
            change_order.client_comment = ''
            change_order.full_clean()
            change_order.save(
                update_fields=(
                    'status',
                    'submitted_by',
                    'submitted_at',
                    'decided_by',
                    'decided_at',
                    'client_comment',
                    'updated_at',
                )
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.CHANGE_ORDER_REVISED,
                summary=(
                    f'{request.user.email} reopened {change_order.display_number} '
                    f'- "{change_order.title}" for revision.'
                ),
                metadata={
                    'change_order_id': change_order.pk,
                    'number': change_order.number,
                },
            )
        messages.success(
            request, f'{change_order.display_number} was reopened as a draft.'
        )
        return redirect(
            'projects:change_order_edit',
            pk=project.pk,
            change_order_pk=change_order.pk,
        )


class ChangeOrderReplaceView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, change_order_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            original = get_object_or_404(
                ChangeOrder.objects.select_for_update(),
                project=project,
                pk=change_order_pk,
            )
            if original.status != ChangeOrder.Status.DECLINED:
                raise PermissionDenied(
                    'Only declined change orders can be replaced.'
                )
            if getattr(original, 'replaced_by', None):
                raise PermissionDenied(
                    'This change order already has a replacement.'
                )
            Project.objects.select_for_update().get(pk=project.pk)
            current_number = project.change_orders.aggregate(
                maximum=Max('number')
            )['maximum']
            replacement = ChangeOrder(
                project=project,
                number=(current_number or 0) + 1,
                title=original.title,
                description=original.description,
                reason=original.reason,
                price_delta=original.price_delta,
                cost_delta=original.cost_delta,
                schedule_delta_days=original.schedule_delta_days,
                required_approvals=original.required_approvals,
                created_by=request.user,
                replaces=original,
            )
            replacement.full_clean()
            replacement.save()
            for line_item in original.line_items.all():
                ChangeOrderLineItem.objects.create(
                    change_order=replacement,
                    category=line_item.category,
                    cost_code=line_item.cost_code,
                    description=line_item.description,
                    quantity=line_item.quantity,
                    unit_price=line_item.unit_price,
                    unit_cost=line_item.unit_cost,
                    sort_order=line_item.sort_order,
                )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.CHANGE_ORDER_REPLACEMENT_CREATED,
                summary=(
                    f'{request.user.email} created {replacement.display_number} '
                    f'to replace {original.display_number}.'
                ),
                metadata={
                    'change_order_id': replacement.pk,
                    'replaces_change_order_id': original.pk,
                    'number': replacement.number,
                },
            )
        messages.success(
            request,
            f'{replacement.display_number} was created to replace '
            f'{original.display_number}.',
        )
        return redirect(
            'projects:change_order_edit',
            pk=project.pk,
            change_order_pk=replacement.pk,
        )


class ChangeOrderLineItemCreateView(LoginRequiredMixin, FormView):
    form_class = ChangeOrderLineItemForm
    template_name = 'projects/change_order_line_item_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.change_order = get_object_or_404(
            ChangeOrder,
            project=self.project,
            pk=kwargs['change_order_pk'],
        )
        if self.change_order.status != ChangeOrder.Status.DRAFT:
            raise PermissionDenied(
                'Line items can only be added to draft change orders.'
            )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'project': self.project,
                'change_order': self.change_order,
                'line_item': None,
            }
        )
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = ChangeOrderLineItem(change_order=self.change_order)
        kwargs['organization'] = self.project.organization
        return kwargs

    def form_valid(self, form):
        with transaction.atomic():
            change_order = get_object_or_404(
                ChangeOrder.objects.select_for_update(),
                project=self.project,
                pk=self.change_order.pk,
            )
            if change_order.status != ChangeOrder.Status.DRAFT:
                raise PermissionDenied(
                    'Line items can only be added to draft change orders.'
                )
            line_item = form.save(commit=False)
            line_item.change_order = change_order
            line_item.full_clean()
            line_item.save()
            change_order.recalculate_from_line_items()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.CHANGE_ORDER_LINE_ITEM_ADDED,
                summary=(
                    f'{self.request.user.email} added line item '
                    f'"{line_item.description}" to {change_order.display_number}.'
                ),
                metadata={
                    'change_order_id': change_order.pk,
                    'line_item_id': line_item.pk,
                    'total_price': str(line_item.total_price),
                    'total_cost': str(line_item.total_cost),
                },
            )
        messages.success(self.request, f'{line_item.description} was added.')
        return redirect(
            'projects:change_order_detail',
            pk=self.project.pk,
            change_order_pk=self.change_order.pk,
        )


class ChangeOrderLineItemUpdateView(LoginRequiredMixin, FormView):
    form_class = ChangeOrderLineItemForm
    template_name = 'projects/change_order_line_item_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.change_order = get_object_or_404(
            ChangeOrder,
            project=self.project,
            pk=kwargs['change_order_pk'],
        )
        self.line_item = get_object_or_404(
            ChangeOrderLineItem,
            change_order=self.change_order,
            pk=kwargs['line_item_pk'],
        )
        if self.change_order.status != ChangeOrder.Status.DRAFT:
            raise PermissionDenied(
                'Line items can only be edited in draft change orders.'
            )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.line_item
        kwargs['organization'] = self.project.organization
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'project': self.project,
                'change_order': self.change_order,
                'line_item': self.line_item,
            }
        )
        return context

    def form_valid(self, form):
        editable_fields = tuple(ChangeOrderLineItemForm.Meta.fields)
        with transaction.atomic():
            change_order = get_object_or_404(
                ChangeOrder.objects.select_for_update(),
                project=self.project,
                pk=self.change_order.pk,
            )
            if change_order.status != ChangeOrder.Status.DRAFT:
                raise PermissionDenied(
                    'Line items can only be edited in draft change orders.'
                )
            line_item = get_object_or_404(
                ChangeOrderLineItem.objects.select_for_update(),
                change_order=change_order,
                pk=self.line_item.pk,
            )
            for field_name in editable_fields:
                setattr(line_item, field_name, form.cleaned_data[field_name])
            line_item.full_clean()
            line_item.save(update_fields=editable_fields + ('updated_at',))
            change_order.recalculate_from_line_items()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.CHANGE_ORDER_LINE_ITEM_UPDATED,
                summary=(
                    f'{self.request.user.email} updated line item '
                    f'"{line_item.description}" in {change_order.display_number}.'
                ),
                metadata={
                    'change_order_id': change_order.pk,
                    'line_item_id': line_item.pk,
                    'total_price': str(line_item.total_price),
                    'total_cost': str(line_item.total_cost),
                },
            )
        messages.success(self.request, f'{line_item.description} was updated.')
        return redirect(
            'projects:change_order_detail',
            pk=self.project.pk,
            change_order_pk=self.change_order.pk,
        )


class ChangeOrderLineItemDeleteView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, change_order_pk, line_item_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            change_order = get_object_or_404(
                ChangeOrder.objects.select_for_update(),
                project=project,
                pk=change_order_pk,
            )
            if change_order.status != ChangeOrder.Status.DRAFT:
                raise PermissionDenied('Line items can only be removed from drafts.')
            line_item = get_object_or_404(
                ChangeOrderLineItem, change_order=change_order, pk=line_item_pk
            )
            description = line_item.description
            line_item_id = line_item.pk
            line_item.delete()
            change_order.recalculate_from_line_items()
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.CHANGE_ORDER_LINE_ITEM_REMOVED,
                summary=(
                    f'{request.user.email} removed line item "{description}" from '
                    f'{change_order.display_number}.'
                ),
                metadata={
                    'change_order_id': change_order.pk,
                    'line_item_id': line_item_id,
                },
            )
        messages.success(request, f'{description} was removed.')
        return redirect(
            'projects:change_order_detail',
            pk=project.pk,
            change_order_pk=change_order.pk,
        )


class EstimateListView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/estimate_list.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = estimates_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        estimates = self.project.estimates.select_related('created_by', 'decided_by')
        if can_approve_for_project(self.request.user, self.project):
            estimates = estimates.exclude(status=Estimate.Status.DRAFT)
        context.update(
            {
                'project': self.project,
                'estimates': estimates,
                'can_manage_project': can_manage_project(
                    self.request.user, self.project
                ),
            }
        )
        return context


class EstimateCreateView(LoginRequiredMixin, FormView):
    form_class = EstimateForm
    template_name = 'projects/estimate_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['organization'] = self.project.organization
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'estimate': None})
        return context

    def form_valid(self, form):
        with transaction.atomic():
            Project.objects.select_for_update().get(pk=self.project.pk)
            current_number = self.project.estimates.aggregate(
                maximum=Max('number')
            )['maximum']
            estimate = form.save(commit=False)
            estimate.project = self.project
            estimate.number = (current_number or 0) + 1
            estimate.created_by = self.request.user
            estimate.full_clean()
            estimate.save()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.ESTIMATE_CREATED,
                summary=(
                    f'{self.request.user.email} created '
                    f'{estimate.display_number} - "{estimate.title}".'
                ),
                metadata={'estimate_id': estimate.pk, 'number': estimate.number},
            )
        messages.success(self.request, f'{estimate.display_number} was created.')
        return redirect(
            'projects:estimate_detail',
            pk=self.project.pk,
            estimate_pk=estimate.pk,
        )


class EstimateUpdateView(LoginRequiredMixin, FormView):
    form_class = EstimateForm
    template_name = 'projects/estimate_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.estimate = get_object_or_404(
            Estimate,
            project=self.project,
            pk=kwargs['estimate_pk'],
        )
        if self.estimate.status != Estimate.Status.DRAFT:
            raise PermissionDenied('Only draft estimates can be edited.')
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.estimate
        kwargs['organization'] = self.project.organization
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'estimate': self.estimate})
        return context

    def form_valid(self, form):
        editable_fields = tuple(EstimateForm.Meta.fields)
        with transaction.atomic():
            estimate = get_object_or_404(
                Estimate.objects.select_for_update(),
                project=self.project,
                pk=self.estimate.pk,
            )
            if estimate.status != Estimate.Status.DRAFT:
                raise PermissionDenied('Only draft estimates can be edited.')
            for field_name in editable_fields:
                setattr(estimate, field_name, form.cleaned_data[field_name])
            estimate.full_clean()
            estimate.save(update_fields=editable_fields + ('updated_at',))
            estimate.recalculate_from_line_items()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.ESTIMATE_UPDATED,
                summary=(
                    f'{self.request.user.email} updated '
                    f'{estimate.display_number} - "{estimate.title}".'
                ),
                metadata={'estimate_id': estimate.pk, 'number': estimate.number},
            )
        messages.success(self.request, f'{estimate.display_number} was updated.')
        return redirect(
            'projects:estimate_detail',
            pk=self.project.pk,
            estimate_pk=estimate.pk,
        )


class EstimateDetailView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/estimate_detail.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = estimates_project_or_404(request.user, kwargs['pk'])
        self.estimate = visible_estimate_or_404(
            request.user, self.project, kwargs['estimate_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        viewer_is_client = can_approve_for_project(self.request.user, self.project)
        can_manage = can_manage_project(self.request.user, self.project)
        decisions = list(self.estimate.decisions.select_related('decided_by'))
        progress = evaluate_approval_progress(
            decisions, self.estimate.required_approvals
        )
        viewer_already_decided = any(
            decision.decided_by_id == self.request.user.pk for decision in decisions
        )
        context.update(
            {
                'project': self.project,
                'estimate': self.estimate,
                'can_manage_project': can_manage,
                'can_decide': bool(
                    viewer_is_client
                    and self.estimate.status == Estimate.Status.PENDING
                    and not viewer_already_decided
                ),
                'decision_form': EstimateDecisionForm(),
                'decisions': decisions,
                'approval_progress': progress,
                'line_items': self.estimate.line_items.all(),
                'void_form': (
                    EstimateVoidForm()
                    if can_manage and self.estimate.status == Estimate.Status.PENDING
                    else None
                ),
                'replacement': getattr(self.estimate, 'replaced_by', None),
            }
        )
        return context


class EstimateSubmitView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, estimate_pk):
        project = managed_project_or_404(request.user, pk)
        if not document_client_recipients(project):
            messages.error(
                request,
                'Assign an active client to the project before requesting approval.',
            )
            return redirect('projects:estimate_detail', pk=project.pk, estimate_pk=estimate_pk)
        with transaction.atomic():
            estimate = get_object_or_404(
                Estimate.objects.select_for_update(),
                project=project,
                pk=estimate_pk,
            )
            if estimate.status != Estimate.Status.DRAFT:
                raise PermissionDenied('Only draft estimates can be submitted.')
            if not estimate.line_items.exists():
                raise PermissionDenied('Add at least one line item before submitting.')
            if project.contract_amount is not None:
                raise PermissionDenied(
                    'This project already has an approved estimate. Use a change '
                    'order for further pricing changes.'
                )
            estimate.status = Estimate.Status.PENDING
            estimate.submitted_by = request.user
            estimate.submitted_at = timezone.now()
            estimate.full_clean()
            estimate.save(
                update_fields=('status', 'submitted_by', 'submitted_at', 'updated_at')
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.ESTIMATE_SUBMITTED,
                summary=(
                    f'{request.user.email} sent {estimate.display_number} '
                    'to the client for a decision.'
                ),
                metadata={'estimate_id': estimate.pk, 'number': estimate.number},
            )
        delivery_result = send_estimate_review_notification(request, estimate)
        warn_if_notification_failed(request, delivery_result)
        messages.success(request, 'The estimate was sent to the client.')
        return redirect('projects:estimate_detail', pk=project.pk, estimate_pk=estimate.pk)


class EstimateDecisionView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, estimate_pk):
        project = estimates_project_or_404(request.user, pk)
        if not can_approve_for_project(request.user, project):
            raise PermissionDenied('Only assigned clients can record a decision.')
        form = EstimateDecisionForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Choose approve or decline before submitting.')
            return redirect('projects:estimate_detail', pk=project.pk, estimate_pk=estimate_pk)
        with transaction.atomic():
            estimate = get_object_or_404(
                Estimate.objects.select_for_update(),
                project=project,
                pk=estimate_pk,
            )
            if estimate.status != Estimate.Status.PENDING:
                messages.info(request, 'This estimate is no longer awaiting a decision.')
                return redirect(
                    'projects:estimate_detail', pk=project.pk, estimate_pk=estimate.pk
                )
            if estimate.decisions.filter(decided_by=request.user).exists():
                messages.info(
                    request, 'Your decision for this estimate is already recorded.'
                )
                return redirect(
                    'projects:estimate_detail', pk=project.pk, estimate_pk=estimate.pk
                )
            decision = EstimateDecision.objects.create(
                estimate=estimate,
                decided_by=request.user,
                decision=form.cleaned_data['decision'],
                comment=form.cleaned_data['comment'],
            )
            progress = evaluate_approval_progress(
                estimate.decisions.all(), estimate.required_approvals
            )
            resolved = progress['resolved']
            if resolved:
                estimate.status = (
                    Estimate.Status.APPROVED
                    if progress['outcome'] == 'approved'
                    else Estimate.Status.DECLINED
                )
                estimate.client_comment = decision.comment
                estimate.decided_by = decision.decided_by
                estimate.decided_at = decision.decided_at
                estimate.full_clean()
                estimate.save(
                    update_fields=(
                        'status',
                        'client_comment',
                        'decided_by',
                        'decided_at',
                        'updated_at',
                    )
                )
                if estimate.status == Estimate.Status.APPROVED:
                    locked_project = Project.objects.select_for_update().get(
                        pk=project.pk
                    )
                    if locked_project.contract_amount is None:
                        locked_project.contract_amount = estimate.price_total
                        locked_project.save(
                            update_fields=('contract_amount', 'updated_at')
                        )
                summary = (
                    f'{request.user.email} {estimate.get_status_display().lower()} '
                    f'{estimate.display_number} - "{estimate.title}".'
                )
            else:
                summary = (
                    f'{request.user.email} {decision.get_decision_display().lower()} '
                    f'{estimate.display_number} - "{estimate.title}" '
                    f"({progress['approved_count']} of "
                    f"{progress['required_approvals']} approvals recorded)."
                )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.ESTIMATE_DECIDED,
                summary=summary,
                metadata={
                    'estimate_id': estimate.pk,
                    'number': estimate.number,
                    'decision': decision.decision,
                    'resolved': resolved,
                    'approved_count': progress['approved_count'],
                    'required_approvals': progress['required_approvals'],
                },
            )
        if resolved:
            delivery_result = send_estimate_decision_notification(request, estimate)
            warn_if_notification_failed(request, delivery_result)
            messages.success(request, 'Your estimate decision was recorded.')
        else:
            remaining = progress['required_approvals'] - progress['approved_count']
            messages.success(
                request,
                f'Your approval was recorded. {remaining} more approval(s) needed.',
            )
        return redirect('projects:estimate_detail', pk=project.pk, estimate_pk=estimate.pk)


class EstimateVoidView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, estimate_pk):
        project = managed_project_or_404(request.user, pk)
        form = EstimateVoidForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Provide a reason before voiding this estimate.')
            return redirect('projects:estimate_detail', pk=project.pk, estimate_pk=estimate_pk)
        with transaction.atomic():
            estimate = get_object_or_404(
                Estimate.objects.select_for_update(),
                project=project,
                pk=estimate_pk,
            )
            if estimate.status != Estimate.Status.PENDING:
                raise PermissionDenied('Only pending estimates can be voided.')
            estimate.status = Estimate.Status.VOIDED
            estimate.voided_by = request.user
            estimate.voided_at = timezone.now()
            estimate.void_reason = form.cleaned_data['reason']
            estimate.full_clean()
            estimate.save(
                update_fields=(
                    'status',
                    'voided_by',
                    'voided_at',
                    'void_reason',
                    'updated_at',
                )
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.ESTIMATE_VOIDED,
                summary=(
                    f'{request.user.email} voided {estimate.display_number} '
                    f'- "{estimate.title}".'
                ),
                metadata={'estimate_id': estimate.pk, 'number': estimate.number},
            )
        delivery_result = send_estimate_voided_notification(request, estimate)
        warn_if_notification_failed(request, delivery_result)
        messages.success(request, 'The estimate was voided.')
        return redirect('projects:estimate_detail', pk=project.pk, estimate_pk=estimate.pk)


class EstimateReviseView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, estimate_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            estimate = get_object_or_404(
                Estimate.objects.select_for_update(),
                project=project,
                pk=estimate_pk,
            )
            if estimate.status != Estimate.Status.DECLINED:
                raise PermissionDenied('Only declined estimates can be revised.')
            estimate.status = Estimate.Status.DRAFT
            estimate.submitted_by = None
            estimate.submitted_at = None
            estimate.decided_by = None
            estimate.decided_at = None
            estimate.client_comment = ''
            estimate.full_clean()
            estimate.save(
                update_fields=(
                    'status',
                    'submitted_by',
                    'submitted_at',
                    'decided_by',
                    'decided_at',
                    'client_comment',
                    'updated_at',
                )
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.ESTIMATE_REVISED,
                summary=(
                    f'{request.user.email} reopened {estimate.display_number} '
                    f'- "{estimate.title}" for revision.'
                ),
                metadata={'estimate_id': estimate.pk, 'number': estimate.number},
            )
        messages.success(request, f'{estimate.display_number} was reopened as a draft.')
        return redirect('projects:estimate_edit', pk=project.pk, estimate_pk=estimate.pk)


class EstimateReplaceView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, estimate_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            original = get_object_or_404(
                Estimate.objects.select_for_update(),
                project=project,
                pk=estimate_pk,
            )
            if original.status != Estimate.Status.DECLINED:
                raise PermissionDenied('Only declined estimates can be replaced.')
            if getattr(original, 'replaced_by', None):
                raise PermissionDenied('This estimate already has a replacement.')
            Project.objects.select_for_update().get(pk=project.pk)
            current_number = project.estimates.aggregate(maximum=Max('number'))['maximum']
            replacement = Estimate(
                project=project,
                number=(current_number or 0) + 1,
                title=original.title,
                description=original.description,
                subtotal_total=original.subtotal_total,
                tax_rate=original.tax_rate,
                tax_amount=original.tax_amount,
                price_total=original.price_total,
                cost_total=original.cost_total,
                required_approvals=original.required_approvals,
                created_by=request.user,
                replaces=original,
            )
            replacement.full_clean()
            replacement.save()
            for line_item in original.line_items.all():
                EstimateLineItem.objects.create(
                    estimate=replacement,
                    category=line_item.category,
                    cost_code=line_item.cost_code,
                    description=line_item.description,
                    quantity=line_item.quantity,
                    unit_price=line_item.unit_price,
                    unit_cost=line_item.unit_cost,
                    sort_order=line_item.sort_order,
                )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.ESTIMATE_REPLACEMENT_CREATED,
                summary=(
                    f'{request.user.email} created {replacement.display_number} '
                    f'to replace {original.display_number}.'
                ),
                metadata={
                    'estimate_id': replacement.pk,
                    'replaces_estimate_id': original.pk,
                    'number': replacement.number,
                },
            )
        messages.success(
            request,
            f'{replacement.display_number} was created to replace '
            f'{original.display_number}.',
        )
        return redirect('projects:estimate_edit', pk=project.pk, estimate_pk=replacement.pk)


class EstimateLineItemCreateView(LoginRequiredMixin, FormView):
    form_class = EstimateLineItemForm
    template_name = 'projects/estimate_line_item_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.estimate = get_object_or_404(
            Estimate,
            project=self.project,
            pk=kwargs['estimate_pk'],
        )
        if self.estimate.status != Estimate.Status.DRAFT:
            raise PermissionDenied('Line items can only be added to draft estimates.')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {'project': self.project, 'estimate': self.estimate, 'line_item': None}
        )
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = EstimateLineItem(estimate=self.estimate)
        kwargs['organization'] = self.project.organization
        return kwargs

    def form_valid(self, form):
        with transaction.atomic():
            estimate = get_object_or_404(
                Estimate.objects.select_for_update(),
                project=self.project,
                pk=self.estimate.pk,
            )
            if estimate.status != Estimate.Status.DRAFT:
                raise PermissionDenied(
                    'Line items can only be added to draft estimates.'
                )
            line_item = form.save(commit=False)
            line_item.estimate = estimate
            line_item.full_clean()
            line_item.save()
            estimate.recalculate_from_line_items()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.ESTIMATE_LINE_ITEM_ADDED,
                summary=(
                    f'{self.request.user.email} added line item '
                    f'"{line_item.description}" to {estimate.display_number}.'
                ),
                metadata={'estimate_id': estimate.pk, 'line_item_id': line_item.pk},
            )
        messages.success(self.request, f'{line_item.description} was added.')
        return redirect(
            'projects:estimate_detail',
            pk=self.project.pk,
            estimate_pk=self.estimate.pk,
        )


class EstimateLineItemUpdateView(LoginRequiredMixin, FormView):
    form_class = EstimateLineItemForm
    template_name = 'projects/estimate_line_item_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.estimate = get_object_or_404(
            Estimate,
            project=self.project,
            pk=kwargs['estimate_pk'],
        )
        self.line_item = get_object_or_404(
            EstimateLineItem,
            estimate=self.estimate,
            pk=kwargs['line_item_pk'],
        )
        if self.estimate.status != Estimate.Status.DRAFT:
            raise PermissionDenied('Line items can only be edited in draft estimates.')
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.line_item
        kwargs['organization'] = self.project.organization
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'project': self.project,
                'estimate': self.estimate,
                'line_item': self.line_item,
            }
        )
        return context

    def form_valid(self, form):
        editable_fields = tuple(EstimateLineItemForm.Meta.fields)
        with transaction.atomic():
            estimate = get_object_or_404(
                Estimate.objects.select_for_update(),
                project=self.project,
                pk=self.estimate.pk,
            )
            if estimate.status != Estimate.Status.DRAFT:
                raise PermissionDenied(
                    'Line items can only be edited in draft estimates.'
                )
            line_item = get_object_or_404(
                EstimateLineItem.objects.select_for_update(),
                estimate=estimate,
                pk=self.line_item.pk,
            )
            for field_name in editable_fields:
                setattr(line_item, field_name, form.cleaned_data[field_name])
            line_item.full_clean()
            line_item.save(update_fields=editable_fields + ('updated_at',))
            estimate.recalculate_from_line_items()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.ESTIMATE_LINE_ITEM_UPDATED,
                summary=(
                    f'{self.request.user.email} updated line item '
                    f'"{line_item.description}" in {estimate.display_number}.'
                ),
                metadata={'estimate_id': estimate.pk, 'line_item_id': line_item.pk},
            )
        messages.success(self.request, f'{line_item.description} was updated.')
        return redirect(
            'projects:estimate_detail',
            pk=self.project.pk,
            estimate_pk=self.estimate.pk,
        )


class EstimateLineItemDeleteView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, estimate_pk, line_item_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            estimate = get_object_or_404(
                Estimate.objects.select_for_update(),
                project=project,
                pk=estimate_pk,
            )
            if estimate.status != Estimate.Status.DRAFT:
                raise PermissionDenied('Line items can only be removed from drafts.')
            line_item = get_object_or_404(
                EstimateLineItem, estimate=estimate, pk=line_item_pk
            )
            description = line_item.description
            line_item_id = line_item.pk
            line_item.delete()
            estimate.recalculate_from_line_items()
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.ESTIMATE_LINE_ITEM_REMOVED,
                summary=(
                    f'{request.user.email} removed line item "{description}" from '
                    f'{estimate.display_number}.'
                ),
                metadata={'estimate_id': estimate.pk, 'line_item_id': line_item_id},
            )
        messages.success(request, f'{description} was removed.')
        return redirect('projects:estimate_detail', pk=project.pk, estimate_pk=estimate.pk)


class FinishSelectionListView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/selection_list.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = selections_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from .selection_board import board_context, remembered_view
        context.update(board_context(self.project, self.request.user, remembered_view(self.request, self.project)))
        return context


class FinishSelectionCreateView(LoginRequiredMixin, FormView):
    form_class = FinishSelectionForm
    template_name = 'projects/selection_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['project'] = self.project
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        package_id = self.request.GET.get('package')
        if package_id and self.project.selection_packages.filter(pk=package_id).exists():
            initial['package'] = package_id
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'selection': None})
        return context

    def form_valid(self, form):
        with transaction.atomic():
            Project.objects.select_for_update().get(pk=self.project.pk)
            current_number = FinishSelection.all_objects.filter(project=self.project).aggregate(
                maximum=Max('number')
            )['maximum']
            selection = form.save(commit=False)
            selection.project = self.project
            selection.package = resolve_selection_package(
                self.project, self.request.user, form
            )
            selection.number = (current_number or 0) + 1
            selection.created_by = self.request.user
            selection.full_clean()
            selection.save()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.SELECTION_CREATED,
                summary=(
                    f'{self.request.user.email} created '
                    f'{selection.display_number} - "{selection.title}".'
                ),
                metadata={
                    'selection_id': selection.pk,
                    'number': selection.number,
                    'allowance_amount': str(selection.allowance_amount),
                },
            )
        messages.success(
            self.request,
            f'{selection.display_number} was created. Add options before publishing.',
        )
        return redirect(
            'projects:selection_detail',
            pk=self.project.pk,
            selection_pk=selection.pk,
        )


class FinishSelectionUpdateView(LoginRequiredMixin, FormView):
    form_class = FinishSelectionForm
    template_name = 'projects/selection_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.selection = get_object_or_404(
            FinishSelection,
            project=self.project,
            pk=kwargs['selection_pk'],
        )
        if self.selection.status != FinishSelection.Status.DRAFT:
            raise PermissionDenied('Only draft selections can be edited.')
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.selection
        kwargs['project'] = self.project
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'selection': self.selection})
        return context

    def form_valid(self, form):
        editable_fields = tuple(FinishSelectionForm.Meta.fields)
        with transaction.atomic():
            selection = get_object_or_404(
                FinishSelection.objects.select_for_update(),
                project=self.project,
                pk=self.selection.pk,
            )
            if selection.status != FinishSelection.Status.DRAFT:
                raise PermissionDenied('Only draft selections can be edited.')
            for field_name in editable_fields:
                if field_name == 'package':
                    continue
                setattr(selection, field_name, form.cleaned_data[field_name])
            selection.package = resolve_selection_package(
                self.project, self.request.user, form
            )
            selection.full_clean()
            selection.save(update_fields=editable_fields + ('updated_at',))
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.SELECTION_UPDATED,
                summary=(
                    f'{self.request.user.email} updated '
                    f'{selection.display_number} - "{selection.title}".'
                ),
                metadata={
                    'selection_id': selection.pk,
                    'number': selection.number,
                    'allowance_amount': str(selection.allowance_amount),
                },
            )
        messages.success(self.request, f'{selection.display_number} was updated.')
        return redirect(
            'projects:selection_detail',
            pk=self.project.pk,
            selection_pk=selection.pk,
        )


class FinishSelectionDetailView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/selection_detail.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = selections_project_or_404(request.user, kwargs['pk'])
        self.selection = visible_selection_or_404(
            request.user, self.project, kwargs['selection_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        viewer_is_client = is_project_client(self.request.user, self.project)
        can_manage = can_manage_project(self.request.user, self.project)
        can_choose = bool(
            viewer_is_client and self.selection.status == FinishSelection.Status.OPEN
        )
        context.update(
            {
                'project': self.project,
                'selection': self.selection,
                **note_context(self.request.user, self.selection),
                **conversation_context(self.request, self.selection, kwargs.get('selection_message_form')),
                'deadline_form': DeadlineForm(instance=self.selection),
                'selection_options': self.selection.options.prefetch_related('gallery_images', 'documents'),
                'reference_photos': self.selection.reference_photos.all() if can_manage else self.selection.reference_photos.filter(client_visible=True),
                'can_manage_project': can_manage,
                'can_choose': can_choose,
                'decision_form': SelectionDecisionForm(selection=self.selection),
                'can_request_custom': can_choose,
                'custom_request_form': SelectionCustomRequestForm(),
                'custom_requests': self.selection.custom_requests.select_related(
                    'requested_by', 'reviewed_by'
                ),
                'can_set_credit_disposition': bool(
                    can_manage
                    and self.selection.has_credit
                    and self.selection.credit_disposition
                    == FinishSelection.CreditDisposition.UNDETERMINED
                ),
                'credit_disposition_form': SelectionCreditDispositionForm(),
                'selection_invoice': getattr(self.selection, 'invoice', None),
                'can_create_credit_change_order': bool(
                    can_manage
                    and self.selection.has_credit
                    and self.selection.credit_disposition
                    == FinishSelection.CreditDisposition.APPLY_ELSEWHERE
                    and not self.selection.credit_change_orders.exclude(
                        status=ChangeOrder.Status.VOIDED
                    ).exists()
                ),
                'can_send_reminder': bool(
                    can_manage
                    and self.selection.status == FinishSelection.Status.OPEN
                ),
            }
        )
        return context


class SelectionMessageSendView(FinishSelectionDetailView):
    http_method_names = ('post',)

    def post(self, request, *args, **kwargs):
        form = ConversationReplyForm(request.POST, request.FILES, auto_id='selection_message_%s')
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(selection_message_form=form), status=400)
        try:
            message, created = save_selection_message(request, self.selection, form)
        except MessageUploadError:
            form.add_error('attachments', UPLOAD_ERROR)
            return self.render_to_response(self.get_context_data(selection_message_form=form), status=400)
        if created:
            warn_if_notification_failed(request, send_message_notifications(request, message))
        mark_message_sent(request, form.cleaned_data['submission_id'])
        messages.success(request, 'Message sent.' if created else 'Your message was already sent.')
        return redirect(conversation_url(message.thread))


class SelectionOptionCreateView(LoginRequiredMixin, FormView):
    form_class = SelectionOptionForm
    template_name = 'projects/selection_option_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.selection = get_object_or_404(
            FinishSelection,
            project=self.project,
            pk=kwargs['selection_pk'],
        )
        if self.selection.status != FinishSelection.Status.DRAFT:
            raise PermissionDenied('Options can only be added to draft selections.')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {'project': self.project, 'selection': self.selection, 'option': None}
        )
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = SelectionOption(selection=self.selection)
        return kwargs

    def form_valid(self, form):
        with saved_choice_files(form), transaction.atomic():
            selection = get_object_or_404(
                FinishSelection.objects.select_for_update(),
                project=self.project,
                pk=self.selection.pk,
            )
            if selection.status != FinishSelection.Status.DRAFT:
                raise PermissionDenied('Options can only be added to draft selections.')
            option = form.save(commit=False)
            option.selection = selection
            option.full_clean()
            option.save()
            form.save_gallery(option)
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.SELECTION_OPTION_ADDED,
                summary=(
                    f'{self.request.user.email} added option "{option.name}" to '
                    f'{selection.display_number}.'
                ),
                metadata={
                    'selection_id': selection.pk,
                    'option_id': option.pk,
                    'price': str(option.price),
                    'cost': str(option.cost),
                },
            )
        messages.success(self.request, f'{option.name} was added.')
        return redirect(
            'projects:selection_detail',
            pk=self.project.pk,
            selection_pk=self.selection.pk,
        )


class SelectionOptionUpdateView(LoginRequiredMixin, FormView):
    form_class = SelectionOptionForm
    template_name = 'projects/selection_option_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.selection = get_object_or_404(
            FinishSelection,
            project=self.project,
            pk=kwargs['selection_pk'],
        )
        self.option = get_object_or_404(
            SelectionOption,
            selection=self.selection,
            pk=kwargs['option_pk'],
        )
        if self.selection.status != FinishSelection.Status.DRAFT:
            raise PermissionDenied('Options can only be edited in draft selections.')
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.option
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'project': self.project,
                'selection': self.selection,
                'option': self.option,
            }
        )
        return context

    def form_valid(self, form):
        editable_fields = tuple(SelectionOptionForm.Meta.fields)
        with saved_choice_files(form), transaction.atomic():
            selection = get_object_or_404(
                FinishSelection.objects.select_for_update(),
                project=self.project,
                pk=self.selection.pk,
            )
            if selection.status != FinishSelection.Status.DRAFT:
                raise PermissionDenied('Options can only be edited in draft selections.')
            option = get_object_or_404(
                SelectionOption.objects.select_for_update(),
                selection=selection,
                pk=self.option.pk,
            )
            for field_name in editable_fields:
                if field_name in ('image', 'attachment'):
                    # ClearableFileInput yields the existing FieldFile (unchanged),
                    # False (cleared), or a new UploadedFile - never None here, so
                    # this mirrors FileField.save_form_data()'s own handling.
                    setattr(option, field_name, form.cleaned_data[field_name] or '')
                else:
                    setattr(option, field_name, form.cleaned_data[field_name])
            form.track_choice_files(option)
            option.full_clean()
            option.save(update_fields=editable_fields + ('updated_at',))
            form.save_gallery(option)
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.SELECTION_OPTION_UPDATED,
                summary=(
                    f'{self.request.user.email} updated option "{option.name}" in '
                    f'{selection.display_number}.'
                ),
                metadata={
                    'selection_id': selection.pk,
                    'option_id': option.pk,
                    'price': str(option.price),
                    'cost': str(option.cost),
                },
            )
        messages.success(self.request, f'{option.name} was updated.')
        return redirect(
            'projects:selection_detail',
            pk=self.project.pk,
            selection_pk=self.selection.pk,
        )


class SelectionOptionDeleteView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, selection_pk, option_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            selection = get_object_or_404(
                FinishSelection.objects.select_for_update(),
                project=project,
                pk=selection_pk,
            )
            if selection.status != FinishSelection.Status.DRAFT:
                raise PermissionDenied('Options can only be removed from drafts.')
            option = get_object_or_404(
                SelectionOption, selection=selection, pk=option_pk
            )
            option_name = option.name
            option_id = option.pk
            option.delete()
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.SELECTION_OPTION_REMOVED,
                summary=(
                    f'{request.user.email} removed option "{option_name}" from '
                    f'{selection.display_number}.'
                ),
                metadata={
                    'selection_id': selection.pk,
                    'option_id': option_id,
                },
            )
        messages.success(request, f'{option_name} was removed.')
        return redirect(
            'projects:selection_detail', pk=project.pk, selection_pk=selection.pk
        )


class FinishSelectionPublishView(LoginRequiredMixin, View):
    http_method_names = ('get', 'post')

    def render_form(self, request, project, selection, form):
        return render(request, 'projects/selection_publish.html', {
            'project': project, 'selection': selection, 'form': form,
            'recipients': document_client_recipients(project),
        })

    def get(self, request, pk, selection_pk):
        project = managed_project_or_404(request.user, pk)
        selection = get_object_or_404(FinishSelection, project=project, pk=selection_pk)
        if selection.status != FinishSelection.Status.DRAFT:
            raise PermissionDenied('Only draft selections can be published.')
        return self.render_form(request, project, selection, SelectionPublishForm())

    def post(self, request, pk, selection_pk):
        project = managed_project_or_404(request.user, pk)
        form = SelectionPublishForm(request.POST)
        with transaction.atomic():
            selection = get_object_or_404(
                FinishSelection.objects.select_for_update(),
                project=project, pk=selection_pk,
            )
            if selection.status != FinishSelection.Status.DRAFT:
                raise PermissionDenied('Only draft selections can be published.')
            valid = form.is_valid()
            if not document_client_recipients(project):
                form.add_error(None, 'Assign an active client to the project before publishing.')
            if not selection.options.exists():
                form.add_error(None, 'Add at least one option before publishing.')
            if not valid or form.errors:
                return self.render_form(request, project, selection, form)
            selection.status = FinishSelection.Status.OPEN
            selection.opened_by = request.user
            selection.opened_at = timezone.now()
            selection.full_clean()
            selection.save(
                update_fields=('status', 'opened_by', 'opened_at', 'updated_at')
            )
            note = None
            if form.cleaned_data['message_to_client']:
                note = SelectionClientNote.objects.create(
                    selection=selection, body=form.cleaned_data['message_to_client'], created_by=request.user,
                )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.SELECTION_PUBLISHED,
                summary=(
                    f'{request.user.email} published {selection.display_number} '
                    'for a client selection.'
                ),
                metadata={
                    'selection_id': selection.pk,
                    'number': selection.number,
                    'option_count': selection.options.count(),
                },
            )
        delivery_result = send_selection_review_notification(
            request, selection, message_to_client=form.cleaned_data['message_to_client'], selection_note=note,
        )
        warn_if_notification_failed(request, delivery_result)
        messages.success(request, 'The selection was published to the client.')
        return redirect(
            'projects:selection_detail', pk=project.pk, selection_pk=selection.pk
        )


class FinishSelectionChooseView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, selection_pk):
        project = selections_project_or_404(request.user, pk)
        if not is_project_client(request.user, project):
            raise PermissionDenied('Only assigned clients can choose an option.')
        selection = visible_selection_or_404(
            request.user,
            project,
            selection_pk,
        )
        form = SelectionDecisionForm(request.POST, selection=selection)
        if not form.is_valid():
            messages.error(request, 'Choose an option before submitting.')
            return redirect(
                'projects:selection_detail',
                pk=project.pk,
                selection_pk=selection.pk,
            )
        with transaction.atomic():
            selection = get_object_or_404(
                FinishSelection.objects.select_for_update(),
                project=project,
                pk=selection_pk,
            )
            if selection.status != FinishSelection.Status.OPEN:
                messages.info(request, 'This selection is no longer awaiting a choice.')
                return redirect(
                    'projects:selection_detail',
                    pk=project.pk,
                    selection_pk=selection.pk,
                )
            option = get_object_or_404(
                SelectionOption,
                selection=selection,
                pk=form.cleaned_data['option'].pk,
            )
            selection.status = FinishSelection.Status.SELECTED
            selection.chosen_option = option
            selection.selected_by = request.user
            selection.selected_at = timezone.now()
            selection.client_comment = form.cleaned_data['comment']
            selection.full_clean()
            selection.save(
                update_fields=(
                    'status',
                    'chosen_option',
                    'selected_by',
                    'selected_at',
                    'client_comment',
                    'updated_at',
                )
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.SELECTION_CHOSEN,
                summary=(
                    f'{request.user.email} selected "{option.name}" for '
                    f'{selection.display_number} - "{selection.title}".'
                ),
                metadata={
                    'selection_id': selection.pk,
                    'option_id': option.pk,
                    'price': str(option.price),
                    'allowance_variance': str(option.allowance_variance),
                },
            )
        delivery_result = send_selection_chosen_notification(request, selection)
        warn_if_notification_failed(request, delivery_result)
        messages.success(request, 'Your finish selection was recorded.')
        return redirect(
            'projects:selection_detail', pk=project.pk, selection_pk=selection.pk
        )


class FinishSelectionReopenView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, selection_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            selection = get_object_or_404(
                FinishSelection.objects.select_for_update(),
                project=project,
                pk=selection_pk,
            )
            if selection.status != FinishSelection.Status.SELECTED:
                raise PermissionDenied('Only completed selections can be reopened.')
            previous_option = selection.chosen_option
            previous_client = selection.selected_by
            selection.status = FinishSelection.Status.OPEN
            selection.chosen_option = None
            selection.selected_by = None
            selection.selected_at = None
            selection.client_comment = ''
            selection.credit_disposition = FinishSelection.CreditDisposition.UNDETERMINED
            selection.credit_disposition_set_by = None
            selection.credit_disposition_set_at = None
            selection.full_clean()
            selection.save(
                update_fields=(
                    'status',
                    'chosen_option',
                    'selected_by',
                    'selected_at',
                    'client_comment',
                    'credit_disposition',
                    'credit_disposition_set_by',
                    'credit_disposition_set_at',
                    'updated_at',
                )
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.SELECTION_REOPENED,
                summary=(
                    f'{request.user.email} reopened {selection.display_number} '
                    'for a new client choice.'
                ),
                metadata={
                    'selection_id': selection.pk,
                    'previous_option_id': previous_option.pk,
                    'previous_client_id': previous_client.pk,
                },
            )
        delivery_result = send_selection_review_notification(request, selection)
        warn_if_notification_failed(request, delivery_result)
        messages.success(request, 'The selection was reopened for the client.')
        return redirect(
            'projects:selection_detail', pk=project.pk, selection_pk=selection.pk
        )


class FinishSelectionVoidView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, selection_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            selection = get_object_or_404(
                FinishSelection.objects.select_for_update(),
                project=project,
                pk=selection_pk,
            )
            if selection.status != FinishSelection.Status.OPEN:
                raise PermissionDenied(
                    'Only selections awaiting a client choice can be voided.'
                )
            selection.status = FinishSelection.Status.VOIDED
            selection.voided_by = request.user
            selection.voided_at = timezone.now()
            selection.full_clean()
            selection.save(
                update_fields=('status', 'voided_by', 'voided_at', 'updated_at')
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.SELECTION_VOIDED,
                summary=(
                    f'{request.user.email} voided {selection.display_number} '
                    f'- "{selection.title}".'
                ),
                metadata={'selection_id': selection.pk, 'number': selection.number},
            )
        delivery_result = send_selection_voided_notification(request, selection)
        warn_if_notification_failed(request, delivery_result)
        messages.success(request, 'The selection request was voided.')
        return redirect(
            'projects:selection_detail', pk=project.pk, selection_pk=selection.pk
        )


class SelectionPackageDetailView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/selection_package_detail.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = selections_project_or_404(request.user, kwargs['pk'])
        self.package = get_object_or_404(
            SelectionPackage, project=self.project, pk=kwargs['package_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        choices = self.package.choices.select_related('chosen_option', 'selected_by')
        if is_project_client(self.request.user, self.project):
            choices = choices.exclude(status=FinishSelection.Status.DRAFT)
        choices = list(choices)
        context.update(
            {
                'project': self.project,
                'package': self.package,
                'choices': choices,
                'chosen_count': sum(
                    1 for choice in choices
                    if choice.status in (FinishSelection.Status.SELECTED, FinishSelection.Status.IMPORTED)
                ),
                'can_manage_project': can_manage_project(
                    self.request.user, self.project
                ),
            }
        )
        return context


class SelectionPackageUpdateView(LoginRequiredMixin, FormView):
    form_class = SelectionPackageForm
    template_name = 'projects/selection_package_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.package = get_object_or_404(
            SelectionPackage, project=self.project, pk=kwargs['package_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.package
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'package': self.package})
        return context

    def form_valid(self, form):
        editable_fields = tuple(SelectionPackageForm.Meta.fields)
        with transaction.atomic():
            package = get_object_or_404(
                SelectionPackage.objects.select_for_update(),
                project=self.project,
                pk=self.package.pk,
            )
            for field_name in editable_fields:
                setattr(package, field_name, form.cleaned_data[field_name])
            package.full_clean()
            package.save(update_fields=editable_fields + ('updated_at',))
        messages.success(self.request, f'{package.title} was updated.')
        return redirect(
            'projects:selection_package_detail',
            pk=self.project.pk,
            package_pk=package.pk,
        )


class SelectionOptionImageView(LoginRequiredMixin, View):
    def get(self, request, pk, selection_pk, option_pk):
        project = selections_project_or_404(request.user, pk)
        selection = visible_selection_or_404(request.user, project, selection_pk)
        option = get_object_or_404(SelectionOption, selection=selection, pk=option_pk)
        if not option.image:
            raise Http404
        from .image_previews import private_image_response
        return private_image_response(request, option.image)


class SelectionOptionAttachmentView(LoginRequiredMixin, View):
    def get(self, request, pk, selection_pk, option_pk, document_pk=None):
        project = selections_project_or_404(request.user, pk)
        selection = visible_selection_or_404(request.user, project, selection_pk)
        option = get_object_or_404(SelectionOption, selection=selection, pk=option_pk)
        if document_pk is not None:
            document = get_object_or_404(option.documents, pk=document_pk)
            file, filename = document.file, document.filename
        else:
            file, filename = option.attachment, option.attachment_filename
        if not file:
            raise Http404
        from .document_viewer import inline_document_response, preview_type

        if request.GET.get('inline') == '1' and request.GET.get('download') != '1':
            return inline_document_response(file, filename=filename)
        if request.GET.get('download') != '1':
            kind = preview_type(file)
            # Open PDFs as top-level documents. Embedded PDF viewers can remain
            # blank even when the same authenticated file opens correctly.
            if kind == 'application/pdf':
                return inline_document_response(file, filename=filename)
            return render(request, 'projects/selection_document_viewer.html', {
                'project': project, 'selection': selection, 'option': option,
                'filename': filename, 'preview_type': kind,
            })
        content_type, _ = mimetypes.guess_type(filename)
        response = FileResponse(
            file.open('rb'),
            as_attachment=True,
            filename=filename,
            content_type=content_type or 'application/octet-stream',
        )
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response


class SelectionCustomRequestCreateView(LoginRequiredMixin, FormView):
    form_class = SelectionCustomRequestForm
    http_method_names = ('post',)

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = selections_project_or_404(request.user, kwargs['pk'])
        if not is_project_client(request.user, self.project):
            raise PermissionDenied('Only assigned clients can request a custom option.')
        self.selection = visible_selection_or_404(
            request.user, self.project, kwargs['selection_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def form_invalid(self, form):
        messages.error(self.request, 'Describe the custom option before submitting.')
        return redirect(
            'projects:selection_detail',
            pk=self.project.pk,
            selection_pk=self.selection.pk,
        )

    def form_valid(self, form):
        if self.selection.status != FinishSelection.Status.OPEN:
            messages.error(self.request, 'This selection is no longer awaiting a choice.')
            return redirect(
                'projects:selection_detail',
                pk=self.project.pk,
                selection_pk=self.selection.pk,
            )
        with transaction.atomic():
            custom_request = form.save(commit=False)
            custom_request.selection = self.selection
            custom_request.requested_by = self.request.user
            custom_request.full_clean()
            custom_request.save()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.SELECTION_CUSTOM_REQUEST_SUBMITTED,
                summary=(
                    f'{self.request.user.email} requested a custom option for '
                    f'{self.selection.display_number}.'
                ),
                metadata={
                    'selection_id': self.selection.pk,
                    'custom_request_id': custom_request.pk,
                },
            )
        delivery_result = send_selection_custom_request_notification(
            self.request, custom_request
        )
        warn_if_notification_failed(self.request, delivery_result)
        messages.success(self.request, 'Your custom option request was submitted.')
        return redirect(
            'projects:selection_detail',
            pk=self.project.pk,
            selection_pk=self.selection.pk,
        )


class SelectionCustomRequestReviewView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, selection_pk, custom_request_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            custom_request = get_object_or_404(
                SelectionCustomRequest.objects.select_for_update(),
                selection__project=project,
                selection_id=selection_pk,
                pk=custom_request_pk,
            )
            if custom_request.status != SelectionCustomRequest.Status.PENDING:
                messages.info(request, 'This request has already been reviewed.')
                return redirect(
                    'projects:selection_detail',
                    pk=project.pk,
                    selection_pk=selection_pk,
                )
            custom_request.status = SelectionCustomRequest.Status.REVIEWED
            custom_request.reviewed_by = request.user
            custom_request.reviewed_at = timezone.now()
            custom_request.full_clean()
            custom_request.save(
                update_fields=('status', 'reviewed_by', 'reviewed_at')
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.SELECTION_CUSTOM_REQUEST_REVIEWED,
                summary=(
                    f'{request.user.email} reviewed a custom option request for '
                    f'{custom_request.selection.display_number}.'
                ),
                metadata={
                    'selection_id': selection_pk,
                    'custom_request_id': custom_request.pk,
                },
            )
        change_order_create_url = reverse(
            'projects:change_order_create', args=(project.pk,)
        )
        return redirect(f'{change_order_create_url}?custom_request={custom_request.pk}')


class SelectionCreditDispositionView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, selection_pk):
        project = managed_project_or_404(request.user, pk)
        form = SelectionCreditDispositionForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Choose a credit disposition before submitting.')
            return redirect(
                'projects:selection_detail', pk=project.pk, selection_pk=selection_pk
            )
        with transaction.atomic():
            selection = get_object_or_404(
                FinishSelection.objects.select_for_update(),
                project=project,
                pk=selection_pk,
            )
            if not selection.has_credit:
                raise PermissionDenied('This selection has no credit to disposition.')
            if (
                selection.credit_disposition
                != FinishSelection.CreditDisposition.UNDETERMINED
            ):
                messages.info(request, 'A disposition is already recorded.')
                return redirect(
                    'projects:selection_detail',
                    pk=project.pk,
                    selection_pk=selection.pk,
                )
            selection.credit_disposition = form.cleaned_data['credit_disposition']
            selection.credit_disposition_set_by = request.user
            selection.credit_disposition_set_at = timezone.now()
            selection.full_clean()
            selection.save(
                update_fields=(
                    'credit_disposition',
                    'credit_disposition_set_by',
                    'credit_disposition_set_at',
                    'updated_at',
                )
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.SELECTION_CREDIT_DISPOSITION_SET,
                summary=(
                    f'{request.user.email} set the credit disposition for '
                    f'{selection.display_number} to '
                    f'{selection.get_credit_disposition_display()}.'
                ),
                metadata={
                    'selection_id': selection.pk,
                    'credit_disposition': selection.credit_disposition,
                },
            )
        messages.success(request, 'The credit disposition was recorded.')
        return redirect(
            'projects:selection_detail', pk=project.pk, selection_pk=selection.pk
        )


class FinishSelectionReminderView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, selection_pk):
        project = managed_project_or_404(request.user, pk)
        selection = get_object_or_404(
            FinishSelection, project=project, pk=selection_pk
        )
        if selection.status != FinishSelection.Status.OPEN:
            raise PermissionDenied('Only selections awaiting a choice can get a reminder.')
        delivery_result = send_selection_overdue_reminder(selection, request)
        warn_if_notification_failed(request, delivery_result)
        if delivery_result:
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.SELECTION_REMINDER_SENT,
                summary=(
                    f'{request.user.email} sent a reminder for '
                    f'{selection.display_number}.'
                ),
                metadata={'selection_id': selection.pk},
            )
        messages.success(request, 'Reminder processed. Each client receives at most one reminder per day through their enabled channels.' if delivery_result else 'No new reminder: clients may already have been reminded today or have alerts disabled.')
        return redirect(
            'projects:selection_detail', pk=project.pk, selection_pk=selection.pk
        )


class DailyLogListView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/daily_log_list.html'
    paginate_by = 12

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = daily_logs_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        logs = self.project.daily_logs.select_related(
            'created_by', 'published_by'
        ).prefetch_related('photos')
        if is_project_client(self.request.user, self.project):
            logs = logs.filter(client_visible=True)
        page_obj = Paginator(logs, self.paginate_by).get_page(
            self.request.GET.get('page')
        )
        context.update(
            {
                'project': self.project,
                'daily_logs': page_obj.object_list,
                'page_obj': page_obj,
                'can_manage_daily_logs': can_manage_daily_logs(
                    self.request.user, self.project
                ),
                'viewer_is_client': is_project_client(
                    self.request.user, self.project
                ),
            }
        )
        return context


class DailyLogCreateView(PhotoUploadFormMixin, LoginRequiredMixin, FormView):
    form_class = DailyLogForm
    template_name = 'projects/daily_log_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'daily_log': None})
        return context

    def form_valid(self, form):
        with photo_batch() as saved_photos:
            daily_log = form.save(commit=False)
            daily_log.project = self.project
            daily_log.created_by = self.request.user
            if daily_log.client_visible:
                daily_log.published_by = self.request.user
                daily_log.published_at = timezone.now()
            daily_log.full_clean()
            daily_log.save()
            save_update_photos(daily_log, form.cleaned_data.get("images", []), self.request.user, saved_photos)
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=(
                    ActivityEvent.Type.DAILY_LOG_PUBLISHED
                    if daily_log.client_visible
                    else ActivityEvent.Type.DAILY_LOG_CREATED
                ),
                summary=(
                    f'{self.request.user.email} '
                    f'{"published" if daily_log.client_visible else "created"} '
                    f'project update "{daily_log.title}".'
                ),
                metadata={'daily_log_id': daily_log.pk},
            )
        if daily_log.client_visible:
            delivery_result = send_daily_log_published_notification(
                self.request, daily_log
            )
            warn_if_notification_failed(self.request, delivery_result)
        messages.success(
            self.request,
            'The project update was published.'
            if daily_log.client_visible
            else 'The internal project update was saved.',
        )
        return redirect(
            'projects:daily_log_detail',
            pk=self.project.pk,
            daily_log_pk=daily_log.pk,
        )


class DailyLogUpdateView(PhotoUploadFormMixin, LoginRequiredMixin, FormView):
    form_class = DailyLogForm
    template_name = 'projects/daily_log_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.daily_log = get_object_or_404(
            DailyLog, project=self.project, pk=kwargs['daily_log_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.daily_log
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'daily_log': self.daily_log})
        return context

    def form_valid(self, form):
        with photo_batch() as saved_photos:
            daily_log = get_object_or_404(
                DailyLog.objects.select_for_update(),
                project=self.project,
                pk=self.daily_log.pk,
            )
            was_visible = daily_log.client_visible
            for field_name in ('log_date', 'title', 'summary', 'client_visible'):
                setattr(daily_log, field_name, form.cleaned_data[field_name])
            became_visible = daily_log.client_visible and not was_visible
            if became_visible:
                daily_log.published_by = self.request.user
                daily_log.published_at = timezone.now()
            daily_log.full_clean()
            daily_log.save()
            save_update_photos(daily_log, form.cleaned_data.get("images", []), self.request.user, saved_photos)
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=(
                    ActivityEvent.Type.DAILY_LOG_PUBLISHED
                    if became_visible
                    else ActivityEvent.Type.DAILY_LOG_UPDATED
                ),
                summary=(
                    f'{self.request.user.email} '
                    f'{"published" if became_visible else "updated"} '
                    f'project update "{daily_log.title}".'
                ),
                metadata={'daily_log_id': daily_log.pk},
            )
        if became_visible:
            delivery_result = send_daily_log_published_notification(
                self.request, daily_log
            )
            warn_if_notification_failed(self.request, delivery_result)
        messages.success(self.request, 'The project update was saved.')
        return redirect(
            'projects:daily_log_detail',
            pk=self.project.pk,
            daily_log_pk=daily_log.pk,
        )


class DailyLogDetailView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/daily_log_detail.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = daily_logs_project_or_404(request.user, kwargs['pk'])
        self.daily_log = visible_daily_log_or_404(
            request.user, self.project, kwargs['daily_log_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'project': self.project,
                'daily_log': self.daily_log,
                'photos': self.daily_log.photos.select_related('uploaded_by'),
                'photo_form': DailyLogPhotoForm(),
                'can_manage_daily_logs': can_manage_daily_logs(
                    self.request.user, self.project
                ),
            }
        )
        return context


class DailyLogPhotoCreateView(LoginRequiredMixin, FormView):
    form_class = DailyLogPhotoForm
    http_method_names = ('post',)

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        self.daily_log = get_object_or_404(
            DailyLog, project=self.project, pk=kwargs['daily_log_pk']
        )
        return super().dispatch(request, *args, **kwargs)

    def form_invalid(self, form):
        messages.error(
            self.request,
            'The photo could not be uploaded. Use a supported image within the size limit.',
        )
        return redirect(
            'projects:daily_log_detail',
            pk=self.project.pk,
            daily_log_pk=self.daily_log.pk,
        )

    def form_valid(self, form):
        photo = form.save(commit=False)
        photo.daily_log = self.daily_log
        photo.original_filename = form.cleaned_data['image'].name
        photo.uploaded_by = self.request.user
        photo.full_clean()
        photo.save()
        record_activity(
            organization=self.project.organization,
            project=self.project,
            actor=self.request.user,
            event_type=ActivityEvent.Type.DAILY_LOG_PHOTO_ADDED,
            summary=(
                f'{self.request.user.email} added a photo to project update '
                f'"{self.daily_log.title}".'
            ),
            metadata={
                'daily_log_id': self.daily_log.pk,
                'photo_id': photo.pk,
            },
        )
        messages.success(self.request, 'The progress photo was added.')
        return redirect(
            'projects:daily_log_detail',
            pk=self.project.pk,
            daily_log_pk=self.daily_log.pk,
        )


class DailyLogPhotoView(LoginRequiredMixin, View):
    def get(self, request, pk, daily_log_pk, photo_pk):
        project = daily_logs_project_or_404(request.user, pk)
        daily_log = visible_daily_log_or_404(request.user, project, daily_log_pk)
        photo = get_object_or_404(DailyLogPhoto, daily_log=daily_log, pk=photo_pk)
        return private_image_response(request, photo.image)


class DailyLogPhotoDeleteView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, daily_log_pk, photo_pk):
        project = managed_project_or_404(request.user, pk)
        daily_log = get_object_or_404(
            DailyLog, project=project, pk=daily_log_pk
        )
        with transaction.atomic():
            photo = get_object_or_404(
                DailyLogPhoto.objects.select_for_update(),
                daily_log=daily_log,
                pk=photo_pk,
            )
            photo_id = photo.pk
            storage = photo.image.storage
            stored_name = photo.image.name
            photo.delete()
            transaction.on_commit(lambda: storage.delete(stored_name))
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.DAILY_LOG_PHOTO_REMOVED,
                summary=(
                    f'{request.user.email} removed a photo from project update '
                    f'"{daily_log.title}".'
                ),
                metadata={'daily_log_id': daily_log.pk, 'photo_id': photo_id},
            )
        messages.success(request, 'The progress photo was removed.')
        return redirect(
            'projects:daily_log_detail',
            pk=project.pk,
            daily_log_pk=daily_log.pk,
        )


class ProjectScheduleView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/schedule.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = schedule_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        milestones = self.project.schedule_milestones.all()
        milestones = list(milestones)
        today = timezone.localdate()
        calendar_month = choose_calendar_month(
            milestones,
            self.request.GET.get('month', ''),
            today=today,
        )
        context.update(
            {
                'project': self.project,
                'milestones': milestones,
                'calendar_month': calendar_month,
                'calendar_weeks': build_month_calendar(
                    milestones,
                    calendar_month,
                    today=today,
                ),
                'previous_month': shift_month(calendar_month, -1),
                'next_month': shift_month(calendar_month, 1),
                'can_manage_project': can_manage_project(
                    self.request.user, self.project
                ),
                'can_manage_schedule': can_manage_schedule(
                    self.request.user, self.project
                ),
            }
        )
        return context


class ScheduleMilestoneCreateView(LoginRequiredMixin, FormView):
    form_class = ScheduleMilestoneForm
    template_name = 'projects/schedule_milestone_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = schedule_project_or_404(request.user, kwargs['pk'])
        if not can_manage_schedule(request.user, self.project):
            raise PermissionDenied(
                'Only administrators, managers, and project managers can manage the schedule.'
            )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'milestone': None})
        return context

    def form_valid(self, form):
        with transaction.atomic():
            milestone = form.save(commit=False)
            milestone.project = self.project
            milestone.created_by = self.request.user
            milestone.full_clean()
            milestone.save()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.SCHEDULE_MILESTONE_CREATED,
                summary=(
                    f'{self.request.user.email} created the schedule milestone '
                    f'"{milestone.title}".'
                ),
                metadata={
                    'milestone_id': milestone.pk,
                    'start_date': milestone.start_date.isoformat(),
                    'end_date': (
                        milestone.end_date.isoformat() if milestone.end_date else None
                    ),
                    'status': milestone.status,
                },
            )
        messages.success(self.request, f'{milestone.title} was added to the schedule.')
        return redirect('projects:schedule', pk=self.project.pk)


class ScheduleMilestoneUpdateView(LoginRequiredMixin, FormView):
    form_class = ScheduleMilestoneForm
    template_name = 'projects/schedule_milestone_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = schedule_project_or_404(request.user, kwargs['pk'])
        if not can_manage_schedule(request.user, self.project):
            raise PermissionDenied(
                'Only administrators, managers, and project managers can manage the schedule.'
            )
        self.milestone = get_object_or_404(
            ScheduleMilestone,
            project=self.project,
            pk=kwargs['milestone_pk'],
        )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.milestone
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'project': self.project, 'milestone': self.milestone})
        return context

    def form_valid(self, form):
        editable_fields = tuple(ScheduleMilestoneForm.Meta.fields)
        with transaction.atomic():
            milestone = get_object_or_404(
                ScheduleMilestone.objects.select_for_update(),
                project=self.project,
                pk=self.milestone.pk,
            )
            for field_name in editable_fields:
                setattr(milestone, field_name, form.cleaned_data[field_name])
            milestone.full_clean()
            milestone.save(update_fields=editable_fields + ('updated_at',))
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.SCHEDULE_MILESTONE_UPDATED,
                summary=(
                    f'{self.request.user.email} updated the schedule milestone '
                    f'"{milestone.title}".'
                ),
                metadata={
                    'milestone_id': milestone.pk,
                    'start_date': milestone.start_date.isoformat(),
                    'end_date': (
                        milestone.end_date.isoformat() if milestone.end_date else None
                    ),
                    'status': milestone.status,
                },
            )
        messages.success(self.request, f'{milestone.title} was updated.')
        return redirect('projects:schedule', pk=self.project.pk)


class ProjectMessageStatusView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, thread_pk, action):
        project = managed_project_or_404(request.user, pk)
        if action not in ('close', 'reopen'):
            raise PermissionDenied('Unknown conversation action.')
        desired_status = (
            ConversationThread.Status.CLOSED
            if action == 'close'
            else ConversationThread.Status.OPEN
        )
        verb = 'closed' if action == 'close' else 'reopened'
        with transaction.atomic():
            thread = get_object_or_404(
                ConversationThread.objects.select_for_update(),
                pk=thread_pk,
                project=project,
            )
            if thread.status == desired_status:
                messages.info(request, f'Conversation is already {verb}.')
                return redirect(
                    'projects:message_thread', pk=project.pk, thread_pk=thread.pk
                )
            thread.status = desired_status
            thread.save(update_fields=('status', 'updated_at'))
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.MESSAGE_THREAD_STATUS_CHANGED,
                summary=f'{request.user.email} {verb} "{thread.subject}".',
                metadata={
                    'thread_id': thread.pk,
                    'subject': thread.subject,
                    'status': thread.status,
                },
            )
        messages.success(request, f'Conversation {verb}.')
        return redirect(
            'projects:message_thread', pk=project.pk, thread_pk=thread.pk
        )


class ProjectCreateView(LoginRequiredMixin, FormView):
    form_class = ProjectForm
    template_name = 'projects/project_form.html'

    def get_organizations(self):
        return internal_organizations_for_user(
            self.request.user, management_only=True
        )

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not self.get_organizations().exists():
            raise PermissionDenied('You cannot create projects.')
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['organizations'] = self.get_organizations()
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        organization_id = self.request.GET.get('organization')
        if organization_id and self.get_organizations().filter(pk=organization_id).exists():
            initial['organization'] = organization_id
        elif self.get_organizations().count() == 1:
            initial['organization'] = self.get_organizations().first()
        return initial

    def form_valid(self, form):
        with transaction.atomic():
            project = form.save(commit=False)
            project.created_by = self.request.user
            project.save()
            membership = organization_membership_for(
                self.request.user, project.organization
            )
            if membership and membership.is_internal:
                ProjectInternalAccess.objects.create(
                    project=project,
                    membership=membership,
                    can_manage=True,
                    can_invite_clients=True,
                    is_project_manager=membership.role == OrganizationMembership.Role.PROJECT_MANAGER,
                    receives_notifications=True,
                    assigned_by=self.request.user,
                )
            record_activity(
                organization=project.organization,
                project=project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.PROJECT_CREATED,
                summary=f'{self.request.user.email} created the project.',
            )
        messages.success(self.request, f'{project.name} was created.')
        return redirect('projects:detail', pk=project.pk)


class ProjectUpdateView(LoginRequiredMixin, FormView):
    form_class = ProjectForm
    template_name = 'projects/project_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = managed_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update(
            {
                'instance': self.project,
                'organizations': Organization.objects.filter(
                    pk=self.project.organization_id
                ),
                'lock_organization': True,
            }
        )
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = self.project
        return context

    def form_valid(self, form):
        changed_fields = list(form.changed_data)
        project = form.save()
        if changed_fields:
            record_activity(
                organization=project.organization,
                project=project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.PROJECT_UPDATED,
                summary=f'{self.request.user.email} updated the project.',
                metadata={'fields': changed_fields},
            )
        messages.success(self.request, f'{project.name} was updated.')
        return redirect('projects:detail', pk=project.pk)


from .staff_clients import StaffClientForm, check_assignment, team as staff_client_team


class ProjectPeopleView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/project_people.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = people_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'project': self.project,
                'can_manage_project': can_manage_project(
                    self.request.user, self.project
                ),
                'staff_client_ids': set(staff_client_team(self.project).values_list('user_id', flat=True)),
                'staff_client_form': StaffClientForm(project=self.project, actor=self.request.user)
                if can_manage_organization(self.request.user, self.project.organization) else None,
                'internal_access_entries': self.project.internal_access.filter(
                    membership__is_active=True,
                ).select_related('membership__user'),
                'internal_access_form': ProjectInternalAccessForm(
                    project=self.project
                ),
                'project_memberships': self.project.project_memberships.select_related(
                    'user'
                ),
                'has_designated_client': self.project.project_memberships.filter(
                    role=OrganizationMembership.Role.CLIENT,
                    client_access_type=ProjectMembership.ClientAccessType.PRIMARY,
                    is_active=True,
                ).exists()
                or self.project.invitations.filter(
                    role=OrganizationMembership.Role.CLIENT,
                    client_access_type=ProjectMembership.ClientAccessType.PRIMARY,
                    accepted_at__isnull=True,
                    revoked_at__isnull=True,
                    expires_at__gt=timezone.now(),
                ).exists(),
                'invitations': self.project.invitations.select_related(
                    'invited_by', 'accepted_by'
                )[:50],
            }
        )
        return context


class ProjectInternalAccessUpdateView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk):
        project = managed_project_or_404(request.user, pk)
        form = ProjectInternalAccessForm(request.POST, project=project)
        if not form.is_valid():
            messages.error(request, 'Choose a valid internal user and permissions.')
            return redirect('projects:people', pk=project.pk)
        membership = form.cleaned_data['membership']
        existing_access = ProjectInternalAccess.objects.filter(
            project=project,
            membership=membership,
        ).first()
        was_project_manager = bool(
            existing_access
            and existing_access.is_active
            and existing_access.is_project_manager
        )
        defaults = {
            'is_project_manager': form.cleaned_data['is_project_manager'],
            'can_manage': form.cleaned_data['can_manage'],
            'can_invite_clients': form.cleaned_data['can_invite_clients'],
            'receives_notifications': (
                existing_access.receives_notifications if existing_access else True
            ),
            'is_active': True,
            'assigned_by': request.user,
        }
        with transaction.atomic():
            Project.objects.select_for_update().get(pk=project.pk)
            if is_project_client(membership.user, project):
                messages.error(request, 'Revoke primary client access before assigning an internal role on this project.')
                return redirect('projects:people', pk=project.pk)
            access, created = ProjectInternalAccess.objects.update_or_create(
                project=project,
                membership=membership,
                defaults=defaults,
            )
            access.full_clean()
            event_type = (
                ActivityEvent.Type.INTERNAL_ACCESS_ASSIGNED
                if created
                else ActivityEvent.Type.INTERNAL_ACCESS_UPDATED
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=event_type,
                summary=(
                    f'{request.user.email} {"assigned" if created else "updated"} '
                    f'project access for {membership.user.email}.'
                ),
                metadata={
                    'membership_id': membership.pk,
                    'is_project_manager': access.is_project_manager,
                    'can_manage': access.can_manage,
                    'can_invite_clients': access.can_invite_clients,
                    'receives_notifications': access.receives_notifications,
                },
            )
        if access.is_project_manager and not was_project_manager:
            delivery_result = send_project_assignment_notification(request, access)
            warn_if_notification_failed(request, delivery_result)
        messages.success(request, f'Project access updated for {membership.user.email}.')
        return redirect('projects:people', pk=project.pk)


class ProjectInternalAccessRevokeView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, access_pk):
        project = managed_project_or_404(request.user, pk)
        with transaction.atomic():
            access = get_object_or_404(
                ProjectInternalAccess.objects.select_for_update().select_related(
                    'membership__user'
                ),
                pk=access_pk,
                project=project,
            )
            if not access.is_active:
                messages.info(request, 'That project access is already revoked.')
                return redirect('projects:people', pk=project.pk)
            if access.membership.user_id == request.user.pk:
                messages.error(request, 'You cannot revoke your own project access.')
                return redirect('projects:people', pk=project.pk)
            access.is_active = False
            access.save(update_fields=('is_active', 'updated_at'))
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.INTERNAL_ACCESS_REVOKED,
                summary=(
                    f'{request.user.email} revoked project access for '
                    f'{access.membership.user.email}.'
                ),
                metadata={'membership_id': access.membership_id},
            )
        messages.success(request, f'Project access revoked for {access.user.email}.')
        return redirect('projects:people', pk=project.pk)


class ClientInviteView(LoginRequiredMixin, FormView):
    form_class = ClientInvitationForm
    template_name = 'projects/invite_client.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = people_project_or_404(request.user, kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['project'] = self.project
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = self.project
        return context

    def get_initial(self):
        initial = super().get_initial()
        if self.request.GET.get('access') == ProjectMembership.ClientAccessType.SIGNER:
            initial['client_access_type'] = ProjectMembership.ClientAccessType.SIGNER
        return initial

    def form_valid(self, form):
        with transaction.atomic():
            Project.objects.select_for_update().get(pk=self.project.pk)
            if (form.cleaned_data['client_access_type'] == 'primary'
                    and self.project.project_memberships.filter(role='client', client_access_type='primary', is_active=True).exists()):
                form.add_error('email', 'This project already has a primary client.')
                return self.form_invalid(form)
            if form.expired_invitation:
                form.expired_invitation.revoked_at = timezone.now()
                form.expired_invitation.save(update_fields=('revoked_at',))
            invitation = form.save(commit=False)
            invitation.project = self.project
            invitation.role = OrganizationMembership.Role.CLIENT
            invitation.invited_by = self.request.user
            invitation.full_clean()
            invitation.save()
            record_activity(
                organization=self.project.organization,
                project=self.project,
                actor=self.request.user,
                event_type=ActivityEvent.Type.CLIENT_INVITED,
                summary=f'{self.request.user.email} invited {invitation.email}.',
                metadata={'email': invitation.email},
            )
        delivery_result = send_project_invitation(self.request, invitation)
        add_invitation_delivery_message(
            self.request,
            delivery_result,
            invitation.email,
        )
        return redirect('projects:people', pk=self.project.pk)


class ProjectInvitationResendView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, invitation_pk):
        project = people_project_or_404(request.user, pk)
        old_invitation = get_object_or_404(
            ProjectInvitation, pk=invitation_pk, project=project
        )
        if staff_client_team(project).filter(user__email__iexact=old_invitation.email).exists():
            messages.error(request, 'Ask a company admin to assign this team member as the primary client.')
            return redirect('projects:people', pk=pk)
        if old_invitation.accepted_at:
            messages.error(request, 'Accepted invitations cannot be resent.')
            return redirect('projects:people', pk=project.pk)
        if (
            old_invitation.client_access_type
            == ProjectMembership.ClientAccessType.PRIMARY
            and project.project_memberships.filter(
            role=OrganizationMembership.Role.CLIENT,
            client_access_type=ProjectMembership.ClientAccessType.PRIMARY,
            is_active=True,
            ).exists()
        ):
            messages.error(
                request,
                'This project already has a designated client account holder.',
            )
            return redirect('projects:people', pk=project.pk)
        with transaction.atomic():
            old_invitation.revoked_at = timezone.now()
            old_invitation.save(update_fields=('revoked_at',))
            invitation = ProjectInvitation.objects.create(
                project=project,
                email=old_invitation.email,
                role=old_invitation.role,
                client_access_type=old_invitation.client_access_type,
                invited_by=request.user,
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.CLIENT_INVITE_RESENT,
                summary=f'{request.user.email} resent the invitation to {invitation.email}.',
                metadata={'email': invitation.email},
            )
        delivery_result = send_project_invitation(request, invitation)
        add_invitation_delivery_message(
            request,
            delivery_result,
            invitation.email,
            resent=True,
        )
        return redirect('projects:people', pk=project.pk)


class ProjectInvitationRevokeView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, invitation_pk):
        project = people_project_or_404(request.user, pk)
        invitation = get_object_or_404(
            ProjectInvitation, pk=invitation_pk, project=project
        )
        if invitation.accepted_at:
            messages.error(request, 'Accepted invitations cannot be revoked.')
        elif invitation.revoked_at:
            messages.info(request, 'That invitation is already revoked.')
        else:
            invitation.revoked_at = timezone.now()
            invitation.save(update_fields=('revoked_at',))
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=ActivityEvent.Type.CLIENT_INVITE_REVOKED,
                summary=f'{request.user.email} revoked the invitation to {invitation.email}.',
                metadata={'email': invitation.email},
            )
            messages.success(request, f'Invitation to {invitation.email} was revoked.')
        return redirect('projects:people', pk=project.pk)


class ProjectMemberAccessView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, pk, membership_pk, action):
        project = people_project_or_404(request.user, pk)
        if action not in ('revoke', 'restore'):
            raise PermissionDenied('Unknown access action.')
        active = action == 'restore'
        state = 'active' if active else 'revoked'
        verb = 'restored' if active else 'revoked'
        with transaction.atomic():
            Project.objects.select_for_update().get(pk=project.pk)
            membership = get_object_or_404(
                ProjectMembership.objects.select_for_update().select_related('user'),
                pk=membership_pk,
                project=project,
            )
            employee = staff_client_team(project).filter(user=membership.user).first()
            if employee and not can_manage_organization(request.user, project.organization):
                raise PermissionDenied('Only an administrator can change a staff client assignment.')
            if active and employee:
                error = check_assignment(request.user, project, employee)
                if error:
                    messages.error(request, error)
                    return redirect('projects:people', pk=project.pk)
            if membership.is_active == active:
                messages.info(request, f'Project access is already {state}.')
                return redirect('projects:people', pk=project.pk)
            if (
                active
                and membership.role == OrganizationMembership.Role.CLIENT
                and membership.client_access_type
                == ProjectMembership.ClientAccessType.PRIMARY
                and ProjectMembership.objects.select_for_update().filter(
                    project=project,
                    role=OrganizationMembership.Role.CLIENT,
                    client_access_type=ProjectMembership.ClientAccessType.PRIMARY,
                    is_active=True,
                ).exclude(pk=membership.pk).exists()
            ):
                messages.error(
                    request,
                    'Revoke the current designated client before restoring this account.',
                )
                return redirect('projects:people', pk=project.pk)
            membership.is_active = active
            membership.save(update_fields=('is_active',))
            event_type = (
                ActivityEvent.Type.CLIENT_ACCESS_RESTORED
                if active
                else ActivityEvent.Type.CLIENT_ACCESS_REVOKED
            )
            record_activity(
                organization=project.organization,
                project=project,
                actor=request.user,
                event_type=event_type,
                summary=(
                    f'{request.user.email} {verb} access for '
                    f'{membership.user.email}.'
                ),
                metadata={'email': membership.user.email},
            )
        messages.success(request, f'Project access was {verb}.')
        return redirect('projects:people', pk=project.pk)


class CompanyListView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/company_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['organizations'] = internal_organizations_for_user(self.request.user)
        return context


class NotificationListView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/notification_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['notifications'] = visible_notifications(self.request.user).select_related(
            'project', 'staff_thread'
        )[:100]
        context['projects'] = projects_for_user(self.request.user).order_by('name')
        return context


class NotificationMarkReadView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, notification_pk):
        notification = get_object_or_404(
            visible_notifications(request.user),
            pk=notification_pk,
            user=request.user,
        )
        if notification.read_at is None:
            notification.read_at = timezone.now()
            notification.save(update_fields=('read_at',))
        target = notification.url_path
        if not target or not target.startswith('/') or target.startswith('//'):
            target = reverse('projects:notification_list')
        return redirect(target)


class NotificationMarkAllReadView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request):
        visible_notifications(request.user).filter(read_at__isnull=True).update(
            read_at=timezone.now()
        )
        return redirect('projects:notification_list')


class ProjectNotificationSettingsView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/notification_settings.html'

    def event_choices(self):
        user, project = self.request.user, self.project
        allowed = {
            NotificationPreference.Event.MESSAGES: can_use_project_messaging(user, project),
            NotificationPreference.Event.DAILY_LOGS: can_use_daily_logs(user, project),
            NotificationPreference.Event.DOCUMENTS: can_use_project_documents(user, project),
            NotificationPreference.Event.ESTIMATES: can_use_estimates(user, project),
            NotificationPreference.Event.CHANGE_ORDERS: can_use_change_orders(user, project),
            NotificationPreference.Event.SELECTIONS: can_use_selections(user, project),
            NotificationPreference.Event.PUNCH_LIST: can_use_project_messaging(user, project),
            NotificationPreference.Event.SCHEDULE: can_use_schedule(user, project),
            NotificationPreference.Event.INVOICES: can_use_invoices(user, project),
            NotificationPreference.Event.PROJECT_ASSIGNMENTS: bool(
                not is_project_client(user, project) and (
                    user.is_superuser or internal_organizations_for_user(user).filter(pk=project.organization_id).exists()
                )
            ),
        }
        return [(value, label) for value, label in NotificationPreference.Event.choices if allowed[value]]

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.project = get_object_or_404(
            projects_for_user(request.user).select_related('organization'),
            pk=kwargs['pk'],
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        existing = {
            preference.event_type: preference
            for preference in NotificationPreference.objects.filter(
                user=self.request.user,
                project=self.project,
            )
        }
        context['project'] = self.project
        context['preference_rows'] = [
            {
                'value': value,
                'label': label,
                'email_enabled': existing.get(value).email_enabled if value in existing else True,
                'in_app_enabled': existing.get(value).in_app_enabled if value in existing else True,
            }
            for value, label in self.event_choices()
        ]
        return context

    def post(self, request, *args, **kwargs):
        for value, _label in self.event_choices():
            NotificationPreference.objects.update_or_create(
                user=request.user,
                project=self.project,
                event_type=value,
                defaults={
                    'email_enabled': request.POST.get(f'{value}_email') == 'on',
                    'in_app_enabled': request.POST.get(f'{value}_in_app') == 'on',
                },
            )
        messages.success(request, 'Notification preferences were saved.')
        return redirect('projects:notification_settings', pk=self.project.pk)


class OrganizationDisclosureListView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/disclosure_list.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.organization = get_object_or_404(Organization, slug=kwargs['slug'])
        if not can_manage_organization(request.user, self.organization):
            raise PermissionDenied('You cannot manage disclosures for this company.')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'organization': self.organization,
                'disclosures': self.organization.disclosures.all(),
                'form': kwargs.get('form') or OrganizationDisclosureForm(),
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        form = OrganizationDisclosureForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        disclosure = form.save(commit=False)
        disclosure.organization = self.organization
        disclosure.full_clean()
        disclosure.save()
        messages.success(request, 'Disclosure added.')
        return redirect('projects:disclosure_list', slug=self.organization.slug)


class OrganizationDisclosureUpdateView(LoginRequiredMixin, FormView):
    form_class = OrganizationDisclosureForm
    template_name = 'projects/disclosure_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.organization = get_object_or_404(Organization, slug=kwargs['slug'])
        if not can_manage_organization(request.user, self.organization):
            raise PermissionDenied('You cannot manage disclosures for this company.')
        self.disclosure = get_object_or_404(
            OrganizationDisclosure,
            pk=kwargs['disclosure_pk'],
            organization=self.organization,
        )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.disclosure
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'organization': self.organization, 'disclosure': self.disclosure})
        return context

    def form_valid(self, form):
        form.save()
        messages.success(self.request, 'Disclosure updated.')
        return redirect('projects:disclosure_list', slug=self.organization.slug)


class CompanyTeamView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/company_team.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.organization = internal_organization_or_404(
            request.user, kwargs['slug']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'organization': self.organization,
                'can_manage_team': can_manage_organization(
                    self.request.user, self.organization
                ),
                'team_memberships': self.organization.memberships.filter(
                    role__in=OrganizationMembership.INTERNAL_ROLES
                ).select_related('user'),
                'team_invitations': self.organization.team_invitations.annotate(
                    has_newer_invitation=Exists(OrganizationInvitation.objects.filter(
                        organization=self.organization, email__iexact=OuterRef('email'),
                        pk__gt=OuterRef('pk'),
                    )),
                    has_active_member=Exists(self.organization.memberships.filter(
                        user__email__iexact=OuterRef('email'), is_active=True,
                        role__in=OrganizationMembership.INTERNAL_ROLES,
                    )),
                ).select_related(
                    'invited_by', 'accepted_by'
                )[:50],
                'team_role_choices': TeamMembershipForm.base_fields[
                    'role'
                ].choices,
                'activity_events': self.organization.activity_events.filter(
                    project__isnull=True
                ).select_related('actor')[:20],
            }
        )
        for membership in context['team_memberships']:
            membership.access_form = TeamMembershipForm(instance=membership, auto_id=f'member_{membership.pk}_%s')
        from projects.access import accounting_organizations_for_user
        context['can_view_accounting_setup'] = accounting_organizations_for_user(
            self.request.user).filter(pk=self.organization.pk).exists()
        return context


class TeamInviteView(LoginRequiredMixin, FormView):
    form_class = TeamInvitationForm
    template_name = 'projects/invite_team_member.html'

    def get_initial(self):
        initial = super().get_initial()
        if self.request.GET.get('purpose') == 'accounting':
            initial.update(role='accountant', accounting_view=True, accounting_edit=True,
                           project_budget_view=False)
        return initial

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.organization = managed_organization_or_404(
            request.user, kwargs['slug']
        )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['organization'] = self.organization
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['organization'] = self.organization
        return context

    def form_valid(self, form):
        with transaction.atomic():
            # Serialize creation and resend, then recheck validation under the lock.
            Organization.objects.select_for_update().get(pk=self.organization.pk)
            try:
                form.clean_email()
            except ValidationError as error:
                form.add_error('email', error)
                return self.form_invalid(form)
            pending = self.organization.team_invitations.filter(
                email__iexact=form.cleaned_data['email'],
                accepted_at__isnull=True, revoked_at__isnull=True,
            ).first()
            if pending:
                pending.revoked_at = timezone.now()
                pending.save(update_fields=('revoked_at',))
            invitation = form.save(commit=False)
            invitation.organization = self.organization
            invitation.invited_by = self.request.user
            invitation.full_clean()
            invitation.save()
            record_activity(
                organization=self.organization,
                actor=self.request.user,
                event_type=ActivityEvent.Type.TEAM_INVITED,
                summary=(
                    f'{self.request.user.email} invited {invitation.email} as '
                    f'{invitation.get_role_display()}.'
                ),
                metadata={'email': invitation.email, 'role': invitation.role},
            )
        delivery_result = send_team_invitation(self.request, invitation)
        add_invitation_delivery_message(
            self.request,
            delivery_result,
            invitation.email,
        )
        return redirect('projects:company_team', slug=self.organization.slug)


class CompanyTaxSettingsView(LoginRequiredMixin, FormView):
    form_class = OrganizationTaxSettingsForm
    template_name = 'projects/company_tax_settings.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.organization = managed_organization_or_404(request.user, kwargs['slug'])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.organization
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['organization'] = self.organization
        return context

    def form_valid(self, form):
        organization = form.save()
        messages.success(
            self.request,
            f'Default tax rate updated to {organization.default_tax_rate}%.',
        )
        return redirect('projects:company_team', slug=self.organization.slug)


class CostCodeListView(LoginRequiredMixin, TemplateView):
    template_name = 'projects/cost_code_list.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.organization = internal_organization_or_404(request.user, kwargs['slug'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                'organization': self.organization,
                'can_manage_team': can_manage_organization(
                    self.request.user, self.organization
                ),
                'cost_codes': self.organization.cost_codes.all(),
            }
        )
        return context


class CostCodeCreateView(LoginRequiredMixin, FormView):
    form_class = CostCodeForm
    template_name = 'projects/cost_code_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.organization = managed_organization_or_404(request.user, kwargs['slug'])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['organization'] = self.organization
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'organization': self.organization, 'cost_code': None})
        return context

    def form_valid(self, form):
        cost_code = form.save(commit=False)
        cost_code.organization = self.organization
        cost_code.full_clean()
        cost_code.save()
        messages.success(self.request, f'{cost_code.code} was added.')
        return redirect('projects:cost_code_list', slug=self.organization.slug)


class CostCodeUpdateView(LoginRequiredMixin, FormView):
    form_class = CostCodeForm
    template_name = 'projects/cost_code_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.organization = managed_organization_or_404(request.user, kwargs['slug'])
        self.cost_code = get_object_or_404(
            CostCode,
            organization=self.organization,
            pk=kwargs['pk'],
        )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['instance'] = self.cost_code
        kwargs['organization'] = self.organization
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({'organization': self.organization, 'cost_code': self.cost_code})
        return context

    def form_valid(self, form):
        cost_code = form.save()
        messages.success(self.request, f'{cost_code.code} was updated.')
        return redirect('projects:cost_code_list', slug=self.organization.slug)


class TeamInvitationResendView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    def post(self, request, slug, invitation_pk):
        organization = managed_organization_or_404(request.user, slug)
        with transaction.atomic():
            Organization.objects.select_for_update().get(pk=organization.pk)
            old_invitation = get_object_or_404(
                OrganizationInvitation.objects.select_for_update(),
                pk=invitation_pk, organization=organization,
            )
            if old_invitation.accepted_at:
                messages.info(request, 'This invitation has already been accepted.')
                return redirect('projects:company_team', slug=organization.slug)
            if organization.memberships.filter(
                user__email__iexact=old_invitation.email, is_active=True,
                role__in=OrganizationMembership.INTERNAL_ROLES,
            ).exists():
                messages.info(request, 'This person is already an active team member.')
                return redirect('projects:company_team', slug=organization.slug)
            if organization.team_invitations.filter(
                email__iexact=old_invitation.email, pk__gt=old_invitation.pk,
            ).exists():
                messages.info(
                    request,
                    'A newer invitation already exists for this email. '
                    'Use the latest invitation row; no additional email was sent.',
                )
                return redirect('projects:company_team', slug=organization.slug)
            if not old_invitation.revoked_at:
                old_invitation.revoked_at = timezone.now()
                old_invitation.save(update_fields=('revoked_at',))
            invitation = OrganizationInvitation.objects.create(
                organization=organization,
                email=old_invitation.email,
                role=old_invitation.role,
                mfa_required=old_invitation.mfa_required,
                accounting_view=old_invitation.accounting_view,
                accounting_edit=old_invitation.accounting_edit,
                desktop_manage=old_invitation.desktop_manage,
                desktop_check=old_invitation.desktop_check,
                project_budget_view=old_invitation.project_budget_view,
                invited_by=request.user,
            )
            record_activity(
                organization=organization,
                actor=request.user,
                event_type=ActivityEvent.Type.TEAM_INVITE_RESENT,
                summary=f'{request.user.email} resent the invitation to {invitation.email}.',
                metadata={'email': invitation.email, 'role': invitation.role},
            )
        delivery_result = send_team_invitation(request, invitation)
        add_invitation_delivery_message(
            request,
            delivery_result,
            invitation.email,
            resent=True,
        )
        return redirect('projects:company_team', slug=organization.slug)


class TeamInvitationRevokeView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    @transaction.atomic
    def post(self, request, slug, invitation_pk):
        organization = managed_organization_or_404(request.user, slug)
        Organization.objects.select_for_update().get(pk=organization.pk)
        invitation = get_object_or_404(
            OrganizationInvitation.objects.select_for_update(),
            pk=invitation_pk,
            organization=organization,
        )
        if invitation.accepted_at:
            messages.error(request, 'Accepted invitations cannot be revoked.')
        elif invitation.revoked_at:
            messages.info(request, 'That invitation is already revoked.')
        else:
            invitation.revoked_at = timezone.now()
            invitation.save(update_fields=('revoked_at',))
            record_activity(
                organization=organization,
                actor=request.user,
                event_type=ActivityEvent.Type.TEAM_INVITE_REVOKED,
                summary=f'{request.user.email} revoked the invitation to {invitation.email}.',
                metadata={'email': invitation.email},
            )
            messages.success(request, f'Invitation to {invitation.email} was revoked.')
        return redirect('projects:company_team', slug=organization.slug)


class OwnMFARequirementUpdateView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    @transaction.atomic
    def post(self, request, slug):
        from .forms import MFARequirementForm
        organization = managed_organization_or_404(request.user, slug)
        Organization.objects.select_for_update().get(pk=organization.pk)
        if not can_manage_organization(request.user, organization):
            raise PermissionDenied('Only company administrators can manage this requirement.')
        get_user_model().objects.select_for_update().get(pk=request.user.pk)
        membership = get_object_or_404(OrganizationMembership, organization=organization,
            user=request.user, is_active=True, role__in=OrganizationMembership.INTERNAL_ROLES)
        form = MFARequirementForm(request.POST)
        if form.is_valid():
            before = membership.mfa_required
            membership.mfa_required = form.cleaned_data['mfa_required']
            membership.save(update_fields=['mfa_required'])
            if before != membership.mfa_required:
                record_activity(organization=organization, actor=request.user,
                    event_type=ActivityEvent.Type.TEAM_ACCESS_CHANGED,
                    summary=f'{request.user.email} changed their two-step verification requirement.',
                    metadata={'before': {'mfa_required': before}, 'after': {'mfa_required': membership.mfa_required}})
            messages.success(request, 'Two-step verification requirement saved. Existing authenticator settings are unchanged.')
        return redirect('projects:company_team', slug=slug)


class TeamMembershipUpdateView(LoginRequiredMixin, View):
    http_method_names = ('post',)

    @transaction.atomic
    def post(self, request, slug, membership_pk):
        organization = managed_organization_or_404(request.user, slug)
        Organization.objects.select_for_update().get(pk=organization.pk)
        if not can_manage_organization(request.user, organization):
            raise PermissionDenied('Only company administrators can manage the team.')
        membership = get_object_or_404(
            OrganizationMembership.objects.select_related('user'),
            pk=membership_pk,
            organization=organization,
            role__in=OrganizationMembership.INTERNAL_ROLES,
        )
        if membership.user_id == request.user.id:
            messages.error(request, 'You cannot change your own role or access.')
            return redirect('projects:company_team', slug=organization.slug)

        get_user_model().objects.select_for_update().get(pk=membership.user_id)
        old_role = membership.role
        old_active = membership.is_active
        old_features = {name: membership.feature_allowed(name) for name in
                        ('accounting_view', 'accounting_edit', 'project_budget_view', 'desktop_manage', 'desktop_check', 'mfa_required')}
        form = TeamMembershipForm(request.POST, instance=membership)
        if not form.is_valid():
            messages.error(request, 'Changes were not saved. ' + ' '.join(
                str(error) for errors in form.errors.values() for error in errors))
            return redirect('projects:company_team', slug=organization.slug)

        new_role = form.cleaned_data['role']
        new_active = form.cleaned_data['is_active']
        removing_admin = old_role == OrganizationMembership.Role.ADMIN and (
            new_role != OrganizationMembership.Role.ADMIN or not new_active
        )
        if removing_admin:
            other_admins = organization.memberships.filter(
                role=OrganizationMembership.Role.ADMIN,
                is_active=True,
            ).exclude(pk=membership.pk)
            if not other_admins.exists():
                messages.error(request, 'A company must retain at least one active admin.')
                return redirect('projects:company_team', slug=organization.slug)

        membership = form.save()
        new_features = {name: membership.feature_allowed(name) for name in old_features}
        if old_features != new_features:
            record_activity(
                organization=organization, actor=request.user,
                event_type=ActivityEvent.Type.TEAM_ACCESS_CHANGED,
                summary=f'{request.user.email} updated feature permissions for {membership.user.email}.',
                metadata={'email': membership.user.email, 'before': old_features, 'after': new_features},
            )
        if old_role != membership.role:
            record_activity(
                organization=organization,
                actor=request.user,
                event_type=ActivityEvent.Type.TEAM_ROLE_CHANGED,
                summary=(
                    f'{request.user.email} changed {membership.user.email} from '
                    f'{OrganizationMembership.Role(old_role).label} to '
                    f'{membership.get_role_display()}.'
                ),
                metadata={
                    'email': membership.user.email,
                    'old_role': old_role,
                    'new_role': membership.role,
                },
            )
        if old_active and not membership.is_active:
            ProjectMembership.objects.filter(
                project__organization=organization, user=membership.user,
                is_active=True, role='client',
            ).update(is_active=False)
        if old_active != membership.is_active:
            status = 'restored' if membership.is_active else 'deactivated'
            record_activity(
                organization=organization,
                actor=request.user,
                event_type=ActivityEvent.Type.TEAM_ACCESS_CHANGED,
                summary=f'{request.user.email} {status} access for {membership.user.email}.',
                metadata={'email': membership.user.email, 'active': membership.is_active},
            )
        messages.success(request, f'{membership.user.email} was updated.')
        return redirect('projects:company_team', slug=organization.slug)


class InvitationAcceptView(View):
    template_name = 'projects/accept_invitation.html'

    def get_invitation(self, token):
        return get_object_or_404(
            ProjectInvitation.objects.select_related('project__organization'),
            token=token,
        )

    def invalid_response(self, request, invitation):
        return render(
            request,
            'projects/invitation_invalid.html',
            {'invitation': invitation},
            status=410,
        )

    def accept_authenticated_user(self, request, invitation):
        if request.user.email.casefold() != invitation.email.casefold():
            return render(
                request,
                'projects/invitation_email_mismatch.html',
                {'invitation': invitation},
                status=403,
            )
        try:
            project = accept_project_invitation(invitation, request.user)
        except ValidationError as error:
            return render(
                request,
                'projects/invitation_invalid.html',
                {'invitation': invitation, 'error': error},
                status=409,
            )
        messages.success(request, f'You now have access to {project.name}.')
        return redirect('projects:detail', pk=project.pk)

    def get(self, request, token):
        invitation = self.get_invitation(token)
        if not invitation.is_valid:
            return self.invalid_response(request, invitation)
        if request.user.is_authenticated:
            if request.user.email.casefold() != invitation.email.casefold():
                return render(
                    request,
                    'projects/invitation_email_mismatch.html',
                    {'invitation': invitation},
                    status=403,
                )
            return render(
                request,
                self.template_name,
                {
                    'invitation': invitation,
                    'existing_user': True,
                    'authenticated_match': True,
                },
            )

        existing_user = get_user_model().objects.filter(
            email__iexact=invitation.email
        ).exists()
        return render(
            request,
            self.template_name,
            {
                'invitation': invitation,
                'existing_user': existing_user,
                'form': None if existing_user else InvitationSignupForm(),
            },
        )

    def post(self, request, token):
        invitation = self.get_invitation(token)
        if not invitation.is_valid:
            return self.invalid_response(request, invitation)
        if request.user.is_authenticated:
            return self.accept_authenticated_user(request, invitation)
        if get_user_model().objects.filter(email__iexact=invitation.email).exists():
            return redirect(
                f"{reverse('login')}?next="
                f"{reverse('projects:accept_invitation', args=(invitation.token,))}"
            )

        form = InvitationSignupForm(request.POST)
        if not form.is_valid():
            return render(
                request,
                self.template_name,
                {
                    'invitation': invitation,
                    'existing_user': False,
                    'form': form,
                },
            )

        user = form.save(commit=False)
        user.email = invitation.email
        user.full_clean()
        user.save()
        project = accept_project_invitation(invitation, user)
        login(request, user, backend='django.contrib.auth.backends.ModelBackend')
        messages.success(request, f'Welcome. You now have access to {project.name}.')
        return redirect('projects:detail', pk=project.pk)


class TeamInvitationAcceptView(View):
    template_name = 'projects/accept_team_invitation.html'

    def get_invitation(self, token):
        return get_object_or_404(
            OrganizationInvitation.objects.select_related('organization'),
            token=token,
        )

    def invalid_response(self, request, invitation, *, error=None, status=410):
        return render(
            request,
            'projects/team_invitation_invalid.html',
            {'invitation': invitation, 'error': error},
            status=status,
        )

    def accept_authenticated_user(self, request, invitation):
        if request.user.email.casefold() != invitation.email.casefold():
            return render(
                request,
                'projects/team_invitation_email_mismatch.html',
                {'invitation': invitation},
                status=403,
            )
        try:
            organization = accept_organization_invitation(invitation, request.user)
        except ValidationError as error:
            return self.invalid_response(
                request, invitation, error=error, status=409
            )
        messages.success(request, f'You joined {organization.name}.')
        from projects.access import accounting_organizations_for_user
        if accounting_organizations_for_user(request.user).filter(pk=organization.pk).exists():
            return redirect(reverse('integrations:quickbooks_setup') + '?' + urlencode({'organization': organization.slug}))
        return redirect('projects:company_team', slug=organization.slug)

    def get(self, request, token):
        invitation = self.get_invitation(token)
        if not invitation.is_valid:
            return self.invalid_response(request, invitation)
        if request.user.is_authenticated:
            if request.user.email.casefold() != invitation.email.casefold():
                return render(
                    request,
                    'projects/team_invitation_email_mismatch.html',
                    {'invitation': invitation},
                    status=403,
                )
            return render(
                request,
                self.template_name,
                {'invitation': invitation, 'authenticated_match': True},
            )
        existing_user = get_user_model().objects.filter(
            email__iexact=invitation.email
        ).exists()
        return render(
            request,
            self.template_name,
            {
                'invitation': invitation,
                'existing_user': existing_user,
                'form': None if existing_user else InvitationSignupForm(),
            },
        )

    def post(self, request, token):
        invitation = self.get_invitation(token)
        if not invitation.is_valid:
            return self.invalid_response(request, invitation)
        if request.user.is_authenticated:
            return self.accept_authenticated_user(request, invitation)
        if get_user_model().objects.filter(email__iexact=invitation.email).exists():
            return redirect(
                f"{reverse('login')}?next="
                f"{reverse('projects:accept_team_invitation', args=(invitation.token,))}"
            )
        form = InvitationSignupForm(request.POST)
        if not form.is_valid():
            return render(
                request,
                self.template_name,
                {
                    'invitation': invitation,
                    'existing_user': False,
                    'form': form,
                },
            )
        user = form.save(commit=False)
        user.email = invitation.email
        user.full_clean()
        user.save()
        organization = accept_organization_invitation(invitation, user)
        login(request, user, backend='django.contrib.auth.backends.ModelBackend')
        messages.success(request, f'Welcome to {organization.name}.')
        from projects.access import accounting_organizations_for_user
        if accounting_organizations_for_user(user).filter(pk=organization.pk).exists():
            return redirect(reverse('integrations:quickbooks_setup') + '?' + urlencode({'organization': organization.slug}))
        return redirect('projects:company_team', slug=organization.slug)
