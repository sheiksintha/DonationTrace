import json
import os
import re
import subprocess
import sys
import tempfile
import time
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.utils import get_random_secret_key
from django.db import IntegrityError, connection, transaction
from django.db.models import F, ProtectedError
from django.test import Client, TestCase, override_settings
from django.urls import resolve, reverse
from PIL import Image

from .forms import DeliveryProofForm, MaterialDonationForm, MoneyDonationForm, UserRegisterForm
from .models import (
    DeliveryProof, Donation, DonationPaymentSettings, PaymentProof,
    ReliefCamp, Requirement, TrackingEvent, UserProfile
)


class PublicRegistrationSecurityTests(TestCase):
    def setUp(self):
        self.register_url = reverse('donations:register')
        self.login_url = reverse('donations:login')
        self.dashboard_url = reverse('donations:dashboard')
        self.coordinator_url = reverse('donations:coordinator_dashboard')
        self.camp_url = reverse('donations:camp_dashboard')

        self.camp = ReliefCamp.objects.create(
            name='Chennai Relief Camp',
            location='Chennai, Tamil Nadu',
            contact='+91 98765 00001',
        )
        self.donation = Donation.objects.create(
            donation_code='DT-2026-9001',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Rice',
            quantity=10,
            unit='kg',
            donor_name='Existing Donor',
            relief_camp=self.camp,
            status=Donation.STATUS_DISPATCHED,
        )

    def _valid_payload(self, **overrides):
        payload = {
            'username': 'new_donor',
            'first_name': 'Asha',
            'last_name': 'Rao',
            'email': 'asha@example.com',
            'phone': '+91 98765 43210',
            'password': 'StrongDonor#2026',
            'password_confirm': 'StrongDonor#2026',
        }
        payload.update(overrides)
        return payload

    def test_register_page_hides_role_and_camp_selection(self):
        response = self.client.get(self.register_url)
        self.assertEqual(response.status_code, 200)

        form = response.context['form']
        self.assertNotIn('role', form.fields)
        self.assertNotIn('camp', form.fields)

        html = response.content.decode('utf-8')
        self.assertNotIn('name="role"', html)
        self.assertNotIn('name="camp"', html)
        self.assertNotIn('COORDINATOR', html)
        self.assertNotIn('CAMP_MANAGER', html)
        self.assertNotIn('Account Role', html)
        self.assertNotIn('Assigned Relief Camp', html)

    def test_user_register_form_excludes_privileged_fields(self):
        form = UserRegisterForm()
        self.assertEqual(
            list(form.fields.keys()),
            ['username', 'email', 'first_name', 'last_name', 'password', 'password_confirm', 'phone'],
        )
        self.assertNotIn('role', form.fields)
        self.assertNotIn('camp', form.fields)
        self.assertNotIn('is_staff', form.fields)
        self.assertNotIn('is_superuser', form.fields)

    def test_valid_public_registration_assigns_donor_role_and_logs_in(self):
        response = self.client.post(self.register_url, self._valid_payload())
        self.assertRedirects(response, self.dashboard_url)

        user = User.objects.get(username='new_donor')
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.check_password('StrongDonor#2026'))

        profile = user.profile
        self.assertEqual(profile.role, UserProfile.ROLE_DONOR)
        self.assertIsNone(profile.camp)
        self.assertEqual(profile.phone, '+91 98765 43210')
        self.assertFalse(profile.is_coordinator)
        self.assertFalse(profile.is_camp_manager)

        dash_response = self.client.get(self.dashboard_url)
        self.assertEqual(dash_response.status_code, 200)

    def test_public_registration_preserves_minimal_donor_signup(self):
        response = self.client.post(
            self.register_url,
            {
                'username': 'minimal_donor',
                'password': 'StrongDonor#2026',
                'password_confirm': 'StrongDonor#2026',
            },
        )
        self.assertRedirects(response, self.dashboard_url)
        user = User.objects.get(username='minimal_donor')
        self.assertEqual(user.profile.role, UserProfile.ROLE_DONOR)
        self.assertIsNone(user.profile.camp)

    def test_post_role_coordinator_is_ignored_and_denied_coordinator_access(self):
        response = self.client.post(
            self.register_url,
            self._valid_payload(username='eve_coord', role='COORDINATOR'),
        )
        self.assertRedirects(response, self.dashboard_url)

        user = User.objects.get(username='eve_coord')
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(user.profile.role, UserProfile.ROLE_DONOR)
        self.assertIsNone(user.profile.camp)
        self.assertFalse(user.profile.is_coordinator)

        self.assertRedirects(self.client.get(self.coordinator_url), self.dashboard_url)
        detail_url = reverse('donations:coordinator_donation_detail', kwargs={'pk': self.donation.pk})
        verify_url = reverse('donations:coordinator_verify', kwargs={'pk': self.donation.pk})
        self.assertEqual(self.client.get(detail_url).status_code, 403)
        self.assertEqual(self.client.post(verify_url).status_code, 403)

    def test_post_role_camp_manager_and_camp_are_ignored_and_denied_camp_access(self):
        response = self.client.post(
            self.register_url,
            self._valid_payload(
                username='eve_camp',
                role='CAMP_MANAGER',
                camp=self.camp.pk,
            ),
        )
        self.assertRedirects(response, self.dashboard_url)

        user = User.objects.get(username='eve_camp')
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(user.profile.role, UserProfile.ROLE_DONOR)
        self.assertIsNone(user.profile.camp)
        self.assertFalse(user.profile.is_camp_manager)

        self.assertRedirects(self.client.get(self.camp_url), self.dashboard_url)
        receive_url = reverse('donations:camp_confirm_received', kwargs={'pk': self.donation.pk})
        self.assertEqual(self.client.post(receive_url).status_code, 403)

    def test_post_superuser_and_staff_flags_are_ignored(self):
        response = self.client.post(
            self.register_url,
            self._valid_payload(
                username='eve_admin',
                role='COORDINATOR',
                is_staff='true',
                is_superuser='true',
            ),
        )
        self.assertRedirects(response, self.dashboard_url)

        user = User.objects.get(username='eve_admin')
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(user.profile.role, UserProfile.ROLE_DONOR)

    def test_direct_form_save_never_assigns_privileged_role(self):
        form = UserRegisterForm(
            data=self._valid_payload(
                username='direct_form_user',
                role='CAMP_MANAGER',
                camp=self.camp.pk,
                is_superuser='1',
                is_staff='1',
            )
        )
        self.assertTrue(form.is_valid(), form.errors)
        user = form.save()
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(user.profile.role, UserProfile.ROLE_DONOR)
        self.assertIsNone(user.profile.camp)

    def test_registration_validation_errors(self):
        # Mismatched passwords
        resp = self.client.post(
            self.register_url,
            self._valid_payload(username='bad_pw_match', password_confirm='DifferentPass#2026'),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username='bad_pw_match').exists())
        self.assertIn('password_confirm', resp.context['form'].errors)

        # Weak / common / numeric passwords rejected by Django validators
        for weak_pw in ('123', 'password123', '12345678'):
            resp = self.client.post(
                self.register_url,
                self._valid_payload(username='weak_pw_user', password=weak_pw, password_confirm=weak_pw),
            )
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(User.objects.filter(username='weak_pw_user').exists())
            self.assertIn('password', resp.context['form'].errors)

        # Invalid phone & overlong phone
        for bad_phone in ('not-a-phone', '1' * 21):
            resp = self.client.post(
                self.register_url,
                self._valid_payload(username='bad_phone_user', phone=bad_phone),
            )
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(User.objects.filter(username='bad_phone_user').exists())
            self.assertIn('phone', resp.context['form'].errors)

        # Invalid email
        resp = self.client.post(
            self.register_url,
            self._valid_payload(username='bad_email_user', email='not-an-email'),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username='bad_email_user').exists())
        self.assertIn('email', resp.context['form'].errors)

        # Duplicate username
        User.objects.create_user(username='taken_user', password='StrongDonor#2026')
        resp = self.client.post(
            self.register_url,
            self._valid_payload(username='taken_user'),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn('username', resp.context['form'].errors)

    def test_only_authorized_admin_can_assign_privileged_roles(self):
        target = User.objects.create_user(username='promote_me', password='StrongDonor#2026')
        self.assertEqual(target.profile.role, UserProfile.ROLE_DONOR)
        admin_change_url = reverse('admin:donations_userprofile_change', args=[target.profile.pk])

        # Non-admin donor, coordinator, camp manager, and unprivileged staff cannot change roles
        donor = User.objects.create_user(username='plain_donor', password='StrongDonor#2026')
        coord = User.objects.create_user(username='coord_user', password='StrongDonor#2026')
        coord.profile.role = UserProfile.ROLE_COORDINATOR
        coord.profile.save()
        camp_mgr = User.objects.create_user(username='camp_user', password='StrongDonor#2026')
        camp_mgr.profile.role = UserProfile.ROLE_CAMP_MANAGER
        camp_mgr.profile.camp = self.camp
        camp_mgr.profile.save()
        plain_staff = User.objects.create_user(username='staff_no_perm', password='StrongDonor#2026', is_staff=True)

        for non_admin in (donor, coord, camp_mgr):
            self.client.force_login(non_admin)
            resp = self.client.post(
                admin_change_url,
                {'user': target.pk, 'role': UserProfile.ROLE_COORDINATOR, 'phone': ''},
            )
            self.assertEqual(resp.status_code, 302)
            self.assertIn('/admin/login/', resp['Location'])
            target.profile.refresh_from_db()
            self.assertEqual(target.profile.role, UserProfile.ROLE_DONOR)

        self.client.force_login(plain_staff)
        resp = self.client.post(
            admin_change_url,
            {'user': target.pk, 'role': UserProfile.ROLE_COORDINATOR, 'phone': ''},
        )
        self.assertEqual(resp.status_code, 403)
        target.profile.refresh_from_db()
        self.assertEqual(target.profile.role, UserProfile.ROLE_DONOR)

        # Authorized superuser can assign COORDINATOR and CAMP_MANAGER via Django Admin
        superuser = User.objects.create_superuser(
            username='root_admin', email='admin@example.com', password='StrongAdmin#2026'
        )
        self.client.force_login(superuser)

        resp_coord = self.client.post(
            admin_change_url,
            {'user': target.pk, 'role': UserProfile.ROLE_COORDINATOR, 'phone': '9999999999'},
        )
        self.assertEqual(resp_coord.status_code, 302)
        target.profile.refresh_from_db()
        self.assertEqual(target.profile.role, UserProfile.ROLE_COORDINATOR)

        resp_camp = self.client.post(
            admin_change_url,
            {
                'user': target.pk,
                'role': UserProfile.ROLE_CAMP_MANAGER,
                'camp': self.camp.pk,
                'phone': '9999999999',
            },
        )
        self.assertEqual(resp_camp.status_code, 302)
        target.profile.refresh_from_db()
        self.assertEqual(target.profile.role, UserProfile.ROLE_CAMP_MANAGER)
        self.assertEqual(target.profile.camp, self.camp)

    def test_existing_login_dashboards_and_role_preservation(self):
        donor = User.objects.create_user(username='existing_donor', password='StrongDonor#2026')
        coord = User.objects.create_user(username='existing_coord', password='StrongDonor#2026')
        coord.profile.role = UserProfile.ROLE_COORDINATOR
        coord.profile.camp = self.camp
        coord.profile.save()

        camp_mgr = User.objects.create_user(username='existing_camp', password='StrongDonor#2026')
        camp_mgr.profile.role = UserProfile.ROLE_CAMP_MANAGER
        camp_mgr.profile.camp = self.camp
        camp_mgr.profile.save()

        superuser = User.objects.create_superuser(
            username='existing_super', email='super@example.com', password='StrongAdmin#2026'
        )

        # Updating User records must preserve assigned roles
        for account in (donor, coord, camp_mgr, superuser):
            account.first_name = 'Updated'
            account.save()

        coord.profile.refresh_from_db()
        camp_mgr.profile.refresh_from_db()
        donor.profile.refresh_from_db()
        self.assertEqual(donor.profile.role, UserProfile.ROLE_DONOR)
        self.assertEqual(coord.profile.role, UserProfile.ROLE_COORDINATOR)
        self.assertEqual(coord.profile.camp, self.camp)
        self.assertEqual(camp_mgr.profile.role, UserProfile.ROLE_CAMP_MANAGER)
        self.assertEqual(camp_mgr.profile.camp, self.camp)

        # Role-based login redirects & dashboards still work
        expectations = [
            ('existing_donor', 'StrongDonor#2026', self.dashboard_url),
            ('existing_coord', 'StrongDonor#2026', self.coordinator_url),
            ('existing_camp', 'StrongDonor#2026', self.camp_url),
            ('existing_super', 'StrongAdmin#2026', self.coordinator_url),
        ]
        for username, password, expected_url in expectations:
            self.client.logout()
            login_resp = self.client.post(
                self.login_url,
                {'username': username, 'password': password},
            )
            self.assertRedirects(login_resp, expected_url)
            self.assertEqual(self.client.get(expected_url).status_code, 200)
            # Authenticated users hitting /register/ redirect to their role dashboard
            self.assertRedirects(self.client.get(self.register_url), expected_url)


class ProductionSecuritySettingsTests(TestCase):
    BASE_DIR = Path(settings.BASE_DIR)

    def _run_settings_probe(self, env_overrides):
        env = os.environ.copy()
        for key in (
            'SECRET_KEY',
            'DEBUG',
            'ALLOWED_HOSTS',
            'CSRF_TRUSTED_ORIGINS',
            'SESSION_COOKIE_SECURE',
            'CSRF_COOKIE_SECURE',
            'SECURE_SSL_REDIRECT',
            'SECURE_HSTS_SECONDS',
            'SECURE_HSTS_INCLUDE_SUBDOMAINS',
            'SECURE_HSTS_PRELOAD',
            'USE_X_FORWARDED_PROTO',
        ):
            env.pop(key, None)
        env.update(env_overrides)
        env['DJANGO_SETTINGS_MODULE'] = 'donationtrace.settings'

        probe = (
            "import json; "
            "from django.conf import settings; "
            "print(json.dumps({"
            "'debug': settings.DEBUG, "
            "'has_secret': bool(settings.SECRET_KEY), "
            "'secret_len': len(settings.SECRET_KEY), "
            "'allowed_hosts': settings.ALLOWED_HOSTS, "
            "'session_cookie_secure': settings.SESSION_COOKIE_SECURE, "
            "'csrf_cookie_secure': settings.CSRF_COOKIE_SECURE, "
            "'secure_ssl_redirect': settings.SECURE_SSL_REDIRECT, "
            "'secure_hsts_seconds': settings.SECURE_HSTS_SECONDS, "
            "'secure_hsts_subdomains': settings.SECURE_HSTS_INCLUDE_SUBDOMAINS, "
            "'secure_hsts_preload': settings.SECURE_HSTS_PRELOAD, "
            "'csrf_trusted_origins': settings.CSRF_TRUSTED_ORIGINS"
            "}))"
        )
        return subprocess.run(
            [sys.executable, '-c', probe],
            cwd=str(self.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_production_rejects_missing_secret_key(self):
        result = self._run_settings_probe({
            'DEBUG': 'False',
            'SECRET_KEY': '',
            'ALLOWED_HOSTS': 'donationtrace.org',
        })
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ImproperlyConfigured', result.stderr)

    def test_production_rejects_insecure_or_placeholder_secret_keys(self):
        for bad_secret in (
            'django-insecure-not-for-production-use-at-all-123456',
            'replace-with-a-strong-random-secret-key',
            'too-short',
            'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
        ):
            result = self._run_settings_probe({
                'DEBUG': 'False',
                'SECRET_KEY': bad_secret,
                'ALLOWED_HOSTS': 'donationtrace.org',
            })
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('ImproperlyConfigured', result.stderr)

    def test_production_rejects_missing_allowed_hosts_and_wildcard(self):
        strong_key = get_random_secret_key()
        for bad_hosts in ('', '*', 'donationtrace.org,*'):
            result = self._run_settings_probe({
                'DEBUG': 'False',
                'SECRET_KEY': strong_key,
                'ALLOWED_HOSTS': bad_hosts,
            })
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('ImproperlyConfigured', result.stderr)

    def test_production_configuration_sets_hardened_defaults_and_hides_secret(self):
        strong_key = get_random_secret_key()
        result = self._run_settings_probe({
            'DEBUG': 'False',
            'SECRET_KEY': strong_key,
            'ALLOWED_HOSTS': 'donationtrace.org,www.donationtrace.org',
            'CSRF_TRUSTED_ORIGINS': 'https://donationtrace.org,https://www.donationtrace.org',
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(strong_key, result.stdout)
        self.assertNotIn(strong_key, result.stderr)

        data = json.loads(result.stdout.strip())
        self.assertFalse(data['debug'])
        self.assertTrue(data['has_secret'])
        self.assertGreaterEqual(data['secret_len'], 32)
        self.assertEqual(data['allowed_hosts'], ['donationtrace.org', 'www.donationtrace.org'])
        self.assertTrue(data['session_cookie_secure'])
        self.assertTrue(data['csrf_cookie_secure'])
        self.assertTrue(data['secure_ssl_redirect'])
        self.assertEqual(data['secure_hsts_seconds'], 31536000)
        self.assertTrue(data['secure_hsts_subdomains'])
        self.assertFalse(data['secure_hsts_preload'])
        self.assertEqual(
            data['csrf_trusted_origins'],
            ['https://donationtrace.org', 'https://www.donationtrace.org'],
        )

    def test_local_development_defaults_allow_http(self):
        result = self._run_settings_probe({
            'DEBUG': 'True',
            'SECRET_KEY': '',
            'ALLOWED_HOSTS': '',
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout.strip())
        self.assertTrue(data['debug'])
        self.assertTrue(data['has_secret'])
        self.assertEqual(data['allowed_hosts'], ['127.0.0.1', 'localhost'])
        self.assertFalse(data['session_cookie_secure'])
        self.assertFalse(data['csrf_cookie_secure'])
        self.assertFalse(data['secure_ssl_redirect'])
        self.assertEqual(data['secure_hsts_seconds'], 0)
        self.assertFalse(data['secure_hsts_preload'])

    def test_env_loader_preserves_existing_environment_variables(self):
        env = os.environ.copy()
        env['DB_NAME'] = 'custom_override_db'
        env['DEBUG'] = 'True'
        env['ALLOWED_HOSTS'] = '127.0.0.1'
        result = subprocess.run(
            [
                sys.executable,
                '-c',
                "import os; import donationtrace.settings; print(os.environ['DB_NAME'])",
            ],
            cwd=str(self.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'custom_override_db')

    def test_production_deploy_check_has_no_errors(self):
        env = os.environ.copy()
        env.update({
            'DEBUG': 'False',
            'SECRET_KEY': get_random_secret_key(),
            'ALLOWED_HOSTS': 'donationtrace.org',
            'CSRF_TRUSTED_ORIGINS': 'https://donationtrace.org',
        })
        result = subprocess.run(
            [sys.executable, 'manage.py', 'check', '--deploy'],
            cwd=str(self.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Only optional W021 (HSTS preload intentionally False by default) may appear as warning, never errors.
        self.assertNotIn('ERROR', result.stderr)
        self.assertNotIn('security.W004', result.stderr)
        self.assertNotIn('security.W008', result.stderr)
        self.assertNotIn('security.W009', result.stderr)
        self.assertNotIn('security.W012', result.stderr)
        self.assertNotIn('security.W016', result.stderr)
        self.assertNotIn('security.W018', result.stderr)


class ExistingFunctionalityRegressionTests(TestCase):
    def setUp(self):
        self.camp = ReliefCamp.objects.create(
            name='Madurai Relief Camp',
            location='Madurai, Tamil Nadu',
            contact='+91 98765 11111',
        )
        self.requirement = Requirement.objects.create(
            camp=self.camp,
            item_name='Blankets',
            required_quantity=Decimal('50.00'),
            received_quantity=Decimal('10.00'),
            unit='units',
            priority='HIGH',
        )
        self.donation = Donation.objects.create(
            donation_code='DT-2026-9901',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Blankets',
            quantity=Decimal('10.00'),
            unit='units',
            donor_name='Regression Donor',
            relief_camp=self.camp,
            requirement=self.requirement,
            status=Donation.STATUS_CREATED,
        )
        TrackingEvent.objects.create(
            donation=self.donation,
            status=Donation.STATUS_CREATED,
            location='Madurai, Tamil Nadu',
            updated_by_name='Regression Donor',
            remarks='Initial test event',
        )

    def test_sqlite_and_static_media_settings_preserved(self):
        self.assertEqual(settings.DATABASES['default']['ENGINE'], 'django.db.backends.sqlite3')
        self.assertEqual(settings.STATIC_URL, '/static/')
        self.assertEqual(settings.MEDIA_URL, '/media/')

    def test_public_pages_and_static_css_referenced(self):
        home_resp = self.client.get(reverse('donations:home'))
        self.assertEqual(home_resp.status_code, 200)
        self.assertIn('css/style.css', home_resp.content.decode('utf-8'))

        for route_name in (
            'donations:donate',
            'donations:requirements',
            'donations:track',
            'donations:india_analytics',
            'donations:reports',
        ):
            resp = self.client.get(reverse(route_name))
            self.assertEqual(resp.status_code, 200)

    def test_qr_generation_and_pdf_reports_work(self):
        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                self.donation.generate_qr()
                self.donation.save(update_fields=['qr_code'])
                self.assertTrue(bool(self.donation.qr_code.name))
                qr_path = Path(tmp_media) / self.donation.qr_code.name
                self.assertTrue(qr_path.exists())
                self.assertGreater(qr_path.stat().st_size, 0)

        # Public aggregate / requirement PDFs remain accessible publicly
        for pdf_route in (
            'donations:requirement_report_pdf',
            'donations:state_impact_report_pdf',
        ):
            resp = self.client.get(reverse(pdf_route))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp['Content-Type'], 'application/pdf')
            self.assertTrue(resp.content.startswith(b'%PDF'))

        # Coordinator-only PDFs work when authenticated as coordinator
        coord = User.objects.create_user(username='pdf_coord', password='StrongDonor#2026')
        coord.profile.role = UserProfile.ROLE_COORDINATOR
        coord.profile.save()
        self.client.force_login(coord)
        for pdf_route in (
            'donations:donation_report_pdf',
            'donations:audit_report_pdf',
        ):
            resp = self.client.get(reverse(pdf_route))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp['Content-Type'], 'application/pdf')
            self.assertTrue(resp.content.startswith(b'%PDF'))


class ReportAndPrivacySecurityTests(TestCase):
    COORDINATOR_REPORT_ROUTES = (
        'donations:donation_report',
        'donations:donation_report_pdf',
        'donations:audit_report',
        'donations:audit_report_pdf',
        'donations:payment_proofs_report',
        'donations:payment_proofs_report_pdf',
        'donations:delivery_proofs_report',
        'donations:delivery_proofs_report_pdf',
    )
    PUBLIC_REPORT_ROUTES = (
        'donations:requirement_report',
        'donations:requirement_report_pdf',
        'donations:state_impact_report',
        'donations:state_impact_report_pdf',
    )

    @staticmethod
    def _dummy_png(name='proof.png'):
        buf = BytesIO()
        Image.new('RGB', (20, 20), color='blue').save(buf, format='PNG')
        return SimpleUploadedFile(name, buf.getvalue(), content_type='image/png')

    def setUp(self):
        self._media_dir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._override.enable()

        self.camp = ReliefCamp.objects.create(
            name='Coimbatore Relief Camp',
            location='Coimbatore, Tamil Nadu',
            contact='+91 98765 22222',
        )
        self.donor_a = User.objects.create_user(
            username='donor_alpha',
            first_name='Alpha',
            last_name='SecretDonor',
            password='StrongDonor#2026',
        )
        self.donor_b = User.objects.create_user(
            username='donor_beta',
            password='StrongDonor#2026',
        )
        self.camp_mgr = User.objects.create_user(
            username='camp_mgr_user',
            password='StrongDonor#2026',
        )
        self.camp_mgr.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_mgr.profile.camp = self.camp
        self.camp_mgr.profile.save()

        self.coord = User.objects.create_user(
            username='coord_secret_user',
            password='StrongDonor#2026',
        )
        self.coord.profile.role = UserProfile.ROLE_COORDINATOR
        self.coord.profile.save()

        self.superuser = User.objects.create_superuser(
            username='super_admin_reports',
            email='admin@example.com',
            password='StrongAdmin#2026',
        )

        self.donation_a = Donation.objects.create(
            donation_code='DT-2026-8101',
            donor=self.donor_a,
            donor_name='Secret Donor Name',
            donor_email='secret@example.com',
            donor_phone='9999988888',
            donation_type=Donation.TYPE_MONEY,
            amount=Decimal('2500.00'),
            payment_method='UPI',
            relief_camp=self.camp,
            status=Donation.STATUS_DELIVERED,
        )
        self.payment_proof = PaymentProof.objects.create(
            donation=self.donation_a,
            image=self._dummy_png('pay.png'),
            transaction_id='UTR_SECRET_123456',
            detected_amount=Decimal('2500.00'),
            verification_status='VERIFIED',
        )
        self.private_delivery_proof = DeliveryProof.objects.create(
            donation=self.donation_a,
            uploaded_by=self.camp_mgr,
            image=self._dummy_png('private_delivery.png'),
            caption='PRIVATE_GROUND_NOTE',
            verification_status='VERIFIED',
            is_public=False,
        )
        self.public_delivery_proof = DeliveryProof.objects.create(
            donation=self.donation_a,
            uploaded_by=self.camp_mgr,
            image=self._dummy_png('public_delivery.png'),
            caption='PUBLIC_VERIFIED_NOTE',
            verification_status='VERIFIED',
            is_public=True,
        )
        TrackingEvent.objects.create(
            donation=self.donation_a,
            status=Donation.STATUS_CREATED,
            location='Chennai, Tamil Nadu (UPI Payment)',
            updated_by=self.donor_a,
            updated_by_name='Secret Donor Name',
            remarks='Payment proof analyzed. Transaction ID UTR_SECRET_123456 detected (95.00% confidence). Status: OCR Accepted.',
        )
        TrackingEvent.objects.create(
            donation=self.donation_a,
            status=Donation.STATUS_VERIFIED,
            location='Finance & Audit Desk',
            updated_by=self.coord,
            updated_by_name='coord_secret_user',
            remarks='Payment proof transaction ID UTR_SECRET_123456 verified by coordinator.',
        )

    def tearDown(self):
        self._override.disable()
        self._media_dir.cleanup()
        super().tearDown()

    def test_anonymous_cannot_access_coordinator_reports_or_pdfs(self):
        for route_name in self.COORDINATOR_REPORT_ROUTES:
            url = reverse(route_name)
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302, route_name)
            self.assertIn('/login/', resp['Location'])

    def test_donor_and_camp_manager_denied_coordinator_reports_and_pdfs(self):
        for user in (self.donor_a, self.camp_mgr):
            self.client.force_login(user)
            for route_name in self.COORDINATOR_REPORT_ROUTES:
                resp = self.client.get(reverse(route_name))
                self.assertEqual(resp.status_code, 403, f'{user.username} -> {route_name}')

    def test_reports_index_hides_sensitive_cards_from_non_coordinators(self):
        reports_url = reverse('donations:reports')
        for actor in (None, self.donor_a, self.camp_mgr):
            self.client.logout()
            if actor:
                self.client.force_login(actor)
            resp = self.client.get(reports_url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode('utf-8')
            self.assertIn(reverse('donations:requirement_report'), html)
            self.assertIn(reverse('donations:state_impact_report'), html)
            self.assertNotIn(reverse('donations:payment_proofs_report'), html)
            self.assertNotIn(reverse('donations:delivery_proofs_report'), html)
            self.assertNotIn(reverse('donations:audit_report'), html)
            self.assertNotIn(reverse('donations:donation_report'), html)

        self.client.force_login(self.coord)
        resp = self.client.get(reports_url)
        html = resp.content.decode('utf-8')
        self.assertIn(reverse('donations:payment_proofs_report'), html)
        self.assertIn(reverse('donations:delivery_proofs_report'), html)
        self.assertIn(reverse('donations:audit_report'), html)
        self.assertIn(reverse('donations:donation_report'), html)

    def test_coordinator_and_superuser_can_access_all_reports_and_pdfs(self):
        for authorized_user in (self.coord, self.superuser):
            self.client.force_login(authorized_user)
            for route_name in self.COORDINATOR_REPORT_ROUTES + self.PUBLIC_REPORT_ROUTES:
                resp = self.client.get(reverse(route_name))
                self.assertEqual(resp.status_code, 200, f'{authorized_user.username} -> {route_name}')
                if route_name.endswith('_pdf'):
                    self.assertEqual(resp['Content-Type'], 'application/pdf')
                    self.assertTrue(resp.content.startswith(b'%PDF'))
                    if route_name in self.COORDINATOR_REPORT_ROUTES:
                        self.assertEqual(resp['Cache-Control'], 'no-store, private')
                        self.assertEqual(resp['X-Content-Type-Options'], 'nosniff')

    def test_public_aggregate_reports_and_pdfs_remain_accessible(self):
        for actor in (None, self.donor_a, self.camp_mgr, self.coord):
            self.client.logout()
            if actor:
                self.client.force_login(actor)
            for route_name in self.PUBLIC_REPORT_ROUTES:
                resp = self.client.get(reverse(route_name))
                self.assertEqual(resp.status_code, 200, route_name)
                if route_name.endswith('_pdf'):
                    self.assertEqual(resp['Content-Type'], 'application/pdf')
                    self.assertTrue(resp.content.startswith(b'%PDF'))

    def test_idor_prevention_on_private_donation_detail_and_success_receipt(self):
        donor_detail_url = reverse('donations:donor_donation_detail', kwargs={'donation_code': self.donation_a.donation_code})
        success_url = reverse('donations:donation_success', kwargs={'donation_code': self.donation_a.donation_code})
        coord_detail_url = reverse('donations:coordinator_donation_detail', kwargs={'pk': self.donation_a.pk})

        # Anonymous cannot access any private donation endpoint
        for url in (donor_detail_url, success_url, coord_detail_url):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertIn('/login/', resp['Location'])

        # Another donor or camp manager cannot access Donor A's private detail/receipt or coordinator detail
        for other_user in (self.donor_b, self.camp_mgr):
            self.client.force_login(other_user)
            self.assertEqual(self.client.get(donor_detail_url).status_code, 403)
            self.assertEqual(self.client.get(success_url).status_code, 403)
            self.assertEqual(self.client.get(coord_detail_url).status_code, 403)

        # Owner Donor A can access their own detail & receipt, but not coordinator detail
        self.client.force_login(self.donor_a)
        owner_resp = self.client.get(donor_detail_url)
        self.assertEqual(owner_resp.status_code, 200)
        self.assertIn('UTR_SECRET_123456', owner_resp.content.decode('utf-8'))
        self.assertIn('PRIVATE_GROUND_NOTE', owner_resp.content.decode('utf-8'))
        self.assertEqual(self.client.get(success_url).status_code, 200)
        self.assertEqual(self.client.get(coord_detail_url).status_code, 403)

        # Coordinator can access all three
        self.client.force_login(self.coord)
        self.assertEqual(self.client.get(donor_detail_url).status_code, 200)
        self.assertEqual(self.client.get(success_url).status_code, 200)
        self.assertEqual(self.client.get(coord_detail_url).status_code, 200)

    def test_anonymous_session_receipt_preserved_after_donation(self):
        anon_donor_client = Client()
        resp = anon_donor_client.post(
            reverse('donations:donate_material'),
            {
                'campaign': 'Flood Aid',
                'item_name': 'Water Bottles',
                'quantity': '20',
                'unit': 'litres',
                'collection_location': 'Main Hub',
                'state': 'Tamil Nadu',
                'city': 'Chennai',
                'donor_name': 'Guest Donor',
                'donor_email': 'guest@example.com',
                'donor_phone': '9876543210',
            },
        )
        self.assertEqual(resp.status_code, 302)
        receipt_url = resp['Location']
        self.assertEqual(anon_donor_client.get(receipt_url).status_code, 200)

        # A different anonymous client cannot access the guest receipt URL
        other_anon_client = Client()
        other_resp = other_anon_client.get(receipt_url)
        self.assertEqual(other_resp.status_code, 302)
        self.assertIn('/login/', other_resp['Location'])

    def test_public_tracking_preserved_and_protects_payment_and_delivery_info(self):
        track_post = self.client.post(
            reverse('donations:track'),
            {'donation_code': self.donation_a.donation_code},
        )
        track_url = reverse('donations:track_detail', kwargs={'donation_code': self.donation_a.donation_code})
        self.assertRedirects(track_post, track_url)

        resp = self.client.get(track_url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        # Legitimate public tracking info is shown
        self.assertIn(self.donation_a.donation_code, html)
        self.assertIn(self.camp.name, html)
        self.assertIn('PUBLIC_VERIFIED_NOTE', html)

        # Private donor, payment, operator, and private delivery proof info are redacted
        self.assertNotIn('Secret Donor Name', html)
        self.assertNotIn('Alpha SecretDonor', html)
        self.assertNotIn('donor_alpha', html)
        self.assertNotIn('secret@example.com', html)
        self.assertNotIn('9999988888', html)
        self.assertNotIn('UTR_SECRET_123456', html)
        self.assertNotIn('PRIVATE_GROUND_NOTE', html)
        self.assertNotIn('coord_secret_user', html)


class FileUploadSecurityTests(TestCase):
    @staticmethod
    def _make_image_bytes(fmt):
        buf = BytesIO()
        Image.new('RGB', (40, 40), color='navy').save(buf, format=fmt)
        return buf.getvalue()

    @staticmethod
    def _valid_mp4_bytes():
        # Minimal valid ISO BMFF ftyp header + dummy mdat box
        return (
            b'\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41'
            b'\x00\x00\x00\x08mdat'
        )

    @staticmethod
    def _valid_webm_bytes():
        # Minimal EBML header declaring DocType 'webm'
        return b'\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01\x42\xf2\x81\x04\x42\xf3\x81\x08\x42\x82\x84webm\x42\x87\x81\x02'

    def setUp(self):
        self._media_dir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._override.enable()

        self.camp_a = ReliefCamp.objects.create(
            name='Camp Alpha',
            location='Chennai, Tamil Nadu',
            contact='+91 98765 33333',
        )
        self.camp_b = ReliefCamp.objects.create(
            name='Camp Beta',
            location='Madurai, Tamil Nadu',
            contact='+91 98765 44444',
        )
        self.requirement_a = Requirement.objects.create(
            camp=self.camp_a,
            item_name='Rice',
            required_quantity=Decimal('100.00'),
            received_quantity=Decimal('0.00'),
            unit='kg',
            priority='URGENT',
        )

        self.donor_a = User.objects.create_user(username='upload_donor_a', password='StrongDonor#2026')
        self.donor_b = User.objects.create_user(username='upload_donor_b', password='StrongDonor#2026')

        self.camp_mgr_a = User.objects.create_user(username='camp_mgr_a', password='StrongDonor#2026')
        self.camp_mgr_a.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_mgr_a.profile.camp = self.camp_a
        self.camp_mgr_a.profile.save()

        self.camp_mgr_b = User.objects.create_user(username='camp_mgr_b', password='StrongDonor#2026')
        self.camp_mgr_b.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_mgr_b.profile.camp = self.camp_b
        self.camp_mgr_b.profile.save()

        self.camp_mgr_unassigned = User.objects.create_user(username='camp_mgr_none', password='StrongDonor#2026')
        self.camp_mgr_unassigned.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_mgr_unassigned.profile.camp = None
        self.camp_mgr_unassigned.profile.save()

        self.coord = User.objects.create_user(username='upload_coord', password='StrongDonor#2026')
        self.coord.profile.role = UserProfile.ROLE_COORDINATOR
        self.coord.profile.save()

        self.material_donation = Donation.objects.create(
            donation_code='DT-2026-7001',
            donor=self.donor_a,
            donor_name='Donor A',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Rice',
            quantity=Decimal('25.00'),
            unit='kg',
            relief_camp=self.camp_a,
            requirement=self.requirement_a,
            status=Donation.STATUS_DISPATCHED,
        )

    def tearDown(self):
        self._override.disable()
        self._media_dir.cleanup()
        super().tearDown()

    def _money_post_data(self, **overrides):
        data = {
            'campaign': 'Flood Relief',
            'amount': '500',
            'state': 'Tamil Nadu',
            'city': 'Chennai',
            'payment_method': 'UPI',
            'donor_name': 'Donor A',
            'donor_email': 'donora@example.com',
            'donor_phone': '9876543210',
            'transaction_id': 'UTR9876543210',
        }
        data.update(overrides)
        return data

    def test_valid_jpeg_png_and_webp_payment_uploads_with_uuid_and_ocr(self):
        self.client.force_login(self.donor_a)
        cases = [
            ('JPEG', 'receipt.jpeg', 'image/jpeg', '.jpg', 'UTRJPEG12345'),
            ('PNG', 'payment_screenshot.png', 'image/png', '.png', ''),  # tests OCR filename heuristic
            ('WEBP', 'proof.webp', 'image/webp', '.webp', 'UTRWEBP12345'),
        ]
        for idx, (fmt, fname, mime, expected_ext, manual_txn) in enumerate(cases, start=1):
            uploaded = SimpleUploadedFile(fname, self._make_image_bytes(fmt), content_type=mime)
            resp = self.client.post(
                reverse('donations:donate_money'),
                self._money_post_data(transaction_id=manual_txn, payment_screenshot=uploaded),
            )
            self.assertEqual(resp.status_code, 302, f'{fmt} upload failed')

            proof = PaymentProof.objects.order_by('-id').first()
            saved_basename = Path(proof.image.name).name
            self.assertTrue(saved_basename.endswith(expected_ext))
            self.assertNotEqual(saved_basename, fname)
            self.assertTrue((Path(self._media_dir.name) / proof.image.name).is_file())
            if fname == 'payment_screenshot.png':
                # OCR original filename cue preserved despite UUID rename without deterministic UTR fallback
                self.assertIn('Filename: payment_screenshot.png', proof.ocr_text)
                self.assertNotEqual(proof.transaction_id, 'ABC123456789')
                self.assertTrue(proof.transaction_id.startswith('OCR'))
                self.assertEqual(len(proof.transaction_id), 15)

    def test_valid_jpeg_png_webp_and_video_delivery_uploads(self):
        self.client.force_login(self.camp_mgr_a)
        receive_url = reverse('donations:camp_confirm_received', kwargs={'pk': self.material_donation.pk})

        for fmt, fname, mime, expected_ext in (
            ('JPEG', 'delivery.jpg', 'image/jpeg', '.jpg'),
            ('PNG', 'delivery.png', 'image/png', '.png'),
            ('WEBP', 'delivery.webp', 'image/webp', '.webp'),
        ):
            self.material_donation.status = Donation.STATUS_DISPATCHED
            self.material_donation.save(update_fields=['status'])
            img = SimpleUploadedFile(fname, self._make_image_bytes(fmt), content_type=mime)
            resp = self.client.post(receive_url, {'image': img, 'caption': f'{fmt} proof'})
            self.assertRedirects(resp, reverse('donations:camp_dashboard'))
            proof = DeliveryProof.objects.order_by('-id').first()
            self.assertTrue(Path(proof.image.name).name.endswith(expected_ext))
            self.assertNotEqual(Path(proof.image.name).name, fname)

        self.requirement_a.refresh_from_db()
        self.assertEqual(self.requirement_a.received_quantity, Decimal('75.00'))

        # Optional valid MP4 and WebM video uploads
        for vname, vbytes, vmime, vext in (
            ('clip.mp4', self._valid_mp4_bytes(), 'video/mp4', '.mp4'),
            ('clip.webm', self._valid_webm_bytes(), 'video/webm', '.webm'),
        ):
            vfile = SimpleUploadedFile(vname, vbytes, content_type=vmime)
            form = DeliveryProofForm(data={'caption': 'Video delivery'}, files={'video': vfile})
            self.assertTrue(form.is_valid(), form.errors)
            self.assertTrue(form.cleaned_data['video'].name.endswith(vext))
            self.assertNotEqual(form.cleaned_data['video'].name, vname)

    def test_invalid_extensions_executables_svg_html_and_disguised_images_rejected(self):
        self.client.force_login(self.donor_a)
        bad_files = [
            ('payload.exe', b'MZ\x90\x00\x03\x00\x00\x00', 'image/png'),
            ('shell.sh', b'#!/bin/sh\necho pwned\n', 'image/jpeg'),
            ('page.html', b'<!DOCTYPE html><html><script>alert(1)</script></html>', 'image/png'),
            ('vector.svg', b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', 'image/webp'),
            ('anim.gif', self._make_image_bytes('GIF'), 'image/png'),
            ('renamed_exe.png', b'MZ\x90\x00\x03\x00\x00\x00executable', 'image/png'),
            ('renamed_html.jpg', b'<html><body>not an image</body></html>', 'image/jpeg'),
            ('renamed_svg.webp', b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', 'image/webp'),
            ('gif_as_png.png', self._make_image_bytes('GIF'), 'image/png'),
            ('png_as_jpg.jpg', self._make_image_bytes('PNG'), 'image/jpeg'),
            ('corrupted.png', b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRtruncated', 'image/png'),
            ('empty.png', b'', 'image/png'),
        ]
        initial_count = PaymentProof.objects.count()
        for idx, (fname, raw_bytes, mime) in enumerate(bad_files, start=1):
            bad = SimpleUploadedFile(fname, raw_bytes, content_type=mime)
            resp = self.client.post(
                reverse('donations:donate_money'),
                self._money_post_data(transaction_id=f'UTRBAD{idx:05d}', payment_screenshot=bad),
            )
            self.assertEqual(resp.status_code, 200, f'Expected rejection for {fname}')
            self.assertIn('payment_screenshot', resp.context['form'].errors, f'Missing error for {fname}')
            self.assertEqual(PaymentProof.objects.count(), initial_count)

            # Same malicious payloads must be rejected on DeliveryProofForm
            dform = DeliveryProofForm(data={'caption': 'bad'}, files={'image': SimpleUploadedFile(fname, raw_bytes, content_type=mime)})
            self.assertFalse(dform.is_valid(), f'DeliveryProofForm accepted {fname}')
            self.assertIn('image', dform.errors)

    def test_invalid_or_disguised_videos_rejected(self):
        bad_videos = [
            ('malware.exe', b'MZ\x90\x00\x03\x00\x00\x00', 'video/mp4'),
            ('fake_exe.mp4', b'MZ\x90\x00\x03\x00\x00\x00', 'video/mp4'),
            ('fake_html.webm', b'<html><script>alert(1)</script></html>', 'video/webm'),
            ('wrong_ext.avi', self._valid_mp4_bytes(), 'video/mp4'),
            ('webm_as_mp4.mp4', self._valid_webm_bytes(), 'video/mp4'),
            ('mp4_as_webm.webm', self._valid_mp4_bytes(), 'video/webm'),
            ('empty.mp4', b'', 'video/mp4'),
        ]
        for fname, raw_bytes, mime in bad_videos:
            vfile = SimpleUploadedFile(fname, raw_bytes, content_type=mime)
            form = DeliveryProofForm(data={'caption': 'bad video'}, files={'video': vfile})
            self.assertFalse(form.is_valid(), f'Video unexpectedly accepted: {fname}')
            self.assertIn('video', form.errors)

    @override_settings(MAX_IMAGE_UPLOAD_SIZE=64, MAX_VIDEO_UPLOAD_SIZE=32)
    def test_oversized_image_and_video_rejected(self):
        png_bytes = self._make_image_bytes('PNG')
        self.assertGreater(len(png_bytes), 64)
        oversized_img = SimpleUploadedFile('big.png', png_bytes, content_type='image/png')
        form = MoneyDonationForm(
            data=self._money_post_data(transaction_id='UTROVER123'),
            files={'payment_screenshot': oversized_img},
        )
        self.assertFalse(form.is_valid())
        self.assertIn('payment_screenshot', form.errors)

        dform_img = DeliveryProofForm(
            data={'caption': 'too big'},
            files={'image': SimpleUploadedFile('big.png', png_bytes, content_type='image/png')},
        )
        self.assertFalse(dform_img.is_valid())
        self.assertIn('image', dform_img.errors)

        oversized_vid = SimpleUploadedFile('big.mp4', self._valid_mp4_bytes() + (b'\x00' * 100), content_type='video/mp4')
        dform_vid = DeliveryProofForm(data={'caption': 'too big'}, files={'video': oversized_vid})
        self.assertFalse(dform_vid.is_valid())
        self.assertIn('video', dform_vid.errors)

    def test_unsafe_path_traversal_filenames_rejected_or_neutralized(self):
        png_bytes = self._make_image_bytes('PNG')
        for unsafe_name in ('../../evil.png', '..\\evil.png', 'dir/evil.png', 'evil\x00.png'):
            f = SimpleUploadedFile('safe.png', png_bytes, content_type='image/png')
            f._name = unsafe_name
            form = MoneyDonationForm(
                data=self._money_post_data(transaction_id='UTRTRAV123'),
                files={'payment_screenshot': f},
            )
            self.assertFalse(form.is_valid(), f'Unsafe filename accepted: {unsafe_name!r}')
            self.assertIn('payment_screenshot', form.errors)

        # Even if Django's UploadedFile setter strips directory prefix, stored name becomes a safe UUID
        sanitized_upload = SimpleUploadedFile('../../evil.png', png_bytes, content_type='image/png')
        form_ok = MoneyDonationForm(
            data=self._money_post_data(transaction_id='UTRTRAVSAFE'),
            files={'payment_screenshot': sanitized_upload},
        )
        self.assertTrue(form_ok.is_valid(), form_ok.errors)
        cleaned = form_ok.cleaned_data['payment_screenshot']
        self.assertTrue(cleaned.name.endswith('.png'))
        self.assertNotIn('evil', cleaned.name)
        self.assertNotIn('..', cleaned.name)

    def test_unauthorized_delivery_upload_and_cross_camp_enforcement(self):
        receive_url = reverse('donations:camp_confirm_received', kwargs={'pk': self.material_donation.pk})
        img = SimpleUploadedFile('proof.png', self._make_image_bytes('PNG'), content_type='image/png')

        # Anonymous -> redirected to login
        anon_resp = self.client.post(receive_url, {'image': img, 'caption': 'anon'})
        self.assertEqual(anon_resp.status_code, 302)
        self.assertIn('/login/', anon_resp['Location'])

        # Ordinary donor, coordinator (non-camp-manager), unassigned camp manager, and wrong-camp manager -> 403
        for unauthorized in (self.donor_a, self.coord, self.camp_mgr_unassigned, self.camp_mgr_b):
            self.client.force_login(unauthorized)
            img = SimpleUploadedFile('proof.png', self._make_image_bytes('PNG'), content_type='image/png')
            resp = self.client.post(receive_url, {'image': img, 'caption': 'unauth'})
            self.assertEqual(resp.status_code, 403, f'{unauthorized.username} should be forbidden')

        self.assertEqual(DeliveryProof.objects.count(), 0)

    def test_private_media_authorization_and_path_traversal_protection(self):
        # Create payment proof belonging to donor_a via real donation upload
        self.client.force_login(self.donor_a)
        resp = self.client.post(
            reverse('donations:donate_money'),
            self._money_post_data(
                transaction_id='UTRMEDIA123',
                payment_screenshot=SimpleUploadedFile('pay.png', self._make_image_bytes('PNG'), content_type='image/png'),
            ),
        )
        self.assertEqual(resp.status_code, 302)
        payment_proof = PaymentProof.objects.get(transaction_id='UTRMEDIA123')
        pay_url = payment_proof.image.url

        # Create private and public delivery proofs for camp_a / donor_a
        self.client.force_login(self.camp_mgr_a)
        self.client.post(
            reverse('donations:camp_confirm_received', kwargs={'pk': self.material_donation.pk}),
            {
                'image': SimpleUploadedFile('priv.png', self._make_image_bytes('PNG'), content_type='image/png'),
                'video': SimpleUploadedFile('priv.mp4', self._valid_mp4_bytes(), content_type='video/mp4'),
                'caption': 'Private proof',
            },
        )
        priv_delivery = DeliveryProof.objects.order_by('-id').first()
        priv_img_url = priv_delivery.image.url
        priv_vid_url = priv_delivery.video.url

        pub_delivery = DeliveryProof.objects.create(
            donation=self.material_donation,
            uploaded_by=self.camp_mgr_a,
            image=SimpleUploadedFile('pub.png', self._make_image_bytes('PNG'), content_type='image/png'),
            caption='Public verified proof',
            verification_status='VERIFIED',
            is_public=True,
        )
        pub_img_url = pub_delivery.image.url

        # Public unverified proof must stay private
        pub_pending = DeliveryProof.objects.create(
            donation=self.material_donation,
            uploaded_by=self.camp_mgr_a,
            image=SimpleUploadedFile('pending.png', self._make_image_bytes('PNG'), content_type='image/png'),
            caption='Pending public proof',
            verification_status='PENDING',
            is_public=True,
        )
        pending_url = pub_pending.image.url

        # Generate QR code to verify public QR access remains intact
        self.material_donation.generate_qr()
        self.material_donation.save(update_fields=['qr_code'])

        # 1. Anonymous user blocked from private payment & delivery media, allowed on verified public delivery & QR
        self.client.logout()
        pay_basename = Path(payment_proof.image.name).name
        for priv_url in (pay_url, f'/media//payment_proofs/{pay_basename}', priv_img_url, priv_vid_url, pending_url):
            r = self.client.get(priv_url)
            self.assertEqual(r.status_code, 302, priv_url)
            self.assertIn('/login/', r['Location'])

        r_pub = self.client.get(pub_img_url)
        self.assertEqual(r_pub.status_code, 200)
        r_pub.close()

        r_qr = self.client.get(self.material_donation.qr_code.url)
        self.assertEqual(r_qr.status_code, 200)
        r_qr.close()

        # 2. Other donor and wrong-camp manager denied private proofs
        for forbidden_user, target_urls in (
            (self.donor_b, (pay_url, priv_img_url, priv_vid_url, pending_url)),
            (self.camp_mgr_b, (pay_url, priv_img_url, priv_vid_url, pending_url)),
            (self.camp_mgr_a, (pay_url,)),  # camp manager cannot access payment proof
        ):
            self.client.force_login(forbidden_user)
            for u in target_urls:
                self.assertEqual(self.client.get(u).status_code, 403, f'{forbidden_user.username} -> {u}')

        # 3. Assigned camp manager can access their camp's private delivery proofs
        self.client.force_login(self.camp_mgr_a)
        for u in (priv_img_url, priv_vid_url):
            r = self.client.get(u)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r['Cache-Control'], 'no-store, private')
            self.assertEqual(r['X-Content-Type-Options'], 'nosniff')
            r.close()

        # 4. Owning donor and coordinator can access private payment & delivery proofs
        for auth_user in (self.donor_a, self.coord):
            self.client.force_login(auth_user)
            for u in (pay_url, priv_img_url, priv_vid_url):
                r = self.client.get(u)
                self.assertEqual(r.status_code, 200, f'{auth_user.username} -> {u}')
                self.assertEqual(r['Cache-Control'], 'no-store, private')
                self.assertEqual(r['X-Content-Type-Options'], 'nosniff')
                r.close()

        # 5. Path traversal and unauthenticated alternative URL patterns blocked even for coordinators
        self.client.force_login(self.coord)
        for bad_media_url in (
            f'/media/./payment_proofs/{pay_basename}',
            f'/media/payment_proofs/../payment_proofs/{pay_basename}',
            '/media/../../donationtrace/settings.py',
            '/media/other_dir/anything.png',
        ):
            self.assertEqual(self.client.get(bad_media_url).status_code, 403, bad_media_url)


class DonationStatusTransitionTests(TestCase):
    @staticmethod
    def _png_file(name='proof.png'):
        buf = BytesIO()
        Image.new('RGB', (30, 30), color='green').save(buf, format='PNG')
        return SimpleUploadedFile(name, buf.getvalue(), content_type='image/png')

    def setUp(self):
        self._media_dir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._override.enable()

        self.camp_a = ReliefCamp.objects.create(
            name='Transition Camp A',
            location='Chennai, Tamil Nadu',
            contact='+91 98765 55555',
        )
        self.camp_b = ReliefCamp.objects.create(
            name='Transition Camp B',
            location='Salem, Tamil Nadu',
            contact='+91 98765 66666',
        )
        self.requirement = Requirement.objects.create(
            camp=self.camp_a,
            item_name='Water Cans',
            required_quantity=Decimal('100.00'),
            received_quantity=Decimal('10.00'),
            unit='litres',
            priority='URGENT',
        )

        self.donor = User.objects.create_user(username='trans_donor', password='StrongDonor#2026')
        self.coord = User.objects.create_user(username='trans_coord', password='StrongDonor#2026')
        self.coord.profile.role = UserProfile.ROLE_COORDINATOR
        self.coord.profile.save()

        self.camp_mgr_a = User.objects.create_user(username='trans_camp_a', password='StrongDonor#2026')
        self.camp_mgr_a.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_mgr_a.profile.camp = self.camp_a
        self.camp_mgr_a.profile.save()

        self.camp_mgr_b = User.objects.create_user(username='trans_camp_b', password='StrongDonor#2026')
        self.camp_mgr_b.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_mgr_b.profile.camp = self.camp_b
        self.camp_mgr_b.profile.save()

        self.superuser = User.objects.create_superuser(
            username='trans_super', email='super@example.com', password='StrongAdmin#2026'
        )

    def tearDown(self):
        self._override.disable()
        self._media_dir.cleanup()
        super().tearDown()

    def _create_material_donation(self, status=Donation.STATUS_CREATED, camp=None, qty=Decimal('30.00')):
        return Donation.objects.create(
            donation_code=Donation.generate_next_code(),
            donor=self.donor,
            donor_name='Trans Donor',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Water Cans',
            quantity=qty,
            unit='litres',
            relief_camp=camp,
            requirement=self.requirement if camp == self.camp_a else None,
            status=status,
        )

    def _create_money_donation(self, status=Donation.STATUS_CREATED, proof_status='OCR_ACCEPTED', camp=None, with_proof=True):
        donation = Donation.objects.create(
            donation_code=Donation.generate_next_code(),
            donor=self.donor,
            donor_name='Trans Donor',
            donation_type=Donation.TYPE_MONEY,
            amount=Decimal('1000.00'),
            payment_method='UPI',
            relief_camp=camp,
            status=status,
        )
        proof = None
        if with_proof:
            proof = PaymentProof.objects.create(
                donation=donation,
                image=self._png_file('pay.png'),
                transaction_id=f'UTR{donation.donation_code.replace("-", "")}',
                detected_amount=Decimal('1000.00'),
                verification_status=proof_status,
            )
        return donation, proof

    def test_permitted_material_donation_end_to_end_workflow(self):
        self.client.force_login(self.donor)
        resp = self.client.post(
            reverse('donations:donate_material'),
            {
                'campaign': 'Relief Drive',
                'item_name': 'Water Cans',
                'quantity': '30',
                'unit': 'litres',
                'collection_location': 'Hub 1',
                'state': 'Tamil Nadu',
                'city': 'Chennai',
                'relief_camp': self.camp_a.pk,
                'requirement': self.requirement.pk,
                'donor_name': 'Trans Donor',
                'donor_email': 'td@example.com',
                'donor_phone': '9876543210',
            },
        )
        self.assertEqual(resp.status_code, 302)
        donation = Donation.objects.order_by('-id').first()
        self.assertEqual(donation.status, Donation.STATUS_CREATED)

        # Coordinator: VERIFY -> ALLOCATE -> DISPATCH
        self.client.force_login(self.coord)
        self.assertRedirects(
            self.client.post(reverse('donations:coordinator_verify', kwargs={'pk': donation.pk})),
            reverse('donations:coordinator_donation_detail', kwargs={'pk': donation.pk}),
        )
        donation.refresh_from_db()
        self.assertEqual(donation.status, Donation.STATUS_VERIFIED)

        self.assertRedirects(
            self.client.post(reverse('donations:coordinator_allocate', kwargs={'pk': donation.pk}), {'camp_id': self.camp_a.pk}),
            reverse('donations:coordinator_donation_detail', kwargs={'pk': donation.pk}),
        )
        donation.refresh_from_db()
        self.assertEqual(donation.status, Donation.STATUS_ALLOCATED)
        self.assertEqual(donation.relief_camp, self.camp_a)

        self.assertRedirects(
            self.client.post(reverse('donations:coordinator_dispatch', kwargs={'pk': donation.pk})),
            reverse('donations:coordinator_donation_detail', kwargs={'pk': donation.pk}),
        )
        donation.refresh_from_db()
        self.assertEqual(donation.status, Donation.STATUS_DISPATCHED)

        # Camp Manager: RECEIVE -> DELIVERED
        self.client.force_login(self.camp_mgr_a)
        self.assertRedirects(
            self.client.post(
                reverse('donations:camp_confirm_received', kwargs={'pk': donation.pk}),
                {'image': self._png_file('delivered.png'), 'caption': 'Received safely'},
            ),
            reverse('donations:camp_dashboard'),
        )
        donation.refresh_from_db()
        self.requirement.refresh_from_db()
        self.assertEqual(donation.status, Donation.STATUS_DELIVERED)
        self.assertEqual(self.requirement.received_quantity, Decimal('40.00'))
        self.assertEqual(
            list(donation.tracking_events.order_by('timestamp').values_list('status', flat=True)),
            [
                Donation.STATUS_CREATED,
                Donation.STATUS_VERIFIED,
                Donation.STATUS_ALLOCATED,
                Donation.STATUS_DISPATCHED,
                Donation.STATUS_RECEIVED,
                Donation.STATUS_DELIVERED,
            ],
        )

    def test_permitted_money_donation_end_to_end_workflow(self):
        self.client.force_login(self.donor)
        resp = self.client.post(
            reverse('donations:donate_money'),
            {
                'campaign': 'Medical Aid',
                'amount': '1500',
                'state': 'Tamil Nadu',
                'city': 'Chennai',
                'payment_method': 'UPI',
                'donor_name': 'Trans Donor',
                'donor_email': 'td@example.com',
                'donor_phone': '9876543210',
                'transaction_id': 'UTRMONEYFLOW01',
                'payment_screenshot': self._png_file('upi.png'),
            },
        )
        self.assertEqual(resp.status_code, 302)
        proof = PaymentProof.objects.get(transaction_id='UTRMONEYFLOW01')
        donation = proof.donation
        self.assertEqual(donation.status, Donation.STATUS_CREATED)

        # Coordinator verifies payment proof -> donation becomes VERIFIED
        self.client.force_login(self.coord)
        self.assertRedirects(
            self.client.post(reverse('donations:coordinator_verify_payment_proof', kwargs={'pk': proof.pk})),
            reverse('donations:coordinator_dashboard'),
        )
        proof.refresh_from_db()
        donation.refresh_from_db()
        self.assertEqual(proof.verification_status, 'VERIFIED')
        self.assertEqual(donation.status, Donation.STATUS_VERIFIED)

        # Allocate -> Dispatch -> Deliver
        self.client.post(reverse('donations:coordinator_allocate', kwargs={'pk': donation.pk}), {'camp_id': self.camp_a.pk})
        self.client.post(reverse('donations:coordinator_dispatch', kwargs={'pk': donation.pk}))
        donation.refresh_from_db()
        self.assertEqual(donation.status, Donation.STATUS_DISPATCHED)

        self.client.force_login(self.camp_mgr_a)
        self.client.post(
            reverse('donations:camp_confirm_received', kwargs={'pk': donation.pk}),
            {'image': self._png_file('money_delivered.png'), 'caption': 'Supplies procured & distributed'},
        )
        donation.refresh_from_db()
        self.assertEqual(donation.status, Donation.STATUS_DELIVERED)

    def test_permitted_model_collected_transition_and_delivered_terminal_state(self):
        d = self._create_material_donation(status=Donation.STATUS_CREATED)
        d.validate_transition(Donation.STATUS_COLLECTED)
        d.status = Donation.STATUS_COLLECTED
        d.validate_transition(Donation.STATUS_VERIFIED)
        d.status = Donation.STATUS_VERIFIED
        d.validate_transition(Donation.STATUS_ALLOCATED, relief_camp=self.camp_a)
        d.relief_camp = self.camp_a
        d.status = Donation.STATUS_ALLOCATED
        d.validate_transition(Donation.STATUS_DISPATCHED)
        d.status = Donation.STATUS_DISPATCHED
        d.validate_transition(Donation.STATUS_RECEIVED)
        d.status = Donation.STATUS_RECEIVED
        d.validate_transition(Donation.STATUS_DELIVERED)
        d.status = Donation.STATUS_DELIVERED

        for next_st, _ in Donation.STATUS_CHOICES:
            with self.assertRaises(ValidationError):
                d.validate_transition(next_st)

    def test_prohibited_stage_skipping_and_backward_transitions(self):
        # 1. CREATED cannot jump to ALLOCATED, DISPATCHED, or RECEIVED/DELIVERED
        d_created = self._create_material_donation(status=Donation.STATUS_CREATED, camp=self.camp_a)
        self.client.force_login(self.coord)
        for url in (
            reverse('donations:coordinator_allocate', kwargs={'pk': d_created.pk}),
            reverse('donations:coordinator_dispatch', kwargs={'pk': d_created.pk}),
        ):
            r = self.client.post(url, {'camp_id': self.camp_a.pk})
            self.assertEqual(r.status_code, 302)
            d_created.refresh_from_db()
            self.assertEqual(d_created.status, Donation.STATUS_CREATED)
            self.assertEqual(d_created.tracking_events.count(), 0)
            msgs = [m.message for m in get_messages(r.wsgi_request)]
            self.assertTrue(any('Invalid status transition' in m for m in msgs), msgs)

        self.client.force_login(self.camp_mgr_a)
        r_camp = self.client.post(
            reverse('donations:camp_confirm_received', kwargs={'pk': d_created.pk}),
            {'image': self._png_file(), 'caption': 'skip'},
        )
        d_created.refresh_from_db()
        self.assertEqual(d_created.status, Donation.STATUS_CREATED)
        self.assertEqual(d_created.delivery_proofs.count(), 0)
        self.assertTrue(any('Invalid status transition' in m.message for m in get_messages(r_camp.wsgi_request)))

        # 2. VERIFIED cannot re-verify, dispatch directly, or deliver
        d_verified = self._create_material_donation(status=Donation.STATUS_VERIFIED, camp=self.camp_a)
        self.client.force_login(self.coord)
        for url in (
            reverse('donations:coordinator_verify', kwargs={'pk': d_verified.pk}),
            reverse('donations:coordinator_dispatch', kwargs={'pk': d_verified.pk}),
        ):
            self.client.post(url)
            d_verified.refresh_from_db()
            self.assertEqual(d_verified.status, Donation.STATUS_VERIFIED)

        # 3. ALLOCATED cannot skip DISPATCHED directly to RECEIVED/DELIVERED
        d_alloc = self._create_material_donation(status=Donation.STATUS_ALLOCATED, camp=self.camp_a)
        self.client.force_login(self.camp_mgr_a)
        self.client.post(
            reverse('donations:camp_confirm_received', kwargs={'pk': d_alloc.pk}),
            {'image': self._png_file(), 'caption': 'skip dispatch'},
        )
        d_alloc.refresh_from_db()
        self.assertEqual(d_alloc.status, Donation.STATUS_ALLOCATED)
        self.assertEqual(d_alloc.delivery_proofs.count(), 0)

        # 4. DISPATCHED cannot regress to VERIFIED or ALLOCATED or re-dispatch
        d_disp = self._create_material_donation(status=Donation.STATUS_DISPATCHED, camp=self.camp_a)
        self.client.force_login(self.coord)
        for url in (
            reverse('donations:coordinator_verify', kwargs={'pk': d_disp.pk}),
            reverse('donations:coordinator_allocate', kwargs={'pk': d_disp.pk}),
            reverse('donations:coordinator_dispatch', kwargs={'pk': d_disp.pk}),
        ):
            self.client.post(url, {'camp_id': self.camp_a.pk})
            d_disp.refresh_from_db()
            self.assertEqual(d_disp.status, Donation.STATUS_DISPATCHED)

    def test_unverified_payment_blocked_from_verification_dispatch_and_completion(self):
        self.client.force_login(self.coord)
        for proof_status in ('PENDING', 'OCR_ACCEPTED', 'MANUAL_REVIEW'):
            d, _ = self._create_money_donation(status=Donation.STATUS_CREATED, proof_status=proof_status)
            r = self.client.post(reverse('donations:coordinator_verify', kwargs={'pk': d.pk}))
            d.refresh_from_db()
            self.assertEqual(d.status, Donation.STATUS_CREATED)
            msgs = [m.message for m in get_messages(r.wsgi_request)]
            self.assertTrue(any('Payment proof must be VERIFIED' in m for m in msgs), msgs)

        # Missing PaymentProof on money donation also blocked
        d_no_proof, _ = self._create_money_donation(status=Donation.STATUS_CREATED, with_proof=False)
        self.client.post(reverse('donations:coordinator_verify', kwargs={'pk': d_no_proof.pk}))
        d_no_proof.refresh_from_db()
        self.assertEqual(d_no_proof.status, Donation.STATUS_CREATED)

        # Unverified payment already in ALLOCATED/DISPATCHED cannot be dispatched or marked delivered
        d_alloc_unverified, _ = self._create_money_donation(
            status=Donation.STATUS_ALLOCATED, proof_status='MANUAL_REVIEW', camp=self.camp_a
        )
        r_disp = self.client.post(reverse('donations:coordinator_dispatch', kwargs={'pk': d_alloc_unverified.pk}))
        d_alloc_unverified.refresh_from_db()
        self.assertEqual(d_alloc_unverified.status, Donation.STATUS_ALLOCATED)
        self.assertTrue(any('Payment proof must be VERIFIED' in m.message for m in get_messages(r_disp.wsgi_request)))

        d_disp_unverified, _ = self._create_money_donation(
            status=Donation.STATUS_DISPATCHED, proof_status='PENDING', camp=self.camp_a
        )
        self.client.force_login(self.camp_mgr_a)
        r_recv = self.client.post(
            reverse('donations:camp_confirm_received', kwargs={'pk': d_disp_unverified.pk}),
            {'image': self._png_file(), 'caption': 'should fail'},
        )
        d_disp_unverified.refresh_from_db()
        self.assertEqual(d_disp_unverified.status, Donation.STATUS_DISPATCHED)
        self.assertEqual(d_disp_unverified.delivery_proofs.count(), 0)
        self.assertTrue(any('Payment proof must be VERIFIED' in m.message for m in get_messages(r_recv.wsgi_request)))

    def test_rejected_payment_blocked_from_verification_dispatch_and_reverification(self):
        d, proof = self._create_money_donation(status=Donation.STATUS_CREATED, proof_status='OCR_ACCEPTED')
        self.client.force_login(self.coord)

        # Reject payment proof
        r_rej = self.client.post(
            reverse('donations:coordinator_reject_payment_proof', kwargs={'pk': proof.pk}),
            {'rejection_reason': 'Fake UTR reference'},
        )
        self.assertRedirects(r_rej, reverse('donations:coordinator_dashboard'))
        proof.refresh_from_db()
        d.refresh_from_db()
        self.assertEqual(proof.verification_status, 'REJECTED')
        self.assertEqual(d.status, Donation.STATUS_CREATED)

        # Rejected proof cannot be verified afterwards
        r_reverify = self.client.post(reverse('donations:coordinator_verify_payment_proof', kwargs={'pk': proof.pk}))
        proof.refresh_from_db()
        d.refresh_from_db()
        self.assertEqual(proof.verification_status, 'REJECTED')
        self.assertEqual(d.status, Donation.STATUS_CREATED)
        self.assertTrue(any('rejected payment proof' in m.message.lower() for m in get_messages(r_reverify.wsgi_request)))

        # Rejected payment cannot pass coordinator_verify, allocate, dispatch, or camp delivery
        self.client.post(reverse('donations:coordinator_verify', kwargs={'pk': d.pk}))
        d.refresh_from_db()
        self.assertEqual(d.status, Donation.STATUS_CREATED)

        d_alloc_rej, _ = self._create_money_donation(
            status=Donation.STATUS_ALLOCATED, proof_status='REJECTED', camp=self.camp_a
        )
        r_disp_rej = self.client.post(reverse('donations:coordinator_dispatch', kwargs={'pk': d_alloc_rej.pk}))
        d_alloc_rej.refresh_from_db()
        self.assertEqual(d_alloc_rej.status, Donation.STATUS_ALLOCATED)
        self.assertTrue(any('REJECTED' in m.message for m in get_messages(r_disp_rej.wsgi_request)))

        # Even if historically DISPATCHED with REJECTED proof, camp delivery cannot complete
        d_hist_rej, _ = self._create_money_donation(
            status=Donation.STATUS_DISPATCHED, proof_status='REJECTED', camp=self.camp_a
        )
        self.client.force_login(self.camp_mgr_a)
        self.client.post(
            reverse('donations:camp_confirm_received', kwargs={'pk': d_hist_rej.pk}),
            {'image': self._png_file(), 'caption': 'blocked'},
        )
        d_hist_rej.refresh_from_db()
        self.assertEqual(d_hist_rej.status, Donation.STATUS_DISPATCHED)
        self.assertEqual(d_hist_rej.delivery_proofs.count(), 0)

        # Already VERIFIED proof cannot subsequently be rejected
        d_ok, proof_ok = self._create_money_donation(status=Donation.STATUS_VERIFIED, proof_status='VERIFIED')
        self.client.force_login(self.coord)
        self.client.post(reverse('donations:coordinator_reject_payment_proof', kwargs={'pk': proof_ok.pk}))
        proof_ok.refresh_from_db()
        self.assertEqual(proof_ok.verification_status, 'VERIFIED')

    def test_duplicate_delivery_confirmation_prevented(self):
        d = self._create_material_donation(status=Donation.STATUS_DISPATCHED, camp=self.camp_a, qty=Decimal('25.00'))
        receive_url = reverse('donations:camp_confirm_received', kwargs={'pk': d.pk})
        self.client.force_login(self.camp_mgr_a)

        # First confirmation succeeds
        self.client.post(receive_url, {'image': self._png_file('first.png'), 'caption': 'First'})
        d.refresh_from_db()
        self.requirement.refresh_from_db()
        self.assertEqual(d.status, Donation.STATUS_DELIVERED)
        self.assertEqual(d.delivery_proofs.count(), 1)
        self.assertEqual(self.requirement.received_quantity, Decimal('35.00'))
        events_after_first = d.tracking_events.count()

        # Second confirmation must fail cleanly without creating proof or re-incrementing quantity
        r_dup = self.client.post(receive_url, {'image': self._png_file('second.png'), 'caption': 'Duplicate'})
        self.assertRedirects(r_dup, reverse('donations:camp_dashboard'))
        d.refresh_from_db()
        self.requirement.refresh_from_db()
        self.assertEqual(d.status, Donation.STATUS_DELIVERED)
        self.assertEqual(d.delivery_proofs.count(), 1)
        self.assertEqual(self.requirement.received_quantity, Decimal('35.00'))
        self.assertEqual(d.tracking_events.count(), events_after_first)
        self.assertTrue(any('Duplicate delivery' in m.message or 'finalized' in m.message for m in get_messages(r_dup.wsgi_request)))

    def test_unauthorized_and_cross_camp_status_modifications_blocked(self):
        d, proof = self._create_money_donation(status=Donation.STATUS_CREATED, proof_status='OCR_ACCEPTED', camp=self.camp_a)
        d_mat = self._create_material_donation(status=Donation.STATUS_DISPATCHED, camp=self.camp_a)

        coord_urls = (
            reverse('donations:coordinator_verify', kwargs={'pk': d_mat.pk}),
            reverse('donations:coordinator_allocate', kwargs={'pk': d_mat.pk}),
            reverse('donations:coordinator_dispatch', kwargs={'pk': d_mat.pk}),
            reverse('donations:coordinator_verify_payment_proof', kwargs={'pk': proof.pk}),
            reverse('donations:coordinator_reject_payment_proof', kwargs={'pk': proof.pk}),
        )
        # Anonymous -> 302 login
        for u in coord_urls:
            self.assertEqual(self.client.post(u).status_code, 302)

        # Donor and Camp Manager -> 403
        for non_coord in (self.donor, self.camp_mgr_a):
            self.client.force_login(non_coord)
            for u in coord_urls:
                self.assertEqual(self.client.post(u, {'camp_id': self.camp_a.pk}).status_code, 403)

        # Cross-camp Camp Manager (Camp B) cannot confirm delivery for Camp A
        self.client.force_login(self.camp_mgr_b)
        r_cross = self.client.post(
            reverse('donations:camp_confirm_received', kwargs={'pk': d_mat.pk}),
            {'image': self._png_file(), 'caption': 'wrong camp'},
        )
        self.assertEqual(r_cross.status_code, 403)
        d_mat.refresh_from_db()
        self.assertEqual(d_mat.status, Donation.STATUS_DISPATCHED)

    def test_django_admin_enforces_status_transition_validation(self):
        d_mat = self._create_material_donation(status=Donation.STATUS_CREATED)
        d_hist_rej, proof_rej = self._create_money_donation(
            status=Donation.STATUS_DISPATCHED, proof_status='REJECTED', camp=self.camp_a
        )
        self.client.force_login(self.superuser)

        # Invalid status jump in Django Admin is rejected
        admin_don_url = reverse('admin:donations_donation_change', args=[d_mat.pk])
        resp_bad = self.client.post(
            admin_don_url,
            {
                'donation_code': d_mat.donation_code,
                'donation_type': d_mat.donation_type,
                'item_name': d_mat.item_name,
                'quantity': str(d_mat.quantity),
                'unit': d_mat.unit,
                'campaign': d_mat.campaign,
                'country': d_mat.country,
                'state': d_mat.state,
                'city': d_mat.city,
                'status': Donation.STATUS_DISPATCHED,
                'payment_proof-TOTAL_FORMS': '0',
                'payment_proof-INITIAL_FORMS': '0',
                'payment_proof-MIN_NUM_FORMS': '0',
                'payment_proof-MAX_NUM_FORMS': '1000',
                'tracking_events-TOTAL_FORMS': '0',
                'tracking_events-INITIAL_FORMS': '0',
                'tracking_events-MIN_NUM_FORMS': '0',
                'tracking_events-MAX_NUM_FORMS': '1000',
                'delivery_proofs-TOTAL_FORMS': '0',
                'delivery_proofs-INITIAL_FORMS': '0',
                'delivery_proofs-MIN_NUM_FORMS': '0',
                'delivery_proofs-MAX_NUM_FORMS': '1000',
            },
        )
        self.assertEqual(resp_bad.status_code, 200)
        self.assertIn('Invalid status transition', resp_bad.content.decode('utf-8'))
        d_mat.refresh_from_db()
        self.assertEqual(d_mat.status, Donation.STATUS_CREATED)

        # Historical record with REJECTED payment proof can still have unrelated remarks edited when status is unchanged
        admin_hist_url = reverse('admin:donations_donation_change', args=[d_hist_rej.pk])
        resp_hist = self.client.post(
            admin_hist_url,
            {
                'donation_code': d_hist_rej.donation_code,
                'donation_type': d_hist_rej.donation_type,
                'campaign': d_hist_rej.campaign,
                'country': d_hist_rej.country,
                'state': d_hist_rej.state,
                'city': d_hist_rej.city,
                'relief_camp': self.camp_a.pk,
                'status': Donation.STATUS_DISPATCHED,
                'remarks': 'Historical audit note preserved',
                'payment_proof-TOTAL_FORMS': '1',
                'payment_proof-INITIAL_FORMS': '1',
                'payment_proof-MIN_NUM_FORMS': '0',
                'payment_proof-MAX_NUM_FORMS': '1000',
                'payment_proof-0-id': str(proof_rej.pk),
                'payment_proof-0-donation': str(d_hist_rej.pk),
                'payment_proof-0-transaction_id': proof_rej.transaction_id,
                'payment_proof-0-detected_status': proof_rej.detected_status,
                'payment_proof-0-ocr_confidence': str(proof_rej.ocr_confidence),
                'payment_proof-0-verification_status': proof_rej.verification_status,
                'tracking_events-TOTAL_FORMS': '0',
                'tracking_events-INITIAL_FORMS': '0',
                'tracking_events-MIN_NUM_FORMS': '0',
                'tracking_events-MAX_NUM_FORMS': '1000',
                'delivery_proofs-TOTAL_FORMS': '0',
                'delivery_proofs-INITIAL_FORMS': '0',
                'delivery_proofs-MIN_NUM_FORMS': '0',
                'delivery_proofs-MAX_NUM_FORMS': '1000',
            },
        )
        self.assertEqual(resp_hist.status_code, 302)
        d_hist_rej.refresh_from_db()
        self.assertEqual(d_hist_rej.remarks, 'Historical audit note preserved')

        # Re-verifying a REJECTED PaymentProof in Django Admin is blocked
        admin_proof_url = reverse('admin:donations_paymentproof_change', args=[proof_rej.pk])
        resp_proof = self.client.post(
            admin_proof_url,
            {
                'donation': d_hist_rej.pk,
                'transaction_id': proof_rej.transaction_id,
                'detected_status': proof_rej.detected_status,
                'ocr_confidence': str(proof_rej.ocr_confidence),
                'verification_status': 'VERIFIED',
            },
        )
        self.assertEqual(resp_proof.status_code, 200)
        self.assertIn('rejected payment proof', resp_proof.content.decode('utf-8').lower())
        proof_rej.refresh_from_db()
        self.assertEqual(proof_rej.verification_status, 'REJECTED')


class AuthenticationAndSessionSecurityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.password = 'Str0ng!AuthPass2026'
        self.camp = ReliefCamp.objects.create(
            name='Auth Test Camp',
            location='Chennai',
            contact='9876543210',
        )
        self.donor = User.objects.create_user(
            username='auth_donor',
            email='auth_donor@example.com',
            password=self.password,
        )
        self.donor.profile.role = UserProfile.ROLE_DONOR
        self.donor.profile.save()

        self.coordinator = User.objects.create_user(
            username='auth_coord',
            email='auth_coord@example.com',
            password=self.password,
        )
        self.coordinator.profile.role = UserProfile.ROLE_COORDINATOR
        self.coordinator.profile.save()

        self.camp_manager = User.objects.create_user(
            username='auth_camp_mgr',
            email='auth_camp@example.com',
            password=self.password,
        )
        self.camp_manager.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_manager.profile.camp = self.camp
        self.camp_manager.profile.save()

        self.superuser = User.objects.create_superuser(
            username='auth_super',
            email='auth_super@example.com',
            password=self.password,
        )

        self.donation = Donation.objects.create(
            donation_code='AUTH-TEST-01',
            donor=self.donor,
            donor_name='Auth Donor',
            donor_email='auth_donor@example.com',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Blankets',
            quantity=10,
            unit='pcs',
            country='India',
            state='Tamil Nadu',
            city='Chennai',
            relief_camp=self.camp,
        )

    def tearDown(self):
        cache.clear()

    def test_login_next_redirect_validation_get_and_post(self):
        login_url = reverse('donations:login')
        for unsafe_next in [
            'https://evil.com/phish',
            'http://evil.com/',
            '//evil.com/phish',
            '///evil.com',
            '/\\evil.com',
            'javascript:alert(1)',
        ]:
            get_resp = self.client.get(f"{login_url}?next={unsafe_next}")
            self.assertEqual(get_resp.status_code, 200)
            self.assertNotContains(get_resp, f'value="{unsafe_next}"')

            post_resp = self.client.post(
                login_url,
                {
                    'username': self.donor.username,
                    'password': self.password,
                    'next': unsafe_next,
                },
            )
            self.assertRedirects(post_resp, reverse('donations:dashboard'), fetch_redirect_response=False)
            self.client.logout()

        safe_next = reverse('donations:coordinator_dashboard')
        get_safe = self.client.get(f"{login_url}?next={safe_next}")
        self.assertEqual(get_safe.status_code, 200)
        self.assertContains(get_safe, f'<input type="hidden" name="next" value="{safe_next}">', html=False)

        post_safe = self.client.post(
            login_url,
            {
                'username': self.coordinator.username,
                'password': self.password,
                'next': safe_next,
            },
        )
        self.assertRedirects(post_safe, safe_next, fetch_redirect_response=False)

    def test_logout_post_only_csrf_and_session_invalidation(self):
        csrf_client = Client(enforce_csrf_checks=True)
        login_url = reverse('donations:login')
        logout_url = reverse('donations:logout')
        dashboard_url = reverse('donations:dashboard')

        login_page = csrf_client.get(login_url)
        csrf_token = login_page.cookies[settings.CSRF_COOKIE_NAME].value
        resp_login = csrf_client.post(
            login_url,
            {
                'username': self.donor.username,
                'password': self.password,
                'csrfmiddlewaretoken': csrf_token,
            },
        )
        self.assertEqual(resp_login.status_code, 302)
        active_session_key = csrf_client.session.session_key
        self.assertIsNotNone(active_session_key)
        self.assertTrue(Session.objects.filter(session_key=active_session_key).exists())

        # GET /logout/ must fail cleanly with 405 and preserve session
        get_logout = csrf_client.get(logout_url)
        self.assertEqual(get_logout.status_code, 405)
        self.assertEqual(csrf_client.get(dashboard_url).status_code, 200)

        # POST /logout/ without CSRF token is rejected with 403 and session stays valid
        post_no_csrf = csrf_client.post(logout_url, {})
        self.assertEqual(post_no_csrf.status_code, 403)
        self.assertEqual(csrf_client.get(dashboard_url).status_code, 200)

        # Navbar renders a CSRF-protected POST logout form instead of a GET link
        dash_html = csrf_client.get(dashboard_url).content.decode('utf-8')
        self.assertIn(f'<form method="POST" action="{logout_url}"', dash_html)
        self.assertNotIn(f'href="{logout_url}"', dash_html)

        # Valid POST logout invalidates DB session and redirects home
        new_csrf = csrf_client.cookies[settings.CSRF_COOKIE_NAME].value
        post_logout = csrf_client.post(logout_url, {'csrfmiddlewaretoken': new_csrf})
        self.assertRedirects(post_logout, reverse('donations:home'), fetch_redirect_response=False)
        self.assertFalse(Session.objects.filter(session_key=active_session_key).exists())
        self.assertEqual(csrf_client.get(dashboard_url).status_code, 302)

    def test_session_key_rotation_and_cookie_session_settings(self):
        # Create pre-login anonymous session key to simulate pre-auth session state
        self.client.get(reverse('donations:donate_money'))
        session = self.client.session
        session['recent_donation_codes'] = ['PRELOGIN01']
        session.save()
        pre_login_key = session.session_key
        self.assertTrue(Session.objects.filter(session_key=pre_login_key).exists())

        login_resp = self.client.post(
            reverse('donations:login'),
            {'username': self.donor.username, 'password': self.password},
        )
        self.assertEqual(login_resp.status_code, 302)

        post_login_key = self.client.session.session_key
        self.assertNotEqual(post_login_key, pre_login_key)
        self.assertFalse(Session.objects.filter(session_key=pre_login_key).exists())
        self.assertTrue(Session.objects.filter(session_key=post_login_key).exists())

        # Session and HTTPOnly CSRF settings assertions
        self.assertTrue(settings.CSRF_COOKIE_HTTPONLY)
        self.assertTrue(settings.SESSION_COOKIE_HTTPONLY)
        self.assertTrue(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertGreaterEqual(settings.SESSION_COOKIE_AGE, 1)
        self.assertIsInstance(settings.SESSION_EXPIRE_AT_BROWSER_CLOSE, bool)

        get_login = self.client.get(reverse('donations:login'))
        # Already authenticated redirects; test cookie on fresh unauthenticated client
        self.assertEqual(get_login.status_code, 302)
        anon_client = Client()
        csrf_resp = anon_client.get(reverse('donations:login'))
        self.assertTrue(csrf_resp.cookies[settings.CSRF_COOKIE_NAME]['httponly'])

    @override_settings(
        LOGIN_RATE_LIMIT_ENABLED=True,
        LOGIN_RATE_LIMIT_MAX_ATTEMPTS=3,
        LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS=10,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=60,
    )
    def test_login_rate_limiting_cooldown_recovery_and_cache_resilience(self):
        login_url = reverse('donations:login')

        # 3 failed attempts across normalized username variations trigger rate limit
        for variant in [' auth_donor ', 'AUTH_DONOR', 'Auth_Donor']:
            resp = self.client.post(
                login_url,
                {'username': variant, 'password': 'WrongPassword!1'},
            )
            self.assertEqual(resp.status_code, 200)

        # 4th attempt is blocked with 429 even if password is now valid
        blocked_resp = self.client.post(
            login_url,
            {'username': self.donor.username, 'password': self.password},
        )
        self.assertEqual(blocked_resp.status_code, 429)
        self.assertFalse(blocked_resp.wsgi_request.user.is_authenticated)
        msg_texts = " ".join(str(m) for m in get_messages(blocked_resp.wsgi_request)).lower()
        self.assertIn('too many failed login attempts', msg_texts)

        # Spoofed X-Forwarded-For does not bypass IP rate limiting when USE_X_FORWARDED_FOR is False
        spoof_resp = self.client.post(
            login_url,
            {'username': self.donor.username, 'password': self.password},
            HTTP_X_FORWARDED_FOR='203.0.113.99',
        )
        self.assertEqual(spoof_resp.status_code, 429)

        # Another legitimate user/IP is not locked out permanently
        other_ip_client = Client(REMOTE_ADDR='198.51.100.20')
        other_resp = other_ip_client.post(
            login_url,
            {'username': self.coordinator.username, 'password': self.password},
        )
        self.assertRedirects(other_resp, reverse('donations:coordinator_dashboard'), fetch_redirect_response=False)

        # Cooldown expiration restores legitimate login without manual intervention
        cache.clear()
        with override_settings(
            LOGIN_RATE_LIMIT_MAX_ATTEMPTS=2,
            LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS=10,
            LOGIN_RATE_LIMIT_WINDOW_SECONDS=3,
        ):
            for _ in range(2):
                r_fail = self.client.post(
                    login_url,
                    {'username': self.donor.username, 'password': 'WrongPassword!1'},
                )
                self.assertEqual(r_fail.status_code, 200)
            r_locked = self.client.post(
                login_url,
                {'username': self.donor.username, 'password': self.password},
            )
            self.assertEqual(r_locked.status_code, 429)

            time.sleep(3.2)
            recovered_resp = self.client.post(
                login_url,
                {'username': self.donor.username, 'password': self.password},
            )
            self.assertRedirects(recovered_resp, reverse('donations:dashboard'), fetch_redirect_response=False)
            self.client.logout()

        # Cache failure must degrade gracefully without breaking login
        with mock.patch.object(cache, 'get', side_effect=RuntimeError('cache unavailable')), \
                mock.patch.object(cache, 'add', side_effect=RuntimeError('cache unavailable')), \
                mock.patch.object(cache, 'delete', side_effect=RuntimeError('cache unavailable')):
            outage_resp = self.client.post(
                login_url,
                {'username': self.donor.username, 'password': self.password},
            )
            self.assertRedirects(outage_resp, reverse('donations:dashboard'), fetch_redirect_response=False)

    def test_never_cache_headers_on_protected_pages(self):
        self.client.force_login(self.donor)
        donor_urls = [
            reverse('donations:dashboard'),
            reverse('donations:donor_donation_detail', args=[self.donation.donation_code]),
            reverse('donations:donation_success', args=[self.donation.donation_code]),
        ]
        for url in donor_urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            cc = resp['Cache-Control'].lower()
            self.assertIn('no-store', cc)
            self.assertIn('no-cache', cc)
            self.assertIn('private', cc)

        self.client.force_login(self.camp_manager)
        camp_resp = self.client.get(reverse('donations:camp_dashboard'))
        self.assertEqual(camp_resp.status_code, 200)
        self.assertIn('no-store', camp_resp['Cache-Control'].lower())
        self.assertIn('no-cache', camp_resp['Cache-Control'].lower())

        self.client.force_login(self.coordinator)
        coord_urls = [
            reverse('donations:coordinator_dashboard'),
            reverse('donations:coordinator_donation_detail', args=[self.donation.pk]),
            reverse('donations:donation_report'),
            reverse('donations:audit_report'),
            reverse('donations:payment_proofs_report'),
            reverse('donations:delivery_proofs_report'),
        ]
        for url in coord_urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            cc = resp['Cache-Control'].lower()
            self.assertIn('no-store', cc)
            self.assertIn('no-cache', cc)
            self.assertIn('private', cc)

    def test_password_change_validation_and_session_preservation(self):
        self.client.force_login(self.donor)
        dash_html = self.client.get(reverse('donations:dashboard')).content.decode('utf-8')
        change_url = reverse('donations:password_change')
        self.assertIn(change_url, dash_html)

        # Weak password rejected by AUTH_PASSWORD_VALIDATORS
        weak_resp = self.client.post(
            change_url,
            {
                'old_password': self.password,
                'new_password1': 'password123',
                'new_password2': 'password123',
            },
        )
        self.assertEqual(weak_resp.status_code, 200)
        self.donor.refresh_from_db()
        self.assertTrue(self.donor.check_password(self.password))

        # Valid password change updates password AND preserves current session via update_session_auth_hash
        new_password = 'N3w!Str0ngPass#2026'
        ok_resp = self.client.post(
            change_url,
            {
                'old_password': self.password,
                'new_password1': new_password,
                'new_password2': new_password,
            },
        )
        self.assertRedirects(ok_resp, reverse('donations:password_change_done'))
        self.donor.refresh_from_db()
        self.assertTrue(self.donor.check_password(new_password))

        # Same logged-in session stays authenticated (not signed out)
        still_logged_in = self.client.get(reverse('donations:dashboard'))
        self.assertEqual(still_logged_in.status_code, 200)

    def test_password_reset_anti_enumeration_and_confirm_validation(self):
        reset_url = reverse('donations:password_reset')
        done_url = reverse('donations:password_reset_done')

        resp_unknown = self.client.post(reset_url, {'email': 'does_not_exist@example.com'})
        self.assertRedirects(resp_unknown, done_url)
        self.assertEqual(len(mail.outbox), 0)

        resp_known = self.client.post(reset_url, {'email': self.donor.email})
        self.assertRedirects(resp_known, done_url)
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertIn('/password-reset/confirm/', body)

        # Both generic confirmation pages are identical
        done_html = self.client.get(done_url).content.decode('utf-8')
        self.assertIn('If an account exists for the email address you entered', done_html)

        # Follow confirm link, enforce AUTH_PASSWORD_VALIDATORS, and verify post_reset_login=False
        import re as _re
        match = _re.search(r'(/password-reset/confirm/[^\s]+)', body)
        self.assertIsNotNone(match)
        confirm_url = match.group(1)

        # First GET sets internal reset session token and redirects to set-password form URL
        step1 = self.client.get(confirm_url, follow=True)
        self.assertEqual(step1.status_code, 200)
        set_pw_url = step1.redirect_chain[-1][0] if step1.redirect_chain else confirm_url

        # Weak password rejected
        weak_reset = self.client.post(
            set_pw_url,
            {'new_password1': '12345', 'new_password2': '12345'},
        )
        self.assertEqual(weak_reset.status_code, 200)
        self.donor.refresh_from_db()
        self.assertTrue(self.donor.check_password(self.password))

        # Strong password accepted and redirects to complete without auto-login
        reset_pw = 'R3set!Str0ngPass2026'
        ok_reset = self.client.post(
            set_pw_url,
            {'new_password1': reset_pw, 'new_password2': reset_pw},
        )
        self.assertRedirects(ok_reset, reverse('donations:password_reset_complete'))
        self.donor.refresh_from_db()
        self.assertTrue(self.donor.check_password(reset_pw))
        self.assertEqual(self.client.get(reverse('donations:dashboard')).status_code, 302)

    def test_already_authenticated_users_redirect_by_role(self):
        role_cases = [
            (self.donor, reverse('donations:dashboard')),
            (self.coordinator, reverse('donations:coordinator_dashboard')),
            (self.camp_manager, reverse('donations:camp_dashboard')),
            (self.superuser, reverse('donations:coordinator_dashboard')),
        ]
        for user_obj, expected_url in role_cases:
            self.client.force_login(user_obj)
            for auth_url in (reverse('donations:login'), reverse('donations:register')):
                resp = self.client.get(auth_url)
                self.assertRedirects(resp, expected_url, fetch_redirect_response=False)

    def test_admin_link_and_userprofile_admin_restricted_to_superuser(self):
        # Coordinator sees coordinator_dashboard WITHOUT /admin/ button or dropdown link
        self.client.force_login(self.coordinator)
        coord_html = self.client.get(reverse('donations:coordinator_dashboard')).content.decode('utf-8')
        self.assertNotIn('href="/admin/"', coord_html)

        # Superuser DOES see /admin/ button and dropdown link
        self.client.force_login(self.superuser)
        super_html = self.client.get(reverse('donations:coordinator_dashboard')).content.decode('utf-8')
        self.assertIn('href="/admin/"', super_html)

        # Non-superuser staff user even with UserProfile & Donation permissions cannot touch UserProfileAdmin
        staff_user = User.objects.create_user(
            username='staff_non_super',
            email='staff@example.com',
            password=self.password,
            is_staff=True,
            is_superuser=False,
        )
        profile_ct = ContentType.objects.get_for_model(UserProfile)
        donation_ct = ContentType.objects.get_for_model(Donation)
        perms = Permission.objects.filter(
            content_type__in=[profile_ct, donation_ct],
        )
        staff_user.user_permissions.add(*perms)

        self.client.force_login(staff_user)
        # Blocked from viewing, adding, changing, deleting UserProfile in Admin
        self.assertEqual(self.client.get(reverse('admin:donations_userprofile_changelist')).status_code, 403)
        self.assertEqual(self.client.get(reverse('admin:donations_userprofile_add')).status_code, 403)
        self.assertEqual(
            self.client.post(
                reverse('admin:donations_userprofile_change', args=[self.donor.profile.pk]),
                {'user': self.donor.pk, 'role': UserProfile.ROLE_COORDINATOR},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse('admin:donations_userprofile_delete', args=[self.donor.profile.pk]),
                {'post': 'yes'},
            ).status_code,
            403,
        )
        self.donor.profile.refresh_from_db()
        self.assertEqual(self.donor.profile.role, UserProfile.ROLE_DONOR)

        # Authorized non-profile admin functionality (DonationAdmin) still works for permitted staff
        self.assertEqual(self.client.get(reverse('admin:donations_donation_changelist')).status_code, 200)

        # Superuser can view UserProfileAdmin and promote role legitimately
        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(reverse('admin:donations_userprofile_changelist')).status_code, 200)
        promote_resp = self.client.post(
            reverse('admin:donations_userprofile_change', args=[self.donor.profile.pk]),
            {'user': self.donor.pk, 'role': UserProfile.ROLE_COORDINATOR},
        )
        self.assertEqual(promote_resp.status_code, 302)
        self.donor.profile.refresh_from_db()
        self.assertEqual(self.donor.profile.role, UserProfile.ROLE_COORDINATOR)

    def test_audit_password_security_command_safe_and_never_leaks_hashes(self):
        legacy_user = User.objects.create(
            username='legacy_hash_user',
            email='legacy@example.com',
            password='pbkdf2_sha256$1000$testsalt123$YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXo=',
        )
        unknown_user = User.objects.create(
            username='unknown_hash_user',
            email='unknown@example.com',
            password='legacy_md5_style$testsalt$0123456789abcdef',
        )
        unusable_user = User.objects.create(
            username='unusable_pw_user',
            email='unusable@example.com',
        )
        unusable_user.set_unusable_password()
        unusable_user.save()

        out = StringIO()
        call_command('audit_password_security', stdout=out)
        output = out.getvalue()

        self.assertIn('Total accounts scanned:', output)
        self.assertIn('Below-current iteration count: 1', output)
        self.assertIn('Unrecognized hash formats: 1', output)
        self.assertIn(f'User ID {legacy_user.pk}: LOW_ITERATIONS', output)
        self.assertIn(f'User ID {unknown_user.pk}: UNKNOWN_HASHER', output)

        # Must NEVER output hashes, salts, or plaintext credentials
        self.assertNotIn('pbkdf2_sha256$', output)
        self.assertNotIn('testsalt', output)
        self.assertNotIn(self.password, output)
        self.assertNotIn('YWJjZGVm', output)


class AuthorizationAndAccessControlAuditTests(TestCase):
    @staticmethod
    def _png_file(name='proof.png'):
        buf = BytesIO()
        Image.new('RGB', (24, 24), color='teal').save(buf, format='PNG')
        return SimpleUploadedFile(name, buf.getvalue(), content_type='image/png')

    def setUp(self):
        cache.clear()
        self._media_dir = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._media_override.enable()

        self.password = 'AuditStr0ng#2026'
        self.camp_a = ReliefCamp.objects.create(name='Audit Camp Alpha', location='Chennai', contact='9000011111')
        self.camp_b = ReliefCamp.objects.create(name='Audit Camp Beta', location='Madurai', contact='9000022222')
        self.req_camp_a = Requirement.objects.create(
            camp=self.camp_a,
            item_name='Blankets',
            required_quantity=Decimal('100.00'),
            received_quantity=Decimal('10.00'),
            unit='units',
            priority='URGENT',
        )
        self.req_camp_b = Requirement.objects.create(
            camp=self.camp_b,
            item_name='Rice',
            required_quantity=Decimal('50.00'),
            received_quantity=Decimal('5.00'),
            unit='kg',
            priority='HIGH',
        )

        self.donor = User.objects.create_user(username='audit_donor', email='audit_donor@example.com', password=self.password)
        self.coord = User.objects.create_user(username='audit_coord_secret', email='coord@example.com', password=self.password)
        self.coord.profile.role = UserProfile.ROLE_COORDINATOR
        self.coord.profile.save()

        self.camp_mgr_a = User.objects.create_user(username='audit_mgr_a', email='mgra@example.com', password=self.password)
        self.camp_mgr_a.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_mgr_a.profile.camp = self.camp_a
        self.camp_mgr_a.profile.save()

        self.camp_mgr_b = User.objects.create_user(username='audit_mgr_b', email='mgrb@example.com', password=self.password)
        self.camp_mgr_b.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_mgr_b.profile.camp = self.camp_b
        self.camp_mgr_b.profile.save()

        self.superuser = User.objects.create_superuser(
            username='audit_superuser',
            email='super@example.com',
            password=self.password,
        )

    def tearDown(self):
        cache.clear()
        self._media_override.disable()
        self._media_dir.cleanup()
        super().tearDown()

    def test_non_superuser_admin_privilege_escalation_payment_settings_and_immutable_audit(self):
        staff_user = User.objects.create_user(
            username='delegated_staff',
            email='staff@example.com',
            password=self.password,
            is_staff=True,
            is_superuser=False,
        )
        cts = ContentType.objects.get_for_models(User, Group, DonationPaymentSettings, TrackingEvent, Donation)
        perms = Permission.objects.filter(content_type__in=cts.values())
        staff_user.user_permissions.add(*perms)

        donation = Donation.objects.create(
            donation_code='DT-2026-9001',
            donor=self.donor,
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Tents',
            quantity=Decimal('5.00'),
            unit='units',
            state='Tamil Nadu',
            city='Chennai',
            relief_camp=self.camp_a,
        )
        event = TrackingEvent.objects.create(
            donation=donation,
            status=Donation.STATUS_CREATED,
            location='Chennai, Tamil Nadu',
            remarks='Initial immutable log',
        )
        pay_settings = DonationPaymentSettings.objects.create(upi_id='legit-relief@upi', is_active=True)

        self.client.force_login(staff_user)

        # User & Group admin endpoints and password reset for other users are restricted to superusers
        for restricted_url in (
            reverse('admin:auth_user_changelist'),
            reverse('admin:auth_user_add'),
            reverse('admin:auth_user_change', args=[staff_user.pk]),
            reverse('admin:auth_user_password_change', args=[self.superuser.pk]),
            reverse('admin:auth_group_changelist'),
            reverse('admin:donations_donationpaymentsettings_changelist'),
            reverse('admin:donations_donationpaymentsettings_change', args=[pay_settings.pk]),
        ):
            self.assertEqual(self.client.get(restricted_url).status_code, 403, restricted_url)

        self.assertEqual(
            self.client.post(
                reverse('admin:auth_user_change', args=[staff_user.pk]),
                {'username': staff_user.username, 'is_superuser': 'on', 'is_staff': 'on', 'is_active': 'on'},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse('admin:donations_donationpaymentsettings_change', args=[pay_settings.pk]),
                {'upi_id': 'attacker@upi', 'instructions': 'Hijacked', 'is_active': 'on'},
            ).status_code,
            403,
        )
        staff_user.refresh_from_db()
        pay_settings.refresh_from_db()
        self.assertFalse(staff_user.is_superuser)
        self.assertEqual(pay_settings.upi_id, 'legit-relief@upi')

        # TrackingEvent is readable by permitted staff, but immutable (no add/change/delete even for superusers)
        self.assertEqual(self.client.get(reverse('admin:donations_trackingevent_changelist')).status_code, 200)
        for admin_actor in (staff_user, self.superuser):
            self.client.force_login(admin_actor)
            self.assertEqual(self.client.get(reverse('admin:donations_trackingevent_add')).status_code, 403)
            self.assertEqual(
                self.client.post(
                    reverse('admin:donations_trackingevent_change', args=[event.pk]),
                    {'donation': donation.pk, 'status': Donation.STATUS_DELIVERED, 'remarks': 'Tampered'},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse('admin:donations_trackingevent_delete', args=[event.pk]),
                    {'post': 'yes'},
                ).status_code,
                403,
            )

        event.refresh_from_db()
        self.assertEqual(event.status, Donation.STATUS_CREATED)
        self.assertEqual(event.remarks, 'Initial immutable log')

        # Superuser retains authorized access to User, Group, and PaymentSettings admin
        self.client.force_login(self.superuser)
        for super_url in (
            reverse('admin:auth_user_changelist'),
            reverse('admin:auth_group_changelist'),
            reverse('admin:donations_donationpaymentsettings_changelist'),
        ):
            self.assertEqual(self.client.get(super_url).status_code, 200, super_url)

    def test_invalid_admin_donation_and_proof_creation_rejected(self):
        self.client.force_login(self.superuser)
        inline_defaults = {
            'payment_proof-TOTAL_FORMS': '0',
            'payment_proof-INITIAL_FORMS': '0',
            'payment_proof-MIN_NUM_FORMS': '0',
            'payment_proof-MAX_NUM_FORMS': '1000',
            'delivery_proofs-TOTAL_FORMS': '0',
            'delivery_proofs-INITIAL_FORMS': '0',
            'delivery_proofs-MIN_NUM_FORMS': '0',
            'delivery_proofs-MAX_NUM_FORMS': '1000',
            'tracking_events-TOTAL_FORMS': '0',
            'tracking_events-INITIAL_FORMS': '0',
            'tracking_events-MIN_NUM_FORMS': '0',
            'tracking_events-MAX_NUM_FORMS': '1000',
        }

        # Creating pre-delivered money donation in Admin without verified PaymentProof is blocked
        add_url = reverse('admin:donations_donation_add')
        bad_money_data = {
            'donation_code': 'DT-2026-9091',
            'donation_type': Donation.TYPE_MONEY,
            'amount': '1000.00',
            'campaign': 'Flood Aid',
            'country': 'India',
            'state': 'Tamil Nadu',
            'city': 'Chennai',
            'relief_camp': self.camp_a.pk,
            'status': Donation.STATUS_DELIVERED,
            **inline_defaults,
        }
        r_bad_money = self.client.post(add_url, bad_money_data)
        self.assertEqual(r_bad_money.status_code, 200)
        self.assertFalse(Donation.objects.filter(donation_code='DT-2026-9091').exists())

        # Creating Donation in Admin with mismatched camp vs requirement is blocked
        bad_mismatch_data = {
            'donation_code': 'DT-2026-9092',
            'donation_type': Donation.TYPE_MATERIAL,
            'item_name': 'Blankets',
            'quantity': '10.00',
            'unit': 'units',
            'campaign': 'Flood Aid',
            'country': 'India',
            'state': 'Tamil Nadu',
            'city': 'Chennai',
            'relief_camp': self.camp_b.pk,
            'requirement': self.req_camp_a.pk,
            'status': Donation.STATUS_CREATED,
            **inline_defaults,
        }
        r_bad_mismatch = self.client.post(add_url, bad_mismatch_data)
        self.assertEqual(r_bad_mismatch.status_code, 200)
        self.assertFalse(Donation.objects.filter(donation_code='DT-2026-9092').exists())

        # Creating DeliveryProof in Admin on a CREATED donation is blocked
        d_created = Donation.objects.create(
            donation_code='DT-2026-9093',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Blankets',
            quantity=Decimal('10.00'),
            unit='units',
            relief_camp=self.camp_a,
            status=Donation.STATUS_CREATED,
        )
        r_bad_dproof = self.client.post(
            reverse('admin:donations_deliveryproof_add'),
            {
                'donation': d_created.pk,
                'image': self._png_file(),
                'caption': 'Early delivery proof',
                'verification_status': 'VERIFIED',
            },
        )
        self.assertEqual(r_bad_dproof.status_code, 200)
        self.assertEqual(DeliveryProof.objects.filter(donation=d_created).count(), 0)

        # Attaching PaymentProof to a MATERIAL donation in Admin is blocked
        r_bad_pproof = self.client.post(
            reverse('admin:donations_paymentproof_add'),
            {
                'donation': d_created.pk,
                'image': self._png_file('pay.png'),
                'transaction_id': 'INVALIDMAT01',
                'detected_status': 'SUCCESS',
                'ocr_confidence': '90.00',
                'verification_status': 'PENDING',
            },
        )
        self.assertEqual(r_bad_pproof.status_code, 200)
        self.assertFalse(PaymentProof.objects.filter(transaction_id='INVALIDMAT01').exists())

    def test_cross_camp_form_allocation_and_delivery_integrity(self):
        # 1. MaterialDonationForm rejects mismatched camp vs requirement
        form = MaterialDonationForm(data={
            'campaign': 'Relief Drive',
            'item_name': 'Blankets',
            'quantity': '10',
            'unit': 'units',
            'collection_location': 'Hub',
            'state': 'Tamil Nadu',
            'city': 'Chennai',
            'relief_camp': self.camp_b.pk,
            'requirement': self.req_camp_a.pk,
            'donor_name': 'Donor',
            'donor_email': 'donor@example.com',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('relief_camp', form.errors)

        # 2. Coordinator allocate rejects allocating a Camp A requirement donation to Camp B
        d_verified = Donation.objects.create(
            donation_code='DT-2026-9010',
            donor=self.donor,
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Blankets',
            quantity=Decimal('15.00'),
            unit='units',
            requirement=self.req_camp_a,
            status=Donation.STATUS_VERIFIED,
        )
        self.client.force_login(self.coord)
        r_alloc = self.client.post(
            reverse('donations:coordinator_allocate', kwargs={'pk': d_verified.pk}),
            {'camp_id': self.camp_b.pk},
        )
        self.assertRedirects(r_alloc, reverse('donations:coordinator_donation_detail', kwargs={'pk': d_verified.pk}))
        d_verified.refresh_from_db()
        self.assertEqual(d_verified.status, Donation.STATUS_VERIFIED)
        self.assertIsNone(d_verified.relief_camp)

        # 3. Even if an existing DB row has mismatched camp_b + req_camp_a, Camp B confirmation never increments Camp A
        d_mismatched = Donation.objects.create(
            donation_code='DT-2026-9011',
            donor=self.donor,
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Blankets',
            quantity=Decimal('20.00'),
            unit='units',
            relief_camp=self.camp_b,
            requirement=self.req_camp_a,
            status=Donation.STATUS_DISPATCHED,
        )
        self.client.force_login(self.camp_mgr_b)
        r_recv = self.client.post(
            reverse('donations:camp_confirm_received', kwargs={'pk': d_mismatched.pk}),
            {'image': self._png_file(), 'caption': 'Attempt cross-camp req'},
        )
        self.assertRedirects(r_recv, reverse('donations:camp_dashboard'))
        d_mismatched.refresh_from_db()
        self.req_camp_a.refresh_from_db()
        self.assertEqual(d_mismatched.status, Donation.STATUS_DISPATCHED)
        self.assertEqual(self.req_camp_a.received_quantity, Decimal('10.00'))

    def test_stored_xss_escaping_in_analytics_and_dashboard_charts(self):
        xss_item = 'Blankets</script><script>window.__xss=1</script>'
        self.client.post(
            reverse('donations:donate_material'),
            {
                'campaign': 'Relief Drive',
                'item_name': xss_item,
                'quantity': '5',
                'unit': 'units',
                'collection_location': 'Street Hub',
                'state': 'Tamil Nadu',
                'city': 'Chennai',
                'relief_camp': self.camp_a.pk,
                'donor_name': 'Guest Donor',
                'donor_email': 'guest@example.com',
            },
        )

        analytics_resp = self.client.get(reverse('donations:india_analytics'))
        self.assertEqual(analytics_resp.status_code, 200)
        analytics_html = analytics_resp.content.decode('utf-8')
        self.assertNotIn('</script><script>window.__xss=1</script>', analytics_html)
        self.assertIn('id="india-item-labels-data" type="application/json"', analytics_html)
        self.assertIn('\\u003C/script\\u003E', analytics_html)

        self.client.force_login(self.donor)
        Donation.objects.create(
            donation_code='DT-2026-9020',
            donor=self.donor,
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Water',
            quantity=Decimal('5.00'),
            unit='litres',
        )
        dash_html = self.client.get(reverse('donations:dashboard')).content.decode('utf-8')
        self.assertIn('id="donor-chart-type-data" type="application/json"', dash_html)
        self.assertIn('id="donor-chart-status-data" type="application/json"', dash_html)

    def test_public_tracking_sanitizes_addresses_rejection_reasons_and_freeform_remarks(self):
        # 1. Submitting material donation stores generalized city/state on initial TrackingEvent
        self.client.post(
            reverse('donations:donate_material'),
            {
                'campaign': 'Flood Aid',
                'item_name': 'Medical Kits',
                'quantity': '12',
                'unit': 'boxes',
                'collection_location': '42 Private Street Flat 9B',
                'state': 'Kerala',
                'city': 'Kochi',
                'donor_name': 'Private Street Donor',
                'donor_email': 'street@example.com',
            },
        )
        created_donation = Donation.objects.get(item_name='Medical Kits')
        initial_ev = created_donation.tracking_events.first()
        self.assertEqual(initial_ev.location, 'Kochi, Kerala')
        self.assertNotIn('Private Street', initial_ev.location)

        # 2. Even historical TrackingEvents with private remarks/addresses/usernames are sanitized publicly
        TrackingEvent.objects.create(
            donation=created_donation,
            status=Donation.STATUS_COLLECTED,
            location='99 Secret Warehouse Road',
            updated_by=self.coord,
            updated_by_name='audit_coord_secret',
            remarks='Payment proof transaction ID TXN999 rejected: INTERNAL_FRAUD_FLAG',
        )
        TrackingEvent.objects.create(
            donation=created_donation,
            status=Donation.STATUS_VERIFIED,
            location='Internal Desk 4',
            updated_by=self.coord,
            remarks='COORDINATOR_INTERNAL_NOTE_DO_NOT_LEAK',
        )

        track_html = self.client.get(
            reverse('donations:track_detail', args=[created_donation.donation_code])
        ).content.decode('utf-8')

        self.assertIn(created_donation.donation_code, track_html)
        self.assertIn('Kochi, Kerala', track_html)
        self.assertIn('Contribution collected and awaiting verification.', track_html)
        self.assertNotIn('42 Private Street Flat 9B', track_html)
        self.assertNotIn('99 Secret Warehouse Road', track_html)
        self.assertNotIn('INTERNAL_FRAUD_FLAG', track_html)
        self.assertNotIn('COORDINATOR_INTERNAL_NOTE_DO_NOT_LEAK', track_html)
        self.assertNotIn('audit_coord_secret', track_html)
        self.assertNotIn('TXN999', track_html)

    def test_donor_proof_visibility_and_media_authorization(self):
        donation = Donation.objects.create(
            donation_code='DT-2026-9030',
            donor=self.donor,
            donation_type=Donation.TYPE_MONEY,
            amount=Decimal('1500.00'),
            payment_method='UPI',
            relief_camp=self.camp_a,
            status=Donation.STATUS_DELIVERED,
        )
        PaymentProof.objects.create(
            donation=donation,
            image=self._png_file('pay.png'),
            transaction_id='UTRDONORPROOF9030',
            verification_status='VERIFIED',
            reviewed_by=self.coord,
        )
        pending_proof = DeliveryProof.objects.create(
            donation=donation,
            uploaded_by=self.camp_mgr_a,
            image=self._png_file('pending_deliv.png'),
            caption='PENDING_INTERNAL_CAPTION',
            verification_status='PENDING',
            is_public=False,
        )
        rejected_proof = DeliveryProof.objects.create(
            donation=donation,
            uploaded_by=self.camp_mgr_a,
            image=self._png_file('rejected_deliv.png'),
            caption='REJECTED_INTERNAL_CAPTION',
            verification_status='REJECTED',
            is_public=False,
        )

        # With only PENDING & REJECTED delivery proofs, donor sees neither "Verified Proof" nor private media
        self.client.force_login(self.donor)
        dash_before = self.client.get(reverse('donations:dashboard')).content.decode('utf-8')
        self.assertNotIn('Verified Proof', dash_before)

        self.assertEqual(self.client.get(pending_proof.image.url).status_code, 403)
        self.assertEqual(self.client.get(rejected_proof.image.url).status_code, 403)

        detail_before = self.client.get(
            reverse('donations:donor_donation_detail', args=[donation.donation_code])
        ).content.decode('utf-8')
        self.assertNotIn('PENDING_INTERNAL_CAPTION', detail_before)
        self.assertNotIn('REJECTED_INTERNAL_CAPTION', detail_before)
        self.assertNotIn(self.coord.username, detail_before)
        self.assertNotIn(self.camp_mgr_a.username, detail_before)

        # Coordinator & assigned camp manager can still access PENDING/REJECTED media
        for authorized in (self.coord, self.camp_mgr_a):
            self.client.force_login(authorized)
            r_p = self.client.get(pending_proof.image.url)
            self.assertEqual(r_p.status_code, 200)
            r_p.close()

        # Once a VERIFIED delivery proof exists, donor sees ONLY the verified proof & can access its media
        verified_proof = DeliveryProof.objects.create(
            donation=donation,
            uploaded_by=self.camp_mgr_a,
            image=self._png_file('verified_deliv.png'),
            caption='VERIFIED_DELIVERY_CAPTION',
            verification_status='VERIFIED',
            is_public=False,
        )
        self.client.force_login(self.donor)
        dash_after = self.client.get(reverse('donations:dashboard')).content.decode('utf-8')
        self.assertIn('Verified Proof', dash_after)

        detail_after = self.client.get(
            reverse('donations:donor_donation_detail', args=[donation.donation_code])
        ).content.decode('utf-8')
        self.assertIn('VERIFIED_DELIVERY_CAPTION', detail_after)
        self.assertNotIn('PENDING_INTERNAL_CAPTION', detail_after)
        self.assertNotIn('REJECTED_INTERNAL_CAPTION', detail_after)
        self.assertNotIn(self.coord.username, detail_after)
        self.assertNotIn(self.camp_mgr_a.username, detail_after)

        r_ver = self.client.get(verified_proof.image.url)
        self.assertEqual(r_ver.status_code, 200)
        r_ver.close()

    def test_invalid_integer_parameters_return_400_or_404_not_500(self):
        self.assertEqual(self.client.get(reverse('donations:donate_material'), {'requirement_id': 'abc'}).status_code, 400)
        self.assertEqual(self.client.get(reverse('donations:donate_material'), {'requirement_id': '999999'}).status_code, 404)
        self.assertEqual(self.client.get(reverse('donations:donate_material'), {'camp_id': 'abc'}).status_code, 400)
        self.assertEqual(self.client.get(reverse('donations:donate_material'), {'camp_id': '999999'}).status_code, 404)

        d = Donation.objects.create(
            donation_code='DT-2026-9040',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Blankets',
            quantity=Decimal('5.00'),
            unit='units',
            status=Donation.STATUS_VERIFIED,
        )

        # Authorization still wins before parameter validation for non-coordinators
        self.client.force_login(self.donor)
        self.assertEqual(
            self.client.post(reverse('donations:coordinator_allocate', args=[d.pk]), {'camp_id': 'abc'}).status_code,
            403,
        )

        self.client.force_login(self.coord)
        self.assertEqual(
            self.client.post(reverse('donations:coordinator_allocate', args=[d.pk]), {'camp_id': 'abc'}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(reverse('donations:coordinator_allocate', args=[d.pk]), {'camp_id': '999999'}).status_code,
            404,
        )

        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(reverse('donations:camp_dashboard'), {'camp_id': 'abc'}).status_code, 400)
        self.assertEqual(self.client.get(reverse('donations:camp_dashboard'), {'camp_id': '999999'}).status_code, 404)

    def test_post_only_mutation_endpoints_enforce_405_and_csrf(self):
        d = Donation.objects.create(
            donation_code='DT-2026-9050',
            donation_type=Donation.TYPE_MONEY,
            amount=Decimal('500.00'),
            payment_method='UPI',
            relief_camp=self.camp_a,
            status=Donation.STATUS_CREATED,
        )
        pproof = PaymentProof.objects.create(
            donation=d,
            image=self._png_file('p.png'),
            transaction_id='UTRPOSTONLY9050',
            verification_status='OCR_ACCEPTED',
        )
        dproof = DeliveryProof.objects.create(
            donation=d,
            uploaded_by=self.camp_mgr_a,
            image=self._png_file('dp.png'),
            verification_status='PENDING',
        )

        coord_mutation_urls = (
            reverse('donations:coordinator_verify', args=[d.pk]),
            reverse('donations:coordinator_allocate', args=[d.pk]),
            reverse('donations:coordinator_dispatch', args=[d.pk]),
            reverse('donations:coordinator_verify_payment_proof', args=[pproof.pk]),
            reverse('donations:coordinator_reject_payment_proof', args=[pproof.pk]),
            reverse('donations:coordinator_verify_delivery_proof', args=[dproof.pk]),
        )

        self.client.force_login(self.coord)
        for u in coord_mutation_urls:
            self.assertEqual(self.client.get(u).status_code, 405, u)

        self.client.force_login(self.camp_mgr_a)
        receive_url = reverse('donations:camp_confirm_received', args=[d.pk])
        self.assertEqual(self.client.get(receive_url).status_code, 405)

        # Enforce CSRF checks on POST mutations
        csrf_client = Client(enforce_csrf_checks=True)
        login_url = reverse('donations:login')
        csrf_tok = csrf_client.get(login_url).cookies[settings.CSRF_COOKIE_NAME].value
        csrf_client.post(
            login_url,
            {'username': self.coord.username, 'password': self.password, 'csrfmiddlewaretoken': csrf_tok},
        )
        for u in coord_mutation_urls:
            self.assertEqual(csrf_client.post(u, {}).status_code, 403, u)

    @override_settings(
        PASSWORD_RESET_RATE_LIMIT_ENABLED=True,
        PASSWORD_RESET_RATE_LIMIT_MAX_ATTEMPTS=2,
        PASSWORD_RESET_RATE_LIMIT_IP_MAX_ATTEMPTS=10,
        PASSWORD_RESET_RATE_LIMIT_WINDOW_SECONDS=60,
    )
    def test_password_reset_rate_limiting_preserves_anti_enumeration(self):
        reset_url = reverse('donations:password_reset')
        done_url = reverse('donations:password_reset_done')

        # 2 allowed reset requests for known email -> generic 302 redirect
        for _ in range(2):
            r = self.client.post(reset_url, {'email': self.donor.email})
            self.assertRedirects(r, done_url)
        self.assertEqual(len(mail.outbox), 2)

        # 3rd request for same known email is rate-limited with 429 and sends no email
        r_known_limited = self.client.post(reset_url, {'email': self.donor.email})
        self.assertEqual(r_known_limited.status_code, 429)
        self.assertEqual(len(mail.outbox), 2)

        # Same throttle behavior applies identically to unknown email addresses
        for _ in range(2):
            r_unk = self.client.post(reset_url, {'email': 'nonexistent_audit@example.com'})
            self.assertRedirects(r_unk, done_url)
        r_unknown_limited = self.client.post(reset_url, {'email': 'nonexistent_audit@example.com'})
        self.assertEqual(r_unknown_limited.status_code, 429)
        self.assertEqual(
            " ".join(str(m) for m in get_messages(r_known_limited.wsgi_request)),
            " ".join(str(m) for m in get_messages(r_unknown_limited.wsgi_request)),
        )

    def test_dynamic_upi_id_displayed_consistently_on_money_donation_page(self):
        DonationPaymentSettings.objects.all().delete()
        DonationPaymentSettings.objects.create(upi_id='verified-relief@upi', is_active=True)

        resp = self.client.get(reverse('donations:donate_money'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('<code class="fs-6 fw-bold text-primary" id="adminUpiIdDisplay">verified-relief@upi</code>', html)
        self.assertIn('data-upi-id="verified-relief@upi"', html)
        self.assertNotIn('sheiksinth31@okicici', html)


class DatabaseSecurityAndIntegrityTests(TestCase):
    def setUp(self):
        self._media_dir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._override.enable()

        self.donor = User.objects.create_user(
            username='db_donor', email='db_donor@example.com', password='StrongDonor#2026'
        )
        self.coord = User.objects.create_user(
            username='db_coord', email='db_coord@example.com', password='StrongCoord#2026'
        )
        self.coord.profile.role = UserProfile.ROLE_COORDINATOR
        self.coord.profile.phone = '+91 9876543210'
        self.coord.profile.save()

        self.camp_a = ReliefCamp.objects.create(
            name='Chennai Camp Alpha', location='Chennai, Tamil Nadu', contact='+91 98765 00011'
        )
        self.camp_b = ReliefCamp.objects.create(
            name='Madurai Camp Beta', location='Madurai, Tamil Nadu', contact='+91 98765 00022'
        )
        self.camp_mgr_a = User.objects.create_user(
            username='db_mgr_a', email='db_mgra@example.com', password='StrongMgr#2026'
        )
        self.camp_mgr_a.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_mgr_a.profile.camp = self.camp_a
        self.camp_mgr_a.profile.save()

        self.superuser = User.objects.create_superuser(
            username='db_super', email='db_super@example.com', password='StrongSuper#2026'
        )

        self.req_a = Requirement.objects.create(
            camp=self.camp_a,
            item_name='Rice Bags',
            required_quantity=Decimal('100.00'),
            received_quantity=Decimal('0.00'),
            unit='kg',
            priority='HIGH',
        )
        DonationPaymentSettings.objects.all().delete()
        DonationPaymentSettings.objects.create(upi_id='relief@okicici', is_active=True)

    def tearDown(self):
        self._override.disable()
        self._media_dir.cleanup()
        super().tearDown()

    def _png_file(self, filename='proof.png'):
        buf = BytesIO()
        Image.new('RGB', (40, 40), color=(30, 120, 210)).save(buf, format='PNG')
        return SimpleUploadedFile(filename, buf.getvalue(), content_type='image/png')

    def _create_money(self, code, amount=Decimal('500.00'), status=Donation.STATUS_CREATED,
                      txn_id='UTRDB00000001', detected_amount=Decimal('500.00'),
                      proof_status='OCR_ACCEPTED', camp=None, with_proof=True):
        donation = Donation.objects.create(
            donation_code=code,
            donor=self.donor,
            donor_name='DB Donor',
            donor_email='db_donor@example.com',
            donor_phone='9876543210',
            donation_type=Donation.TYPE_MONEY,
            amount=amount,
            payment_method='UPI',
            relief_camp=camp,
            status=status,
        )
        proof = None
        if with_proof:
            proof = PaymentProof.objects.create(
                donation=donation,
                image=self._png_file(f'{code}.png'),
                transaction_id=txn_id,
                detected_amount=detected_amount,
                verification_status=proof_status,
            )
        return donation, proof

    def test_duplicate_verified_txn_blocked_while_unverified_duplicates_coexist(self):
        # Preserve ability for multiple unverified/manual-review duplicates plus ONE verified proof (like historical ABC123456789)
        _, proof_ver = self._create_money(
            'DT-2026-8001', txn_id='ABC123456789', proof_status='VERIFIED', status=Donation.STATUS_VERIFIED
        )
        _, proof_ocr = self._create_money(
            'DT-2026-8002', txn_id='ABC123456789', proof_status='OCR_ACCEPTED', status=Donation.STATUS_CREATED
        )
        d_man, proof_man = self._create_money(
            'DT-2026-8003', txn_id='ABC123456789', proof_status='MANUAL_REVIEW', status=Donation.STATUS_CREATED
        )
        self.assertEqual(PaymentProof.objects.filter(transaction_id='ABC123456789').count(), 3)

        # Coordinator cannot verify a second proof sharing the already-VERIFIED transaction_id
        self.client.force_login(self.coord)
        resp = self.client.post(
            reverse('donations:coordinator_verify_payment_proof', kwargs={'pk': proof_ocr.pk}),
            follow=True,
        )
        self.assertIn('already been verified on another donation', resp.content.decode('utf-8'))
        proof_ocr.refresh_from_db()
        self.assertEqual(proof_ocr.verification_status, 'OCR_ACCEPTED')

        # DB partial UniqueConstraint also enforces uniqueness at database level even if view validation is bypassed
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PaymentProof.objects.filter(pk=proof_man.pk).update(verification_status='VERIFIED')

        # Direct manual duplicate transaction_id submission on donate_money is rejected
        self.client.force_login(self.donor)
        resp_dup_post = self.client.post(
            reverse('donations:donate_money'),
            {
                'campaign': 'Relief Fund',
                'amount': '500',
                'state': 'Tamil Nadu',
                'city': 'Chennai',
                'payment_method': 'UPI',
                'donor_name': 'DB Donor',
                'donor_email': 'db_donor@example.com',
                'donor_phone': '9876543210',
                'transaction_id': 'ABC123456789',
                'payment_screenshot': self._png_file('dup.png'),
            },
        )
        self.assertEqual(resp_dup_post.status_code, 200)
        self.assertIn('already been submitted', resp_dup_post.content.decode('utf-8'))
        self.assertEqual(d_man.status, Donation.STATUS_CREATED)
        self.assertEqual(proof_ver.verification_status, 'VERIFIED')

    def test_ocr_fallback_generates_unique_references_never_hardcoded_constant(self):
        self.client.force_login(self.donor)
        txns = []
        for idx in range(2):
            resp = self.client.post(
                reverse('donations:donate_money'),
                {
                    'campaign': 'Relief Fund',
                    'amount': '750',
                    'state': 'Tamil Nadu',
                    'city': 'Chennai',
                    'payment_method': 'UPI',
                    'donor_name': 'DB Donor',
                    'donor_email': 'db_donor@example.com',
                    'donor_phone': '9876543210',
                    'transaction_id': '',
                    'payment_screenshot': self._png_file('payment_screenshot.png'),
                },
            )
            self.assertEqual(resp.status_code, 302)
            proof = PaymentProof.objects.order_by('-id').first()
            txns.append(proof.transaction_id)
            self.assertNotEqual(proof.transaction_id, 'ABC123456789')
            self.assertTrue(proof.transaction_id.startswith('OCR'))
            self.assertEqual(proof.verification_status, 'OCR_ACCEPTED')
        self.assertEqual(len(set(txns)), 2)

    def test_amount_discrepancy_requires_documented_review_note(self):
        donation, proof = self._create_money(
            'DT-2026-8010',
            amount=Decimal('1000.00'),
            detected_amount=Decimal('450.00'),
            txn_id='UTRMISMATCH001',
            proof_status='OCR_ACCEPTED',
        )
        self.client.force_login(self.coord)

        # Without discrepancy_review_note -> blocked
        r_fail = self.client.post(
            reverse('donations:coordinator_verify_payment_proof', kwargs={'pk': proof.pk}),
            {'from_detail': '1'},
            follow=True,
        )
        self.assertIn('Document a discrepancy review note to verify', r_fail.content.decode('utf-8'))
        proof.refresh_from_db()
        donation.refresh_from_db()
        self.assertEqual(proof.verification_status, 'OCR_ACCEPTED')
        self.assertEqual(donation.status, Donation.STATUS_CREATED)

        # With explicit documented discrepancy_review_note -> permitted and audited
        r_ok = self.client.post(
            reverse('donations:coordinator_verify_payment_proof', kwargs={'pk': proof.pk}),
            {'from_detail': '1', 'discrepancy_review_note': 'Bank statement confirmed full ₹1000 transfer'},
            follow=True,
        )
        self.assertEqual(r_ok.status_code, 200)
        proof.refresh_from_db()
        donation.refresh_from_db()
        self.assertEqual(proof.verification_status, 'VERIFIED')
        self.assertEqual(donation.status, Donation.STATUS_VERIFIED)
        self.assertIn('Bank statement confirmed full', proof.rejection_reason)
        self.assertTrue(
            donation.tracking_events.filter(
                status=Donation.STATUS_VERIFIED,
                remarks__icontains='Bank statement confirmed full',
            ).exists()
        )

    def test_verified_financial_fields_immutable_and_admin_updates_audited(self):
        d_money, proof = self._create_money(
            'DT-2026-8020',
            amount=Decimal('2500.00'),
            detected_amount=Decimal('2500.00'),
            txn_id='UTRFREEZE0001',
            proof_status='VERIFIED',
            status=Donation.STATUS_VERIFIED,
        )
        d_money.amount = Decimal('9999.00')
        with self.assertRaises(ValidationError):
            d_money.full_clean()
        with self.assertRaises(ValidationError):
            d_money.save()

        d_money.refresh_from_db()
        d_money.donor_name = 'Tampered Name'
        with self.assertRaises(ValidationError):
            d_money.save(update_fields=['donor_name'])

        d_money.refresh_from_db()
        proof.transaction_id = 'UTRFREEZE9999'
        with self.assertRaises(ValidationError):
            proof.full_clean()
        with self.assertRaises(ValidationError):
            proof.save()

        proof.refresh_from_db()
        proof.detected_amount = Decimal('10.00')
        with self.assertRaises(ValidationError):
            proof.save(update_fields=['detected_amount'])

        # Authorized Django Admin edit to non-financial remarks succeeds and creates an audit TrackingEvent
        self.client.force_login(self.superuser)
        admin_url = reverse('admin:donations_donation_change', args=[d_money.pk])
        resp = self.client.post(
            admin_url,
            {
                'donation_code': d_money.donation_code,
                'campaign': d_money.campaign,
                'country': d_money.country,
                'state': d_money.state,
                'city': d_money.city,
                'status': Donation.STATUS_VERIFIED,
                'remarks': 'Verified ledger audit note',
                'payment_proof-TOTAL_FORMS': '1',
                'payment_proof-INITIAL_FORMS': '1',
                'payment_proof-MIN_NUM_FORMS': '0',
                'payment_proof-MAX_NUM_FORMS': '1000',
                'payment_proof-0-id': str(proof.pk),
                'payment_proof-0-ocr_confidence': str(proof.ocr_confidence),
                'payment_proof-0-verification_status': proof.verification_status,
                'payment_proof-0-rejection_reason': proof.rejection_reason,
                'tracking_events-TOTAL_FORMS': '0',
                'tracking_events-INITIAL_FORMS': '0',
                'tracking_events-MIN_NUM_FORMS': '0',
                'tracking_events-MAX_NUM_FORMS': '1000',
                'delivery_proofs-TOTAL_FORMS': '0',
                'delivery_proofs-INITIAL_FORMS': '0',
                'delivery_proofs-MIN_NUM_FORMS': '0',
                'delivery_proofs-MAX_NUM_FORMS': '1000',
            },
        )
        self.assertEqual(resp.status_code, 302)
        d_money.refresh_from_db()
        self.assertEqual(d_money.remarks, 'Verified ledger audit note')
        self.assertTrue(
            d_money.tracking_events.filter(remarks__icontains='Authorized Admin update').exists()
        )

    def test_historical_record_deletion_protection_and_cascade_guards(self):
        d_hist, proof_hist = self._create_money(
            'DT-2026-8030',
            txn_id='UTRPROTECT001',
            proof_status='VERIFIED',
            status=Donation.STATUS_DISPATCHED,
            camp=self.camp_a,
        )
        d_hist.requirement = self.req_a
        d_hist.save(update_fields=['requirement'])
        delivery_hist = DeliveryProof.objects.create(
            donation=d_hist, uploaded_by=self.camp_mgr_a, image=self._png_file('deliv.png'), verification_status='VERIFIED'
        )
        event_hist = TrackingEvent.objects.create(
            donation=d_hist, status=Donation.STATUS_VERIFIED, location='Audit', remarks='Locked audit'
        )

        # Model .delete() blocks deletion of historical/locked records and referenced requirements
        with self.assertRaises(ValidationError):
            d_hist.delete()
        with self.assertRaises(ValidationError):
            proof_hist.delete()
        with self.assertRaises(ValidationError):
            delivery_hist.delete()
        with self.assertRaises(ValidationError):
            event_hist.delete()
        with self.assertRaises(ValidationError):
            self.req_a.delete()

        # ORM PROTECT blocks cascading deletion of camp/requirement/donation when historical records exist
        with self.assertRaises(ProtectedError):
            ReliefCamp.objects.filter(pk=self.camp_a.pk).delete()
        with self.assertRaises(ProtectedError):
            Requirement.objects.filter(pk=self.req_a.pk).delete()
        with self.assertRaises(ProtectedError):
            Donation.objects.filter(pk=d_hist.pk).delete()

        # Deleting a donor user preserves Donation record via SET_NULL
        temp_donor = User.objects.create_user(username='temp_hist_donor', password='StrongTemp#2026')
        d_temp = Donation.objects.create(
            donation_code='DT-2026-8031',
            donor=temp_donor,
            donor_name='Temp Donor',
            donation_type=Donation.TYPE_MONEY,
            amount=Decimal('250.00'),
        )
        temp_donor.delete()
        d_temp.refresh_from_db()
        self.assertIsNone(d_temp.donor)
        self.assertEqual(d_temp.donor_name, 'Temp Donor')

        # Django Admin disables delete_selected and rejects delete permission on historical records
        from django.contrib import admin as django_admin
        from django.test import RequestFactory
        rf = RequestFactory()
        req = rf.get('/admin/')
        req.user = self.superuser

        for model_cls, obj in (
            (Donation, d_hist),
            (PaymentProof, proof_hist),
            (DeliveryProof, delivery_hist),
            (TrackingEvent, event_hist),
            (Requirement, self.req_a),
            (ReliefCamp, self.camp_a),
        ):
            model_admin = django_admin.site._registry[model_cls]
            self.assertNotIn('delete_selected', model_admin.get_actions(req) or {})
            self.assertFalse(model_admin.has_delete_permission(req, obj))

    def test_negative_zero_financial_values_quantities_ocr_and_validators(self):
        # Negative and zero MONEY amounts
        for bad_amt in (Decimal('0.00'), Decimal('-50.00')):
            d = Donation(
                donation_code=f'DT-2026-BAD-{abs(int(bad_amt))}',
                donation_type=Donation.TYPE_MONEY,
                amount=bad_amt,
                donor_phone='9876543210',
            )
            with self.assertRaises(ValidationError):
                d.full_clean()
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    d.save()

        # Negative/zero MATERIAL quantity
        for bad_qty in (Decimal('0.00'), Decimal('-5.00')):
            d_m = Donation(
                donation_code=f'DT-2026-BMAT-{abs(int(bad_qty))}',
                donation_type=Donation.TYPE_MATERIAL,
                item_name='Blankets',
                quantity=bad_qty,
                unit='pcs',
            )
            with self.assertRaises(ValidationError):
                d_m.full_clean()
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    d_m.save()

        # Forms reject negative/zero/invalid phone values
        money_form = MoneyDonationForm(
            data={
                'campaign': 'Relief',
                'amount': '-100',
                'state': 'Tamil Nadu',
                'city': 'Chennai',
                'donor_phone': 'invalid-phone!!',
            },
            files={'payment_screenshot': self._png_file()},
        )
        self.assertFalse(money_form.is_valid())
        self.assertIn('amount', money_form.errors)
        self.assertIn('donor_phone', money_form.errors)

        # Requirement validation + DB constraints (required > 0, 0 <= received <= required, CI uniqueness per camp)
        bad_req = Requirement(camp=self.camp_a, item_name='Blankets', required_quantity=Decimal('0.00'))
        with self.assertRaises(ValidationError):
            bad_req.full_clean()
        over_req = Requirement(
            camp=self.camp_a, item_name='Blankets', required_quantity=Decimal('10.00'), received_quantity=Decimal('12.00')
        )
        with self.assertRaises(ValidationError):
            over_req.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                over_req.save()

        dup_ci_req = Requirement(camp=self.camp_a, item_name='rice bags', required_quantity=Decimal('20.00'))
        with self.assertRaises(ValidationError):
            dup_ci_req.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                dup_ci_req.save()

        # PaymentProof OCR confidence boundaries and detected_amount > 0 + UPI ID format
        d_ok, _ = self._create_money('DT-2026-8040', with_proof=False)
        bad_proof = PaymentProof(
            donation=d_ok,
            image=self._png_file(),
            transaction_id='UTROCRBOUND01',
            detected_amount=Decimal('0.00'),
            ocr_confidence=Decimal('120.00'),
        )
        with self.assertRaises(ValidationError):
            bad_proof.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                bad_proof.save()

        bad_upi = DonationPaymentSettings(upi_id='invalid upi id', is_active=False)
        with self.assertRaises(ValidationError):
            bad_upi.full_clean()

    def test_active_payment_settings_uniqueness_enforced(self):
        # SetUp already created 1 active setting
        second_active = DonationPaymentSettings(upi_id='second@okicici', is_active=True)
        with self.assertRaises(ValidationError):
            second_active.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                second_active.save()

        # Inactive configuration is allowed
        inactive = DonationPaymentSettings(upi_id='backup@okicici', is_active=False)
        inactive.full_clean()
        inactive.save()
        self.assertEqual(DonationPaymentSettings.get_active_settings().upi_id, 'relief@okicici')

    def test_donation_code_collision_retry_handling(self):
        year = Donation.generate_next_code().split('-')[1]
        existing_code = f"DT-{year}-0900"
        next_code = f"DT-{year}-0901"
        Donation.objects.create(
            donation_code=existing_code,
            donation_type=Donation.TYPE_MONEY,
            amount=Decimal('100.00'),
        )
        d_retry = Donation(
            donation_type=Donation.TYPE_MONEY,
            amount=Decimal('200.00'),
            donor_name='Collision Retry',
        )
        with mock.patch.object(
            Donation, 'generate_next_code', side_effect=[existing_code, existing_code, next_code]
        ):
            d_retry.save_with_unique_code(max_attempts=5)

        self.assertIsNotNone(d_retry.pk)
        self.assertEqual(d_retry.donation_code, next_code)

    def test_outstanding_pledges_and_atomic_delivery_prevent_over_fulfillment(self):
        # Pledging 70 kg leaves only 30 kg available even while still in CREATED status
        self.client.force_login(self.donor)
        r1 = self.client.post(
            reverse('donations:donate_material'),
            {
                'campaign': 'Food Drive',
                'item_name': 'Rice Bags',
                'quantity': '70',
                'unit': 'kg',
                'collection_location': 'Hub',
                'state': 'Tamil Nadu',
                'city': 'Chennai',
                'relief_camp': self.camp_a.pk,
                'requirement': self.req_a.pk,
                'donor_name': 'Pledge One',
                'donor_phone': '9876543210',
            },
        )
        self.assertEqual(r1.status_code, 302)
        self.assertEqual(self.req_a.available_remaining_quantity, Decimal('30.00'))

        # Trying to pledge another 40 kg (total 110 > 100 required) is rejected
        r2 = self.client.post(
            reverse('donations:donate_material'),
            {
                'campaign': 'Food Drive',
                'item_name': 'Rice Bags',
                'quantity': '40',
                'unit': 'kg',
                'collection_location': 'Hub',
                'state': 'Tamil Nadu',
                'city': 'Chennai',
                'relief_camp': self.camp_a.pk,
                'requirement': self.req_a.pk,
                'donor_name': 'Pledge Two',
                'donor_phone': '9876543210',
            },
        )
        self.assertEqual(r2.status_code, 200)
        self.assertIn('exceed', r2.content.decode('utf-8').lower())

        # Now simulate another donation having already pushed received_quantity to 80 kg,
        # then a DISPATCHED donation of 40 kg tries camp_confirm_received -> atomic guard blocks over-fulfillment.
        Requirement.objects.filter(pk=self.req_a.pk).update(received_quantity=Decimal('80.00'))
        d_over = Donation.objects.create(
            donation_code='DT-2026-8050',
            donor=self.donor,
            donor_name='Over Test',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Rice Bags',
            quantity=Decimal('40.00'),
            unit='kg',
            relief_camp=self.camp_a,
            requirement=self.req_a,
            status=Donation.STATUS_DISPATCHED,
        )
        self.client.force_login(self.camp_mgr_a)
        r_over = self.client.post(
            reverse('donations:camp_confirm_received', kwargs={'pk': d_over.pk}),
            {'image': self._png_file('over.png'), 'caption': 'Attempt over-fulfill'},
            follow=True,
        )
        self.assertIn('received quantity would exceed target', r_over.content.decode('utf-8'))
        d_over.refresh_from_db()
        self.req_a.refresh_from_db()
        self.assertEqual(d_over.status, Donation.STATUS_DISPATCHED)
        self.assertEqual(self.req_a.received_quantity, Decimal('80.00'))
        self.assertFalse(DeliveryProof.objects.filter(donation=d_over).exists())

    def test_historical_compatibility_sqlite_pragmas_env_config_and_backup_security(self):
        # 1. SQLite foreign keys enforced cleanly on active test connection
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA foreign_keys;')
            self.assertEqual(cursor.fetchone()[0], 1)

        # 2. Legacy patterns (DISPATCHED with REJECTED proof, MONEY without PaymentProof) work cleanly
        d_legacy_rej, _ = self._create_money(
            'DT-2026-0010-SIM',
            status=Donation.STATUS_DISPATCHED,
            proof_status='REJECTED',
            txn_id='UTRLEG01',
            camp=self.camp_a,
        )
        d_legacy_noproof, _ = self._create_money(
            'DT-2026-0001-SIM',
            status=Donation.STATUS_VERIFIED,
            with_proof=False,
        )
        self.client.force_login(self.donor)
        self.assertEqual(
            self.client.get(reverse('donations:donor_donation_detail', kwargs={'donation_code': d_legacy_rej.donation_code})).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse('donations:donor_donation_detail', kwargs={'donation_code': d_legacy_noproof.donation_code})).status_code,
            200,
        )
        self.client.force_login(self.coord)
        self.assertEqual(self.client.get(reverse('donations:payment_proofs_report')).status_code, 200)

        # 3. Protected media endpoint never exposes database files or backups
        for bad_path in ('/media/db.sqlite3', '/media/../backups/dump.sql', '/media/backups/db.sqlite3'):
            self.assertEqual(self.client.get(bad_path).status_code, 403)

        # 4. PostgreSQL DB_ENGINE settings configuration and invalid engine rejection
        env_pg = {
            **os.environ,
            'DJANGO_SETTINGS_MODULE': 'donationtrace.settings',
            'SECRET_KEY': get_random_secret_key(),
            'DEBUG': 'False',
            'ALLOWED_HOSTS': 'app.donationtrace.org',
            'DB_ENGINE': 'postgresql',
            'DB_NAME': 'donationtrace_prod',
            'DB_USER': 'dt_prod_user',
            'DB_PASSWORD': 'prod-password-example',
            'DB_HOST': '10.0.0.5',
            'DB_PORT': '5432',
        }
        proc_pg = subprocess.run(
            [
                sys.executable,
                '-c',
                'import json; from django.conf import settings; '
                'print(json.dumps({"engine": settings.DATABASES["default"]["ENGINE"], '
                '"name": settings.DATABASES["default"]["NAME"], '
                '"sslmode": settings.DATABASES["default"]["OPTIONS"].get("sslmode")}))',
            ],
            cwd=str(settings.BASE_DIR),
            env=env_pg,
            capture_output=True,
            text=True,
            check=True,
        )
        pg_cfg = json.loads(proc_pg.stdout.strip().splitlines()[-1])
        self.assertEqual(pg_cfg['engine'], 'django.db.backends.postgresql')
        self.assertEqual(pg_cfg['name'], 'donationtrace_prod')
        self.assertEqual(pg_cfg['sslmode'], 'require')

        env_bad_db = {**env_pg, 'DB_ENGINE': 'mysql_unsupported'}
        proc_bad = subprocess.run(
            [sys.executable, '-c', 'from django.conf import settings; print(settings.DATABASES)'],
            cwd=str(settings.BASE_DIR),
            env=env_bad_db,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc_bad.returncode, 0)
        self.assertIn('Unsupported DB_ENGINE', proc_bad.stderr)

        # 5. Backup exclusions and documentation verified
        gitignore_text = (settings.BASE_DIR / '.gitignore').read_text(encoding='utf-8')
        for pattern in ('backups/', '*.db', '*.sql', '*.bak', '*.dump'):
            self.assertIn(pattern, gitignore_text)
        readme_text = (settings.BASE_DIR / 'README.md').read_text(encoding='utf-8')
        self.assertIn('Backup & Recovery', readme_text)


class PdfXmlInjectionAndErrorProtectionTests(TestCase):
    def setUp(self):
        self._media_dir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._override.enable()

        self.coord = User.objects.create_user(
            username='pdf_coord_sec', email='pdf_coord@example.com', password='StrongCoord#2026'
        )
        self.coord.profile.role = UserProfile.ROLE_COORDINATOR
        self.coord.profile.save()

        self.camp = ReliefCamp.objects.create(
            name='Relief & Care <Camp> "A"',
            location='Chennai — Sector 1',
            contact='+91 98765 00099',
        )
        self.req = Requirement.objects.create(
            camp=self.camp,
            item_name='<font color="red">injected</font>',
            required_quantity=Decimal('100.00'),
            received_quantity=Decimal('25.00'),
            unit='units',
            priority='HIGH',
        )

    def tearDown(self):
        self._override.disable()
        self._media_dir.cleanup()
        super().tearDown()

    def _png_file(self, filename='proof.png'):
        buf = BytesIO()
        Image.new('RGB', (32, 32), color=(40, 140, 220)).save(buf, format='PNG')
        return SimpleUploadedFile(filename, buf.getvalue(), content_type='image/png')

    def test_pdf_escapes_malicious_markup_unicode_and_preserves_static_formatting(self):
        from reportlab.platypus import Paragraph as RLParagraph
        from . import report as report_mod

        unclosed_bold = '<b>unclosed'
        phish_link = '<a href="https://evil.com">phishing</a>'
        red_font = '<font color="red">injected</font>'
        amp_text = 'Flood & Relief Aid'
        unicode_text = 'José — Café ₹1,000 தமிழ்'

        d1 = Donation.objects.create(
            donation_code='DT-2026-PDF1',
            donor_name=phish_link,
            donation_type=Donation.TYPE_MATERIAL,
            item_name=unclosed_bold,
            quantity=Decimal('10.00'),
            unit='boxes',
            campaign=f'{amp_text} {phish_link}',
            state='Tamil Nadu',
            city=unicode_text,
            relief_camp=self.camp,
            requirement=self.req,
            status=Donation.STATUS_DELIVERED,
        )
        d2 = Donation.objects.create(
            donation_code='DT-2026-PDF2',
            donor_name=unicode_text,
            donation_type=Donation.TYPE_MONEY,
            amount=Decimal('500.00'),
            campaign=red_font,
            state='Kerala',
            city='Kochi',
            status=Donation.STATUS_VERIFIED,
        )
        PaymentProof.objects.create(
            donation=d2,
            image=self._png_file('p.png'),
            transaction_id=amp_text,
            detected_amount=Decimal('500.00'),
            verification_status='VERIFIED',
        )
        DeliveryProof.objects.create(
            donation=d1,
            uploaded_by=self.coord,
            image=self._png_file('d.png'),
            caption=f'{unclosed_bold} {red_font} {unicode_text}',
            verification_status='VERIFIED',
        )
        TrackingEvent.objects.create(
            donation=d1,
            status=Donation.STATUS_VERIFIED,
            location=phish_link,
            updated_by=self.coord,
            remarks=f'{unclosed_bold} & {red_font}',
        )

        # Spy on Paragraph instantiation across all live PDF HTTP endpoints
        captured = []

        def _spy_paragraph(text, style, *args, **kwargs):
            p = RLParagraph(text, style, *args, **kwargs)
            captured.append((text, p.getPlainText(), [f.__dict__.copy() for f in getattr(p, 'frags', [])]))
            return p

        self.client.force_login(self.coord)
        with mock.patch.object(report_mod, 'Paragraph', side_effect=_spy_paragraph):
            for route_name in (
                'donations:donation_report_pdf',
                'donations:requirement_report_pdf',
                'donations:audit_report_pdf',
                'donations:payment_proofs_report_pdf',
                'donations:delivery_proofs_report_pdf',
                'donations:state_impact_report_pdf',
            ):
                resp = self.client.get(reverse(route_name))
                self.assertEqual(resp.status_code, 200, route_name)
                self.assertEqual(resp['Content-Type'], 'application/pdf')
                self.assertTrue(resp.content.startswith(b'%PDF'), route_name)
                self.assertNotIn(b'/URI', resp.content, f'Active PDF URI link injected in {route_name}')

        plain_texts = [plain for _, plain, _ in captured]
        # Malicious payloads rendered strictly as literal plain text
        self.assertTrue(any(unclosed_bold in t for t in plain_texts))
        self.assertTrue(any(phish_link in t for t in plain_texts))
        self.assertTrue(any(red_font in t for t in plain_texts))
        self.assertTrue(any(amp_text in t for t in plain_texts))
        self.assertTrue(any(unicode_text in t for t in plain_texts))

        # No dynamic cell gained injected link, red color, bold, or markup tags
        for raw_markup, plain, frags in captured:
            if any(marker in plain for marker in (unclosed_bold, phish_link, red_font)):
                self.assertNotIn('<a ', raw_markup)
                self.assertNotIn('<font ', raw_markup)
                for frag in frags:
                    self.assertEqual(frag.get('__tag__'), 'para')
                    self.assertFalse(frag.get('link'))
                    self.assertEqual(frag.get('bold', 0), 0)
                    self.assertLess(frag['textColor'].red, 0.5)

        # Existing legitimate static bold formatting on summary metrics is preserved
        summary_entries = [frags for _, plain, frags in captured if 'Total Records:' in plain]
        self.assertTrue(summary_entries)
        self.assertTrue(any(f.get('bold') == 1 and f.get('fontName') == 'Helvetica-Bold' for f in summary_entries[0]))

    def test_pdf_generators_handle_empty_none_and_control_chars_safely(self):
        from types import SimpleNamespace
        from .report import (
            generate_audit_pdf,
            generate_delivery_proofs_pdf,
            generate_donations_pdf,
            generate_payment_proofs_pdf,
            generate_requirements_pdf,
            generate_state_impact_pdf,
        )

        class FakeQS(list):
            def count(self):
                return len(self)

            def filter(self, **kwargs):
                return FakeQS()

        none_donation = SimpleNamespace(
            donation_code=None,
            get_donation_type_display=lambda: None,
            donation_type='MATERIAL',
            amount=None,
            quantity=None,
            unit=None,
            item_name='',
            campaign=None,
            relief_camp=SimpleNamespace(name=''),
            get_status_display=lambda: '',
            created_at=None,
            display_item_or_amount='',
        )
        none_req = SimpleNamespace(
            camp=SimpleNamespace(name=None),
            item_name='',
            required_quantity=None,
            received_quantity=None,
            remaining_quantity=None,
            unit=None,
            get_priority_display=lambda: None,
            is_fulfilled=False,
            progress_percentage=0,
        )
        none_event = SimpleNamespace(
            timestamp=None,
            donation=SimpleNamespace(donation_code=None),
            get_status_display=lambda: '',
            location=None,
            updated_by=None,
            updated_by_name='',
            remarks='<b>unclosed\x00 & <font color="red">x</font>',
        )
        none_payment = SimpleNamespace(
            donation=SimpleNamespace(donation_code=None, amount=None, donor_name=None, donor=None),
            detected_amount=None,
            transaction_id='',
            ocr_confidence=None,
            get_verification_status_display=lambda: '',
            uploaded_at=None,
        )
        none_delivery = SimpleNamespace(
            donation=none_donation,
            uploaded_by=None,
            get_verification_status_display=lambda: None,
            caption=None,
            uploaded_at=None,
        )

        buffers = [
            generate_donations_pdf(FakeQS([none_donation])),
            generate_requirements_pdf(FakeQS([none_req])),
            generate_audit_pdf(FakeQS([none_event])),
            generate_payment_proofs_pdf(FakeQS([none_payment])),
            generate_delivery_proofs_pdf(FakeQS([none_delivery])),
            generate_state_impact_pdf([
                {'state': None, 'count': None, 'money': None, 'materials': None},
                {'state': '', 'count': 0, 'money': 0, 'materials': 0},
            ]),
        ]
        for buf in buffers:
            raw = buf.getvalue()
            self.assertTrue(raw.startswith(b'%PDF'))
            self.assertNotIn(b'/URI', raw)


class AdminLoginRateLimitingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.password = 'Str0ng!Adm1nPass2026'
        self.admin_login_url = reverse('admin:login')
        self.user_login_url = reverse('donations:login')
        self.superuser = User.objects.create_superuser(
            username='admin_root',
            email='admin_root@example.com',
            password=self.password,
        )
        self.staff_user = User.objects.create_user(
            username='admin_staff',
            email='admin_staff@example.com',
            password=self.password,
            is_staff=True,
        )
        self.donor_user = User.objects.create_user(
            username='admin_donor',
            email='admin_donor@example.com',
            password=self.password,
        )
        UserProfile.objects.update_or_create(
            user=self.donor_user,
            defaults={'role': 'DONOR'},
        )

    def tearDown(self):
        cache.clear()

    def test_admin_login_route_uses_rate_limited_view_and_no_cache_headers(self):
        from .views import admin_login

        self.assertEqual(self.admin_login_url, '/admin/login/')
        match = resolve(self.admin_login_url)
        self.assertIs(match.func, admin_login)

        get_resp = self.client.get(self.admin_login_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertIn('no-store', get_resp['Cache-Control'].lower())

    @override_settings(
        LOGIN_RATE_LIMIT_ENABLED=True,
        LOGIN_RATE_LIMIT_MAX_ATTEMPTS=3,
        LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS=10,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=60,
        USE_X_FORWARDED_FOR=False,
    )
    def test_repeated_failed_admin_logins_blocked_even_with_valid_credentials_or_xff(self):
        for variant in [' admin_root ', 'ADMIN_ROOT', 'Admin_Root']:
            resp = self.client.post(
                self.admin_login_url,
                {'username': variant, 'password': 'WrongPassword!1'},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.wsgi_request.user.is_authenticated)

        blocked_resp = self.client.post(
            self.admin_login_url,
            {'username': self.superuser.username, 'password': self.password},
        )
        self.assertEqual(blocked_resp.status_code, 429)
        self.assertFalse(blocked_resp.wsgi_request.user.is_authenticated)
        self.assertIn('no-store', blocked_resp['Cache-Control'].lower())
        self.assertIn(b'Too many failed login attempts', blocked_resp.content)

        # Spoofed X-Forwarded-For header must not bypass IP-bound throttling
        spoofed_resp = self.client.post(
            self.admin_login_url,
            {'username': self.superuser.username, 'password': self.password},
            HTTP_X_FORWARDED_FOR='198.51.100.77',
        )
        self.assertEqual(spoofed_resp.status_code, 429)
        self.assertFalse(spoofed_resp.wsgi_request.user.is_authenticated)

        # Normal /login/ also remains protected cleanly for a separate IP
        other_client = Client(REMOTE_ADDR='203.0.113.45')
        for _ in range(3):
            r = other_client.post(
                self.user_login_url,
                {'username': self.donor_user.username, 'password': 'WrongPassword!1'},
            )
            self.assertEqual(r.status_code, 200)
        donor_blocked = other_client.post(
            self.user_login_url,
            {'username': self.donor_user.username, 'password': self.password},
        )
        self.assertEqual(donor_blocked.status_code, 429)

    @override_settings(
        LOGIN_RATE_LIMIT_ENABLED=True,
        LOGIN_RATE_LIMIT_MAX_ATTEMPTS=3,
        LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS=5,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=60,
        USE_X_FORWARDED_FOR=False,
    )
    def test_varying_usernames_cannot_bypass_admin_ip_rate_limit(self):
        for idx in range(5):
            resp = self.client.post(
                self.admin_login_url,
                {'username': f'unknown_admin_{idx}', 'password': 'WrongPassword!1'},
            )
            self.assertEqual(resp.status_code, 200)

        # Even a brand new username or valid superuser from the same IP hits IP threshold
        blocked = self.client.post(
            self.admin_login_url,
            {'username': self.superuser.username, 'password': self.password},
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertFalse(blocked.wsgi_request.user.is_authenticated)

        # Spoofed XFF does not evade the IP cap
        spoofed = self.client.post(
            self.admin_login_url,
            {'username': 'fresh_user', 'password': self.password},
            HTTP_X_FORWARDED_FOR='192.0.2.55',
        )
        self.assertEqual(spoofed.status_code, 429)

    @override_settings(
        LOGIN_RATE_LIMIT_ENABLED=True,
        LOGIN_RATE_LIMIT_MAX_ATTEMPTS=3,
        LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS=20,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=60,
        USE_X_FORWARDED_FOR=False,
    )
    def test_requests_below_threshold_work_and_success_resets_failed_counter(self):
        # Fail twice (< 3 threshold), then authenticate successfully
        for _ in range(2):
            resp = self.client.post(
                self.admin_login_url,
                {'username': self.superuser.username, 'password': 'WrongPassword!1'},
            )
            self.assertEqual(resp.status_code, 200)

        ok_resp = self.client.post(
            self.admin_login_url,
            {
                'username': self.superuser.username,
                'password': self.password,
                'next': reverse('admin:index'),
            },
        )
        self.assertRedirects(ok_resp, reverse('admin:index'), fetch_redirect_response=False)
        self.assertTrue(ok_resp.wsgi_request.user.is_authenticated)

        # Logout and verify counter was reset (2 more failures must still leave 3rd attempt allowed)
        self.client.post(reverse('admin:logout'))
        for _ in range(2):
            resp = self.client.post(
                self.admin_login_url,
                {'username': self.superuser.username, 'password': 'WrongPassword!1'},
            )
            self.assertEqual(resp.status_code, 200)

        ok_again = self.client.post(
            self.admin_login_url,
            {
                'username': self.superuser.username,
                'password': self.password,
                'next': reverse('admin:index'),
            },
        )
        self.assertRedirects(ok_again, reverse('admin:index'), fetch_redirect_response=False)

    @override_settings(
        LOGIN_RATE_LIMIT_ENABLED=True,
        LOGIN_RATE_LIMIT_MAX_ATTEMPTS=2,
        LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS=10,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=6,
        USE_X_FORWARDED_FOR=False,
    )
    def test_admin_login_cooldown_recovery_and_cache_outage_resilience(self):
        for _ in range(2):
            r_fail = self.client.post(
                self.admin_login_url,
                {'username': self.superuser.username, 'password': 'WrongPassword!1'},
            )
            self.assertEqual(r_fail.status_code, 200)

        r_locked = self.client.post(
            self.admin_login_url,
            {'username': self.superuser.username, 'password': self.password},
        )
        self.assertEqual(r_locked.status_code, 429)

        time.sleep(6.2)
        recovered = self.client.post(
            self.admin_login_url,
            {
                'username': self.superuser.username,
                'password': self.password,
                'next': reverse('admin:index'),
            },
        )
        self.assertRedirects(recovered, reverse('admin:index'), fetch_redirect_response=False)
        self.client.post(reverse('admin:logout'))

        with mock.patch.object(cache, 'get', side_effect=RuntimeError('cache unavailable')), \
                mock.patch.object(cache, 'add', side_effect=RuntimeError('cache unavailable')), \
                mock.patch.object(cache, 'delete', side_effect=RuntimeError('cache unavailable')):
            outage_resp = self.client.post(
                self.admin_login_url,
                {
                    'username': self.superuser.username,
                    'password': self.password,
                    'next': reverse('admin:index'),
                },
            )
            self.assertRedirects(outage_resp, reverse('admin:index'), fetch_redirect_response=False)

    def test_admin_login_preserves_csrf_and_existing_admin_permissions(self):
        csrf_client = Client(enforce_csrf_checks=True)

        # POST without CSRF token must be rejected with 403
        no_csrf = csrf_client.post(
            self.admin_login_url,
            {'username': self.superuser.username, 'password': self.password},
        )
        self.assertEqual(no_csrf.status_code, 403)

        # GET issues CSRF token inside admin/login.html and POST succeeds
        get_page = csrf_client.get(self.admin_login_url)
        self.assertEqual(get_page.status_code, 200)
        match = re.search(
            r'name="csrfmiddlewaretoken"\s+value="([^"]+)"',
            get_page.content.decode('utf-8'),
        )
        self.assertIsNotNone(match)
        csrf_token = match.group(1)

        with_csrf = csrf_client.post(
            self.admin_login_url,
            {
                'csrfmiddlewaretoken': csrf_token,
                'username': self.superuser.username,
                'password': self.password,
                'next': reverse('admin:index'),
            },
        )
        self.assertRedirects(with_csrf, reverse('admin:index'), fetch_redirect_response=False)

        # Superuser can still access /admin/ and User changelist
        self.assertEqual(csrf_client.get(reverse('admin:index')).status_code, 200)
        self.assertEqual(csrf_client.get('/admin/auth/user/').status_code, 200)

        # Non-staff donor cannot authenticate via /admin/login/ (counted as failed attempt)
        donor_client = Client()
        donor_resp = donor_client.post(
            self.admin_login_url,
            {'username': self.donor_user.username, 'password': self.password},
        )
        self.assertEqual(donor_resp.status_code, 200)
        self.assertFalse(donor_resp.wsgi_request.user.is_authenticated)

        # Non-superuser staff can log into admin index, but superuser-only user changelist stays restricted
        staff_client = Client()
        staff_resp = staff_client.post(
            self.admin_login_url,
            {
                'username': self.staff_user.username,
                'password': self.password,
                'next': reverse('admin:index'),
            },
        )
        self.assertRedirects(staff_resp, reverse('admin:index'), fetch_redirect_response=False)
        self.assertEqual(staff_client.get(reverse('admin:index')).status_code, 200)
        self.assertEqual(staff_client.get('/admin/auth/user/').status_code, 403)


class SharedCacheConfigurationTests(TestCase):
    BASE_DIR = Path(settings.BASE_DIR)

    def _run_cache_probe(self, env_overrides):
        env = os.environ.copy()
        for key in (
            'SECRET_KEY',
            'DEBUG',
            'ALLOWED_HOSTS',
            'CACHE_BACKEND',
            'REDIS_URL',
            'REDIS_SSL_CERT_REQS',
            'CACHE_TIMEOUT',
            'CACHE_KEY_PREFIX',
            'CACHE_MAX_ENTRIES',
            'CACHE_CONNECT_TIMEOUT',
            'CACHE_SOCKET_TIMEOUT',
            'CACHE_HEALTH_CHECK_INTERVAL',
            'CACHE_FALLBACK_TO_LOCMEM',
            'CACHE_LOCATION',
        ):
            env.pop(key, None)
        env.update(env_overrides)
        env['DJANGO_SETTINGS_MODULE'] = 'donationtrace.settings'

        probe = (
            "import json; "
            "from django.conf import settings; "
            "c = settings.CACHES['default']; "
            "opts = dict(c.get('OPTIONS', {})); "
            "loc = c.get('LOCATION', ''); "
            "print(json.dumps({"
            "'backend': c.get('BACKEND'), "
            "'timeout': c.get('TIMEOUT'), "
            "'key_prefix': c.get('KEY_PREFIX'), "
            "'has_location': bool(loc), "
            "'location_scheme': loc.split('://', 1)[0] if '://' in str(loc) else str(loc), "
            "'socket_connect_timeout': opts.get('socket_connect_timeout'), "
            "'socket_timeout': opts.get('socket_timeout'), "
            "'health_check_interval': opts.get('health_check_interval'), "
            "'ssl_cert_reqs': int(opts['ssl_cert_reqs']) if 'ssl_cert_reqs' in opts else None"
            "}))"
        )
        return subprocess.run(
            [sys.executable, '-c', probe],
            cwd=str(self.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_local_default_uses_locmem_cache_and_rejects_invalid_backend(self):
        res_local = self._run_cache_probe({'DEBUG': 'True'})
        self.assertEqual(res_local.returncode, 0, res_local.stderr)
        cfg = json.loads(res_local.stdout.strip().splitlines()[-1])
        self.assertEqual(cfg['backend'], 'django.core.cache.backends.locmem.LocMemCache')
        self.assertEqual(cfg['timeout'], 300)
        self.assertEqual(cfg['key_prefix'], 'donationtrace')

        res_bad = self._run_cache_probe({'DEBUG': 'True', 'CACHE_BACKEND': 'invalid_cache_backend'})
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn('ImproperlyConfigured', res_bad.stderr)

    def test_production_redis_cache_configuration_hides_credentials(self):
        secret_pwd = 'SuperSecretRedisAuth999!'
        strong_key = get_random_secret_key()
        res_tls = self._run_cache_probe({
            'DEBUG': 'False',
            'SECRET_KEY': strong_key,
            'ALLOWED_HOSTS': 'donationtrace.org',
            'CACHE_BACKEND': 'redis',
            'REDIS_URL': f'rediss://:{secret_pwd}@redis.internal.org:6380/0',
            'REDIS_SSL_CERT_REQS': 'required',
            'CACHE_TIMEOUT': '600',
            'CACHE_KEY_PREFIX': 'dt_prod',
            'CACHE_CONNECT_TIMEOUT': '7',
            'CACHE_SOCKET_TIMEOUT': '9',
            'CACHE_HEALTH_CHECK_INTERVAL': '45',
        })
        self.assertEqual(res_tls.returncode, 0, res_tls.stderr)
        self.assertNotIn(secret_pwd, res_tls.stdout)
        self.assertNotIn(secret_pwd, res_tls.stderr)
        cfg = json.loads(res_tls.stdout.strip().splitlines()[-1])
        self.assertEqual(cfg['backend'], 'django.core.cache.backends.redis.RedisCache')
        self.assertEqual(cfg['location_scheme'], 'rediss')
        self.assertEqual(cfg['timeout'], 600)
        self.assertEqual(cfg['key_prefix'], 'dt_prod')
        self.assertEqual(cfg['socket_connect_timeout'], 7)
        self.assertEqual(cfg['socket_timeout'], 9)
        self.assertEqual(cfg['health_check_interval'], 45)
        self.assertIsNotNone(cfg['ssl_cert_reqs'])

        # Database shared cache option works without Redis broker
        res_db = self._run_cache_probe({
            'DEBUG': 'False',
            'SECRET_KEY': strong_key,
            'ALLOWED_HOSTS': 'donationtrace.org',
            'CACHE_BACKEND': 'database',
            'CACHE_LOCATION': 'dt_shared_cache',
        })
        self.assertEqual(res_db.returncode, 0, res_db.stderr)
        db_cfg = json.loads(res_db.stdout.strip().splitlines()[-1])
        self.assertEqual(db_cfg['backend'], 'django.core.cache.backends.db.DatabaseCache')
        self.assertEqual(db_cfg['location_scheme'], 'dt_shared_cache')

    def test_redis_missing_url_rejection_and_controlled_local_fallback(self):
        strong_key = get_random_secret_key()
        res_prod_missing = self._run_cache_probe({
            'DEBUG': 'False',
            'SECRET_KEY': strong_key,
            'ALLOWED_HOSTS': 'donationtrace.org',
            'CACHE_BACKEND': 'redis',
            'REDIS_URL': '',
            'CACHE_FALLBACK_TO_LOCMEM': 'False',
        })
        self.assertNotEqual(res_prod_missing.returncode, 0)
        self.assertIn('REDIS_URL must be configured', res_prod_missing.stderr)

        res_dev_fallback = self._run_cache_probe({
            'DEBUG': 'True',
            'CACHE_BACKEND': 'redis',
            'REDIS_URL': '',
            'CACHE_FALLBACK_TO_LOCMEM': 'True',
        })
        self.assertEqual(res_dev_fallback.returncode, 0, res_dev_fallback.stderr)
        fb_cfg = json.loads(res_dev_fallback.stdout.strip().splitlines()[-1])
        self.assertEqual(fb_cfg['backend'], 'django.core.cache.backends.locmem.LocMemCache')

    def test_shared_cache_shares_login_rate_limits_and_deploy_check_warns_on_locmem(self):
        from django.core.checks import run_checks

        cache.clear()
        su = User.objects.create_superuser('cache_su', 'su@example.com', 'Str0ng!Pass2026')
        admin_url = reverse('admin:login')

        with override_settings(
            LOGIN_RATE_LIMIT_ENABLED=True,
            LOGIN_RATE_LIMIT_MAX_ATTEMPTS=3,
            LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS=10,
            LOGIN_RATE_LIMIT_WINDOW_SECONDS=60,
            USE_X_FORWARDED_FOR=False,
        ):
            worker_a = Client(REMOTE_ADDR='198.51.100.88')
            worker_b = Client(REMOTE_ADDR='198.51.100.88')
            self.assertEqual(worker_a.post(admin_url, {'username': su.username, 'password': 'bad'}).status_code, 200)
            self.assertEqual(worker_b.post(admin_url, {'username': su.username, 'password': 'bad'}).status_code, 200)
            self.assertEqual(worker_a.post(admin_url, {'username': su.username, 'password': 'bad'}).status_code, 200)
            # Worker B sees cumulative count from shared cache and blocks 4th attempt
            self.assertEqual(
                worker_b.post(admin_url, {'username': su.username, 'password': 'Str0ng!Pass2026'}).status_code,
                429,
            )

        with override_settings(
            DEBUG=False,
            CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
        ):
            warnings = run_checks(include_deployment_checks=True)
            self.assertTrue(any(w.id == 'donations.W001' for w in warnings))

        with override_settings(
            DEBUG=False,
            SERVE_PUBLIC_MEDIA=False,
            CACHES={'default': {'BACKEND': 'django.core.cache.backends.redis.RedisCache', 'LOCATION': 'redis://127.0.0.1:6379/0'}},
        ):
            warnings_shared = run_checks(include_deployment_checks=True)
            self.assertFalse(any(w.id == 'donations.W001' for w in warnings_shared))


class SubresourceIntegrityAndCspTests(TestCase):
    def setUp(self):
        self.donor = User.objects.create_user('csp_donor', 'csp@example.com', 'Str0ng!Pass2026')
        self.camp = ReliefCamp.objects.create(name='CSP Camp', location='Kochi, Kerala', contact='+91 90000 11111')
        self.req = Requirement.objects.create(
            camp=self.camp,
            item_name='Blankets',
            required_quantity=Decimal('20.00'),
            received_quantity=Decimal('5.00'),
            unit='units',
            priority='URGENT',
        )
        self.donation = Donation.objects.create(
            donation_code='DT-2026-CSP1',
            donor=self.donor,
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Blankets',
            quantity=Decimal('2.00'),
            unit='units',
            relief_camp=self.camp,
            requirement=self.req,
            state='Kerala',
            city='Kochi',
        )

    def test_csp_headers_present_and_strict_across_endpoints(self):
        for url in (
            reverse('donations:home'),
            reverse('donations:login'),
            reverse('donations:donate_money'),
            reverse('donations:india_analytics'),
            reverse('admin:login'),
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            csp = resp.headers.get('Content-Security-Policy', '')
            self.assertTrue(csp, f'Missing CSP header on {url}')
            self.assertIn("default-src 'self'", csp)
            self.assertIn("object-src 'none'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertIn("base-uri 'self'", csp)
            self.assertIn("form-action 'self'", csp)
            self.assertIn("img-src 'self' data:", csp)
            self.assertIn('https://cdn.jsdelivr.net', csp)
            self.assertIn('https://fonts.gstatic.com', csp)
            self.assertNotIn('*', csp)
            self.assertNotIn("'unsafe-inline'", csp)
            self.assertNotIn("'unsafe-eval'", csp)

        self.client.force_login(self.donor)
        dash_resp = self.client.get(reverse('donations:dashboard'))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertIn("default-src 'self'", dash_resp.headers.get('Content-Security-Policy', ''))

    def test_external_cdn_assets_use_sri_and_templates_eliminate_inline_scripts_or_styles(self):
        self.client.force_login(self.donor)
        pages = [
            reverse('donations:home'),
            reverse('donations:donate_money'),
            reverse('donations:dashboard'),
            reverse('donations:india_analytics'),
            reverse('donations:requirements'),
        ]
        inline_script_re = re.compile(r'<script(?![^>]*type="application/json")(?![^>]*\bsrc=)[^>]*>', re.IGNORECASE)
        inline_style_attr_re = re.compile(r'\bstyle\s*=\s*["\']', re.IGNORECASE)
        inline_event_re = re.compile(r'\bon(change|click|submit|load)\s*=\s*["\']', re.IGNORECASE)

        for url in pages:
            html = self.client.get(url).content.decode('utf-8')
            self.assertNotRegex(html, inline_script_re, f'Inline script found on {url}')
            self.assertNotRegex(html, inline_style_attr_re, f'Inline style attr found on {url}')
            self.assertNotRegex(html, inline_event_re, f'Inline event attr found on {url}')

            # Verify Bootstrap 5.3.3 CSS & JS and Bootstrap Icons SRI
            self.assertIn('integrity="sha384-QWTKZyjpPEjISv5WaRU9OFeRpok6YctnYmDr5pNlyT2bRjXh0JMhjY6hW+ALEwIH"', html)
            self.assertIn('integrity="sha384-YvpcrYf0tY3lHB60NNkmXc5s9fDVZLESaAA55NDzOxhy9GkcIdslK1eN7N6jIeHz"', html)
            self.assertIn('integrity="sha256-9kPW/n5nn53j4WMRYAxe9c1rCY96Oogo/MKSVdKzPmI="', html)
            self.assertIn('crossorigin="anonymous"', html)

        analytics_html = self.client.get(reverse('donations:india_analytics')).content.decode('utf-8')
        dash_html = self.client.get(reverse('donations:dashboard')).content.decode('utf-8')
        for chart_html in (analytics_html, dash_html):
            self.assertIn('chart.js@4.4.1/dist/chart.umd.min.js', chart_html)
            self.assertIn('integrity="sha256-0q+JdOlScWOHcunpUk21uab1jW7C1deBQARHtKMcaB4="', chart_html)
            self.assertIn('charts.js', chart_html)


class DependencySecurityAndRequirementsTests(TestCase):
    def test_requirements_txt_pinned_clean_and_excludes_unused_mysqlclient(self):
        req_path = Path(settings.BASE_DIR) / 'requirements.txt'
        self.assertTrue(req_path.exists())
        lines = [
            ln.strip()
            for ln in req_path.read_text(encoding='utf-8').splitlines()
            if ln.strip() and not ln.strip().startswith('#')
        ]
        self.assertTrue(lines)
        pkg_versions = {}
        for line in lines:
            self.assertIn('==', line, f'Unpinned requirement: {line}')
            name, ver = line.split('==', 1)
            pkg_versions[name.lower()] = ver

        self.assertNotIn('mysqlclient', pkg_versions)
        for required_pkg in ('django', 'pillow', 'reportlab', 'qrcode', 'psycopg', 'psycopg-binary', 'redis', 'sqlparse'):
            self.assertIn(required_pkg, pkg_versions)

        # Verify clean runtime imports of core security/DB/PDF/image dependencies
        import django
        import PIL
        import psycopg
        import qrcode
        import redis
        import reportlab
        import sqlparse

        self.assertEqual(django.__version__, pkg_versions['django'])
        self.assertEqual(PIL.__version__, pkg_versions['pillow'])
        self.assertEqual(reportlab.__version__, pkg_versions['reportlab'])
        self.assertEqual(sqlparse.__version__, pkg_versions['sqlparse'])
        self.assertEqual(redis.__version__, pkg_versions['redis'])
        self.assertTrue(psycopg.__version__.startswith(pkg_versions['psycopg']))
        self.assertEqual(qrcode.__name__, 'qrcode')


class DeliveryUploadRollbackAndStockTests(TestCase):
    @staticmethod
    def _png_file(name='proof.png'):
        buf = BytesIO()
        Image.new('RGB', (32, 32), color=(20, 120, 180)).save(buf, format='PNG')
        return SimpleUploadedFile(name, buf.getvalue(), content_type='image/png')

    @staticmethod
    def _mp4_file(name='clip.mp4'):
        raw = b'\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41\x00\x00\x00\x08mdat'
        return SimpleUploadedFile(name, raw, content_type='video/mp4')

    def setUp(self):
        self._media_dir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._override.enable()

        self.camp = ReliefCamp.objects.create(name='Rollback Camp', location='Trichy, Tamil Nadu', contact='+91 98765 00099')
        self.req = Requirement.objects.create(
            camp=self.camp,
            item_name='Rice Bags',
            required_quantity=Decimal('50.00'),
            received_quantity=Decimal('20.00'),
            unit='kg',
            priority='HIGH',
        )
        self.mgr = User.objects.create_user('rb_mgr', 'mgr@example.com', 'Str0ng!Pass2026')
        self.mgr.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.mgr.profile.camp = self.camp
        self.mgr.profile.save()

    def tearDown(self):
        self._override.disable()
        self._media_dir.cleanup()

    def _list_media_files(self):
        root = Path(self._media_dir.name)
        return sorted(str(p.relative_to(root)) for p in root.rglob('*') if p.is_file())

    def test_failed_delivery_stock_guard_leaves_zero_orphaned_files(self):
        d_over = Donation.objects.create(
            donation_code='DT-2026-RB01',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Rice Bags',
            quantity=Decimal('40.00'),
            unit='kg',
            relief_camp=self.camp,
            requirement=self.req,
            status=Donation.STATUS_DISPATCHED,
        )
        self.client.force_login(self.mgr)
        resp = self.client.post(
            reverse('donations:camp_confirm_received', args=[d_over.pk]),
            {'image': self._png_file('over_img.png'), 'video': self._mp4_file('over_vid.mp4'), 'caption': 'Over capacity'},
            follow=True,
        )
        self.assertIn('exceed target', resp.content.decode('utf-8'))
        d_over.refresh_from_db()
        self.assertEqual(d_over.status, Donation.STATUS_DISPATCHED)
        self.assertFalse(DeliveryProof.objects.filter(donation=d_over).exists())
        self.assertEqual(self._list_media_files(), [])

    def test_mid_transaction_exception_cleans_up_uploaded_delivery_image_and_video(self):
        # Create a pre-existing historical proof file that MUST remain intact during rollback
        d_existing = Donation.objects.create(
            donation_code='DT-2026-RB02',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Blankets',
            quantity=Decimal('5.00'),
            unit='units',
            relief_camp=self.camp,
            status=Donation.STATUS_DELIVERED,
        )
        existing_proof = DeliveryProof.objects.create(
            donation=d_existing,
            uploaded_by=self.mgr,
            image=self._png_file('existing.png'),
            verification_status='VERIFIED',
        )
        baseline_files = self._list_media_files()
        self.assertEqual(len(baseline_files), 1)

        d_fail = Donation.objects.create(
            donation_code='DT-2026-RB03',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Rice Bags',
            quantity=Decimal('15.00'),
            unit='kg',
            relief_camp=self.camp,
            requirement=self.req,
            status=Donation.STATUS_DISPATCHED,
        )
        self.client.force_login(self.mgr)

        orig_create = TrackingEvent.objects.create
        call_count = {'n': 0}

        def fail_on_delivered(**kwargs):
            call_count['n'] += 1
            if kwargs.get('status') == Donation.STATUS_DELIVERED:
                raise RuntimeError('Simulated DB crash before DELIVERED commit')
            return orig_create(**kwargs)

        with mock.patch.object(TrackingEvent.objects, 'create', side_effect=fail_on_delivered):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    reverse('donations:camp_confirm_received', args=[d_fail.pk]),
                    {
                        'image': self._png_file('rollback_img.png'),
                        'video': self._mp4_file('rollback_vid.mp4'),
                        'caption': 'Will fail mid-transaction',
                    },
                )

        d_fail.refresh_from_db()
        self.req.refresh_from_db()
        self.assertEqual(d_fail.status, Donation.STATUS_DISPATCHED)
        self.assertEqual(self.req.received_quantity, Decimal('20.00'))
        self.assertFalse(DeliveryProof.objects.filter(donation=d_fail).exists())
        # Both image & video from failed tx are cleaned up; pre-existing historical file stays intact
        self.assertEqual(self._list_media_files(), baseline_files)
        self.assertTrue(existing_proof.image.storage.exists(existing_proof.image.name))

        # Successful submission retains proof media and blocks duplicate submission
        ok_resp = self.client.post(
            reverse('donations:camp_confirm_received', args=[d_fail.pk]),
            {
                'image': self._png_file('valid_img.png'),
                'video': self._mp4_file('valid_vid.mp4'),
                'caption': 'Delivered cleanly',
            },
        )
        self.assertRedirects(ok_resp, reverse('donations:camp_dashboard'))
        d_fail.refresh_from_db()
        self.req.refresh_from_db()
        self.assertEqual(d_fail.status, Donation.STATUS_DELIVERED)
        self.assertEqual(self.req.received_quantity, Decimal('35.00'))
        saved_proof = DeliveryProof.objects.get(donation=d_fail)
        self.assertTrue(saved_proof.image.storage.exists(saved_proof.image.name))
        self.assertTrue(saved_proof.video.storage.exists(saved_proof.video.name))
        after_ok_files = self._list_media_files()
        self.assertEqual(len(after_ok_files), 3)

        # Duplicate confirmation is rejected with zero stock change and zero new files
        dup_resp = self.client.post(
            reverse('donations:camp_confirm_received', args=[d_fail.pk]),
            {'image': self._png_file('dup.png'), 'caption': 'Duplicate attempt'},
            follow=True,
        )
        self.assertIn('delivered donations are finalized', dup_resp.content.decode('utf-8').lower())
        self.req.refresh_from_db()
        self.assertEqual(self.req.received_quantity, Decimal('35.00'))
        self.assertEqual(self._list_media_files(), after_ok_files)

    def test_donate_money_rollback_cleans_up_orphaned_qr_and_screenshot(self):
        # Generate active payment settings QR cleanly before rollback test
        DonationPaymentSettings.get_active_settings()
        baseline_files = self._list_media_files()
        donor = User.objects.create_user('rb_money_donor', 'rm@example.com', 'Str0ng!Pass2026')
        self.client.force_login(donor)

        with mock.patch.object(
            TrackingEvent.objects,
            'create',
            side_effect=RuntimeError('Simulated DB failure after QR and screenshot saved'),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    reverse('donations:donate_money'),
                    {
                        'campaign': 'Rollback Fund',
                        'amount': '500',
                        'state': 'Tamil Nadu',
                        'city': 'Chennai',
                        'payment_method': 'UPI',
                        'donor_name': 'Rollback Donor',
                        'donor_email': 'rm@example.com',
                        'transaction_id': 'UTRROLLBACK01',
                        'payment_screenshot': self._png_file('rb_upi.png'),
                    },
                )

        self.assertFalse(Donation.objects.filter(campaign='Rollback Fund').exists())
        self.assertFalse(PaymentProof.objects.filter(transaction_id='UTRROLLBACK01').exists())
        self.assertEqual(self._list_media_files(), baseline_files)


class ModelFormAdminConsistencyTests(TestCase):
    @staticmethod
    def _png_file(name='pay.png'):
        buf = BytesIO()
        Image.new('RGB', (32, 32), color=(50, 90, 140)).save(buf, format='PNG')
        return SimpleUploadedFile(name, buf.getvalue(), content_type='image/png')

    def setUp(self):
        self._media_dir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._override.enable()

        self.superuser = User.objects.create_superuser('con_su', 'su@example.com', 'Str0ng!Pass2026')
        self.coord = User.objects.create_user('con_coord', 'coord@example.com', 'Str0ng!Pass2026')
        self.coord.profile.role = UserProfile.ROLE_COORDINATOR
        self.coord.profile.save()
        self.donor_a = User.objects.create_user('con_donor_a', 'da@example.com', 'Str0ng!Pass2026')
        self.donor_b = User.objects.create_user('con_donor_b', 'db@example.com', 'Str0ng!Pass2026')

        self.camp = ReliefCamp.objects.create(name='Consistency Camp', location='Salem, Tamil Nadu', contact='+91 90000 22222')
        self.req_rice = Requirement.objects.create(
            camp=self.camp,
            item_name='Rice Bags',
            required_quantity=Decimal('100.00'),
            received_quantity=Decimal('10.00'),
            unit='kg',
            priority='URGENT',
        )

    def tearDown(self):
        self._override.disable()
        self._media_dir.cleanup()

    def test_transaction_id_normalization_and_malformed_or_case_duplicate_rejection(self):
        # Whitespace & lowercase normalized in form and model
        form_ok = MoneyDonationForm(
            data={
                'campaign': 'Relief Aid',
                'amount': '500',
                'state': 'Tamil Nadu',
                'city': 'Salem',
                'payment_method': 'UPI',
                'donor_name': 'Alice',
                'donor_email': 'alice@example.com',
                'transaction_id': '  utr_case_901  ',
            },
            files={'payment_screenshot': self._png_file()},
        )
        self.assertTrue(form_ok.is_valid(), form_ok.errors)
        self.assertEqual(form_ok.cleaned_data['transaction_id'], 'UTR_CASE_901')

        # Malformed or whitespace-only rejection
        for bad_txn in ('bad', 'INVALID<TAG>', 'ab 123456'):
            f_bad = MoneyDonationForm(
                data={
                    'campaign': 'Relief Aid',
                    'amount': '500',
                    'state': 'Tamil Nadu',
                    'city': 'Salem',
                    'payment_method': 'UPI',
                    'donor_name': 'Alice',
                    'donor_email': 'alice@example.com',
                    'transaction_id': bad_txn,
                },
                files={'payment_screenshot': self._png_file()},
            )
            self.assertFalse(f_bad.is_valid(), bad_txn)
            self.assertIn('transaction_id', f_bad.errors)

        # Model full_clean normalizes and rejects invalid/empty txns
        d_m1 = Donation.objects.create(
            donation_code='DT-2026-CON1',
            donation_type=Donation.TYPE_MONEY,
            amount=Decimal('500.00'),
            payment_method='UPI',
            status=Donation.STATUS_VERIFIED,
        )
        p1 = PaymentProof(
            donation=d_m1,
            image=self._png_file(),
            transaction_id='  utr_norm_01  ',
            detected_amount=Decimal('500.00'),
            verification_status='VERIFIED',
        )
        p1.full_clean()
        self.assertEqual(p1.transaction_id, 'UTR_NORM_01')
        p1.save()

        # Case-insensitive duplicate blocked in form & Admin when changing BOTH txn_id and status
        d_m2 = Donation.objects.create(
            donation_code='DT-2026-CON2',
            donation_type=Donation.TYPE_MONEY,
            amount=Decimal('500.00'),
            payment_method='UPI',
            status=Donation.STATUS_CREATED,
        )
        p2 = PaymentProof.objects.create(
            donation=d_m2,
            image=self._png_file(),
            transaction_id='TEMP_PENDING_02',
            detected_amount=Decimal('500.00'),
            verification_status='OCR_ACCEPTED',
        )
        self.client.force_login(self.superuser)
        admin_resp = self.client.post(
            reverse('admin:donations_paymentproof_change', args=[p2.pk]),
            {
                'donation': d_m2.pk,
                'transaction_id': ' utr_norm_01 ',
                'detected_amount': '500.00',
                'detected_status': 'SUCCESS',
                'ocr_confidence': '92.00',
                'verification_status': 'VERIFIED',
            },
        )
        self.assertEqual(admin_resp.status_code, 200)
        p2.refresh_from_db()
        self.assertEqual(p2.verification_status, 'OCR_ACCEPTED')

        # Valid Admin verification of PaymentProof synchronizes Donation status to VERIFIED
        admin_ok = self.client.post(
            reverse('admin:donations_paymentproof_change', args=[p2.pk]),
            {
                'donation': d_m2.pk,
                'transaction_id': '  utr_unique_02  ',
                'detected_amount': '500.00',
                'detected_status': 'SUCCESS',
                'ocr_confidence': '92.00',
                'verification_status': 'VERIFIED',
            },
        )
        self.assertEqual(admin_ok.status_code, 302)
        p2.refresh_from_db()
        d_m2.refresh_from_db()
        self.assertEqual(p2.transaction_id, 'UTR_UNIQUE_02')
        self.assertEqual(p2.verification_status, 'VERIFIED')
        self.assertEqual(d_m2.status, Donation.STATUS_VERIFIED)

    def test_unlinked_material_pledges_match_inventory_and_admin_received_delivered_sync(self):
        # 1. Form matches unlinked pledge with camp + padded lowercase item_name against requirement capacity
        form_unlinked = MaterialDonationForm(
            data={
                'campaign': 'Food Relief',
                'item_name': '  rice bags  ',
                'quantity': '50.00',
                'unit': 'kg',
                'collection_location': 'Center',
                'state': 'Tamil Nadu',
                'city': 'Salem',
                'relief_camp': self.camp.pk,
                'donor_name': 'Donor',
                'donor_email': 'd@example.com',
            }
        )
        self.assertTrue(form_unlinked.is_valid(), form_unlinked.errors)
        self.assertEqual(form_unlinked.cleaned_data['requirement'].pk, self.req_rice.pk)

        # Unlinked DB pledge still counts against available_remaining_quantity and matches coordinator_allocate
        d_unlinked = Donation.objects.create(
            donation_code='DT-2026-UNL1',
            donation_type=Donation.TYPE_MATERIAL,
            item_name=' rice bags ',
            quantity=Decimal('30.00'),
            unit='kg',
            status=Donation.STATUS_VERIFIED,
        )
        self.client.force_login(self.coord)
        alloc_resp = self.client.post(
            reverse('donations:coordinator_allocate', args=[d_unlinked.pk]),
            {'camp_id': self.camp.pk},
        )
        self.assertEqual(alloc_resp.status_code, 302)
        d_unlinked.refresh_from_db()
        self.assertEqual(d_unlinked.requirement_id, self.req_rice.pk)
        self.assertEqual(self.req_rice.available_remaining_quantity, Decimal('60.00'))

        # Admin status transitions DISPATCHED -> RECEIVED increments once; RECEIVED -> DELIVERED does NOT double-increment
        d_unlinked.status = Donation.STATUS_DISPATCHED
        d_unlinked.save(update_fields=['status'])

        self.client.force_login(self.superuser)
        admin_url = reverse('admin:donations_donation_change', args=[d_unlinked.pk])
        base_payload = {
            'donation_code': d_unlinked.donation_code,
            'donation_type': d_unlinked.donation_type,
            'item_name': d_unlinked.item_name,
            'quantity': str(d_unlinked.quantity),
            'unit': d_unlinked.unit,
            'campaign': d_unlinked.campaign,
            'country': d_unlinked.country,
            'state': d_unlinked.state,
            'city': d_unlinked.city,
            'relief_camp': self.camp.pk,
            'requirement': self.req_rice.pk,
            'payment_proof-TOTAL_FORMS': '0',
            'payment_proof-INITIAL_FORMS': '0',
            'payment_proof-MIN_NUM_FORMS': '0',
            'payment_proof-MAX_NUM_FORMS': '1000',
            'delivery_proofs-TOTAL_FORMS': '0',
            'delivery_proofs-INITIAL_FORMS': '0',
            'delivery_proofs-MIN_NUM_FORMS': '0',
            'delivery_proofs-MAX_NUM_FORMS': '1000',
            'tracking_events-TOTAL_FORMS': '0',
            'tracking_events-INITIAL_FORMS': '0',
            'tracking_events-MIN_NUM_FORMS': '0',
            'tracking_events-MAX_NUM_FORMS': '1000',
        }

        # Invalid jump DISPATCHED -> DELIVERED blocked
        r_skip = self.client.post(admin_url, {**base_payload, 'status': Donation.STATUS_DELIVERED})
        self.assertEqual(r_skip.status_code, 200)
        self.req_rice.refresh_from_db()
        self.assertEqual(self.req_rice.received_quantity, Decimal('10.00'))

        # DISPATCHED -> RECEIVED updates stock from 10 to 40
        r_recv = self.client.post(admin_url, {**base_payload, 'status': Donation.STATUS_RECEIVED})
        self.assertEqual(r_recv.status_code, 302)
        d_unlinked.refresh_from_db()
        self.req_rice.refresh_from_db()
        self.assertEqual(d_unlinked.status, Donation.STATUS_RECEIVED)
        self.assertEqual(self.req_rice.received_quantity, Decimal('40.00'))

        # RECEIVED -> DELIVERED keeps stock at 40 (no duplicate increment)
        r_deliv = self.client.post(admin_url, {**base_payload, 'status': Donation.STATUS_DELIVERED})
        self.assertEqual(r_deliv.status_code, 302)
        d_unlinked.refresh_from_db()
        self.req_rice.refresh_from_db()
        self.assertEqual(d_unlinked.status, Donation.STATUS_DELIVERED)
        self.assertEqual(self.req_rice.received_quantity, Decimal('40.00'))

        # Admin marking another DISPATCHED donation RECEIVED beyond stock limit (70 + 40 > 100) is blocked
        d_excess = Donation.objects.create(
            donation_code='DT-2026-EXC1',
            donation_type=Donation.TYPE_MATERIAL,
            item_name='Rice Bags',
            quantity=Decimal('70.00'),
            unit='kg',
            relief_camp=self.camp,
            requirement=self.req_rice,
            status=Donation.STATUS_DISPATCHED,
        )
        r_excess = self.client.post(
            reverse('admin:donations_donation_change', args=[d_excess.pk]),
            {
                **base_payload,
                'donation_code': d_excess.donation_code,
                'item_name': d_excess.item_name,
                'quantity': str(d_excess.quantity),
                'status': Donation.STATUS_RECEIVED,
            },
        )
        self.assertEqual(r_excess.status_code, 200)
        d_excess.refresh_from_db()
        self.req_rice.refresh_from_db()
        self.assertEqual(d_excess.status, Donation.STATUS_DISPATCHED)
        self.assertEqual(self.req_rice.received_quantity, Decimal('40.00'))

    def test_guest_receipt_session_cleared_on_account_login(self):
        # Guest submits material donation and receives session receipt access
        r_mat = self.client.post(
            reverse('donations:donate_material'),
            {
                'campaign': 'Flood Aid',
                'item_name': 'Emergency Blankets',
                'quantity': '5',
                'unit': 'units',
                'collection_location': 'Hub',
                'state': 'Tamil Nadu',
                'city': 'Salem',
                'donor_name': 'Guest Person',
                'donor_email': 'guest@example.com',
            },
        )
        guest_don = Donation.objects.get(item_name='Emergency Blankets')
        success_url = reverse('donations:donation_success', args=[guest_don.donation_code])
        self.assertRedirects(r_mat, success_url)
        self.assertEqual(self.client.get(success_url).status_code, 200)

        # Different user logging into same browser session cannot inherit anonymous session receipt
        self.client.post(
            reverse('donations:login'),
            {'username': self.donor_b.username, 'password': 'Str0ng!Pass2026'},
        )
        self.assertEqual(self.client.get(success_url).status_code, 403)
