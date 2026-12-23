import os
import re
import uuid
from decimal import Decimal
from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from PIL import Image, UnidentifiedImageError
from .models import (
    Donation, Requirement, ReliefCamp, UserProfile, INDIAN_STATES,
    PaymentProof, DeliveryProof, PHONE_VALIDATOR,
    TRANSACTION_ID_VALIDATOR, normalize_transaction_id,
)


_IMAGE_FORMAT_TO_EXT = {
    'JPEG': '.jpg',
    'PNG': '.png',
    'WEBP': '.webp',
}
_EXT_TO_IMAGE_FORMAT = {
    '.jpg': 'JPEG',
    '.jpeg': 'JPEG',
    '.png': 'PNG',
    '.webp': 'WEBP',
}
_ALLOWED_MP4_BRANDS = {
    b'isom', b'iso2', b'iso3', b'iso4', b'iso5', b'iso6',
    b'mp41', b'mp42', b'avc1', b'mmp4', b'M4V ', b'M4VP',
    b'dash', b'3gp4', b'3gp5', b'3gp6', b'f4v ',
}


def _preflight_uploaded_file(uploaded_file, max_size, allowed_exts, file_label):
    """Validate file size, filename safety, and extension before inspecting content."""
    if uploaded_file.size is None or uploaded_file.size <= 0:
        raise forms.ValidationError(f"Uploaded {file_label} file is empty.")
    if uploaded_file.size > max_size:
        max_mb = max_size / (1024 * 1024)
        raise forms.ValidationError(f"{file_label.capitalize()} file size exceeds the {max_mb:g} MB limit.")

    raw_name = str(getattr(uploaded_file, 'name', '') or '')
    if '\x00' in raw_name:
        raise forms.ValidationError("Invalid filename.")
    normalized_raw = raw_name.replace('\\', '/')
    if '/' in normalized_raw or '..' in normalized_raw.split('/'):
        raise forms.ValidationError("Unsafe filename detected. Path segments are not allowed.")

    ext = os.path.splitext(raw_name)[1].lower()
    if ext not in allowed_exts:
        allowed_str = ', '.join(e.lstrip('.').upper() for e in allowed_exts)
        raise forms.ValidationError(f"Unsupported {file_label} file extension. Allowed formats: {allowed_str}.")

    return raw_name, ext


def validate_uploaded_image(uploaded_file):
    """
    Validate an uploaded image using Pillow content verification (JPEG, PNG, WEBP only)
    and rewrite its filename to a safe UUID with canonical extension.
    """
    if not isinstance(uploaded_file, UploadedFile):
        return uploaded_file

    max_size = getattr(settings, 'MAX_IMAGE_UPLOAD_SIZE', 5 * 1024 * 1024)
    allowed_exts = tuple(getattr(settings, 'ALLOWED_IMAGE_EXTENSIONS', ('.jpg', '.jpeg', '.png', '.webp')))
    allowed_formats = set(getattr(settings, 'ALLOWED_IMAGE_FORMATS', ('JPEG', 'PNG', 'WEBP')))

    raw_name, ext = _preflight_uploaded_file(uploaded_file, max_size, allowed_exts, "image")

    try:
        uploaded_file.seek(0)
        img = Image.open(uploaded_file)
        img_format = (img.format or '').upper()
        if img_format not in allowed_formats:
            raise forms.ValidationError(
                f"Unsupported image format '{img_format or 'unknown'}'. Only JPEG, PNG, and WEBP images are permitted."
            )
        if _EXT_TO_IMAGE_FORMAT.get(ext) != img_format:
            raise forms.ValidationError(
                "Uploaded file extension does not match the actual image format."
            )
        img.verify()

        # Re-open and decode image data to catch truncated or malformed files.
        uploaded_file.seek(0)
        img_decoded = Image.open(uploaded_file)
        img_decoded.load()
    except forms.ValidationError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError, ValueError) as exc:
        raise forms.ValidationError(
            "Uploaded file is corrupted or not a valid JPEG, PNG, or WEBP image."
        ) from exc
    finally:
        uploaded_file.seek(0)

    if not hasattr(uploaded_file, '_original_name'):
        uploaded_file._original_name = os.path.basename(raw_name)
    canonical_ext = _IMAGE_FORMAT_TO_EXT[img_format]
    if not getattr(uploaded_file, '_uuid_renamed', False):
        uploaded_file.name = f"{uuid.uuid4().hex}{canonical_ext}"
        uploaded_file._uuid_renamed = True
    return uploaded_file


