import hashlib
import re
from contextlib import contextmanager
from decimal import Decimal
from functools import wraps
from pathlib import Path
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import SuspiciousFileOperation, ValidationError
from django.shortcuts import render, redirect, get_object_or_404
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.contrib import admin, messages
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import login, logout
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import PasswordResetView, redirect_to_login
from django.db import IntegrityError, transaction
from django.db.models import F, Prefetch, Sum, Count, Q
from django.urls import reverse
from django.utils import timezone
from django.utils._os import safe_join
from django.utils.csp import CSP
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .models import (
    ReliefCamp, Requirement, Donation, TrackingEvent, UserProfile,
    DonationPaymentSettings, PaymentProof, DeliveryProof, INDIAN_STATES
)
from .forms import (
    UserRegisterForm, MoneyDonationForm, MaterialDonationForm,
    DeliveryProofForm, CoordinatorActionForm
)
from .ocr import analyze_payment_proof
from .report import (
    generate_donations_pdf, generate_requirements_pdf, generate_audit_pdf,
    generate_payment_proofs_pdf, generate_delivery_proofs_pdf, generate_state_impact_pdf
)


def _format_validation_error(exc):
    """Flatten Django ValidationError messages into a user-friendly string."""
    return " ".join(exc.messages)


def _parse_positive_int(raw_value):
    """Parse a strictly positive base-10 integer ID or return None."""
    text = str(raw_value or '').strip()
    if not text.isdigit():
        return None
    val = int(text)
    return val if val > 0 else None


def _is_coordinator_or_admin(user):
    """Return True only for authenticated superusers or relief coordinators."""
    if not user.is_authenticated:
        return False
    return user.is_superuser or (hasattr(user, 'profile') and user.profile.is_coordinator)


def coordinator_required(view_func):
    """Require login and coordinator/admin privileges, returning 403 otherwise."""
    @wraps(view_func)
    @login_required
    def _wrapped_view(request, *args, **kwargs):
        if not _is_coordinator_or_admin(request.user):
            return HttpResponseForbidden("You do not have permission to access this report.")
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def _remember_recent_donation(request, donation_code):
    """Track donation codes created in the current session for receipt access."""
    recent = list(request.session.get('recent_donation_codes', []))
    if donation_code not in recent:
        recent.append(donation_code)
        request.session['recent_donation_codes'] = recent[-20:]


def _sanitize_public_tracking_events(events, donation):
    """Return standardized milestone descriptions without donor/staff identities, payment refs, pickup addresses, or internal notes."""
    city_state = ", ".join(part for part in (donation.city, donation.state) if part) or "Registered Origin"
    camp_name = donation.relief_camp.name if donation.relief_camp else "Relief Camp"
    camp_location = donation.relief_camp.location if donation.relief_camp else "Regional Logistics Center"
    is_money = donation.donation_type == Donation.TYPE_MONEY

    milestone_map = {
        Donation.STATUS_CREATED: (
            "Registered Contributor",
            city_state,
            "Monetary contribution payment proof submitted and queued for verification."
            if is_money else
            "Material relief pledge registered and queued for coordinator verification.",
        ),
        Donation.STATUS_COLLECTED: (
            "Relief Logistics Team",
            city_state,
            "Contribution collected and awaiting verification.",
        ),
        Donation.STATUS_VERIFIED: (
            "Relief Logistics Team",
            "Central Verification Hub",
            "Payment proof verified by relief coordinator."
            if is_money else
            "Relief materials verified and cleared for camp allocation.",
        ),
        Donation.STATUS_ALLOCATED: (
            "Relief Logistics Team",
            camp_location,
            f"Allocated to {camp_name}." if donation.relief_camp else "Allocated to relief logistics pool.",
        ),
        Donation.STATUS_DISPATCHED: (
            "Relief Logistics Team",
            "In Transit to Relief Camp",
            f"Dispatched in relief convoy towards {camp_name}." if donation.relief_camp else "Dispatched towards destination relief camp.",
        ),
        Donation.STATUS_RECEIVED: (
            "Camp Ground Team",
            camp_location,
            f"Shipment received at {camp_name}." if donation.relief_camp else "Shipment received at relief camp.",
        ),
        Donation.STATUS_DELIVERED: (
            "Camp Ground Team",
            camp_location,
            "Confirmed received into camp relief inventory and staged for distribution.",
        ),
    }

    sanitized = []
    for ev in events:
        public_actor, public_location, public_remarks = milestone_map.get(
            ev.status,
            ("Relief Logistics Team", camp_location, "Milestone recorded in relief logistics ledger."),
        )
        sanitized.append({
            'status': ev.status,
            'get_status_display': ev.get_status_display(),
            'location': public_location,
            'timestamp': ev.timestamp,
            'remarks': public_remarks,
            'public_actor': public_actor,
        })
    return sanitized


@contextmanager
def _atomic_file_cleanup():
    """
    Wrap DB work in transaction.atomic(), track newly saved storage files, and delete
    those newly saved files if the transaction rolls back or fails before commit.
    """
    tracked_files = []
    commit_state = {'exited_cleanly': False, 'on_commit_ran': False}

    def register_instance_files(instance, *field_names):
        for fname in field_names:
            field_file = getattr(instance, fname, None)
            if field_file and getattr(field_file, 'name', ''):
                tracked_files.append((field_file.storage, field_file.name))

    try:
        with transaction.atomic():
            yield register_instance_files
            transaction.on_commit(lambda: commit_state.__setitem__('on_commit_ran', True))
            if not transaction.get_rollback():
                commit_state['exited_cleanly'] = True
    finally:
        still_in_outer_tx = transaction.get_connection().in_atomic_block
        committed = (
            commit_state['on_commit_ran']
            or (still_in_outer_tx and commit_state['exited_cleanly'])
        )
        if not committed:
            for storage, file_name in tracked_files:
                try:
                    storage.delete(file_name)
                except Exception:
                    pass


def _pdf_response(pdf_buffer, filename, private=False):
    """Build a PDF download response with appropriate content-type and cache headers."""
    response = HttpResponse(pdf_buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['X-Content-Type-Options'] = 'nosniff'
    if private:
        response['Cache-Control'] = 'no-store, private'
    return response


def _open_media_response(full_path, private=False):
    if not full_path.is_file():
        raise Http404("Media file not found.")
    response = FileResponse(open(full_path, 'rb'))
    response['X-Content-Type-Options'] = 'nosniff'
    response._csp_config = {
        'default-src': [CSP.NONE],
        'img-src': [CSP.SELF],
        'media-src': [CSP.SELF],
        'script-src': [CSP.NONE],
        'object-src': [CSP.NONE],
        'frame-ancestors': [CSP.NONE],
        'base-uri': [CSP.NONE],
    }
    if private:
        response['Cache-Control'] = 'no-store, private'
    return response


def _authorize_payment_proof_media(request, rel_path):
    proof = PaymentProof.objects.select_related('donation', 'donation__donor').filter(image=rel_path).first()
    if proof is None:
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not _is_coordinator_or_admin(request.user):
            return HttpResponseForbidden("You do not have permission to access this file.")
        return None

    is_coord = _is_coordinator_or_admin(request.user)
    is_owner = request.user.is_authenticated and proof.donation.donor_id == request.user.id
    in_session = (
        proof.donation.donation_code in request.session.get('recent_donation_codes', [])
        and (proof.donation.donor_id is None or is_owner)
    )
    if not (is_coord or is_owner or in_session):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        return HttpResponseForbidden("You do not have permission to access this payment proof.")
    return None


def _authorize_delivery_proof_media(request, rel_path):
    proof = DeliveryProof.objects.select_related(
        'donation', 'donation__donor', 'donation__relief_camp'
    ).filter(Q(image=rel_path) | Q(video=rel_path)).first()

    if proof is None:
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path()), True
        if not _is_coordinator_or_admin(request.user):
            return HttpResponseForbidden("You do not have permission to access this file."), True
        return None, True

    if proof.is_public and proof.verification_status == 'VERIFIED':
        return None, False

    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path()), True

    is_coord = _is_coordinator_or_admin(request.user)
    is_owner = (proof.donation.donor_id == request.user.id and proof.verification_status == 'VERIFIED')
    profile = getattr(request.user, 'profile', None)
    is_assigned_camp_mgr = bool(
        profile
        and profile.is_camp_manager
        and profile.camp_id is not None
        and proof.donation.relief_camp_id == profile.camp_id
    )
    if not (is_coord or is_owner or is_assigned_camp_mgr):
        return HttpResponseForbidden("You do not have permission to access this delivery proof."), True
    return None, True


