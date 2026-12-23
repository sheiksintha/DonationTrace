from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from .forms import StrictImageField, StrictVideoField
from .models import (
    ReliefCamp, Requirement, Donation, TrackingEvent, UserProfile,
    DonationPaymentSettings, PaymentProof, DeliveryProof,
    TRANSACTION_ID_VALIDATOR, normalize_transaction_id,
)


def _is_active_superuser(request):
    return bool(request.user and request.user.is_active and request.user.is_superuser)


class NoBulkDeleteAdminMixin:
    """Remove bulk delete actions from sensitive administrative models."""

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions


class SuperuserOnlyAdminMixin:
    """Restrict all Django Admin access on a ModelAdmin strictly to active superusers."""

    def has_module_permission(self, request):
        return _is_active_superuser(request)

    def has_view_permission(self, request, obj=None):
        return _is_active_superuser(request)

    def has_add_permission(self, request):
        return _is_active_superuser(request)

    def has_change_permission(self, request, obj=None):
        return _is_active_superuser(request)

    def has_delete_permission(self, request, obj=None):
        return _is_active_superuser(request)


class RestrictedUserAdmin(SuperuserOnlyAdminMixin, UserAdmin):
    """Prevent non-superusers from viewing, elevating, or resetting users via Django Admin."""

    def user_change_password(self, request, id, form_url=""):
        if not _is_active_superuser(request):
            raise PermissionDenied
        return super().user_change_password(request, id, form_url=form_url)

    def get_readonly_fields(self, request, obj=None):
        if not _is_active_superuser(request):
            return tuple(f.name for f in User._meta.fields)
        return super().get_readonly_fields(request, obj)


class RestrictedGroupAdmin(SuperuserOnlyAdminMixin, GroupAdmin):
    """Prevent non-superusers from altering permission groups in Django Admin."""


if admin.site.is_registered(User):
    admin.site.unregister(User)
if admin.site.is_registered(Group):
    admin.site.unregister(Group)

admin.site.register(User, RestrictedUserAdmin)
admin.site.register(Group, RestrictedGroupAdmin)


class DonationPaymentSettingsAdminForm(forms.ModelForm):
    class Meta:
        model = DonationPaymentSettings
        fields = '__all__'
        field_classes = {
            'qr_code_image': StrictImageField,
        }


class DonationAdminForm(forms.ModelForm):
    class Meta:
        model = Donation
        fields = '__all__'

    def clean(self):
        cleaned_data = super().clean()
        new_status = cleaned_data.get('status') or getattr(self.instance, 'status', None)
        new_camp = (
            cleaned_data.get('relief_camp')
            if 'relief_camp' in self.fields
            else getattr(self.instance, 'relief_camp', None)
        )
        new_req = (
            cleaned_data.get('requirement')
            if 'requirement' in self.fields
            else getattr(self.instance, 'requirement', None)
        )
        donation_type = (
            cleaned_data.get('donation_type')
            if 'donation_type' in self.fields
            else getattr(self.instance, 'donation_type', None)
        )
        amount = (
            cleaned_data.get('amount')
            if 'amount' in self.fields
            else getattr(self.instance, 'amount', None)
        )
        quantity = (
            cleaned_data.get('quantity')
            if 'quantity' in self.fields
            else getattr(self.instance, 'quantity', None)
        )
        item_name = (
            cleaned_data.get('item_name')
            if 'item_name' in self.fields
            else getattr(self.instance, 'item_name', '')
        )

        if donation_type == Donation.TYPE_MONEY:
            if amount is None or amount <= 0:
                raise forms.ValidationError("Monetary donation amount must be greater than zero.")
        elif donation_type == Donation.TYPE_MATERIAL:
            if quantity is None or quantity <= 0:
                raise forms.ValidationError("Material donation quantity must be greater than zero.")
            if not (item_name or '').strip():
                raise forms.ValidationError("Relief item name is required for material donations.")

        if self.instance.pk:
            persisted = Donation.objects.select_related('requirement__camp', 'relief_camp').get(pk=self.instance.pk)
            if persisted.is_financially_locked:
                for fname in Donation.FROZEN_FINANCIAL_FIELDS:
                    if fname in self.changed_data:
                        raise forms.ValidationError(
                            f"Field '{fname}' cannot be modified after verification."
                        )
            if (
                ('status' in self.changed_data or 'relief_camp' in self.changed_data or 'requirement' in self.changed_data)
                and new_camp and new_req and new_req.camp_id != new_camp.id
            ):
                raise forms.ValidationError(
                    f"Requirement '{new_req.item_name}' belongs to '{new_req.camp.name}', not '{new_camp.name}'."
                )
            if 'status' in self.changed_data:
                persisted.validate_transition(new_status, relief_camp=new_camp, requirement=new_req)
                if new_status == Donation.STATUS_RECEIVED and persisted.status != Donation.STATUS_RECEIVED:
                    matched_req = persisted.resolve_matching_requirement(
                        requirement=new_req,
                        relief_camp=new_camp,
                    )
                    if (
                        matched_req is not None
                        and new_camp is not None
                        and matched_req.camp_id == new_camp.pk
                        and donation_type == Donation.TYPE_MATERIAL
                        and quantity
                    ):
                        if matched_req.received_quantity + quantity > matched_req.required_quantity:
                            raise forms.ValidationError(
                                f"Cannot mark donation as Received: received quantity would exceed target "
                                f"({matched_req.required_quantity} {matched_req.unit}) for '{matched_req.item_name}'."
                            )
        else:
            if new_status in Donation.CAMP_REQUIRED_STATUSES and not new_camp:
                raise forms.ValidationError(
                    "A Relief Camp is required for Allocated, Dispatched, Received, or Delivered donations."
                )
            if donation_type == Donation.TYPE_MONEY and new_status in Donation.ADVANCING_STATUSES:
                raise forms.ValidationError(
                    "Cannot create a monetary donation directly in an advanced status without a verified payment proof."
                )
            if donation_type == Donation.TYPE_MATERIAL and new_status in (Donation.STATUS_RECEIVED, Donation.STATUS_DELIVERED):
                raise forms.ValidationError(
                    "Cannot create a donation directly in Received or Delivered status without completing workflow transitions."
                )
            if new_camp and new_req and new_req.camp_id != new_camp.id:
                raise forms.ValidationError(
                    f"Requirement '{new_req.item_name}' belongs to '{new_req.camp.name}', not '{new_camp.name}'."
                )
        return cleaned_data


