import os
from decimal import Decimal
from io import BytesIO
from django.db import IntegrityError, models, transaction
from django.db.models import F, Q, Sum
from django.db.models.functions import Lower
from django.contrib.auth.models import User
from django.utils import timezone
from django.urls import reverse
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db.models.signals import post_save
from django.dispatch import receiver
import qrcode


PHONE_VALIDATOR = RegexValidator(
    regex=r'^[0-9+\-\s()]{7,20}$',
    message="Enter a valid phone number (7-20 characters: digits, spaces, +, -, parentheses)."
)
UPI_ID_VALIDATOR = RegexValidator(
    regex=r'^[A-Za-z0-9.\-_]{2,64}@[A-Za-z0-9.\-]{2,64}$',
    message="Enter a valid UPI ID (e.g. handle@bank)."
)
TRANSACTION_ID_REGEX = r'^[A-Z0-9_\-\.]{6,35}$'
TRANSACTION_ID_VALIDATOR = RegexValidator(
    regex=TRANSACTION_ID_REGEX,
    message="Transaction ID must be 6-35 characters containing letters, digits, '.', '-', or '_'.",
)

_UNSET = object()


def normalize_transaction_id(value):
    """Normalize payment transaction/UTR identifiers cleanly via strip + uppercase."""
    return (value or '').strip().upper()


INDIAN_STATES = [
    ('Andhra Pradesh', 'Andhra Pradesh'),
    ('Arunachal Pradesh', 'Arunachal Pradesh'),
    ('Assam', 'Assam'),
    ('Bihar', 'Bihar'),
    ('Chhattisgarh', 'Chhattisgarh'),
    ('Goa', 'Goa'),
    ('Gujarat', 'Gujarat'),
    ('Haryana', 'Haryana'),
    ('Himachal Pradesh', 'Himachal Pradesh'),
    ('Jharkhand', 'Jharkhand'),
    ('Karnataka', 'Karnataka'),
    ('Kerala', 'Kerala'),
    ('Madhya Pradesh', 'Madhya Pradesh'),
    ('Maharashtra', 'Maharashtra'),
    ('Manipur', 'Manipur'),
    ('Meghalaya', 'Meghalaya'),
    ('Mizoram', 'Mizoram'),
    ('Nagaland', 'Nagaland'),
    ('Odisha', 'Odisha'),
    ('Punjab', 'Punjab'),
    ('Rajasthan', 'Rajasthan'),
    ('Sikkim', 'Sikkim'),
    ('Tamil Nadu', 'Tamil Nadu'),
    ('Telangana', 'Telangana'),
    ('Tripura', 'Tripura'),
    ('Uttar Pradesh', 'Uttar Pradesh'),
    ('Uttarakhand', 'Uttarakhand'),
    ('West Bengal', 'West Bengal'),
    ('Andaman and Nicobar Islands', 'Andaman and Nicobar Islands'),
    ('Chandigarh', 'Chandigarh'),
    ('Dadra and Nagar Haveli and Daman and Diu', 'Dadra and Nagar Haveli and Daman and Diu'),
    ('Delhi', 'Delhi'),
    ('Jammu and Kashmir', 'Jammu and Kashmir'),
    ('Ladakh', 'Ladakh'),
    ('Lakshadweep', 'Lakshadweep'),
    ('Puducherry', 'Puducherry'),
]