def serve_media(request, path):
    """Serve media files with path-traversal protection and DB-backed authorization."""
    if not path or '\x00' in path or '\\' in path:
        return HttpResponseForbidden("Invalid media path.")

    raw_parts = [p for p in path.split('/') if p]
    if not raw_parts or '.' in raw_parts or '..' in raw_parts:
        return HttpResponseForbidden("Invalid media path.")

    rel_path = '/'.join(raw_parts)
    try:
        resolved_root = Path(settings.MEDIA_ROOT).resolve()
        full_path = Path(safe_join(str(resolved_root), *raw_parts)).resolve()
        full_path.relative_to(resolved_root)
    except (SuspiciousFileOperation, ValueError, OSError):
        return HttpResponseForbidden("Invalid media path.")

    if rel_path.startswith('payment_proofs/'):
        denied = _authorize_payment_proof_media(request, rel_path)
        if denied is not None:
            return denied
        return _open_media_response(full_path, private=True)

    if rel_path.startswith('delivery_proofs/'):
        denied, is_private = _authorize_delivery_proof_media(request, rel_path)
        if denied is not None:
            return denied
        return _open_media_response(full_path, private=is_private)

    if rel_path.startswith(('qr/', 'payment/')):
        if not getattr(settings, 'SERVE_PUBLIC_MEDIA', False):
            raise Http404("Media not found.")
        return _open_media_response(full_path, private=False)

    return HttpResponseForbidden("Access denied.")


def home(request):
    """Homepage: Problem statement, real live stats, urgent needs, and donation flow."""
    total_donations = Donation.objects.count()
    delivered_donations = Donation.objects.filter(status=Donation.STATUS_DELIVERED).count()
    active_camps = ReliefCamp.objects.count()
    unfulfilled_reqs = Requirement.objects.filter(received_quantity__lt=F('required_quantity')).count()

    total_money = Donation.objects.filter(donation_type=Donation.TYPE_MONEY).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')

    # Urgent and high priority needs
    urgent_requirements = Requirement.objects.filter(
        received_quantity__lt=F('required_quantity')
    ).select_related('camp').order_by(
        F('priority').desc(), 'created_at'
    )[:6]

    context = {
        'total_donations': total_donations,
        'total_money': total_money,
        'delivered_donations': delivered_donations,
        'active_camps': active_camps,
        'unfulfilled_reqs': unfulfilled_reqs,
        'urgent_requirements': urgent_requirements,
    }
    return render(request, 'donations/home.html', context)


# -------------------------------------------------------------
# Donation Flows
# -------------------------------------------------------------

def donate_index(request):
    """Choice page: Money vs Material vs Donate What Is Needed."""
    urgent_requirements = Requirement.objects.filter(
        received_quantity__lt=F('required_quantity')
    ).select_related('camp').order_by('-priority')[:4]

    return render(request, 'donate.html', {'urgent_requirements': urgent_requirements})


def donate_money(request):
    """
    Money donation via Admin UPI QR Code:
    Requires mandatory payment screenshot upload and performs OCR image-text analysis.
    """
    payment_settings = DonationPaymentSettings.get_active_settings()

    if request.method == 'POST':
        form = MoneyDonationForm(request.POST, request.FILES)
        if form.is_valid():
            screenshot = form.cleaned_data['payment_screenshot']
            user_txn = form.cleaned_data.get('transaction_id')
            amt = form.cleaned_data.get('amount')

            # Run OCR / Image Analysis
            ocr_res = analyze_payment_proof(screenshot, expected_amount=amt, manual_txn_id=user_txn)
            if not ocr_res['is_valid']:
                form.add_error('payment_screenshot', ocr_res.get('error') or "Transaction ID could not be detected. Please upload a clearer payment screenshot showing the transaction/reference ID or enter it below.")
                return render(request, 'money_donation.html', {
                    'form': form,
                    'payment_settings': payment_settings,
                })

            txn_id = ocr_res['transaction_id']

            with _atomic_file_cleanup() as register_files:
                existing_statuses = list(
                    PaymentProof.objects.select_for_update()
                    .filter(transaction_id__iexact=txn_id)
                    .values_list('verification_status', flat=True)
                )
                is_dup = bool(existing_statuses)
                if is_dup and user_txn:
                    transaction.set_rollback(True)
                    form.add_error(
                        'transaction_id',
                        f"This transaction/reference ID '{txn_id}' has already been submitted for another donation."
                    )
                    return render(request, 'money_donation.html', {
                        'form': form,
                        'payment_settings': payment_settings,
                    })

                verif_status = 'MANUAL_REVIEW' if is_dup else 'OCR_ACCEPTED'

                donation = form.save(commit=False)
                donation.donation_type = Donation.TYPE_MONEY
                donation.payment_method = 'UPI'
                donation.status = Donation.STATUS_CREATED

                if request.user.is_authenticated:
                    donation.donor = request.user
                    if not donation.donor_name:
                        donation.donor_name = request.user.get_full_name() or request.user.username
                    if not donation.donor_email:
                        donation.donor_email = request.user.email

                donation.save_with_unique_code()
                donation.generate_qr(request)
                donation.save(update_fields=['qr_code'])
                register_files(donation, 'qr_code')

                # Save PaymentProof
                proof = PaymentProof.objects.create(
                    donation=donation,
                    image=screenshot,
                    transaction_id=txn_id,
                    detected_amount=ocr_res.get('detected_amount'),
                    detected_status=ocr_res.get('detected_status', 'SUCCESS'),
                    detected_datetime=ocr_res.get('detected_datetime', ''),
                    ocr_text=ocr_res.get('ocr_text', ''),
                    ocr_confidence=ocr_res.get('ocr_confidence', Decimal('92.00')),
                    verification_status=verif_status,
                    is_user_provided_id=ocr_res.get('is_user_provided_id', False),
                    rejection_reason="Duplicate transaction ID detected. Sent for manual coordinator review." if is_dup else ""
                )
                register_files(proof, 'image')

                # Create initial TrackingEvent
                TrackingEvent.objects.create(
                    donation=donation,
                    status=Donation.STATUS_CREATED,
                    location=f"{donation.city}, {donation.state} (UPI Payment)",
                    updated_by=request.user if request.user.is_authenticated else None,
                    updated_by_name=donation.donor_name or "Anonymous Donor",
                    remarks=f"Payment proof analyzed. Transaction ID {txn_id} detected ({proof.ocr_confidence}% confidence). Status: {proof.get_verification_status_display()}.",
                )

            if is_dup:
                messages.warning(
                    request,
                    f"Donation {donation.donation_code} created. Notice: Transaction ID '{txn_id}' was previously submitted and has been flagged for manual coordinator review."
                )
            else:
                messages.success(
                    request,
                    f"UPI payment confirmation recorded for {donation.donation_code}. Transaction ID: {txn_id} (OCR Confidence: {proof.ocr_confidence}%). This hackathon demo does not automatically verify bank transactions."
                )
            _remember_recent_donation(request, donation.donation_code)
            return redirect('donations:donation_success', donation_code=donation.donation_code)
    else:
        initial = {
            'campaign': 'Disaster Relief & Rehabilitation',
            'payment_method': 'UPI',
            'country': 'India',
            'state': 'Tamil Nadu',
            'city': 'Chennai',
        }
        if request.user.is_authenticated:
            initial.update({
                'donor_name': request.user.get_full_name() or request.user.username,
                'donor_email': request.user.email,
            })
            if hasattr(request.user, 'profile') and request.user.profile.phone:
                initial['donor_phone'] = request.user.profile.phone
        form = MoneyDonationForm(initial=initial)

    return render(request, 'money_donation.html', {
        'form': form,
        'payment_settings': payment_settings,
    })


def _build_material_requirement_sync_map():
    """Return requirement metadata keyed by ID for CSP-safe client-side camp synchronization."""
    return {
        str(req['id']): {
            'camp_id': str(req['camp_id']),
            'item_name': req['item_name'],
            'unit': req['unit'],
        }
        for req in Requirement.objects.values('id', 'camp_id', 'item_name', 'unit')
    }


def _render_material_donation(request, form, preselected_req):
    return render(request, 'material_donation.html', {
        'form': form,
        'preselected_req': preselected_req,
        'requirement_sync_map': _build_material_requirement_sync_map(),
    })