class PaymentProofAdminForm(forms.ModelForm):
    class Meta:
        model = PaymentProof
        fields = '__all__'
        field_classes = {
            'image': StrictImageField,
        }

    def clean(self):
        cleaned_data = super().clean()
        donation = (
            cleaned_data.get('donation')
            if 'donation' in self.fields
            else getattr(self.instance, 'donation', None)
        )
        target_status = (
            cleaned_data.get('verification_status')
            if 'verification_status' in self.fields
            else getattr(self.instance, 'verification_status', None)
        )
        if 'transaction_id' in self.fields:
            txn_id = normalize_transaction_id(cleaned_data.get('transaction_id'))
            cleaned_data['transaction_id'] = txn_id
        else:
            txn_id = normalize_transaction_id(getattr(self.instance, 'transaction_id', ''))

        detected_amount = (
            cleaned_data.get('detected_amount')
            if 'detected_amount' in self.fields
            else getattr(self.instance, 'detected_amount', None)
        )
        discrepancy_note = (
            cleaned_data.get('rejection_reason')
            if 'rejection_reason' in self.fields
            else getattr(self.instance, 'rejection_reason', '')
        )

        if 'transaction_id' in self.fields:
            if not txn_id:
                raise forms.ValidationError({'transaction_id': "Transaction ID is required."})
            TRANSACTION_ID_VALIDATOR(txn_id)

        if self.instance.pk:
            persisted = PaymentProof.objects.select_related('donation').get(pk=self.instance.pk)
            if persisted.verification_status in ('VERIFIED', 'REJECTED'):
                for fname in ('donation', 'transaction_id', 'detected_amount'):
                    if fname in self.changed_data:
                        raise forms.ValidationError(
                            f"Verified or rejected payment proof field '{fname}' cannot be modified."
                        )
            if 'verification_status' in self.changed_data:
                persisted.transaction_id = txn_id
                persisted.detected_amount = detected_amount
                persisted.validate_review_transition(target_status, discrepancy_note=discrepancy_note)
        elif donation is not None:
            if donation.donation_type != Donation.TYPE_MONEY:
                raise forms.ValidationError("Payment proofs can only be attached to monetary donations.")
            if target_status == 'VERIFIED':
                if donation.status not in (
                    Donation.STATUS_CREATED, Donation.STATUS_COLLECTED, Donation.STATUS_VERIFIED
                ):
                    raise forms.ValidationError(
                        f"Cannot attach a VERIFIED payment proof directly to a donation in '{donation.get_status_display()}' status."
                    )
                if txn_id and PaymentProof.objects.filter(
                    transaction_id__iexact=txn_id,
                    verification_status='VERIFIED',
                ).exists():
                    raise forms.ValidationError(
                        f"Transaction ID '{txn_id}' has already been verified on another donation."
                    )
                if (
                    detected_amount is not None
                    and donation.amount is not None
                    and detected_amount != donation.amount
                    and not (discrepancy_note or '').strip()
                ):
                    raise forms.ValidationError(
                        "Detected payment amount does not match donation amount; document discrepancy note before verifying."
                    )
        return cleaned_data


