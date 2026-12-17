from .document_groups import DocumentGroupManageView
from .document_preview import ProjectDocumentPreviewView
from django.urls import path
from .message_attachments import attachment_view
from . import staff_clients

from . import (
    client_preview,
    job_site,
    message_receipts,
    project_lifecycle,
    punch,
    selection_deadline,
    selection_photos,
    staff_messaging,
    views,
)

app_name = 'projects'

urlpatterns = [
    path('projects/<int:pk>/selections/<int:selection_pk>/options/<int:option_pk>/documents/<int:document_pk>/',
         views.SelectionOptionAttachmentView.as_view(), name='selection_choice_document'),
    path('projects/<int:pk>/people/staff-client/', staff_clients.assign, name='assign_staff_client'),
    path('projects/<int:pk>/message-attachments/<int:attachment_pk>/', attachment_view, name='message_attachment'),
    path('staff/message-attachments/<int:attachment_pk>/', attachment_view, name='staff_message_attachment'),
    path('projects/<int:pk>/selections/<int:selection_pk>/messages/', views.SelectionMessageSendView.as_view(), name='selection_message_send'),
    path('projects/<int:pk>/messages/<int:thread_pk>/receipts/', message_receipts.project_receipts, name='message_receipts'),
    path('staff/messages/<int:thread_pk>/receipts/', message_receipts.staff_receipts, name='staff_message_receipts'),
    path('projects/<int:pk>/job-site/', job_site.manage, name='job_site_manage'),
    path('projects/<int:pk>/job-site/sign/', job_site.sign, name='job_site_sign'),
    path('projects/<int:pk>/job-site/qr.png', job_site.qr, name='job_site_qr'),
    path('job-site/<uuid:token>/', job_site.public, name='job_site_public'),
    path('job-site/<uuid:token>/documents/<int:version_pk>/', job_site.document, name='job_site_document'),
    path('job-site/<uuid:token>/selections/<int:selection_pk>/image/', job_site.photo, name='job_site_photo'),
    path('job-site/<uuid:token>/selections/<int:selection_pk>/images/<int:photo_pk>/', job_site.photo, name='job_site_gallery'),
    path('staff/messages/', staff_messaging.inbox, name='staff_message_inbox'),
    path('staff/messages/new/', staff_messaging.start, name='staff_message_start'),
    path('staff/messages/compose/', staff_messaging.compose, name='staff_message_compose'),
    path('staff/messages/<int:thread_pk>/', staff_messaging.conversation, name='staff_message_thread'),
    path('staff/messages/<int:thread_pk>/preferences/', staff_messaging.preferences, name='staff_message_preferences'),
    path('projects/<int:pk>/selections/<int:selection_pk>/deadline/', selection_deadline.update, name='selection_deadline'),
    path('projects/<int:pk>/punch-list/', punch.listing, name='punch_list'),
    path('projects/<int:pk>/punch-list/new/', punch.edit, name='punch_create'),
    path('projects/<int:pk>/punch-list/<int:item_pk>/', punch.detail, name='punch_detail'),
    path('projects/<int:pk>/punch-list/<int:item_pk>/edit/', punch.edit, name='punch_edit'),
    path('projects/<int:pk>/punch-list/<int:item_pk>/photos/<int:photo_pk>/', punch.photo, name='punch_photo'),
    path('client-preview/', client_preview.start, name='client_preview_start'),
    path('client-preview/stop/', client_preview.stop, name='client_preview_stop'),
    path('projects/<int:pk>/selections/photos/', selection_photos.photo_import, name='selection_photo_import'),
    path('projects/<int:pk>/selections/photos/<int:photo_pk>/visibility/', selection_photos.photo_visibility, name='selection_photo_visibility'),
    path('projects/<int:pk>/selections/<int:selection_pk>/photos/<int:photo_pk>/', selection_photos.photo_image, name='selection_reference_image'),
    path('notifications/', views.NotificationListView.as_view(), name='notification_list'),
    path(
        'notifications/read-all/',
        views.NotificationMarkAllReadView.as_view(),
        name='notification_mark_all_read',
    ),
    path(
        'notifications/<int:notification_pk>/read/',
        views.NotificationMarkReadView.as_view(),
        name='notification_mark_read',
    ),
    path(
        'public/documents/<uuid:token>/',
        views.PublicDocumentView.as_view(),
        name='public_document',
    ),
    path(
        'public/documents/<uuid:token>/download/',
        views.PublicDocumentDownloadView.as_view(),
        name='public_document_download',
    ),
    path('projects/new/', views.ProjectCreateView.as_view(), name='create'),
    path('projects/deleted/', project_lifecycle.deleted_projects, name='deleted_projects'),
    path('projects/<int:pk>/copy/', project_lifecycle.copy_project, name='copy'),
    path('projects/<int:pk>/delete/', project_lifecycle.delete_project, name='delete'),
    path('projects/<int:pk>/restore/', project_lifecycle.restore_project, name='restore'),
    path('projects/<int:pk>/', views.ProjectDetailView.as_view(), name='detail'),
    path(
        'projects/<int:pk>/actions/',
        views.ProjectActionCenterView.as_view(),
        name='action_center',
    ),
    path(
        'projects/<int:pk>/edit/',
        views.ProjectUpdateView.as_view(),
        name='edit',
    ),
    path(
        'projects/<int:pk>/people/',
        views.ProjectPeopleView.as_view(),
        name='people',
    ),
    path(
        'projects/<int:pk>/notification-settings/',
        views.ProjectNotificationSettingsView.as_view(),
        name='notification_settings',
    ),
    path(
        'projects/<int:pk>/people/internal-access/',
        views.ProjectInternalAccessUpdateView.as_view(),
        name='internal_access_update',
    ),
    path(
        'projects/<int:pk>/people/internal-access/<int:access_pk>/revoke/',
        views.ProjectInternalAccessRevokeView.as_view(),
        name='internal_access_revoke',
    ),
    path(
        'projects/<int:pk>/messages/',
        views.ProjectMessageListView.as_view(),
        name='message_list',
    ),
    path(
        'projects/<int:pk>/messages/new/',
        views.ProjectMessageCreateView.as_view(),
        name='message_create',
    ),
    path(
        'projects/<int:pk>/messages/<int:thread_pk>/',
        views.ProjectMessageThreadView.as_view(),
        name='message_thread',
    ),
    path(
        'projects/<int:pk>/messages/<int:thread_pk>/<str:action>/',
        views.ProjectMessageStatusView.as_view(),
        name='message_status',
    ),
    path(
        'projects/<int:pk>/documents/',
        views.ProjectDocumentListView.as_view(),
        name='document_list',
    ),
    path('projects/<int:pk>/document-groups/new/', DocumentGroupManageView.as_view(), name='document_group_create'),
    path('projects/<int:pk>/document-groups/<int:group_pk>/', DocumentGroupManageView.as_view(), name='document_group_edit'),
    path(
        'projects/<int:pk>/documents/new/',
        views.ProjectDocumentCreateView.as_view(),
        name='document_create',
    ),
    path(
        'projects/<int:pk>/documents/client-upload/',
        views.ClientProjectUploadView.as_view(),
        name='client_upload',
    ),
    path(
        'projects/<int:pk>/documents/<int:document_pk>/',
        views.ProjectDocumentDetailView.as_view(),
        name='document_detail',
    ),
    path(
        'projects/<int:pk>/documents/<int:document_pk>/versions/new/',
        views.ProjectDocumentVersionCreateView.as_view(),
        name='document_version_create',
    ),
    path(
        'projects/<int:pk>/documents/<int:document_pk>/versions/<int:version_pk>/view/',
        ProjectDocumentPreviewView.as_view(),
        name='document_view',
    ),
    path(
        'projects/<int:pk>/documents/<int:document_pk>/versions/<int:version_pk>/download/',
        views.ProjectDocumentDownloadView.as_view(),
        name='document_download',
    ),
    path(
        'projects/<int:pk>/documents/<int:document_pk>/versions/<int:version_pk>/public-share/',
        views.ProjectDocumentPublicShareView.as_view(),
        name='document_public_share',
    ),
    path(
        'projects/<int:pk>/documents/<int:document_pk>/decision/',
        views.ProjectDocumentDecisionView.as_view(),
        name='document_decision',
    ),
    path(
        'projects/<int:pk>/documents/<int:document_pk>/versions/<int:version_pk>/signatures/new/',
        views.ProjectDocumentSignatureRequestCreateView.as_view(),
        name='document_signature_request',
    ),
    path(
        'projects/<int:pk>/documents/<int:document_pk>/signatures/<int:signature_request_pk>/',
        views.ProjectDocumentSignatureReviewView.as_view(),
        name='document_signature_review',
    ),
    path(
        'projects/<int:pk>/documents/<int:document_pk>/signatures/<int:signature_request_pk>/cancel/',
        views.ProjectDocumentSignatureCancelView.as_view(),
        name='document_signature_cancel',
    ),
    path(
        'projects/<int:pk>/documents/<int:document_pk>/signatures/<int:signature_request_pk>/certificate/',
        views.ProjectDocumentSignatureCertificateView.as_view(),
        name='document_signature_certificate',
    ),
    path(
        'projects/<int:pk>/change-orders/',
        views.ChangeOrderListView.as_view(),
        name='change_order_list',
    ),
    path(
        'projects/<int:pk>/change-orders/new/',
        views.ChangeOrderCreateView.as_view(),
        name='change_order_create',
    ),
    path(
        'projects/<int:pk>/change-orders/<int:change_order_pk>/',
        views.ChangeOrderDetailView.as_view(),
        name='change_order_detail',
    ),
    path(
        'projects/<int:pk>/change-orders/<int:change_order_pk>/edit/',
        views.ChangeOrderUpdateView.as_view(),
        name='change_order_edit',
    ),
    path(
        'projects/<int:pk>/change-orders/<int:change_order_pk>/submit/',
        views.ChangeOrderSubmitView.as_view(),
        name='change_order_submit',
    ),
    path(
        'projects/<int:pk>/change-orders/<int:change_order_pk>/decision/',
        views.ChangeOrderDecisionView.as_view(),
        name='change_order_decision',
    ),
    path(
        'projects/<int:pk>/change-orders/<int:change_order_pk>/void/',
        views.ChangeOrderVoidView.as_view(),
        name='change_order_void',
    ),
    path(
        'projects/<int:pk>/change-orders/<int:change_order_pk>/revise/',
        views.ChangeOrderReviseView.as_view(),
        name='change_order_revise',
    ),
    path(
        'projects/<int:pk>/change-orders/<int:change_order_pk>/replace/',
        views.ChangeOrderReplaceView.as_view(),
        name='change_order_replace',
    ),
    path(
        'projects/<int:pk>/change-orders/<int:change_order_pk>/line-items/add/',
        views.ChangeOrderLineItemCreateView.as_view(),
        name='change_order_line_item_create',
    ),
    path(
        'projects/<int:pk>/change-orders/<int:change_order_pk>/line-items/<int:line_item_pk>/edit/',
        views.ChangeOrderLineItemUpdateView.as_view(),
        name='change_order_line_item_edit',
    ),
    path(
        'projects/<int:pk>/change-orders/<int:change_order_pk>/line-items/<int:line_item_pk>/delete/',
        views.ChangeOrderLineItemDeleteView.as_view(),
        name='change_order_line_item_delete',
    ),
    path(
        'projects/<int:pk>/estimates/',
        views.EstimateListView.as_view(),
        name='estimate_list',
    ),
    path(
        'projects/<int:pk>/estimates/new/',
        views.EstimateCreateView.as_view(),
        name='estimate_create',
    ),
    path(
        'projects/<int:pk>/estimates/<int:estimate_pk>/',
        views.EstimateDetailView.as_view(),
        name='estimate_detail',
    ),
    path(
        'projects/<int:pk>/estimates/<int:estimate_pk>/edit/',
        views.EstimateUpdateView.as_view(),
        name='estimate_edit',
    ),
    path(
        'projects/<int:pk>/estimates/<int:estimate_pk>/submit/',
        views.EstimateSubmitView.as_view(),
        name='estimate_submit',
    ),
    path(
        'projects/<int:pk>/estimates/<int:estimate_pk>/decision/',
        views.EstimateDecisionView.as_view(),
        name='estimate_decision',
    ),
    path(
        'projects/<int:pk>/estimates/<int:estimate_pk>/void/',
        views.EstimateVoidView.as_view(),
        name='estimate_void',
    ),
    path(
        'projects/<int:pk>/estimates/<int:estimate_pk>/revise/',
        views.EstimateReviseView.as_view(),
        name='estimate_revise',
    ),
    path(
        'projects/<int:pk>/estimates/<int:estimate_pk>/replace/',
        views.EstimateReplaceView.as_view(),
        name='estimate_replace',
    ),
    path(
        'projects/<int:pk>/estimates/<int:estimate_pk>/line-items/add/',
        views.EstimateLineItemCreateView.as_view(),
        name='estimate_line_item_create',
    ),
    path(
        'projects/<int:pk>/estimates/<int:estimate_pk>/line-items/<int:line_item_pk>/edit/',
        views.EstimateLineItemUpdateView.as_view(),
        name='estimate_line_item_edit',
    ),
    path(
        'projects/<int:pk>/estimates/<int:estimate_pk>/line-items/<int:line_item_pk>/delete/',
        views.EstimateLineItemDeleteView.as_view(),
        name='estimate_line_item_delete',
    ),
    path('projects/<int:pk>/financials/reconciliation/', views.ProjectReconciliationView.as_view(), name='reconciliation'),
    path(
        'projects/<int:pk>/financials/',
        views.ProjectFinancialSummaryView.as_view(),
        name='financial_summary',
    ),
    path(
        'projects/<int:pk>/financials/cost-entries/new/',
        views.ProjectCostEntryCreateView.as_view(),
        name='cost_entry_create',
    ),
    path(
        'projects/<int:pk>/financials/cost-entries/<int:entry_pk>/delete/',
        views.ProjectCostEntryDeleteView.as_view(),
        name='cost_entry_delete',
    ),
    path(
        'projects/<int:pk>/selections/',
        views.FinishSelectionListView.as_view(),
        name='selection_list',
    ),
    path(
        'projects/<int:pk>/selections/new/',
        views.FinishSelectionCreateView.as_view(),
        name='selection_create',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/',
        views.FinishSelectionDetailView.as_view(),
        name='selection_detail',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/edit/',
        views.FinishSelectionUpdateView.as_view(),
        name='selection_edit',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/options/new/',
        views.SelectionOptionCreateView.as_view(),
        name='selection_option_create',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/options/<int:option_pk>/edit/',
        views.SelectionOptionUpdateView.as_view(),
        name='selection_option_edit',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/options/<int:option_pk>/delete/',
        views.SelectionOptionDeleteView.as_view(),
        name='selection_option_delete',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/publish/',
        views.FinishSelectionPublishView.as_view(),
        name='selection_publish',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/choose/',
        views.FinishSelectionChooseView.as_view(),
        name='selection_choose',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/reopen/',
        views.FinishSelectionReopenView.as_view(),
        name='selection_reopen',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/void/',
        views.FinishSelectionVoidView.as_view(),
        name='selection_void',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/remind/',
        views.FinishSelectionReminderView.as_view(),
        name='selection_remind',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/custom-request/',
        views.SelectionCustomRequestCreateView.as_view(),
        name='selection_custom_request_create',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/custom-request/<int:custom_request_pk>/review/',
        views.SelectionCustomRequestReviewView.as_view(),
        name='selection_custom_request_review',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/credit-disposition/',
        views.SelectionCreditDispositionView.as_view(),
        name='selection_credit_disposition',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/options/<int:option_pk>/image/',
        views.SelectionOptionImageView.as_view(),
        name='selection_option_image',
    ),
    path(
        'projects/<int:pk>/selections/<int:selection_pk>/options/<int:option_pk>/attachment/',
        views.SelectionOptionAttachmentView.as_view(),
        name='selection_option_attachment',
    ),
    path(
        'projects/<int:pk>/selection-packages/<int:package_pk>/',
        views.SelectionPackageDetailView.as_view(),
        name='selection_package_detail',
    ),
    path(
        'projects/<int:pk>/selection-packages/<int:package_pk>/edit/',
        views.SelectionPackageUpdateView.as_view(),
        name='selection_package_edit',
    ),
    path(
        'projects/<int:pk>/daily-logs/',
        views.DailyLogListView.as_view(),
        name='daily_log_list',
    ),
    path(
        'projects/<int:pk>/daily-logs/new/',
        views.DailyLogCreateView.as_view(),
        name='daily_log_create',
    ),
    path(
        'projects/<int:pk>/daily-logs/<int:daily_log_pk>/',
        views.DailyLogDetailView.as_view(),
        name='daily_log_detail',
    ),
    path(
        'projects/<int:pk>/daily-logs/<int:daily_log_pk>/edit/',
        views.DailyLogUpdateView.as_view(),
        name='daily_log_edit',
    ),
    path(
        'projects/<int:pk>/daily-logs/<int:daily_log_pk>/photos/new/',
        views.DailyLogPhotoCreateView.as_view(),
        name='daily_log_photo_create',
    ),
    path(
        'projects/<int:pk>/daily-logs/<int:daily_log_pk>/photos/<int:photo_pk>/',
        views.DailyLogPhotoView.as_view(),
        name='daily_log_photo',
    ),
    path(
        'projects/<int:pk>/daily-logs/<int:daily_log_pk>/photos/<int:photo_pk>/delete/',
        views.DailyLogPhotoDeleteView.as_view(),
        name='daily_log_photo_delete',
    ),
    path(
        'projects/<int:pk>/schedule/',
        views.ProjectScheduleView.as_view(),
        name='schedule',
    ),
    path(
        'projects/<int:pk>/schedule/new/',
        views.ScheduleMilestoneCreateView.as_view(),
        name='schedule_milestone_create',
    ),
    path(
        'projects/<int:pk>/schedule/<int:milestone_pk>/edit/',
        views.ScheduleMilestoneUpdateView.as_view(),
        name='schedule_milestone_edit',
    ),
    path(
        'projects/<int:pk>/invite-client/',
        views.ClientInviteView.as_view(),
        name='invite_client',
    ),
    path(
        'projects/<int:pk>/invitations/<int:invitation_pk>/resend/',
        views.ProjectInvitationResendView.as_view(),
        name='resend_client_invitation',
    ),
    path(
        'projects/<int:pk>/invitations/<int:invitation_pk>/revoke/',
        views.ProjectInvitationRevokeView.as_view(),
        name='revoke_client_invitation',
    ),
    path(
        'projects/<int:pk>/members/<int:membership_pk>/<str:action>/',
        views.ProjectMemberAccessView.as_view(),
        name='project_member_access',
    ),
    path(
        'invitations/<uuid:token>/',
        views.InvitationAcceptView.as_view(),
        name='accept_invitation',
    ),
    path('companies/', views.CompanyListView.as_view(), name='company_list'),
    path(
        'companies/<slug:slug>/team/',
        views.CompanyTeamView.as_view(),
        name='company_team',
    ),
    path(
        'companies/<slug:slug>/tax-settings/',
        views.CompanyTaxSettingsView.as_view(),
        name='company_tax_settings',
    ),
    path(
        'companies/<slug:slug>/cost-codes/',
        views.CostCodeListView.as_view(),
        name='cost_code_list',
    ),
    path(
        'companies/<slug:slug>/disclosures/',
        views.OrganizationDisclosureListView.as_view(),
        name='disclosure_list',
    ),
    path(
        'companies/<slug:slug>/disclosures/<int:disclosure_pk>/edit/',
        views.OrganizationDisclosureUpdateView.as_view(),
        name='disclosure_edit',
    ),
    path(
        'companies/<slug:slug>/cost-codes/new/',
        views.CostCodeCreateView.as_view(),
        name='cost_code_create',
    ),
    path(
        'companies/<slug:slug>/cost-codes/<int:pk>/edit/',
        views.CostCodeUpdateView.as_view(),
        name='cost_code_edit',
    ),
    path(
        'companies/<slug:slug>/team/invite/',
        views.TeamInviteView.as_view(),
        name='invite_team_member',
    ),
    path(
        'companies/<slug:slug>/team/invitations/<int:invitation_pk>/resend/',
        views.TeamInvitationResendView.as_view(),
        name='resend_team_invitation',
    ),
    path(
        'companies/<slug:slug>/team/invitations/<int:invitation_pk>/revoke/',
        views.TeamInvitationRevokeView.as_view(),
        name='revoke_team_invitation',
    ),
    path('companies/<slug:slug>/team/own-two-step/', views.OwnMFARequirementUpdateView.as_view(),
         name='update_own_mfa_requirement'),
    path(
        'companies/<slug:slug>/team/members/<int:membership_pk>/update/',
        views.TeamMembershipUpdateView.as_view(),
        name='update_team_membership',
    ),
    path(
        'team-invitations/<uuid:token>/',
        views.TeamInvitationAcceptView.as_view(),
        name='accept_team_invitation',
    ),
]

from .selection_template_urls import urlpatterns as selection_template_patterns

urlpatterns += selection_template_patterns