def donate_material(request):
    """Material donation flow, supports preselecting a specific relief requirement and location."""
    req_id = request.GET.get('requirement_id')
    camp_id = request.GET.get('camp_id')
    preselected_req = None
    preselected_camp = None

    if req_id:
        parsed_req_id = _parse_positive_int(req_id)
        if parsed_req_id is None:
            return HttpResponseBadRequest("Invalid requirement ID.")
        preselected_req = get_object_or_404(Requirement.objects.select_related('camp'), id=parsed_req_id)
    elif camp_id:
        parsed_camp_id = _parse_positive_int(camp_id)
        if parsed_camp_id is None:
            return HttpResponseBadRequest("Invalid camp ID.")
        preselected_camp = get_object_or_404(ReliefCamp, id=parsed_camp_id)

    if request.method == 'POST':
        form = MaterialDonationForm(request.POST)
        if form.is_valid():
            with _atomic_file_cleanup() as register_files:
                donation = form.save(commit=False)
                donation.donation_type = Donation.TYPE_MATERIAL
                donation.status = Donation.STATUS_CREATED

                if request.user.is_authenticated:
                    donation.donor = request.user
                    if not donation.donor_name:
                        donation.donor_name = request.user.get_full_name() or request.user.username
                    if not donation.donor_email:
                        donation.donor_email = request.user.email

                # Sync camp from requirement if selected
                if donation.requirement and not donation.relief_camp:
                    donation.relief_camp = donation.requirement.camp

                locked_req = donation.resolve_matching_requirement(for_update=True)
                if locked_req is not None:
                    if donation.requirement_id is None:
                        donation.requirement = locked_req
                    available = locked_req.get_available_remaining_quantity()
                    if available < donation.quantity:
                        transaction.set_rollback(True)
                        form.add_error(
                            'quantity',
                            f"Quantity cannot exceed available remaining need ({available} {locked_req.unit})."
                        )
                        return _render_material_donation(request, form, preselected_req)

                donation.save_with_unique_code()
                donation.generate_qr(request)
                donation.save(update_fields=['qr_code'])
                register_files(donation, 'qr_code')

                generalized_loc = ", ".join(p for p in (donation.city, donation.state) if p) or "Registered Origin"
                TrackingEvent.objects.create(
                    donation=donation,
                    status=Donation.STATUS_CREATED,
                    location=generalized_loc,
                    updated_by=request.user if request.user.is_authenticated else None,
                    updated_by_name=donation.donor_name or "Material Donor",
                    remarks=f"Material donation registered for {donation.quantity} {donation.unit} of {donation.item_name} from {donation.city}, {donation.state}."
                )

            messages.success(request, f"Material donation {donation.donation_code} registered successfully!")
            _remember_recent_donation(request, donation.donation_code)
            return redirect('donations:donation_success', donation_code=donation.donation_code)
    else:
        initial = {
            'campaign': 'Disaster Relief Materials Drive',
            'collection_location': 'Central Relief Transit Center',
            'country': 'India',
            'state': 'Tamil Nadu',
            'city': 'Chennai',
        }
        if preselected_req:
            initial.update({
                'requirement': preselected_req,
                'relief_camp': preselected_req.camp,
                'item_name': preselected_req.item_name,
                'unit': preselected_req.unit,
                'quantity': preselected_req.remaining_quantity,
            })
        elif preselected_camp:
            initial['relief_camp'] = preselected_camp

        if request.user.is_authenticated:
            initial.update({
                'donor_name': request.user.get_full_name() or request.user.username,
                'donor_email': request.user.email,
            })
            if hasattr(request.user, 'profile') and request.user.profile.phone:
                initial['donor_phone'] = request.user.profile.phone

        form = MaterialDonationForm(initial=initial)

    return _render_material_donation(request, form, preselected_req)


@never_cache
def donation_success(request, donation_code):
    """Success confirmation with QR code, payment proof verification result, and tracking link."""
    donation = get_object_or_404(
        Donation.objects.select_related('relief_camp', 'requirement'),
        donation_code=donation_code
    )
    is_owner = request.user.is_authenticated and donation.donor_id == request.user.id
    is_coord = _is_coordinator_or_admin(request.user)
    in_session = (
        donation_code in request.session.get('recent_donation_codes', [])
        and (donation.donor_id is None or is_owner)
    )
    if not (is_owner or is_coord or in_session):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        return HttpResponseForbidden("You do not have permission to view this donation receipt.")

    payment_proof = getattr(donation, 'payment_proof', None)
    return render(request, 'donation_success.html', {
        'donation': donation,
        'payment_proof': payment_proof,
    })


# -------------------------------------------------------------
# Public Donation Tracking
# -------------------------------------------------------------

def track_donation(request):
    """Lookup search for donation code."""
    query = request.GET.get('code', '').strip().upper()
    if request.method == 'POST':
        query = request.POST.get('donation_code', '').strip().upper()

    if query:
        donation = Donation.objects.filter(donation_code=query).first()
        if donation:
            return redirect('donations:track_detail', donation_code=donation.donation_code)
        messages.error(request, f"Donation ID '{query}' not found. Please verify the code (e.g. DT-2026-0001).")

    return render(request, 'track_donation.html', {'searched_code': query})


def track_detail(request, donation_code):
    """Public detail page for tracking a donation. Never reveals private donor data, operator IDs, or payment details."""
    donation = get_object_or_404(
        Donation.objects.select_related('relief_camp', 'requirement'),
        donation_code=donation_code
    )
    raw_events = donation.tracking_events.all().order_by('timestamp')
    tracking_events = _sanitize_public_tracking_events(raw_events, donation)

    # Public delivery proof (only if explicitly marked public, otherwise privacy-protected)
    public_delivery_proofs = donation.delivery_proofs.filter(is_public=True, verification_status='VERIFIED')

    all_statuses = Donation.STATUS_ORDER
    try:
        current_idx = all_statuses.index(donation.status)
    except ValueError:
        current_idx = 0

    return render(request, 'track_detail.html', {
        'donation': donation,
        'tracking_events': tracking_events,
        'all_statuses': all_statuses,
        'current_idx': current_idx,
        'public_delivery_proofs': public_delivery_proofs,
    })


# -------------------------------------------------------------
# Relief Requirements (Donate What Is Needed)
# -------------------------------------------------------------

def requirements_list(request):
    """Relief requirements page with priority and fulfillment filtering."""
    priority_filter = request.GET.get('priority', 'ALL').upper()
    status_filter = request.GET.get('status', 'ALL').upper()
    search_query = request.GET.get('q', '').strip()

    qs = Requirement.objects.select_related('camp').all()

    if search_query:
        qs = qs.filter(
            Q(item_name__icontains=search_query) |
            Q(camp__name__icontains=search_query) |
            Q(camp__location__icontains=search_query)
        )

    if priority_filter in ['URGENT', 'HIGH', 'MEDIUM', 'LOW']:
        qs = qs.filter(priority=priority_filter)

    if status_filter == 'UNFULFILLED':
        qs = qs.filter(received_quantity__lt=F('required_quantity'))
    elif status_filter == 'FULFILLED':
        qs = qs.filter(received_quantity__gte=F('required_quantity'))

    requirements = qs.order_by('-priority', 'camp__name')

    context = {
        'requirements': requirements,
        'priority_filter': priority_filter,
        'status_filter': status_filter,
        'search_query': search_query,
    }
    return render(request, 'requirements.html', context)


# -------------------------------------------------------------
# Donor Dashboard & Personal Donation Detail
# -------------------------------------------------------------

@never_cache
@login_required
def donor_dashboard(request):
    """Dashboard for donors to view their personal contribution summary, charts, and history."""
    verified_proofs_prefetch = Prefetch(
        'delivery_proofs',
        queryset=DeliveryProof.objects.filter(verification_status='VERIFIED').order_by('-uploaded_at'),
        to_attr='verified_delivery_proofs',
    )
    user_donations = Donation.objects.filter(donor=request.user).select_related(
        'relief_camp', 'requirement'
    ).prefetch_related(verified_proofs_prefetch).order_by('-created_at')

    total_donated = user_donations.count()
    total_money = user_donations.filter(donation_type=Donation.TYPE_MONEY).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    total_materials = user_donations.filter(donation_type=Donation.TYPE_MATERIAL).count()

    delivered_count = user_donations.filter(status=Donation.STATUS_DELIVERED).count()
    in_transit_count = user_donations.filter(status__in=[Donation.STATUS_ALLOCATED, Donation.STATUS_DISPATCHED, Donation.STATUS_RECEIVED]).count()
    pending_count = user_donations.filter(status__in=[Donation.STATUS_CREATED, Donation.STATUS_COLLECTED, Donation.STATUS_VERIFIED]).count()

    # Count fulfilled requirements linked to user's donations
    fulfilled_reqs_count = user_donations.filter(
        requirement__received_quantity__gte=F('requirement__required_quantity')
    ).values('requirement').distinct().count()

    # Chart data (passed safely to template json_script)
    money_count = user_donations.filter(donation_type=Donation.TYPE_MONEY).count()
    material_count = total_materials
    chart_type_data = [money_count, material_count]

    chart_status_data = [
        user_donations.filter(status=Donation.STATUS_CREATED).count(),
        user_donations.filter(status=Donation.STATUS_VERIFIED).count(),
        user_donations.filter(status=Donation.STATUS_ALLOCATED).count(),
        user_donations.filter(status=Donation.STATUS_DISPATCHED).count(),
        user_donations.filter(status=Donation.STATUS_RECEIVED).count(),
        user_donations.filter(status=Donation.STATUS_DELIVERED).count(),
    ]

    context = {
        'donations': user_donations,
        'total_donated': total_donated,
        'total_money': total_money,
        'total_materials': total_materials,
        'delivered_count': delivered_count,
        'in_transit_count': in_transit_count,
        'pending_count': pending_count,
        'fulfilled_reqs_count': fulfilled_reqs_count,
        'chart_type_data': chart_type_data,
        'chart_status_data': chart_status_data,
    }
    return render(request, 'dashboard.html', context)