class UserProfile(models.Model):
    ROLE_DONOR = 'DONOR'
    ROLE_COORDINATOR = 'COORDINATOR'
    ROLE_CAMP_MANAGER = 'CAMP_MANAGER'

    ROLE_CHOICES = [
        (ROLE_DONOR, 'Donor'),
        (ROLE_COORDINATOR, 'Relief Coordinator'),
        (ROLE_CAMP_MANAGER, 'Camp Manager'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=ROLE_DONOR)
    phone = models.CharField(max_length=20, blank=True, validators=[PHONE_VALIDATOR])
    camp = models.ForeignKey(
        'ReliefCamp',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='managers',
        help_text="Assigned relief camp for Camp Managers"
    )

    def __str__(self):
        return f"{self.user.username} ({self.get_role_display()})"

    @property
    def is_coordinator(self):
        return self.user.is_superuser or self.role == self.ROLE_COORDINATOR

    @property
    def is_camp_manager(self):
        return self.user.is_superuser or self.role == self.ROLE_CAMP_MANAGER


@receiver(post_save, sender=User)
def create_or_update_user_profile(sender, instance, created, **kwargs):
    if created or not hasattr(instance, 'profile'):
        role = UserProfile.ROLE_COORDINATOR if instance.is_superuser else UserProfile.ROLE_DONOR
        UserProfile.objects.get_or_create(user=instance, defaults={'role': role})


class ReliefCamp(models.Model):
    name = models.CharField(max_length=200)
    location = models.CharField(max_length=255)
    contact = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f"{self.name} - {self.location}"

    @property
    def active_requirements_count(self):
        return self.requirements.filter(received_quantity__lt=models.F('required_quantity')).count()


class Requirement(models.Model):
    PRIORITY_CHOICES = [
        ('URGENT', 'Urgent'),
        ('HIGH', 'High'),
        ('MEDIUM', 'Medium'),
        ('LOW', 'Low'),
    ]

    camp = models.ForeignKey(ReliefCamp, on_delete=models.PROTECT, related_name='requirements')
    item_name = models.CharField(max_length=150)
    required_quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    received_quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        validators=[MinValueValidator(Decimal('0.00'))],
    )
    unit = models.CharField(max_length=50, default='kg')
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default='MEDIUM')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-priority', 'item_name']
        constraints = [
            models.CheckConstraint(
                condition=Q(required_quantity__gt=Decimal('0.00')),
                name='req_required_qty_gt_0',
            ),
            models.CheckConstraint(
                condition=Q(received_quantity__gte=Decimal('0.00')),
                name='req_received_qty_gte_0',
            ),
            models.CheckConstraint(
                condition=Q(received_quantity__lte=F('required_quantity')),
                name='req_received_lte_required',
            ),
            models.UniqueConstraint(
                Lower('item_name'),
                'camp',
                name='unique_camp_requirement_item_ci',
            ),
        ]

    def __str__(self):
        return f"{self.item_name} for {self.camp.name} ({self.remaining_quantity} {self.unit} needed)"

    def clean(self):
        if self.required_quantity is not None and self.required_quantity <= Decimal('0.00'):
            raise ValidationError({'required_quantity': "Required quantity must be greater than zero."})
        if self.received_quantity is not None and self.received_quantity < Decimal('0.00'):
            raise ValidationError({'received_quantity': "Received quantity cannot be negative."})
        if (
            self.required_quantity is not None
            and self.received_quantity is not None
            and self.received_quantity > self.required_quantity
        ):
            raise ValidationError({'received_quantity': "Received quantity cannot exceed required quantity."})
        if self.camp_id and self.item_name:
            dup = Requirement.objects.filter(
                camp_id=self.camp_id,
                item_name__iexact=self.item_name.strip(),
            ).exclude(pk=self.pk).exists()
            if dup:
                raise ValidationError(
                    {'item_name': f"A requirement for '{self.item_name.strip()}' already exists for this camp."}
                )

    def delete(self, *args, **kwargs):
        if self.donations.exists():
            raise ValidationError("Cannot delete a requirement referenced by historical donations.")
        return super().delete(*args, **kwargs)

    @property
    def remaining_quantity(self):
        remaining = self.required_quantity - self.received_quantity
        return max(Decimal('0.00'), remaining)

    def get_pending_pledged_quantity(self, exclude_donation_id=None):
        pending_statuses = [
            Donation.STATUS_CREATED,
            Donation.STATUS_COLLECTED,
            Donation.STATUS_VERIFIED,
            Donation.STATUS_ALLOCATED,
            Donation.STATUS_DISPATCHED,
        ]
        match_filter = Q(requirement_id=self.pk)
        item_norm = (self.item_name or '').strip()
        if self.camp_id and item_norm:
            match_filter |= Q(
                requirement__isnull=True,
                relief_camp_id=self.camp_id,
                item_name__iexact=item_norm,
            )
        qs = Donation.objects.filter(
            match_filter,
            donation_type=Donation.TYPE_MATERIAL,
            status__in=pending_statuses,
            quantity__isnull=False,
        )
        if exclude_donation_id is not None:
            qs = qs.exclude(pk=exclude_donation_id)
        return qs.aggregate(total=Sum('quantity'))['total'] or Decimal('0.00')

    @property
    def pending_pledged_quantity(self):
        return self.get_pending_pledged_quantity()

    def get_available_remaining_quantity(self, exclude_donation_id=None):
        available = (
            self.required_quantity
            - self.received_quantity
            - self.get_pending_pledged_quantity(exclude_donation_id=exclude_donation_id)
        )
        return max(Decimal('0.00'), available)

    @property
    def available_remaining_quantity(self):
        return self.get_available_remaining_quantity()

    @property
    def is_fulfilled(self):
        return self.received_quantity >= self.required_quantity

    @property
    def progress_percentage(self):
        if self.required_quantity <= 0:
            return 100
        pct = (self.received_quantity / self.required_quantity) * 100
        return max(0, min(100, int(round(pct))))