class DeliveryProofAdminForm(forms.ModelForm):
    class Meta:
        model = DeliveryProof
        fields = '__all__'
        field_classes = {
            'image': StrictImageField,
            'video': StrictVideoField,
        }

    def clean(self):
        cleaned_data = super().clean()
        image = cleaned_data.get('image')
        video = cleaned_data.get('video')
        donation = cleaned_data.get('donation') or getattr(self.instance, 'donation', None)
        target_status = cleaned_data.get('verification_status')

        if not image and not video and not self.errors:
            raise forms.ValidationError("Delivery proof requires at least a photo or video.")

        if self.instance.pk and 'verification_status' in self.changed_data:
            persisted = DeliveryProof.objects.get(pk=self.instance.pk)
            persisted.validate_verification_transition(target_status)
        elif not self.instance.pk and donation is not None:
            allowed_delivery_statuses = {
                Donation.STATUS_DISPATCHED,
                Donation.STATUS_RECEIVED,
                Donation.STATUS_DELIVERED,
            }
            if donation.status not in allowed_delivery_statuses:
                raise forms.ValidationError(
                    f"Cannot attach a delivery proof while donation is in '{donation.get_status_display()}' status."
                )
            if not donation.relief_camp_id:
                raise forms.ValidationError("Cannot add a delivery proof to a donation without an assigned relief camp.")
            if donation.donation_type == Donation.TYPE_MONEY:
                proof = PaymentProof.objects.filter(donation_id=donation.pk).first()
                if proof is None or proof.verification_status != 'VERIFIED':
                    raise forms.ValidationError(
                        "Cannot attach a delivery proof to a monetary donation without a verified payment proof."
                    )
        return cleaned_data


@admin.register(DonationPaymentSettings)
class DonationPaymentSettingsAdmin(SuperuserOnlyAdminMixin, admin.ModelAdmin):
    form = DonationPaymentSettingsAdminForm
    list_display = ('upi_id', 'is_active', 'updated_at')
    list_filter = ('is_active',)
    search_fields = ('upi_id', 'instructions')
    fieldsets = (
        ("UPI Configuration", {
            'fields': ('upi_id', 'qr_code_image', 'instructions', 'is_active')
        }),
    )


@admin.register(UserProfile)
class UserProfileAdmin(SuperuserOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('user', 'role', 'camp', 'phone')
    list_filter = ('role', 'camp')
    search_fields = ('user__username', 'user__email', 'phone')

    def get_readonly_fields(self, request, obj=None):
        if not _is_active_superuser(request):
            return ('user', 'role', 'camp')
        return super().get_readonly_fields(request, obj)


class RequirementInline(admin.TabularInline):
    model = Requirement
    extra = 1


@admin.register(ReliefCamp)
class ReliefCampAdmin(NoBulkDeleteAdminMixin, admin.ModelAdmin):
    list_display = ('name', 'location', 'contact', 'created_at')
    search_fields = ('name', 'location', 'contact')
    inlines = [RequirementInline]

    def has_delete_permission(self, request, obj=None):
        if not _is_active_superuser(request) or obj is None:
            return False
        if obj.donations.exists() or obj.requirements.exists():
            return False
        return super().has_delete_permission(request, obj)


@admin.register(Requirement)
class RequirementAdmin(NoBulkDeleteAdminMixin, admin.ModelAdmin):
    list_display = ('item_name', 'camp', 'required_quantity', 'received_quantity', 'unit', 'priority', 'is_fulfilled')
    list_filter = ('priority', 'camp', 'created_at')
    search_fields = ('item_name', 'camp__name')

    def has_delete_permission(self, request, obj=None):
        if not _is_active_superuser(request) or obj is None:
            return False
        if obj.donations.exists():
            return False
        return super().has_delete_permission(request, obj)


class TrackingEventInline(admin.TabularInline):
    model = TrackingEvent
    extra = 0
    max_num = 0
    can_delete = False
    readonly_fields = ('status', 'location', 'updated_by', 'updated_by_name', 'remarks', 'timestamp')

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class PaymentProofInline(admin.StackedInline):
    model = PaymentProof
    form = PaymentProofAdminForm
    extra = 0
    can_delete = False
    readonly_fields = ('uploaded_at',)

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        proof = None
        if obj is not None and obj.pk:
            proof = PaymentProof.objects.filter(donation_id=obj.pk).first()
        if proof is not None and proof.verification_status in ('VERIFIED', 'REJECTED'):
            for field_name in (
                'donation', 'image', 'transaction_id', 'detected_amount',
                'detected_status', 'detected_datetime', 'is_user_provided_id',
                'reviewed_by', 'reviewed_at',
            ):
                if field_name not in readonly:
                    readonly.append(field_name)
        return tuple(readonly)

    def has_delete_permission(self, request, obj=None):
        return False


class DeliveryProofInline(admin.StackedInline):
    model = DeliveryProof
    form = DeliveryProofAdminForm
    extra = 0
    can_delete = False
    readonly_fields = ('uploaded_at',)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Donation)