@never_cache
@login_required
def donor_donation_detail(request, donation_code):
    """
    Authenticated donor view for their specific donation:
    Displays verified ground delivery proofs, payment proof status, and private tracking logs.
    """
    donation = get_object_or_404(
        Donation.objects.select_related('relief_camp', 'requirement', 'donor'),
        donation_code=donation_code
    )

    # Permission check: Donor or coordinator/admin
    is_owner = (donation.donor == request.user)
    is_coordinator = (request.user.is_superuser or (hasattr(request.user, 'profile') and request.user.profile.is_coordinator))
    if not (is_owner or is_coordinator):
        return HttpResponseForbidden("You do not have permission to view private details of this donation.")

    payment_proof = getattr(donation, 'payment_proof', None)
    delivery_proofs = donation.delivery_proofs.filter(verification_status='VERIFIED').order_by('-uploaded_at')
    tracking_events = donation.tracking_events.all().order_by('timestamp')

    return render(request, 'donor_donation_detail.html', {
        'donation': donation,
        'payment_proof': payment_proof,
        'delivery_proofs': delivery_proofs,
        'tracking_events': tracking_events,
    })


# -------------------------------------------------------------
# India-Wide Donation Impact Analytics
# -------------------------------------------------------------

def india_analytics(request):
    """
    Visual analytics dashboard showing India-wide disaster relief distribution,
    state-wise donation breakdowns, and material metrics using Chart.js.
    """
    selected_state = request.GET.get('state', 'ALL')
    selected_city = request.GET.get('city', '').strip()

    qs = Donation.objects.all()
    if selected_state != 'ALL':
        qs = qs.filter(state=selected_state)
    if selected_city:
        qs = qs.filter(city__icontains=selected_city)

    # Metric totals
    total_donations = qs.count()
    total_money = qs.filter(donation_type=Donation.TYPE_MONEY).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    total_materials = qs.filter(donation_type=Donation.TYPE_MATERIAL).count()
    delivered_count = qs.filter(status=Donation.STATUS_DELIVERED).count()
    active_camps = ReliefCamp.objects.count()
    fulfilled_reqs = Requirement.objects.filter(received_quantity__gte=F('required_quantity')).count()

    # Chart 1: Money vs Material
    money_count = qs.filter(donation_type=Donation.TYPE_MONEY).count()
    material_count = total_materials
    chart_type_data = [money_count, material_count]

    # Chart 2: Status distribution
    chart_status_data = [
        qs.filter(status=Donation.STATUS_CREATED).count(),
        qs.filter(status=Donation.STATUS_VERIFIED).count(),
        qs.filter(status=Donation.STATUS_ALLOCATED).count(),
        qs.filter(status=Donation.STATUS_DISPATCHED).count(),
        qs.filter(status=Donation.STATUS_RECEIVED).count(),
        qs.filter(status=Donation.STATUS_DELIVERED).count(),
    ]

    # Chart 3: State-wise donation counts (top states)
    state_counts_qs = Donation.objects.values('state').annotate(total=Count('id')).order_by('-total')[:10]
    state_labels = [s['state'] for s in state_counts_qs]
    state_totals = [s['total'] for s in state_counts_qs]

    # Chart 4: State-wise money contributions
    state_money_qs = Donation.objects.filter(donation_type=Donation.TYPE_MONEY).values('state').annotate(m=Sum('amount')).order_by('-m')[:10]
    money_state_labels = [s['state'] for s in state_money_qs]
    money_state_totals = [float(s['m'] or 0) for s in state_money_qs]

    # Chart 5: Material items distribution
    material_items_qs = Donation.objects.filter(donation_type=Donation.TYPE_MATERIAL).values('item_name').annotate(cnt=Count('id')).order_by('-cnt')[:8]
    item_labels = [m['item_name'] for m in material_items_qs]
    item_counts = [m['cnt'] for m in material_items_qs]

    context = {
        'selected_state': selected_state,
        'selected_city': selected_city,
        'indian_states': INDIAN_STATES,
        'total_donations': total_donations,
        'total_money': total_money,
        'total_materials': total_materials,
        'delivered_count': delivered_count,
        'active_camps': active_camps,
        'fulfilled_reqs': fulfilled_reqs,
        'chart_type_data': chart_type_data,
        'chart_status_data': chart_status_data,
        'state_labels': state_labels,
        'state_totals': state_totals,
        'money_state_labels': money_state_labels,
        'money_state_totals': money_state_totals,
        'item_labels': item_labels,
        'item_counts': item_counts,
    }
    return render(request, 'india_analytics.html', context)


# -------------------------------------------------------------
# Coordinator Dashboard & Workflow
# -------------------------------------------------------------

@never_cache
@login_required
def coordinator_dashboard(request):
    """Dashboard for relief coordinators to review payment proofs, delivery proofs, and logistics."""
    if not (request.user.is_superuser or (hasattr(request.user, 'profile') and request.user.profile.is_coordinator)):
        messages.error(request, "Access restricted to authorized coordinators.")
        return redirect('donations:dashboard')

    all_donations = Donation.objects.select_related('relief_camp', 'donor', 'payment_proof').order_by('-created_at')

    total_count = all_donations.count()
    total_money = all_donations.filter(donation_type=Donation.TYPE_MONEY).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    total_materials = all_donations.filter(donation_type=Donation.TYPE_MATERIAL).count()

    pending_payment_proofs = PaymentProof.objects.filter(
        verification_status__in=['PENDING', 'OCR_ACCEPTED', 'MANUAL_REVIEW']
    ).select_related('donation').order_by('-uploaded_at')

    pending_delivery_proofs = DeliveryProof.objects.filter(
        verification_status='PENDING'
    ).select_related('donation', 'uploaded_by').order_by('-uploaded_at')

    in_transit_count = all_donations.filter(status__in=[Donation.STATUS_ALLOCATED, Donation.STATUS_DISPATCHED]).count()
    delivered_count = all_donations.filter(status=Donation.STATUS_DELIVERED).count()
    unfulfilled_reqs = Requirement.objects.filter(received_quantity__lt=F('required_quantity')).count()

    camps = ReliefCamp.objects.all()

    context = {
        'donations': all_donations,
        'total_count': total_count,
        'total_money': total_money,
        'total_materials': total_materials,
        'pending_payment_proofs': pending_payment_proofs,
        'pending_delivery_proofs': pending_delivery_proofs,
        'in_transit_count': in_transit_count,
        'delivered_count': delivered_count,
        'unfulfilled_reqs': unfulfilled_reqs,
        'camps': camps,
    }
    return render(request, 'coordinator_dashboard.html', context)


@never_cache
@login_required
def coordinator_donation_detail(request, pk):
    """View donation details and perform coordinator actions."""
    if not (request.user.is_superuser or (hasattr(request.user, 'profile') and request.user.profile.is_coordinator)):
        return HttpResponseForbidden("Unauthorized")

    donation = get_object_or_404(Donation.objects.select_related('relief_camp', 'requirement', 'donor'), pk=pk)
    events = donation.tracking_events.all().order_by('timestamp')
    camps = ReliefCamp.objects.all()
    payment_proof = getattr(donation, 'payment_proof', None)
    delivery_proofs = donation.delivery_proofs.all().order_by('-uploaded_at')

    return render(request, 'coordinator_donation_detail.html', {
        'donation': donation,
        'tracking_events': events,
        'camps': camps,
        'payment_proof': payment_proof,
        'delivery_proofs': delivery_proofs,
    })