class Donation(models.Model):
    TYPE_MONEY = 'MONEY'
    TYPE_MATERIAL = 'MATERIAL'
    DONATION_TYPES = [
        (TYPE_MONEY, 'Money'),
        (TYPE_MATERIAL, 'Material'),
    ]

    STATUS_CREATED = 'CREATED'
    STATUS_COLLECTED = 'COLLECTED'
    STATUS_VERIFIED = 'VERIFIED'
    STATUS_ALLOCATED = 'ALLOCATED'
    STATUS_DISPATCHED = 'DISPATCHED'
    STATUS_RECEIVED = 'RECEIVED'
    STATUS_DELIVERED = 'DELIVERED'

    STATUS_CHOICES = [
        (STATUS_CREATED, 'Created'),
        (STATUS_COLLECTED, 'Collected'),
        (STATUS_VERIFIED, 'Verified'),
        (STATUS_ALLOCATED, 'Allocated'),
        (STATUS_DISPATCHED, 'Dispatched'),
        (STATUS_RECEIVED, 'Received'),
        (STATUS_DELIVERED, 'Delivered'),
    ]

    STATUS_ORDER = [
        STATUS_CREATED,
        STATUS_COLLECTED,
        STATUS_VERIFIED,
        STATUS_ALLOCATED,
        STATUS_DISPATCHED,
        STATUS_RECEIVED,
        STATUS_DELIVERED,
    ]

    ALLOWED_STATUS_TRANSITIONS = {
        STATUS_CREATED: {STATUS_COLLECTED, STATUS_VERIFIED},
        STATUS_COLLECTED: {STATUS_VERIFIED},
        STATUS_VERIFIED: {STATUS_ALLOCATED},
        STATUS_ALLOCATED: {STATUS_DISPATCHED},
        STATUS_DISPATCHED: {STATUS_RECEIVED},
        STATUS_RECEIVED: {STATUS_DELIVERED},
        STATUS_DELIVERED: set(),
    }

    ADVANCING_STATUSES = {
        STATUS_VERIFIED,
        STATUS_ALLOCATED,
        STATUS_DISPATCHED,
        STATUS_RECEIVED,
        STATUS_DELIVERED,
    }

    CAMP_REQUIRED_STATUSES = {
        STATUS_ALLOCATED,
        STATUS_DISPATCHED,
        STATUS_RECEIVED,
        STATUS_DELIVERED,
    }

    FINANCIALLY_LOCKED_STATUSES = {
        STATUS_VERIFIED,
        STATUS_ALLOCATED,
        STATUS_DISPATCHED,
        STATUS_RECEIVED,
        STATUS_DELIVERED,
    }

    FROZEN_FINANCIAL_FIELDS = (
        'donor',
        'donor_name',
        'donor_email',
        'donor_phone',
        'donation_type',
        'amount',
        'quantity',
        'unit',
        'item_name',
        'payment_method',
    )

    donation_code = models.CharField(max_length=32, unique=True, db_index=True)
    donor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='donations')
    donor_name = models.CharField(max_length=150, blank=True)
    donor_email = models.EmailField(blank=True)
    donor_phone = models.CharField(max_length=30, blank=True, validators=[PHONE_VALIDATOR])

    donation_type = models.CharField(max_length=20, choices=DONATION_TYPES, db_index=True)
    item_name = models.CharField(max_length=150, blank=True)
    quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    unit = models.CharField(max_length=50, blank=True)
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    campaign = models.CharField(max_length=200, default='Disaster Relief Fund')

    collection_location = models.CharField(max_length=255, blank=True)
    country = models.CharField(max_length=100, default='India')
    state = models.CharField(max_length=100, choices=INDIAN_STATES, default='Tamil Nadu', db_index=True)
    city = models.CharField(max_length=100, default='Chennai')
    relief_camp = models.ForeignKey(ReliefCamp, on_delete=models.PROTECT, null=True, blank=True, related_name='donations')
    requirement = models.ForeignKey(Requirement, on_delete=models.PROTECT, null=True, blank=True, related_name='donations')

    payment_method = models.CharField(max_length=50, blank=True)  # UPI, Card, Net Banking (Demo)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=STATUS_CREATED, db_index=True)
    remarks = models.TextField(blank=True)
    qr_code = models.ImageField(upload_to='qr/', null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                condition=~Q(donation_type='MONEY') | (Q(amount__isnull=False) & Q(amount__gt=Decimal('0.00'))),
                name='donation_money_amount_gt_0',
            ),
            models.CheckConstraint(
                condition=~Q(donation_type='MATERIAL') | (Q(quantity__isnull=False) & Q(quantity__gt=Decimal('0.00'))),
                name='donation_material_qty_gt_0',
            ),
        ]
        indexes = [
            models.Index(fields=['status'], name='idx_donation_status'),
            models.Index(fields=['donation_type'], name='idx_donation_type'),
            models.Index(fields=['state'], name='idx_donation_state'),
            models.Index(fields=['-created_at'], name='idx_donation_created_at'),
        ]

    def __str__(self):
        if self.donation_type == self.TYPE_MONEY:
            detail = f"₹{self.amount}"
        else:
            detail = f"{self.quantity} {self.unit} of {self.item_name}"
        return f"{self.donation_code} - {detail} ({self.get_status_display()})"

    @classmethod
    def generate_next_code(cls):
        year = timezone.now().year
        prefix = f"DT-{year}-"
        latest = cls.objects.filter(donation_code__startswith=prefix).order_by('-donation_code').first()
        if latest and latest.donation_code:
            try:
                seq_str = latest.donation_code.split('-')[-1]
                next_num = int(seq_str) + 1
            except (ValueError, IndexError):
                next_num = cls.objects.filter(donation_code__startswith=prefix).count() + 1
        else:
            next_num = 1

        while True:
            code = f"{prefix}{next_num:04d}"
            if not cls.objects.filter(donation_code=code).exists():
                return code
            next_num += 1

    def generate_qr(self, request=None):
        if request:
            relative_url = reverse('donations:track_detail', kwargs={'donation_code': self.donation_code})
            qr_content = request.build_absolute_uri(relative_url)
        else:
            qr_content = f"/track/{self.donation_code}/"

        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=3,
        )
        qr.add_data(qr_content)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#090d16", back_color="white")

        buffer = BytesIO()
        img.save(buffer, format='PNG')
        filename = f"qr_{self.donation_code}.png"
        self.qr_code.save(filename, ContentFile(buffer.getvalue()), save=False)

    @property
    def is_delivered(self):
        return self.status == self.STATUS_DELIVERED

    @property
    def is_financially_locked(self):
        if self.status in self.FINANCIALLY_LOCKED_STATUSES:
            return True
        if self.pk and PaymentProof.objects.filter(donation_id=self.pk, verification_status='VERIFIED').exists():
            return True
        return False

    def _validate_frozen_financial_fields(self, persisted):
        if not persisted.is_financially_locked:
            return
        changed = []
        if persisted.donor_id != self.donor_id:
            changed.append('donor')
        for fname in ('donor_name', 'donor_email', 'donor_phone', 'donation_type', 'unit', 'item_name', 'payment_method'):
            if (getattr(persisted, fname) or '') != (getattr(self, fname) or ''):
                changed.append(fname)
        for num_field in ('amount', 'quantity'):
            old_val = getattr(persisted, num_field)
            new_val = getattr(self, num_field)
            old_dec = Decimal(str(old_val)) if old_val is not None else None
            new_dec = Decimal(str(new_val)) if new_val is not None else None
            if old_dec != new_dec:
                changed.append(num_field)
        if changed:
            raise ValidationError(
                f"Verified donation financial fields cannot be modified ({', '.join(changed)})."
            )

    def clean(self):
        if self.donation_type == self.TYPE_MONEY:
            if self.amount is None or Decimal(str(self.amount)) <= Decimal('0.00'):
                raise ValidationError({'amount': "Monetary donation amount must be greater than zero."})
        elif self.donation_type == self.TYPE_MATERIAL:
            if self.quantity is None or Decimal(str(self.quantity)) <= Decimal('0.00'):
                raise ValidationError({'quantity': "Material donation quantity must be greater than zero."})
            if not (self.item_name or '').strip():
                raise ValidationError({'item_name': "Relief item name is required for material donations."})

        if self.requirement_id and self.relief_camp_id and self.requirement.camp_id != self.relief_camp_id:
            raise ValidationError({
                'requirement': (
                    f"Requirement '{self.requirement.item_name}' belongs to "
                    f"'{self.requirement.camp.name}', not '{self.relief_camp.name}'."
                )
            })

        if self.pk:
            persisted = Donation.objects.filter(pk=self.pk).first()
            if persisted is not None:
                self._validate_frozen_financial_fields(persisted)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        if self.pk:
            check_fields = (
                update_fields is None
                or bool(set(update_fields) & (set(self.FROZEN_FINANCIAL_FIELDS) | {'donor_id'}))
            )
            if check_fields:
                persisted = Donation.objects.filter(pk=self.pk).first()
                if persisted is not None:
                    self._validate_frozen_financial_fields(persisted)
        return super().save(*args, **kwargs)

    def save_with_unique_code(self, max_attempts=5):
        """Persist a new donation retrying automatically on donation_code collisions."""
        for attempt in range(max_attempts):
            self.donation_code = Donation.generate_next_code()
            try:
                with transaction.atomic():
                    self.save()
                return
            except IntegrityError as exc:
                err_msg = str(exc).lower()
                if 'donation_code' not in err_msg and 'unique' not in err_msg:
                    raise
                if attempt == max_attempts - 1:
                    raise

    def delete(self, *args, **kwargs):
        if (
            self.is_financially_locked
            or PaymentProof.objects.filter(donation_id=self.pk).exists()
            or DeliveryProof.objects.filter(donation_id=self.pk).exists()
            or TrackingEvent.objects.filter(donation_id=self.pk).exists()
        ):
            raise ValidationError(
                "Historical donations with verification, proofs, or tracking events cannot be deleted."
            )
        return super().delete(*args, **kwargs)

    @property
    def display_item_or_amount(self):
        if self.donation_type == self.TYPE_MONEY:
            return f"₹{self.amount:,.2f}" if self.amount else "₹0.00"
        return f"{self.quantity} {self.unit} {self.item_name}"

    def resolve_matching_requirement(self, for_update=False, requirement=_UNSET, relief_camp=_UNSET):
        """Return explicit requirement or matching camp requirement for unlinked material pledges."""
        eff_req = self.requirement if requirement is _UNSET else requirement
        eff_camp = self.relief_camp if relief_camp is _UNSET else relief_camp
        if eff_req is not None:
            if for_update:
                return Requirement.objects.select_for_update().filter(pk=eff_req.pk).first()
            return eff_req
        if eff_camp is not None and self.donation_type == self.TYPE_MATERIAL:
            normalized_item = (self.item_name or '').strip()
            if normalized_item:
                qs = Requirement.objects.filter(camp_id=eff_camp.pk, item_name__iexact=normalized_item)
                if for_update:
                    qs = qs.select_for_update()
                return qs.first()
        return None

    def can_transition_to(self, target_status):
        return target_status in self.ALLOWED_STATUS_TRANSITIONS.get(self.status, set())

    def validate_transition(self, target_status, relief_camp=None, payment_proof=None, requirement=_UNSET):
        """Enforce lifecycle state machine and payment/camp prerequisites."""
        status_labels = dict(self.STATUS_CHOICES)
        if target_status not in status_labels:
            raise ValidationError(f"Invalid target status '{target_status}'.")

        if target_status == self.status:
            if self.status in (self.STATUS_RECEIVED, self.STATUS_DELIVERED):
                raise ValidationError(
                    "This donation has already been received/delivered. Duplicate delivery confirmation is not permitted."
                )
            raise ValidationError(f"Donation is already in '{self.get_status_display()}' status.")

        allowed = self.ALLOWED_STATUS_TRANSITIONS.get(self.status, set())
        if target_status not in allowed:
            if self.status == self.STATUS_DELIVERED:
                raise ValidationError("Delivered donations are finalized and cannot transition to another status.")
            expected = ", ".join(status_labels[s] for s in self.STATUS_ORDER if s in allowed)
            raise ValidationError(
                f"Invalid status transition from '{self.get_status_display()}' to "
                f"'{status_labels[target_status]}'. Permitted next stage(s): {expected or 'None'}."
            )

        effective_camp = relief_camp if relief_camp is not None else self.relief_camp
        effective_req = self.requirement if requirement is _UNSET else requirement
        if target_status in self.CAMP_REQUIRED_STATUSES:
            if effective_camp is None:
                raise ValidationError(
                    f"A Relief Camp must be assigned before transitioning to '{status_labels[target_status]}'."
                )
            if effective_req is not None and effective_req.camp_id != effective_camp.pk:
                raise ValidationError(
                    f"Requirement '{effective_req.item_name}' belongs to '{effective_req.camp.name}', "
                    f"not '{effective_camp.name}'."
                )

        if self.donation_type == self.TYPE_MONEY and target_status in self.ADVANCING_STATUSES:
            proof = payment_proof
            if proof is None and self.pk:
                proof = PaymentProof.objects.filter(donation_id=self.pk).first()
            if proof is None:
                raise ValidationError("Monetary donation cannot advance without a verified payment proof.")
            if proof.verification_status == 'REJECTED':
                raise ValidationError(
                    "Cannot verify, allocate, dispatch, or deliver a donation whose payment proof was REJECTED."
                )
            if proof.verification_status != 'VERIFIED':
                raise ValidationError(
                    f"Payment proof must be VERIFIED before advancing this monetary donation "
                    f"(current proof status: {proof.get_verification_status_display()})."
                )