class DonationAdmin(NoBulkDeleteAdminMixin, admin.ModelAdmin):
    form = DonationAdminForm
    list_display = ('donation_code', 'donation_type', 'item_name', 'amount', 'quantity', 'unit', 'state', 'city', 'status', 'relief_camp', 'created_at')
    list_filter = ('donation_type', 'status', 'state', 'relief_camp', 'created_at')
    search_fields = ('donation_code', 'item_name', 'campaign', 'donor_name', 'city', 'state')
    readonly_fields = ('donation_code', 'created_at', 'updated_at')
    inlines = [PaymentProofInline, DeliveryProofInline, TrackingEventInline]

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.is_financially_locked:
            for field_name in Donation.FROZEN_FINANCIAL_FIELDS:
                if field_name not in readonly:
                    readonly.append(field_name)
        return tuple(readonly)

    def has_delete_permission(self, request, obj=None):
        if not _is_active_superuser(request) or obj is None:
            return False
        if (
            obj.is_financially_locked
            or PaymentProof.objects.filter(donation_id=obj.pk).exists()
            or DeliveryProof.objects.filter(donation_id=obj.pk).exists()
            or TrackingEvent.objects.filter(donation_id=obj.pk).exists()
        ):
            return False
        return super().has_delete_permission(request, obj)

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        if not change:
            if not obj.donation_code:
                obj.donation_code = Donation.generate_next_code()
            super().save_model(request, obj, form, change)
            return

        persisted = Donation.objects.select_for_update().select_related(
            'requirement__camp', 'relief_camp'
        ).get(pk=obj.pk)
        if 'status' in form.changed_data:
            persisted.validate_transition(
                obj.status,
                relief_camp=obj.relief_camp,
                requirement=obj.requirement,
            )

        transitioning_to_received = (
            persisted.status != Donation.STATUS_RECEIVED
            and obj.status == Donation.STATUS_RECEIVED
        )
        if transitioning_to_received:
            matched_req = persisted.resolve_matching_requirement(
                for_update=True,
                requirement=obj.requirement,
                relief_camp=obj.relief_camp,
            )
            if (
                matched_req is not None
                and obj.relief_camp_id is not None
                and matched_req.camp_id == obj.relief_camp_id
                and obj.donation_type == Donation.TYPE_MATERIAL
                and obj.quantity
            ):
                updated = Requirement.objects.filter(
                    pk=matched_req.pk,
                    camp_id=obj.relief_camp_id,
                    received_quantity__lte=F('required_quantity') - obj.quantity,
                ).update(
                    received_quantity=F('received_quantity') + obj.quantity,
                    updated_at=timezone.now(),
                )
                if not updated:
                    transaction.set_rollback(True)
                    raise ValidationError(
                        f"Cannot mark donation as Received: received quantity would exceed target for '{matched_req.item_name}'."
                    )

        super().save_model(request, obj, form, change)
        if form.changed_data:
            TrackingEvent.objects.create(
                donation=obj,
                status=obj.status,
                location="Django Admin",
                updated_by=request.user,
                updated_by_name=request.user.get_full_name() or request.user.username,
                remarks=f"Authorized Admin update: modified {', '.join(form.changed_data)}.",
            )

    def save_formset(self, request, form, formset, change):
        instances = formset.save(commit=False)
        for obj in instances:
            if isinstance(obj, PaymentProof):
                if obj.verification_status in ('VERIFIED', 'REJECTED'):
                    if not obj.reviewed_by_id:
                        obj.reviewed_by = request.user
                    if obj.reviewed_at is None:
                        obj.reviewed_at = timezone.now()
                obj.save()
                _sync_verified_payment_proof(request, obj)
            else:
                obj.save()
        for deleted_obj in formset.deleted_objects:
            deleted_obj.delete()
        formset.save_m2m()