@require_POST
@login_required
def coordinator_verify(request, pk):
    """Verify a donation following strict lifecycle and payment-proof rules."""
    if not _is_coordinator_or_admin(request.user):
        return HttpResponseForbidden("Unauthorized")

    location = (request.POST.get('location') or '').strip() or 'Central Verification Hub'
    remarks = (request.POST.get('remarks') or '').strip() or 'Donation physical contents / payment authorization verified.'

    with transaction.atomic():
        donation = get_object_or_404(Donation.objects.select_for_update(), pk=pk)
        try:
            donation.validate_transition(Donation.STATUS_VERIFIED)
        except ValidationError as exc:
            messages.error(request, _format_validation_error(exc))
            return redirect('donations:coordinator_donation_detail', pk=donation.pk)

        donation.status = Donation.STATUS_VERIFIED
        donation.save(update_fields=['status', 'updated_at'])

        TrackingEvent.objects.create(
            donation=donation,
            status=Donation.STATUS_VERIFIED,
            location=location,
            updated_by=request.user,
            updated_by_name=request.user.get_full_name() or request.user.username,
            remarks=remarks,
        )

    messages.success(request, f"Donation {donation.donation_code} has been verified.")
    return redirect('donations:coordinator_donation_detail', pk=donation.pk)


@require_POST
@login_required
def coordinator_allocate(request, pk):
    """Allocate a verified donation to a relief camp."""
    if not _is_coordinator_or_admin(request.user):
        return HttpResponseForbidden("Unauthorized")

    camp_id = request.POST.get('camp_id')
    if not camp_id:
        messages.error(request, "Please select a valid Relief Camp for allocation.")
        return redirect('donations:coordinator_donation_detail', pk=pk)
    parsed_camp_id = _parse_positive_int(camp_id)
    if parsed_camp_id is None:
        return HttpResponseBadRequest("Invalid camp ID.")
    camp = get_object_or_404(ReliefCamp, pk=parsed_camp_id)
    location = (request.POST.get('location') or '').strip() or 'Logistics Allocation Center'
    remarks = (request.POST.get('remarks') or '').strip() or f"Allocated to {camp.name} ({camp.location})."

    with transaction.atomic():
        donation = get_object_or_404(Donation.objects.select_for_update().select_related('requirement__camp'), pk=pk)
        try:
            donation.validate_transition(Donation.STATUS_ALLOCATED, relief_camp=camp)
        except ValidationError as exc:
            messages.error(request, _format_validation_error(exc))
            return redirect('donations:coordinator_donation_detail', pk=donation.pk)

        update_fields = ['relief_camp', 'status', 'updated_at']
        if donation.requirement_id is None and donation.donation_type == Donation.TYPE_MATERIAL:
            matched_req = donation.resolve_matching_requirement(for_update=True, relief_camp=camp)
            if matched_req is not None:
                available = matched_req.get_available_remaining_quantity(exclude_donation_id=donation.pk)
                if donation.quantity and donation.quantity > available:
                    transaction.set_rollback(True)
                    messages.error(
                        request,
                        f"Cannot allocate: quantity exceeds available remaining need ({available} {matched_req.unit}) "
                        f"for '{matched_req.item_name}' at {camp.name}."
                    )
                    return redirect('donations:coordinator_donation_detail', pk=donation.pk)
                donation.requirement = matched_req
                update_fields.append('requirement')

        donation.relief_camp = camp
        donation.status = Donation.STATUS_ALLOCATED
        donation.save(update_fields=update_fields)

        TrackingEvent.objects.create(
            donation=donation,
            status=Donation.STATUS_ALLOCATED,
            location=location,
            updated_by=request.user,
            updated_by_name=request.user.get_full_name() or request.user.username,
            remarks=remarks,
        )

    messages.success(request, f"Donation {donation.donation_code} allocated to {camp.name}.")
    return redirect('donations:coordinator_donation_detail', pk=donation.pk)


@require_POST
@login_required
def coordinator_dispatch(request, pk):
    """Dispatch an allocated donation towards its assigned destination relief camp."""
    if not _is_coordinator_or_admin(request.user):
        return HttpResponseForbidden("Unauthorized")

    location = (request.POST.get('location') or '').strip() or 'Regional Distribution Center'

    with transaction.atomic():
        donation = get_object_or_404(Donation.objects.select_for_update().select_related('requirement__camp', 'relief_camp'), pk=pk)
        try:
            donation.validate_transition(Donation.STATUS_DISPATCHED)
        except ValidationError as exc:
            messages.error(request, _format_validation_error(exc))
            return redirect('donations:coordinator_donation_detail', pk=donation.pk)

        camp_name = donation.relief_camp.name if donation.relief_camp else "Destination Camp"
        remarks = (request.POST.get('remarks') or '').strip() or f"Dispatched via convoy/courier heading to {camp_name}."

        donation.status = Donation.STATUS_DISPATCHED
        donation.save(update_fields=['status', 'updated_at'])

        TrackingEvent.objects.create(
            donation=donation,
            status=Donation.STATUS_DISPATCHED,
            location=location,
            updated_by=request.user,
            updated_by_name=request.user.get_full_name() or request.user.username,
            remarks=remarks,
        )

    messages.success(request, f"Donation {donation.donation_code} dispatched successfully.")
    return redirect('donations:coordinator_donation_detail', pk=donation.pk)


@require_POST
@login_required
def coordinator_verify_payment_proof(request, pk):
    """Coordinator approves payment proof and advances donation to VERIFIED."""
    if not _is_coordinator_or_admin(request.user):
        return HttpResponseForbidden("Unauthorized")

    discrepancy_note = (request.POST.get('discrepancy_review_note') or '').strip()

    with transaction.atomic():
        proof = get_object_or_404(PaymentProof.objects.select_for_update(), pk=pk)
        donation = Donation.objects.select_for_update().get(pk=proof.donation_id)
        if proof.transaction_id:
            list(
                PaymentProof.objects.select_for_update()
                .filter(transaction_id=proof.transaction_id)
                .values_list('id', flat=True)
            )
        try:
            proof.validate_review_transition('VERIFIED', discrepancy_note=discrepancy_note)
        except ValidationError as exc:
            messages.error(request, _format_validation_error(exc))
            if request.POST.get('from_detail'):
                return redirect('donations:coordinator_donation_detail', pk=donation.pk)
            return redirect('donations:coordinator_dashboard')

        proof.verification_status = 'VERIFIED'
        proof.reviewed_by = request.user
        proof.reviewed_at = timezone.now()
        update_proof_fields = ['verification_status', 'reviewed_by', 'reviewed_at']
        if discrepancy_note and proof.detected_amount is not None and donation.amount is not None and proof.detected_amount != donation.amount:
            proof.rejection_reason = f"Verified with discrepancy note: {discrepancy_note}"
            update_proof_fields.append('rejection_reason')
        try:
            proof.save(update_fields=update_proof_fields)
        except IntegrityError:
            transaction.set_rollback(True)
            messages.error(
                request,
                f"Transaction ID '{proof.transaction_id}' has already been verified on another donation."
            )
            if request.POST.get('from_detail'):
                return redirect('donations:coordinator_donation_detail', pk=donation.pk)
            return redirect('donations:coordinator_dashboard')

        try:
            donation.validate_transition(Donation.STATUS_VERIFIED, payment_proof=proof)
        except ValidationError as exc:
            transaction.set_rollback(True)
            messages.error(request, _format_validation_error(exc))
            if request.POST.get('from_detail'):
                return redirect('donations:coordinator_donation_detail', pk=donation.pk)
            return redirect('donations:coordinator_dashboard')

        donation.status = Donation.STATUS_VERIFIED
        donation.save(update_fields=['status', 'updated_at'])
        remarks_text = f"Payment proof transaction ID {proof.transaction_id} verified by coordinator."
        if discrepancy_note:
            remarks_text += f" [Discrepancy review: {discrepancy_note}]"
        TrackingEvent.objects.create(
            donation=donation,
            status=Donation.STATUS_VERIFIED,
            location="Finance & Audit Desk",
            updated_by=request.user,
            updated_by_name=request.user.get_full_name() or request.user.username,
            remarks=remarks_text,
        )

    messages.success(request, f"Payment proof for {donation.donation_code} verified successfully.")
    if request.POST.get('from_detail'):
        return redirect('donations:coordinator_donation_detail', pk=donation.pk)
    return redirect('donations:coordinator_dashboard')


