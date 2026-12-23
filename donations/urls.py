from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy
from django.views.decorators.cache import never_cache
from . import views

app_name = 'donations'

urlpatterns = [
    # Core Landing & Auth
    path('', views.home, name='home'),
    path('login/', views.user_login, name='login'),
    path('logout/', views.user_logout, name='logout'),
    path('register/', views.user_register, name='register'),
    path(
        'password-change/',
        never_cache(auth_views.PasswordChangeView.as_view(
            template_name='password_change.html',
            success_url=reverse_lazy('donations:password_change_done'),
        )),
        name='password_change',
    ),
    path(
        'password-change/done/',
        never_cache(auth_views.PasswordChangeDoneView.as_view(
            template_name='password_change_done.html',
        )),
        name='password_change_done',
    ),
    path(
        'password-reset/',
        views.SafePasswordResetView.as_view(
            template_name='password_reset_form.html',
            email_template_name='password_reset_email.txt',
            subject_template_name='password_reset_subject.txt',
            success_url=reverse_lazy('donations:password_reset_done'),
        ),
        name='password_reset',
    ),
    path(
        'password-reset/done/',
        never_cache(auth_views.PasswordResetDoneView.as_view(
            template_name='password_reset_done.html',
        )),
        name='password_reset_done',
    ),
    path(
        'password-reset/confirm/<uidb64>/<token>/',
        never_cache(auth_views.PasswordResetConfirmView.as_view(
            template_name='password_reset_confirm.html',
            success_url=reverse_lazy('donations:password_reset_complete'),
            post_reset_login=False,
        )),
        name='password_reset_confirm',
    ),
    path(
        'password-reset/complete/',
        never_cache(auth_views.PasswordResetCompleteView.as_view(
            template_name='password_reset_complete.html',
        )),
        name='password_reset_complete',
    ),

    # Donation flows
    path('donate/', views.donate_index, name='donate'),
    path('donate/money/', views.donate_money, name='donate_money'),
    path('donate/material/', views.donate_material, name='donate_material'),
    path('donation/success/<str:donation_code>/', views.donation_success, name='donation_success'),

    # Public Tracking (No login required)
    path('track/', views.track_donation, name='track'),
    path('track/<str:donation_code>/', views.track_detail, name='track_detail'),

    # Relief Requirements
    path('requirements/', views.requirements_list, name='requirements'),

    # India-wide Impact Analytics
    path('analytics/', views.india_analytics, name='india_analytics'),

    # Donor Dashboard & Private Views
    path('dashboard/', views.donor_dashboard, name='dashboard'),
    path('dashboard/donations/<str:donation_code>/', views.donor_donation_detail, name='donor_donation_detail'),

    # Coordinator Dashboard & Workflow
    path('coordinator/', views.coordinator_dashboard, name='coordinator_dashboard'),
    path('coordinator/donations/', views.coordinator_dashboard, name='coordinator_donations'),
    path('coordinator/donations/<int:pk>/', views.coordinator_donation_detail, name='coordinator_donation_detail'),
    path('coordinator/donations/<int:pk>/verify/', views.coordinator_verify, name='coordinator_verify'),
    path('coordinator/donations/<int:pk>/allocate/', views.coordinator_allocate, name='coordinator_allocate'),
    path('coordinator/donations/<int:pk>/dispatch/', views.coordinator_dispatch, name='coordinator_dispatch'),
    path('coordinator/proofs/payment/<int:pk>/verify/', views.coordinator_verify_payment_proof, name='coordinator_verify_payment_proof'),
    path('coordinator/proofs/payment/<int:pk>/reject/', views.coordinator_reject_payment_proof, name='coordinator_reject_payment_proof'),
    path('coordinator/proofs/delivery/<int:pk>/verify/', views.coordinator_verify_delivery_proof, name='coordinator_verify_delivery_proof'),

    # Camp Manager Dashboard & Workflow
    path('camp/', views.camp_dashboard, name='camp_dashboard'),
    path('camp/donations/<int:pk>/receive/', views.camp_confirm_received, name='camp_confirm_received'),

    # Reports & PDF downloads
    path('reports/', views.reports_index, name='reports'),
    path('reports/donations/', views.donation_report, name='donation_report'),
    path('reports/donations/pdf/', views.donation_report_pdf, name='donation_report_pdf'),
    path('reports/requirements/', views.requirement_report, name='requirement_report'),
    path('reports/requirements/pdf/', views.requirement_report_pdf, name='requirement_report_pdf'),
    path('reports/audit/', views.audit_report, name='audit_report'),
    path('reports/audit/pdf/', views.audit_report_pdf, name='audit_report_pdf'),
    path('reports/payments/', views.payment_proofs_report, name='payment_proofs_report'),
    path('reports/payments/pdf/', views.payment_proofs_report_pdf, name='payment_proofs_report_pdf'),
    path('reports/deliveries/', views.delivery_proofs_report, name='delivery_proofs_report'),
    path('reports/deliveries/pdf/', views.delivery_proofs_report_pdf, name='delivery_proofs_report_pdf'),
    path('reports/states/', views.state_impact_report, name='state_impact_report'),
    path('reports/states/pdf/', views.state_impact_report_pdf, name='state_impact_report_pdf'),
]