def _sync_verified_payment_proof(request, proof, changed_fields=None):
    """Ensure verified PaymentProof advances CREATED/COLLECTED donations consistently and logs audit."""
    donation = Donation.objects.select_for_update().get(pk=proof.donation_id)
    if proof.verification_status == 'VERIFIED' and donation.status in (
        Donation.STATUS_CREATED, Donation.STATUS_COLLECTED
    ):
        donation.validate_transition(Donation.STATUS_VERIFIED, payment_proof=proof)
        donation.status = Donation.STATUS_VERIFIED
        donation.save(update_fields=['status', 'updated_at'])
        TrackingEvent.objects.create(
            donation=donation,
            status=Donation.STATUS_VERIFIED,
            location="Django Admin",
            updated_by=request.user,
            updated_by_name=request.user.get_full_name() or request.user.username,
            remarks=f"Payment proof transaction ID {proof.transaction_id} verified via Admin.",
        )
    elif changed_fields:
        TrackingEvent.objects.create(
            donation=donation,
            status=donation.status,
            location="Django Admin",
            updated_by=request.user,
            updated_by_name=request.user.get_full_name() or request.user.username,
            remarks=f"Authorized Admin PaymentProof update ({', '.join(changed_fields)}).",
        )


@admin.register(PaymentProof)
class PaymentProofAdmin(NoBulkDeleteAdminMixin, admin.ModelAdmin):
    form = PaymentProofAdminForm
    list_display = ('donation', 'transaction_id', 'detected_amount', 'verification_status', 'ocr_confidence', 'uploaded_at')
    list_filter = ('verification_status', 'uploaded_at')
    search_fields = ('transaction_id', 'donation__donation_code', 'donation__donor_name')
    readonly_fields = ('uploaded_at', 'ocr_text')

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.verification_status in ('VERIFIED', 'REJECTED'):
            for field_name in (
                'donation', 'image', 'transaction_id', 'detected_amount',
                'detected_status', 'detected_datetime', 'is_user_provided_id',
                'reviewed_by', 'reviewed_at',
            ):
                if field_name not in readonly:
                    readonly.append(field_name)
        return tuple(readonly)

    def has_delete_permission(self, request, obj=None):
        if not _is_active_superuser(request) or obj is None:
            return False
        if obj.verification_status in ('VERIFIED', 'REJECTED') or obj.donation.is_financially_locked:
            return False
        return super().has_delete_permission(request, obj)

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        if obj.verification_status in ('VERIFIED', 'REJECTED'):
            if not obj.reviewed_by_id:
                obj.reviewed_by = request.user
            if obj.reviewed_at is None:
                obj.reviewed_at = timezone.now()
        super().save_model(request, obj, form, change)
        _sync_verified_payment_proof(
            request,
            obj,
            changed_fields=form.changed_data if change else None,
        )


@admin.register(DeliveryProof)
class DeliveryProofAdmin(NoBulkDeleteAdminMixin, admin.ModelAdmin):
    form = DeliveryProofAdminForm
    list_display = ('donation', 'uploaded_by', 'verification_status', 'is_public', 'uploaded_at')
    list_filter = ('verification_status', 'is_public', 'uploaded_at')
    search_fields = ('donation__donation_code', 'caption', 'uploaded_by__username')
    readonly_fields = ('uploaded_at',)

    def has_delete_permission(self, request, obj=None):
        if not _is_active_superuser(request) or obj is None:
            return False
        if obj.verification_status in ('VERIFIED', 'REJECTED') or obj.donation.is_financially_locked:
            return False
        return super().has_delete_permission(request, obj)


@admin.register(TrackingEvent)
class TrackingEventAdmin(admin.ModelAdmin):
    list_display = ('donation', 'status', 'location', 'updated_by', 'timestamp')
    list_filter = ('status', 'timestamp')
    search_fields = ('donation__donation_code', 'location', 'remarks')
    readonly_fields = ('donation', 'status', 'location', 'updated_by', 'updated_by_name', 'remarks', 'timestamp')
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