@require_POST
@login_required
def coordinator_reject_payment_proof(request, pk):
    """Coordinator rejects payment proof with a reason and blocks further advancement."""
    if not _is_coordinator_or_admin(request.user):
        return HttpResponseForbidden("Unauthorized")

    reason = (request.POST.get('rejection_reason') or '').strip() or 'Transaction ID could not be confirmed.'

    with transaction.atomic():
        proof = get_object_or_404(PaymentProof.objects.select_for_update(), pk=pk)
        donation = Donation.objects.select_for_update().get(pk=proof.donation_id)
        try:
            proof.validate_review_transition('REJECTED')
        except ValidationError as exc:
            messages.error(request, _format_validation_error(exc))
            if request.POST.get('from_detail'):
                return redirect('donations:coordinator_donation_detail', pk=donation.pk)
            return redirect('donations:coordinator_dashboard')

        proof.verification_status = 'REJECTED'
        proof.rejection_reason = reason
        proof.reviewed_by = request.user
        proof.reviewed_at = timezone.now()
        proof.save(update_fields=['verification_status', 'rejection_reason', 'reviewed_by', 'reviewed_at'])

        TrackingEvent.objects.create(
            donation=donation,
            status=donation.status,
            location="Finance & Audit Desk",
            updated_by=request.user,
            updated_by_name=request.user.get_full_name() or request.user.username,
            remarks=f"Payment proof transaction ID {proof.transaction_id} rejected by coordinator: {reason}",
        )

    messages.warning(request, f"Payment proof for {donation.donation_code} marked as REJECTED.")
    if request.POST.get('from_detail'):
        return redirect('donations:coordinator_donation_detail', pk=donation.pk)
    return redirect('donations:coordinator_dashboard')


@require_POST
@login_required
def coordinator_verify_delivery_proof(request, pk):
    """Coordinator approves pending ground delivery proof."""
    if not _is_coordinator_or_admin(request.user):
        return HttpResponseForbidden("Unauthorized")

    with transaction.atomic():
        proof = get_object_or_404(DeliveryProof.objects.select_for_update(), pk=pk)
        try:
            proof.validate_verification_transition('VERIFIED')
        except ValidationError as exc:
            messages.error(request, _format_validation_error(exc))
            return redirect('donations:coordinator_dashboard')

        proof.verification_status = 'VERIFIED'
        proof.save(update_fields=['verification_status'])

    messages.success(request, f"Delivery proof for {proof.donation.donation_code} verified.")
    return redirect('donations:coordinator_dashboard')


# -------------------------------------------------------------
# Camp Manager Dashboard & Receiving Workflow with Delivery Proof
# -------------------------------------------------------------

@never_cache
@login_required
def camp_dashboard(request):
    """Camp manager dashboard: displays incoming donations, requirements, and proof upload."""
    user = request.user
    is_admin = user.is_superuser
    profile = getattr(user, 'profile', None)

    if not (is_admin or (profile and profile.is_camp_manager)):
        messages.error(request, "Access restricted to authorized Camp Managers.")
        return redirect('donations:dashboard')

    camp = None
    if profile and profile.camp:
        camp = profile.camp
    elif is_admin:
        camp_id = request.GET.get('camp_id')
        if camp_id:
            parsed_camp_id = _parse_positive_int(camp_id)
            if parsed_camp_id is None:
                return HttpResponseBadRequest("Invalid camp ID.")
            camp = get_object_or_404(ReliefCamp, pk=parsed_camp_id)
        if not camp:
            camp = ReliefCamp.objects.first()

    all_camps = ReliefCamp.objects.all() if is_admin else []

    if camp:
        requirements = camp.requirements.all().order_by('-priority')
        incoming_donations = Donation.objects.filter(
            relief_camp=camp,
            status__in=[Donation.STATUS_ALLOCATED, Donation.STATUS_DISPATCHED]
        ).order_by('-updated_at')
        received_donations = Donation.objects.filter(
            relief_camp=camp,
            status__in=[Donation.STATUS_RECEIVED, Donation.STATUS_DELIVERED]
        ).prefetch_related('delivery_proofs').order_by('-updated_at')

        total_reqs = requirements.count()
        unfulfilled_reqs = requirements.filter(received_quantity__lt=F('required_quantity')).count()
        fulfilled_reqs = requirements.filter(received_quantity__gte=F('required_quantity')).count()
    else:
        requirements = Requirement.objects.none()
        incoming_donations = Donation.objects.none()
        received_donations = Donation.objects.none()
        total_reqs = unfulfilled_reqs = fulfilled_reqs = 0

    proof_form = DeliveryProofForm()

    context = {
        'camp': camp,
        'all_camps': all_camps,
        'requirements': requirements,
        'incoming_donations': incoming_donations,
        'received_donations': received_donations,
        'total_reqs': total_reqs,
        'unfulfilled_reqs': unfulfilled_reqs,
        'fulfilled_reqs': fulfilled_reqs,
        'proof_form': proof_form,
    }
    return render(request, 'camp_dashboard.html', context)


@require_POST
@login_required
def camp_confirm_received(request, pk):
    """
    CRITICAL WORKFLOW: Camp manager confirms receipt/delivery with mandatory Delivery Proof.
    1. Validates delivery proof upload (Photo/Video + caption)
    2. Updates status to RECEIVED and DELIVERED
    3. Finds related requirement (strictly scoped to the donation's assigned relief camp)
    4. Increases received_quantity safely
    5. Checks fulfillment
    6. Creates TrackingEvents (RECEIVED, DELIVERED)
    7. Stores DeliveryProof accessible to authenticated donor
    """
    user = request.user
    profile = getattr(user, 'profile', None)

    if not user.is_superuser:
        if not (profile and profile.is_camp_manager and profile.camp_id):
            return HttpResponseForbidden("Unauthorized: No assigned relief camp.")

    with _atomic_file_cleanup() as register_files:
        donation = get_object_or_404(
            Donation.objects.select_for_update().select_related('requirement__camp', 'relief_camp'),
            pk=pk,
        )
        if not user.is_superuser and donation.relief_camp_id != profile.camp_id:
            return HttpResponseForbidden("Unauthorized: Donation is not assigned to your relief camp.")

        req = donation.resolve_matching_requirement(for_update=True)
        if req and req.camp_id != donation.relief_camp_id:
            messages.error(
                request,
                "Requirement and relief camp mismatch detected; delivery confirmation blocked to protect camp inventory integrity."
            )
            return redirect('donations:camp_dashboard')

        try:
            donation.validate_transition(Donation.STATUS_RECEIVED)
        except ValidationError as exc:
            messages.error(request, _format_validation_error(exc))
            return redirect('donations:camp_dashboard')

        proof_form = DeliveryProofForm(request.POST, request.FILES)
        if not proof_form.is_valid():
            err_msg = " ".join([f"{f}: {e[0]}" for f, e in proof_form.errors.items()])
            messages.error(request, f"Delivery proof is required before confirming delivery. {err_msg}")
            return redirect('donations:camp_dashboard')

        if (
            req is not None
            and req.camp_id == donation.relief_camp_id
            and donation.quantity
            and req.received_quantity + donation.quantity > req.required_quantity
        ):
            messages.error(
                request,
                f"Cannot confirm delivery: received quantity would exceed target for '{req.item_name}'."
            )
            return redirect('donations:camp_dashboard')

        delivery_proof = proof_form.save(commit=False)
        delivery_proof.donation = donation
        delivery_proof.uploaded_by = user
        delivery_proof.verification_status = 'VERIFIED'

        location = (request.POST.get('location') or '').strip() or (
            donation.relief_camp.location if donation.relief_camp else "Relief Camp Ground"
        )
        remarks = (request.POST.get('remarks') or '').strip() or (
            f"Shipment verified by ground team at {donation.relief_camp.name if donation.relief_camp else 'camp'}."
        )

        delivery_proof.save()
        register_files(delivery_proof, 'image', 'video')

        # Update donation to RECEIVED
        donation.status = Donation.STATUS_RECEIVED
        donation.save(update_fields=['status', 'updated_at'])

        TrackingEvent.objects.create(
            donation=donation,
            status=Donation.STATUS_RECEIVED,
            location=location,
            updated_by=user,
            updated_by_name=user.get_full_name() or user.username,
            remarks=remarks,
        )

        if req and req.camp_id == donation.relief_camp_id and donation.quantity:
            updated = Requirement.objects.filter(
                pk=req.pk,
                camp_id=donation.relief_camp_id,
                received_quantity__lte=F('required_quantity') - donation.quantity,
            ).update(
                received_quantity=F('received_quantity') + donation.quantity,
                updated_at=timezone.now(),
            )
            if not updated:
                transaction.set_rollback(True)
                messages.error(
                    request,
                    f"Cannot confirm delivery: received quantity would exceed target for '{req.item_name}'."
                )
                return redirect('donations:camp_dashboard')
            req.refresh_from_db()

        # Validate and advance to DELIVERED status (stock already incremented on RECEIVED)
        donation.validate_transition(Donation.STATUS_DELIVERED)
        donation.status = Donation.STATUS_DELIVERED
        donation.save(update_fields=['status', 'updated_at'])

        delivery_remarks = "Donation successfully accepted into camp inventory and staged for distribution. Delivery proof verified."
        if req and req.is_fulfilled:
            delivery_remarks += f" [Requirement for {req.item_name} is now 100% FULFILLED!]"

        TrackingEvent.objects.create(
            donation=donation,
            status=Donation.STATUS_DELIVERED,
            location=location,
            updated_by=user,
            updated_by_name=user.get_full_name() or user.username,
            remarks=delivery_remarks,
        )

    messages.success(request, f"Donation {donation.donation_code} confirmed as RECEIVED and DELIVERED! Delivery proof stored.")
    return redirect('donations:camp_dashboard')