class TrackingEvent(models.Model):
    donation = models.ForeignKey(Donation, on_delete=models.PROTECT, related_name='tracking_events')
    status = models.CharField(max_length=30, choices=Donation.STATUS_CHOICES)
    location = models.CharField(max_length=255, blank=True)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='tracking_events')
    updated_by_name = models.CharField(max_length=150, blank=True)
    remarks = models.TextField(blank=True)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['timestamp']

    def __str__(self):
        return f"{self.donation.donation_code} -> {self.get_status_display()} ({self.timestamp:%Y-%m-%d %H:%M})"

    def delete(self, *args, **kwargs):
        raise ValidationError("Tracking events are immutable audit logs and cannot be deleted.")


class DonationPaymentSettings(models.Model):
    upi_id = models.CharField(
        max_length=150,
        default="donationtrace@upi",
        validators=[UPI_ID_VALIDATOR],
        help_text="Official Administrator UPI ID"
    )
    qr_code_image = models.ImageField(upload_to='payment/', null=True, blank=True, help_text="Official UPI payment QR code image")
    instructions = models.TextField(
        default="Scan the QR code below using Google Pay, PhonePe, Paytm, BHIM, or another UPI app to complete your donation.",
        help_text="Payment instructions displayed to donors"
    )
    is_active = models.BooleanField(default=True, help_text="Active configuration used on the money donation page")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Donation Payment Setting"
        verbose_name_plural = "Donation Payment Settings"
        constraints = [
            models.UniqueConstraint(
                fields=['is_active'],
                condition=Q(is_active=True),
                name='unique_active_payment_settings',
            ),
        ]

    def __str__(self):
        status = "Active" if self.is_active else "Inactive"
        return f"UPI: {self.upi_id} ({status})"

    def clean(self):
        if self.is_active:
            conflict = DonationPaymentSettings.objects.filter(is_active=True).exclude(pk=self.pk).exists()
            if conflict:
                raise ValidationError({'is_active': "Only one DonationPaymentSettings configuration can be active at a time."})

    @classmethod
    def get_active_settings(cls):
        active = cls.objects.filter(is_active=True).first()
        if active:
            if not active.qr_code_image:
                active.generate_default_qr()
            return active

        try:
            with transaction.atomic():
                active = cls.objects.filter(is_active=True).first()
                if not active:
                    active = cls.objects.create(
                        upi_id="donationtrace@upi",
                        instructions="Scan the QR code below using Google Pay, PhonePe, Paytm, BHIM, or another UPI app to complete your donation.",
                        is_active=True
                    )
                    active.generate_default_qr()
                elif not active.qr_code_image:
                    active.generate_default_qr()
                return active
        except IntegrityError:
            active = cls.objects.filter(is_active=True).first()
            if active and not active.qr_code_image:
                active.generate_default_qr()
            return active

    def generate_default_qr(self):
        """Generate a standard UPI payment QR code based on the configured upi_id."""
        upi_uri = f"upi://pay?pa={self.upi_id}&pn=DonationTrace%20Disaster%20Relief&cu=INR"
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=3,
        )
        qr.add_data(upi_uri)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#090d16", back_color="white")

        buffer = BytesIO()
        img.save(buffer, format='PNG')
        filename = f"admin_upi_qr_{self.pk or 1}.png"
        self.qr_code_image.save(filename, ContentFile(buffer.getvalue()), save=True)