def validate_uploaded_video(uploaded_file):
    """
    Validate an optional delivery video using binary container signatures (MP4, WebM)
    and rewrite its filename to a safe UUID.
    """
    if not isinstance(uploaded_file, UploadedFile):
        return uploaded_file

    max_size = getattr(settings, 'MAX_VIDEO_UPLOAD_SIZE', 25 * 1024 * 1024)
    allowed_exts = tuple(getattr(settings, 'ALLOWED_VIDEO_EXTENSIONS', ('.mp4', '.webm')))
    _, ext = _preflight_uploaded_file(uploaded_file, max_size, allowed_exts, "video")

    try:
        uploaded_file.seek(0)
        header = uploaded_file.read(128)
    finally:
        uploaded_file.seek(0)

    is_valid_video = False
    if ext == '.mp4' and len(header) >= 12:
        box_size = int.from_bytes(header[:4], 'big')
        is_valid_video = (8 <= box_size <= 4096) and (header[4:8] == b'ftyp') and (header[8:12] in _ALLOWED_MP4_BRANDS)
    elif ext == '.webm' and len(header) >= 8:
        is_valid_video = header.startswith(b'\x1a\x45\xdf\xa3') and (b'webm' in header[:128])

    if not is_valid_video:
        raise forms.ValidationError("Uploaded video file is invalid or does not match MP4/WebM container format.")

    if not getattr(uploaded_file, '_uuid_renamed', False):
        uploaded_file.name = f"{uuid.uuid4().hex}{ext}"
        uploaded_file._uuid_renamed = True
    return uploaded_file


class StrictImageField(forms.ImageField):
    """ImageField enforcing preflight size/filename checks and JPEG/PNG/WEBP Pillow validation."""

    def to_python(self, data):
        if data is None or data is False:
            return None
        if isinstance(data, UploadedFile):
            max_size = getattr(settings, 'MAX_IMAGE_UPLOAD_SIZE', 5 * 1024 * 1024)
            allowed_exts = tuple(getattr(settings, 'ALLOWED_IMAGE_EXTENSIONS', ('.jpg', '.jpeg', '.png', '.webp')))
            _preflight_uploaded_file(data, max_size, allowed_exts, "image")
        file_obj = super().to_python(data)
        if file_obj is not None and isinstance(file_obj, UploadedFile):
            validate_uploaded_image(file_obj)
        return file_obj


class StrictVideoField(forms.FileField):
    """FileField enforcing size, filename safety, and binary container validation for MP4/WebM."""

    def to_python(self, data):
        file_obj = super().to_python(data)
        if file_obj is not None and isinstance(file_obj, UploadedFile):
            validate_uploaded_video(file_obj)
        return file_obj


def _validate_optional_phone(raw_phone):
    """Validate optional donor/profile phone numbers using the shared PHONE_VALIDATOR."""
    phone = (raw_phone or '').strip()
    if phone:
        PHONE_VALIDATOR(phone)
    return phone


class UserRegisterForm(forms.ModelForm):
    password = forms.CharField(widget=forms.PasswordInput(attrs={'class': 'form-control', 'placeholder': 'Create password'}))
    password_confirm = forms.CharField(widget=forms.PasswordInput(attrs={'class': 'form-control', 'placeholder': 'Confirm password'}))
    phone = forms.CharField(
        max_length=20,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': '+91 98765 43210'})
    )

    class Meta:
        model = User
        fields = ['username', 'email', 'first_name', 'last_name']
        widgets = {
            'username': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Choose username'}),
            'email': forms.EmailInput(attrs={'class': 'form-control', 'placeholder': 'email@example.com'}),
            'first_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'First name'}),
            'last_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Last name'}),
        }

    def clean_phone(self):
        return _validate_optional_phone(self.cleaned_data.get('phone'))

    def clean(self):
        cleaned_data = super().clean()
        p1 = cleaned_data.get('password')
        p2 = cleaned_data.get('password_confirm')

        if p1:
            candidate_user = User(
                username=cleaned_data.get('username') or '',
                email=cleaned_data.get('email') or '',
                first_name=cleaned_data.get('first_name') or '',
                last_name=cleaned_data.get('last_name') or '',
            )
            try:
                validate_password(p1, user=candidate_user)
            except forms.ValidationError as exc:
                self.add_error('password', exc)

        if p1 and p2 and p1 != p2:
            self.add_error('password_confirm', "Passwords do not match.")

        return cleaned_data

    def save(self, commit=True):
        """Create a donor user with privileges explicitly locked to DONOR."""
        user = super().save(commit=False)
        user.set_password(self.cleaned_data['password'])
        user.is_staff = False
        user.is_superuser = False

        if commit:
            with transaction.atomic():
                user.save()
                profile, _ = UserProfile.objects.get_or_create(
                    user=user,
                    defaults={'role': UserProfile.ROLE_DONOR},
                )
                profile.role = UserProfile.ROLE_DONOR
                profile.phone = self.cleaned_data.get('phone', '')
                profile.camp = None
                profile.save()

        return user