# -------------------------------------------------------------
# Reports & PDF Generation
# -------------------------------------------------------------

@never_cache
def reports_index(request):
    """Reports navigation dashboard (shows sensitive audit/payment/delivery links only to coordinators/admins)."""
    is_coordinator = _is_coordinator_or_admin(request.user)
    total_donations = Donation.objects.count()
    money_donations = Donation.objects.filter(donation_type=Donation.TYPE_MONEY).count()
    material_donations = Donation.objects.filter(donation_type=Donation.TYPE_MATERIAL).count()
    total_requirements = Requirement.objects.count()
    fulfilled_requirements = Requirement.objects.filter(received_quantity__gte=F('required_quantity')).count()

    context = {
        'is_coordinator': is_coordinator,
        'total_donations': total_donations,
        'money_donations': money_donations,
        'material_donations': material_donations,
        'total_requirements': total_requirements,
        'fulfilled_requirements': fulfilled_requirements,
    }
    if is_coordinator:
        context['total_events'] = TrackingEvent.objects.count()
        context['total_payment_proofs'] = PaymentProof.objects.count()
        context['total_delivery_proofs'] = DeliveryProof.objects.count()

    return render(request, 'reports.html', context)


@never_cache
@coordinator_required
def donation_report(request):
    """Coordinator/Admin live web report of all donations."""
    donations = Donation.objects.select_related('relief_camp', 'donor').order_by('-created_at')
    return render(request, 'donation_report.html', {'donations': donations})


@coordinator_required
def donation_report_pdf(request):
    """Coordinator/Admin downloadable PDF report of all donations."""
    donations = Donation.objects.select_related('relief_camp').order_by('-created_at')
    pdf_buffer = generate_donations_pdf(donations)
    return _pdf_response(pdf_buffer, "DonationTrace_Donations_Report.pdf", private=True)


def requirement_report(request):
    """Public live web report of all camp requirements."""
    requirements = Requirement.objects.select_related('camp').order_by('-priority', 'camp__name')
    return render(request, 'requirement_report.html', {'requirements': requirements})


def requirement_report_pdf(request):
    """Public downloadable PDF report of all relief requirements."""
    requirements = Requirement.objects.select_related('camp').order_by('-priority', 'camp__name')
    pdf_buffer = generate_requirements_pdf(requirements)
    return _pdf_response(pdf_buffer, "DonationTrace_Requirements_Report.pdf")


@never_cache
@coordinator_required
def audit_report(request):
    """Coordinator/Admin live web report of the immutable transaction audit trail."""
    events = TrackingEvent.objects.select_related('donation', 'updated_by').order_by('-timestamp')[:100]
    return render(request, 'audit_report.html', {'events': events})


@coordinator_required
def audit_report_pdf(request):
    """Coordinator/Admin downloadable PDF report of transaction audit log."""
    events = TrackingEvent.objects.select_related('donation', 'updated_by').order_by('-timestamp')[:200]
    pdf_buffer = generate_audit_pdf(events)
    return _pdf_response(pdf_buffer, "DonationTrace_Audit_Trail_Report.pdf", private=True)


@never_cache
@coordinator_required
def payment_proofs_report(request):
    """Coordinator/Admin live web report of verified payment proofs."""
    proofs = PaymentProof.objects.select_related('donation', 'donation__donor').order_by('-uploaded_at')
    return render(request, 'payment_proofs_report.html', {'proofs': proofs})


@coordinator_required
def payment_proofs_report_pdf(request):
    """Coordinator/Admin downloadable PDF report of UPI payment proof records."""
    proofs = PaymentProof.objects.select_related('donation', 'donation__donor').order_by('-uploaded_at')
    pdf_buffer = generate_payment_proofs_pdf(proofs)
    return _pdf_response(pdf_buffer, "DonationTrace_Payment_Proofs_Report.pdf", private=True)


@never_cache
@coordinator_required
def delivery_proofs_report(request):
    """Coordinator/Admin live web report of camp delivery proofs."""
    proofs = DeliveryProof.objects.select_related('donation', 'donation__relief_camp', 'uploaded_by').order_by('-uploaded_at')
    return render(request, 'delivery_proofs_report.html', {'proofs': proofs})


@coordinator_required
def delivery_proofs_report_pdf(request):
    """Coordinator/Admin downloadable PDF report of camp delivery proof records."""
    proofs = DeliveryProof.objects.select_related('donation', 'donation__relief_camp', 'uploaded_by').order_by('-uploaded_at')
    pdf_buffer = generate_delivery_proofs_pdf(proofs)
    return _pdf_response(pdf_buffer, "DonationTrace_Delivery_Proofs_Report.pdf", private=True)


def state_impact_report(request):
    """Live web report of state-wise donation statistics."""
    stats = Donation.objects.values('state').annotate(
        count=Count('id'),
        money=Sum('amount'),
        materials=Count('id', filter=Q(donation_type=Donation.TYPE_MATERIAL))
    ).order_by('-count')
    return render(request, 'state_impact_report.html', {'stats': stats})


def state_impact_report_pdf(request):
    """Downloadable PDF report of state-wise donation distribution."""
    stats = Donation.objects.values('state').annotate(
        count=Count('id'),
        money=Sum('amount'),
        materials=Count('id', filter=Q(donation_type=Donation.TYPE_MATERIAL))
    ).order_by('-count')
    # Clean None values in money
    formatted_stats = []
    for s in stats:
        formatted_stats.append({
            'state': s['state'] or 'Unknown',
            'count': s['count'],
            'money': float(s['money'] or 0),
            'materials': s['materials'],
        })
    pdf_buffer = generate_state_impact_pdf(formatted_stats)
    return _pdf_response(pdf_buffer, "DonationTrace_State_Impact_Report.pdf")


# -------------------------------------------------------------
# Authentication Views
# -------------------------------------------------------------

def _redirect_for_authenticated_user(user):
    """Redirect an authenticated user to their primary role-appropriate dashboard."""
    if user.is_superuser or (hasattr(user, 'profile') and user.profile.is_coordinator):
        return redirect('donations:coordinator_dashboard')
    if hasattr(user, 'profile') and user.profile.is_camp_manager:
        return redirect('donations:camp_dashboard')
    return redirect('donations:dashboard')