class PaymentProof(models.Model):
    VERIFICATION_STATUSES = [
        ('PENDING', 'Pending Review'),
        ('OCR_ACCEPTED', 'Payment Proof Accepted for Review'),
        ('MANUAL_REVIEW', 'Manual Review Required'),
        ('VERIFIED', 'Verified'),
        ('REJECTED', 'Rejected'),
    ]

    donation = models.OneToOneField(Donation, on_delete=models.PROTECT, related_name='payment_proof')
    image = models.ImageField(upload_to='payment_proofs/', help_text="Uploaded UPI payment screenshot")
    transaction_id = models.CharField(max_length=100, db_index=True, help_text="Detected or confirmed UPI / UTR Transaction ID")
    detected_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    detected_status = models.CharField(max_length=50, default='SUCCESS')
    detected_datetime = models.CharField(max_length=100, blank=True)
    ocr_text = models.TextField(blank=True, help_text="Internal OCR text summary (never exposed publicly)")
    ocr_confidence = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal('92.00'),
        validators=[MinValueValidator(Decimal('0.00')), MaxValueValidator(Decimal('100.00'))],
    )
    verification_status = models.CharField(max_length=30, choices=VERIFICATION_STATUSES, default='OCR_ACCEPTED', db_index=True)
    is_user_provided_id = models.BooleanField(default=False)
    rejection_reason = models.TextField(blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_payment_proofs')
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-uploaded_at']
        constraints = [
            models.UniqueConstraint(
                fields=['transaction_id'],
                condition=Q(verification_status='VERIFIED'),
                name='unique_verified_payment_transaction_id',
            ),
            models.CheckConstraint(
                condition=Q(detected_amount__isnull=True) | Q(detected_amount__gt=Decimal('0.00')),
                name='paymentproof_detected_amount_gt_0',
            ),
            models.CheckConstraint(
                condition=Q(ocr_confidence__gte=Decimal('0.00')) & Q(ocr_confidence__lte=Decimal('100.00')),
                name='paymentproof_ocr_conf_0_100',
            ),
        ]
        indexes = [
            models.Index(fields=['verification_status'], name='idx_paymentproof_verif_status'),
        ]

    REVIEWABLE_STATUSES = {'PENDING', 'OCR_ACCEPTED', 'MANUAL_REVIEW'}
    FROZEN_PROOF_FIELDS = ('donation_id', 'transaction_id', 'detected_amount')

    def __str__(self):
        return f"PaymentProof for {self.donation.donation_code} ({self.transaction_id}) - {self.get_verification_status_display()}"

    def _validate_frozen_fields(self, persisted):
        if persisted.verification_status not in ('VERIFIED', 'REJECTED'):
            return
        if persisted.donation_id != self.donation_id or persisted.transaction_id != self.transaction_id:
            raise ValidationError("Verified or rejected payment proof donation and transaction ID cannot be altered.")
        old_amt = Decimal(str(persisted.detected_amount)) if persisted.detected_amount is not None else None
        new_amt = Decimal(str(self.detected_amount)) if self.detected_amount is not None else None
        if old_amt != new_amt:
            raise ValidationError("Verified or rejected payment proof detected amount cannot be altered.")

    def clean(self):
        self.transaction_id = normalize_transaction_id(self.transaction_id)
        if not self.transaction_id:
            raise ValidationError({'transaction_id': "Transaction ID is required."})
        TRANSACTION_ID_VALIDATOR(self.transaction_id)
        if self.detected_amount is not None and Decimal(str(self.detected_amount)) <= Decimal('0.00'):
            raise ValidationError({'detected_amount': "Detected amount must be greater than zero."})
        if self.ocr_confidence is not None and not (Decimal('0.00') <= Decimal(str(self.ocr_confidence)) <= Decimal('100.00')):
            raise ValidationError({'ocr_confidence': "OCR confidence must be between 0 and 100."})
        if (
            self.verification_status == 'VERIFIED'
            and PaymentProof.objects.filter(
                transaction_id__iexact=self.transaction_id,
                verification_status='VERIFIED',
            ).exclude(pk=self.pk).exists()
        ):
            raise ValidationError({'transaction_id': f"Transaction ID '{self.transaction_id}' has already been verified on another donation."})
        if self.pk:
            persisted = PaymentProof.objects.filter(pk=self.pk).first()
            if persisted is not None:
                self._validate_frozen_fields(persisted)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        if self.transaction_id is not None and (update_fields is None or 'transaction_id' in update_fields):
            self.transaction_id = normalize_transaction_id(self.transaction_id)
        if self.pk and (update_fields is None or bool(set(update_fields) & {'donation', 'donation_id', 'transaction_id', 'detected_amount'})):
            persisted = PaymentProof.objects.filter(pk=self.pk).first()
            if persisted is not None:
                self._validate_frozen_fields(persisted)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.verification_status in ('VERIFIED', 'REJECTED') or self.donation.is_financially_locked:
            raise ValidationError("Verified, rejected, or locked payment proofs cannot be deleted.")
        return super().delete(*args, **kwargs)

    def validate_review_transition(self, target_status, discrepancy_note=''):
        if target_status not in {'VERIFIED', 'REJECTED'}:
            raise ValidationError("Payment proof review target status must be VERIFIED or REJECTED.")
        if self.verification_status == 'VERIFIED':
            raise ValidationError("This payment proof has already been verified.")
        if self.verification_status == 'REJECTED':
            raise ValidationError("A rejected payment proof cannot be re-reviewed or verified.")
        if self.verification_status not in self.REVIEWABLE_STATUSES:
            raise ValidationError(
                f"Payment proof in status '{self.get_verification_status_display()}' cannot be reviewed."
            )
        if self.donation.status not in (Donation.STATUS_CREATED, Donation.STATUS_COLLECTED):
            raise ValidationError(
                f"Cannot modify payment proof status once donation is '{self.donation.get_status_display()}'."
            )
        self.transaction_id = normalize_transaction_id(self.transaction_id)
        if target_status == 'VERIFIED':
            if (
                self.transaction_id
                and PaymentProof.objects.filter(
                    transaction_id__iexact=self.transaction_id,
                    verification_status='VERIFIED',
                ).exclude(pk=self.pk).exists()
            ):
                raise ValidationError(
                    f"Transaction ID '{self.transaction_id}' has already been verified on another donation."
                )
            if (
                self.detected_amount is not None
                and self.donation.amount is not None
                and Decimal(str(self.detected_amount)) != Decimal(str(self.donation.amount))
                and not (discrepancy_note or '').strip()
            ):
                raise ValidationError(
                    f"Detected payment amount (₹{self.detected_amount}) does not match donation amount "
                    f"(₹{self.donation.amount}). Document a discrepancy review note to verify."
                )


class DeliveryProof(models.Model):
    VERIFICATION_STATUSES = [
        ('PENDING', 'Pending Review'),
        ('VERIFIED', 'Verified Delivery Proof'),
        ('REJECTED', 'Rejected'),
    ]

    donation = models.ForeignKey(Donation, on_delete=models.PROTECT, related_name='delivery_proofs')
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='uploaded_delivery_proofs')
    image = models.ImageField(upload_to='delivery_proofs/images/', null=True, blank=True, help_text="Ground delivery photo")
    video = models.FileField(upload_to='delivery_proofs/videos/', null=True, blank=True, help_text="Ground delivery video (optional, max 25MB)")
    caption = models.TextField(blank=True, help_text="Notes from camp manager regarding delivery / distribution")
    uploaded_at = models.DateTimeField(auto_now_add=True)
    verification_status = models.CharField(max_length=30, choices=VERIFICATION_STATUSES, default='VERIFIED', db_index=True)
    rejection_reason = models.TextField(blank=True)
    is_public = models.BooleanField(default=False, help_text="Whether this delivery proof is allowed on public tracking (private to donor by default)")

    class Meta:
        ordering = ['-uploaded_at']
        indexes = [
            models.Index(fields=['verification_status'], name='idx_deliveryproof_verif_status'),
        ]

    def __str__(self):
        return f"DeliveryProof for {self.donation.donation_code} by {self.uploaded_by.username if self.uploaded_by else 'Camp Manager'}"

    def delete(self, *args, **kwargs):
        if self.verification_status in ('VERIFIED', 'REJECTED') or self.donation.is_financially_locked:
            raise ValidationError("Verified, rejected, or locked delivery proofs cannot be deleted.")
        return super().delete(*args, **kwargs)

    def validate_verification_transition(self, target_status):
        if target_status not in {'VERIFIED', 'REJECTED'}:
            raise ValidationError("Delivery proof target status must be VERIFIED or REJECTED.")
        if self.verification_status == 'VERIFIED':
            raise ValidationError("This delivery proof has already been verified.")
        if self.verification_status == 'REJECTED':
            raise ValidationError("A rejected delivery proof cannot be verified.")