class MoneyDonationForm(forms.ModelForm):
    payment_method = forms.CharField(
        initial='UPI',
        widget=forms.HiddenInput(),
        required=False
    )
    state = forms.ChoiceField(
        choices=INDIAN_STATES,
        initial='Tamil Nadu',
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    city = forms.CharField(
        initial='Chennai',
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Chennai, Coimbatore, Madurai'})
    )
    payment_screenshot = StrictImageField(
        required=True,
        widget=forms.FileInput(attrs={'class': 'form-control', 'accept': '.jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp'}),
        help_text="Upload screenshot showing completed UPI payment (Max 5MB: JPG, PNG, WEBP)"
    )
    transaction_id = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Auto-detected via OCR or enter UTR / Txn ID (e.g. ABC123456789)'}),
        help_text="Optional: Leave blank for automatic OCR detection, or enter if known."
    )

    class Meta:
        model = Donation
        fields = [
            'campaign', 'amount', 'state', 'city', 'payment_method',
            'donor_name', 'donor_email', 'donor_phone', 'remarks'
        ]
        widgets = {
            'campaign': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Flood Relief Fund'}),
            'amount': forms.NumberInput(attrs={'class': 'form-control form-control-lg', 'placeholder': 'Enter amount in ₹', 'min': '1', 'step': 'any'}),
            'donor_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Full Name'}),
            'donor_email': forms.EmailInput(attrs={'class': 'form-control', 'placeholder': 'donor@example.com'}),
            'donor_phone': forms.TextInput(attrs={'class': 'form-control', 'placeholder': '+91 98765 43210'}),
            'remarks': forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'Optional donor message or remarks'}),
        }

    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if amount is None or amount <= Decimal('0.00'):
            raise forms.ValidationError("Donation amount must be greater than zero.")
        return amount

    def clean_payment_method(self):
        method = self.cleaned_data.get('payment_method') or 'UPI'
        if method != 'UPI':
            raise forms.ValidationError("Only UPI is accepted for monetary donations.")
        return 'UPI'

    def clean_payment_screenshot(self):
        img = self.cleaned_data.get('payment_screenshot')
        if not img:
            raise forms.ValidationError("A payment transaction screenshot is required to complete this donation.")
        return validate_uploaded_image(img)

    def clean_donor_phone(self):
        return _validate_optional_phone(self.cleaned_data.get('donor_phone'))

    def clean_transaction_id(self):
        cleaned = normalize_transaction_id(self.cleaned_data.get('transaction_id'))
        if not cleaned:
            return ''
        TRANSACTION_ID_VALIDATOR(cleaned)
        if PaymentProof.objects.filter(transaction_id__iexact=cleaned).exists():
            raise forms.ValidationError(
                f"This transaction/reference ID '{cleaned}' has already been submitted for another donation."
            )
        return cleaned