def _get_safe_next_url(request):
    """Return a validated local/same-host redirect path or None."""
    raw_next = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if not raw_next:
        return None
    if url_has_allowed_host_and_scheme(
        url=raw_next,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return raw_next
    return None


def _get_client_ip(request):
    """Extract client IP safely without trusting spoofable headers unless enabled."""
    if getattr(settings, 'USE_X_FORWARDED_FOR', False):
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        if xff:
            first_ip = xff.split(',')[0].strip()
            if first_ip:
                return first_ip
    return (request.META.get('REMOTE_ADDR') or 'unknown').strip() or 'unknown'


def _normalize_identifier(value):
    """Normalize username or email for case/whitespace-insensitive rate-limit tracking."""
    return (value or '').strip().lower()


def _rate_limit_keys(prefix, client_ip, identifier, bind_ident_to_ip=True):
    ip_digest = hashlib.sha256(client_ip.encode('utf-8')).hexdigest()
    keys = {'ip': f'donations:{prefix}:ip:{ip_digest}'}
    if identifier:
        seed = f'{client_ip}\n{identifier}' if bind_ident_to_ip else identifier
        ident_digest = hashlib.sha256(seed.encode('utf-8')).hexdigest()
        keys['ident'] = f'donations:{prefix}:id:{ident_digest}'
    return keys


def _is_rate_limited(prefix, enabled, max_ident, max_ip, client_ip, identifier, bind_ident_to_ip=True):
    """Check whether cache-backed IP or identifier counters reached their threshold."""
    if not enabled:
        return False
    keys = _rate_limit_keys(prefix, client_ip, identifier, bind_ident_to_ip=bind_ident_to_ip)
    try:
        ip_count = cache.get(keys['ip'], 0) or 0
        if ip_count >= max_ip:
            return True
        if 'ident' in keys:
            ident_count = cache.get(keys['ident'], 0) or 0
            if ident_count >= max_ident:
                return True
    except Exception:
        return False
    return False


def _increment_cache_counter(key, window_seconds):
    """Increment an expiring cache counter without failing requests if cache is unavailable."""
    try:
        added = cache.add(key, 1, timeout=window_seconds)
        if not added:
            try:
                cache.incr(key)
            except ValueError:
                cache.set(key, 1, timeout=window_seconds)
    except Exception:
        pass


def _record_rate_limit_hit(prefix, enabled, window_seconds, client_ip, identifier, bind_ident_to_ip=True):
    """Increment IP and identifier rate-limit counters."""
    if not enabled:
        return
    keys = _rate_limit_keys(prefix, client_ip, identifier, bind_ident_to_ip=bind_ident_to_ip)
    _increment_cache_counter(keys['ip'], window_seconds)
    if 'ident' in keys:
        _increment_cache_counter(keys['ident'], window_seconds)


def _clear_rate_limit_identifier(prefix, client_ip, identifier, bind_ident_to_ip=True):
    """Reset identifier counter upon successful authentication."""
    keys = _rate_limit_keys(prefix, client_ip, identifier, bind_ident_to_ip=bind_ident_to_ip)
    if 'ident' in keys:
        try:
            cache.delete(keys['ident'])
        except Exception:
            pass


def _is_login_rate_limited(client_ip, normalized_username):
    max_acct = max(1, int(getattr(settings, 'LOGIN_RATE_LIMIT_MAX_ATTEMPTS', 5)))
    max_ip = max(max_acct, int(getattr(settings, 'LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS', max_acct * 3)))
    return _is_rate_limited(
        'login_fail',
        getattr(settings, 'LOGIN_RATE_LIMIT_ENABLED', True),
        max_acct,
        max_ip,
        client_ip,
        normalized_username,
        bind_ident_to_ip=True,
    )


def _record_failed_login(client_ip, normalized_username):
    _record_rate_limit_hit(
        'login_fail',
        getattr(settings, 'LOGIN_RATE_LIMIT_ENABLED', True),
        max(1, int(getattr(settings, 'LOGIN_RATE_LIMIT_WINDOW_SECONDS', 900))),
        client_ip,
        normalized_username,
        bind_ident_to_ip=True,
    )


def _clear_failed_logins(client_ip, normalized_username):
    _clear_rate_limit_identifier('login_fail', client_ip, normalized_username, bind_ident_to_ip=True)


@method_decorator(never_cache, name='dispatch')
class SafePasswordResetView(PasswordResetView):
    """Cache-throttled password reset view preserving generic anti-enumeration responses."""

    def post(self, request, *args, **kwargs):
        enabled = getattr(settings, 'PASSWORD_RESET_RATE_LIMIT_ENABLED', True)
        max_email = max(1, int(getattr(settings, 'PASSWORD_RESET_RATE_LIMIT_MAX_ATTEMPTS', 5)))
        max_ip = max(max_email, int(getattr(settings, 'PASSWORD_RESET_RATE_LIMIT_IP_MAX_ATTEMPTS', max_email * 2)))
        window_seconds = max(1, int(getattr(settings, 'PASSWORD_RESET_RATE_LIMIT_WINDOW_SECONDS', 900)))

        client_ip = _get_client_ip(request)
        normalized_email = _normalize_identifier(request.POST.get('email'))

        if _is_rate_limited(
            'pw_reset',
            enabled,
            max_email,
            max_ip,
            client_ip,
            normalized_email,
            bind_ident_to_ip=False,
        ):
            messages.error(
                request,
                "Too many password reset requests. Please wait a few minutes before trying again."
            )
            form = self.get_form_class()()
            return render(request, self.template_name, self.get_context_data(form=form), status=429)

        _record_rate_limit_hit(
            'pw_reset',
            enabled,
            window_seconds,
            client_ip,
            normalized_email,
            bind_ident_to_ip=False,
        )
        return super().post(request, *args, **kwargs)


@never_cache
def user_register(request):
    """Register a new public donor account; never trust role/camp in POST data."""
    if request.user.is_authenticated:
        return _redirect_for_authenticated_user(request.user)

    if request.method == 'POST':
        form = UserRegisterForm(request.POST)
        if form.is_valid():
            user = form.save()

            # Defense-in-depth: ensure public signup always results in DONOR with no camp assignment.
            profile, _ = UserProfile.objects.get_or_create(
                user=user,
                defaults={'role': UserProfile.ROLE_DONOR},
            )
            if profile.role != UserProfile.ROLE_DONOR or profile.camp is not None:
                profile.role = UserProfile.ROLE_DONOR
                profile.camp = None
                profile.save(update_fields=['role', 'camp'])

            request.session.pop('recent_donation_codes', None)
            login(request, user)
            messages.success(request, f"Welcome to DonationTrace, {user.username}!")
            return redirect('donations:dashboard')
    else:
        form = UserRegisterForm()

    return render(request, 'register.html', {'form': form})


LOGIN_RATE_LIMIT_ERROR_MESSAGE = (
    "Too many failed login attempts. Please wait a few minutes before trying again."
)


@never_cache
def user_login(request):
    """Login existing user with next-URL validation, rate limiting, and role-based landing."""
    if request.user.is_authenticated:
        return _redirect_for_authenticated_user(request.user)

    next_url = _get_safe_next_url(request)

    if request.method == 'POST':
        client_ip = _get_client_ip(request)
        normalized_username = _normalize_identifier(request.POST.get('username'))

        if _is_login_rate_limited(client_ip, normalized_username):
            messages.error(request, LOGIN_RATE_LIMIT_ERROR_MESSAGE)
            form = AuthenticationForm(request)
            return render(
                request,
                'login.html',
                {'form': form, 'next': next_url or ''},
                status=429,
            )

        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            _clear_failed_logins(client_ip, normalized_username)
            request.session.pop('recent_donation_codes', None)
            login(request, user)
            messages.success(request, f"Logged in successfully as {user.username}.")
            if next_url:
                return redirect(next_url)
            return _redirect_for_authenticated_user(user)
        else:
            _record_failed_login(client_ip, normalized_username)
            messages.error(request, "Invalid username or password.")
    else:
        form = AuthenticationForm()

    return render(request, 'login.html', {'form': form, 'next': next_url or ''})


@never_cache
def admin_login(request, extra_context=None):
    """Protect Django Admin's login view with IP and normalized-username rate limiting."""
    if request.method != 'POST':
        return admin.site.login(request, extra_context=extra_context)

    client_ip = _get_client_ip(request)
    normalized_username = _normalize_identifier(request.POST.get('username'))

    if _is_login_rate_limited(client_ip, normalized_username):
        form = AdminAuthenticationForm(request)
        form.cleaned_data = {}
        form.add_error(None, LOGIN_RATE_LIMIT_ERROR_MESSAGE)
        next_url = _get_safe_next_url(request) or reverse(
            'admin:index', current_app=admin.site.name
        )
        context = {
            **admin.site.each_context(request),
            'title': 'Log in',
            'subtitle': None,
            'app_path': request.get_full_path(),
            'username': request.user.get_username(),
            'next': next_url,
            'form': form,
        }
        if extra_context:
            context.update(extra_context)
        request.current_app = admin.site.name
        return render(
            request,
            admin.site.login_template or 'admin/login.html',
            context,
            status=429,
        )

    response = admin.site.login(request, extra_context=extra_context)
    if response.status_code == 302 and request.user.is_authenticated:
        _clear_failed_logins(client_ip, normalized_username)
        request.session.pop('recent_donation_codes', None)
    else:
        _record_failed_login(client_ip, normalized_username)
    return response


@require_POST
def user_logout(request):
    """Logout current user via CSRF-protected POST only."""
    logout(request)
    messages.info(request, "You have been logged out.")
    return redirect('donations:home')