class MaterialDonationForm(forms.ModelForm):
    UNIT_CHOICES = [
        ('kg', 'Kilograms (kg)'),
        ('litres', 'Litres'),
        ('units', 'Individual Units / Pieces'),
        ('boxes', 'Standard Boxes'),
        ('packets', 'Packets'),
    ]

    unit = forms.ChoiceField(choices=UNIT_CHOICES, widget=forms.Select(attrs={'class': 'form-select'}))
    state = forms.ChoiceField(
        choices=INDIAN_STATES,
        initial='Tamil Nadu',
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    city = forms.CharField(
        initial='Chennai',
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Chennai, Coimbatore, Madurai'})
    )

    class Meta:
        model = Donation
        fields = [
            'campaign', 'item_name', 'quantity', 'unit', 'collection_location',
            'state', 'city', 'relief_camp', 'requirement', 'donor_name', 'donor_email', 'donor_phone', 'remarks'
        ]
        widgets = {
            'campaign': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. North Chennai Flood Relief'}),
            'item_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Rice, Water, Blankets'}),
            'quantity': forms.NumberInput(attrs={'class': 'form-control form-control-lg', 'placeholder': 'Quantity to donate', 'min': '0.1', 'step': 'any'}),
            'collection_location': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Central Donation Hub / Local Drop point'}),
            'relief_camp': forms.Select(attrs={'class': 'form-select'}),
            'requirement': forms.Select(attrs={'class': 'form-select'}),
            'donor_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Full Name'}),
            'donor_email': forms.EmailInput(attrs={'class': 'form-control', 'placeholder': 'donor@example.com'}),
            'donor_phone': forms.TextInput(attrs={'class': 'form-control', 'placeholder': '+91 98765 43210'}),
            'remarks': forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'Packaging details or drop-off notes'}),
        }

    def clean_item_name(self):
        return (self.cleaned_data.get('item_name') or '').strip()

    def clean_donor_phone(self):
        return _validate_optional_phone(self.cleaned_data.get('donor_phone'))

    def clean_quantity(self):
        qty = self.cleaned_data.get('quantity')
        if not qty or qty <= Decimal('0.00'):
            raise forms.ValidationError("Donation quantity must be greater than zero.")
        return qty

    def clean(self):
        cleaned_data = super().clean()
        req = cleaned_data.get('requirement')
        qty = cleaned_data.get('quantity')
        camp = cleaned_data.get('relief_camp')
        item_name = (cleaned_data.get('item_name') or '').strip()

        if req:
            # Enforce same-camp consistency if both camp and requirement are submitted
            if camp and camp.pk != req.camp_id:
                self.add_error(
                    'relief_camp',
                    f"Selected relief camp does not match the camp assigned to '{req.item_name}' ({req.camp.name})."
                )
            # Sync camp and item name with requirement if chosen
            if not camp:
                cleaned_data['relief_camp'] = req.camp
            if not item_name:
                cleaned_data['item_name'] = req.item_name
            else:
                cleaned_data['item_name'] = item_name
            if not cleaned_data.get('unit'):
                cleaned_data['unit'] = req.unit
        elif camp and item_name:
            matched_req = Requirement.objects.filter(
                camp_id=camp.pk,
                item_name__iexact=item_name,
            ).first()
            if matched_req is not None:
                req = matched_req
                cleaned_data['requirement'] = matched_req
                cleaned_data['item_name'] = item_name
        elif not item_name:
            self.add_error('item_name', "Relief item name is required for material donations.")

        if req and not self.errors.get('relief_camp'):
            # Enforce available remaining quantity constraint including outstanding pledges
            available = req.available_remaining_quantity
            if available <= Decimal('0.00'):
                self.add_error('requirement', f"This requirement for {req.item_name} at {req.camp.name} is already fulfilled or fully pledged.")
            elif qty and qty > available:
                self.add_error('quantity', f"Quantity cannot exceed available remaining need ({available} {req.unit}).")

        return cleaned_data


class DeliveryProofForm(forms.ModelForm):
    image = StrictImageField(
        required=False,
        widget=forms.FileInput(attrs={'class': 'form-control', 'accept': '.jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp'}),
    )
    video = StrictVideoField(
        required=False,
        widget=forms.FileInput(attrs={'class': 'form-control', 'accept': '.mp4,.webm,video/mp4,video/webm'}),
    )

    class Meta:
        model = DeliveryProof
        fields = ['image', 'video', 'caption', 'is_public']
        widgets = {
            'caption': forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'Describe receipt, distribution, or beneficiaries served...'}),
            'is_public': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

    def clean(self):
        cleaned_data = super().clean()
        img = cleaned_data.get('image')
        vid = cleaned_data.get('video')

        if not img and not vid and not self.errors:
            raise forms.ValidationError("Delivery proof requires at least one photo or video.")

        return cleaned_data


class CoordinatorActionForm(forms.Form):
    action = forms.ChoiceField(
        choices=[
            ('VERIFY', 'Verify Donation'),
            ('ALLOCATE', 'Allocate to Relief Camp'),
            ('DISPATCH', 'Dispatch to Destination'),
        ],
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    relief_camp = forms.ModelChoiceField(
        queryset=ReliefCamp.objects.all(),
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    location = forms.CharField(
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Current processing location / Transit Hub'})
    )
    remarks = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'Log entry notes or transit details'})
    )
