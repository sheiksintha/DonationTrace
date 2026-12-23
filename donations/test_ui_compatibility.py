import json
import os
import re
import tempfile
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .models import (
    DeliveryProof, Donation, DonationPaymentSettings, PaymentProof,
    ReliefCamp, Requirement, UserProfile,
)


def _make_png_bytes(color=(12, 120, 210)):
    buf = BytesIO()
    img = Image.new('RGB', (40, 40), color)
    img.save(buf, format='PNG')
    return buf.getvalue()


class UiResponsivenessAndCompatibilityTests(TestCase):
    def setUp(self):
        self._media_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._media_dir.cleanup)

        self.camp_a = ReliefCamp.objects.create(
            name='Chennai Central Camp',
            location='Chennai, Tamil Nadu',
            contact='+91 98765 11111',
        )
        self.camp_b = ReliefCamp.objects.create(
            name='Madurai Relief Camp',
            location='Madurai, Tamil Nadu',
            contact='+91 98765 22222',
        )
        self.req_a = Requirement.objects.create(
            camp=self.camp_a,
            item_name='Rice Bags',
            required_quantity=Decimal('100.00'),
            unit='kg',
            priority='URGENT',
        )
        self.req_b = Requirement.objects.create(
            camp=self.camp_b,
            item_name='Emergency Blankets',
            required_quantity=Decimal('50.00'),
            unit='units',
            priority='HIGH',
        )
        self.payment_settings = DonationPaymentSettings.objects.create(
            upi_id='relief-desk@upi',
            is_active=True,
        )

        self.donor = User.objects.create_user(
            username='ui_donor',
            email='uidonor@example.com',
            password='Str0ng!UiPass2026',
        )
        self.coordinator = User.objects.create_user(
            username='ui_coord',
            email='uicoord@example.com',
            password='Str0ng!UiPass2026',
        )
        self.coordinator.profile.role = UserProfile.ROLE_COORDINATOR
        self.coordinator.profile.save()

        self.camp_manager = User.objects.create_user(
            username='ui_camp_mgr',
            email='uicamp@example.com',
            password='Str0ng!UiPass2026',
        )
        self.camp_manager.profile.role = UserProfile.ROLE_CAMP_MANAGER
        self.camp_manager.profile.camp = self.camp_a
        self.camp_manager.profile.save()

    def test_invalid_money_donation_form_renders_errors_cleanly(self):
        with override_settings(MEDIA_ROOT=self._media_dir.name):
            resp = self.client.post(
                reverse('donations:donate_money'),
                data={
                    'campaign': '',
                    'amount': '0',
                    'state': 'Tamil Nadu',
                    'city': 'Chennai',
                    'donor_name': 'N' * 180,
                    'donor_email': 'not-an-email',
                    'donor_phone': '12',
                    'payment_screenshot': SimpleUploadedFile('bad.txt', b'not-an-image'),
                },
            )
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertNotIn('{{', html)
        self.assertNotIn('}}', html)
        self.assertNotIn('src="#"', html)
        self.assertIn('Enter a valid email address.', html)
        self.assertIn('Ensure this value has at most 150 characters', html)
        self.assertIn('Unsupported image file extension', html)
        self.assertIn('id="copyUpiIdBtn"', html)
        self.assertIn('id="copyUpiFeedback"', html)
        self.assertIn('id="screenshotSizeError"', html)

    def test_donate_material_emits_requirement_sync_json_on_get_and_invalid_post(self):
        get_resp = self.client.get(reverse('donations:donate_material'))
        self.assertEqual(get_resp.status_code, 200)
        get_html = get_resp.content.decode('utf-8')
        match = re.search(
            r'<script id="material-requirement-sync-data" type="application/json">(.*?)</script>',
            get_html,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        payload = json.loads(match.group(1))
        self.assertEqual(
            payload[str(self.req_a.pk)],
            {'camp_id': str(self.camp_a.pk), 'item_name': 'Rice Bags', 'unit': 'kg'},
        )
        self.assertEqual(
            payload[str(self.req_b.pk)],
            {'camp_id': str(self.camp_b.pk), 'item_name': 'Emergency Blankets', 'unit': 'units'},
        )

        post_resp = self.client.post(
            reverse('donations:donate_material'),
            data={
                'campaign': 'Relief Drive',
                'relief_camp': str(self.camp_b.pk),
                'requirement': str(self.req_a.pk),
                'item_name': 'Rice Bags',
                'quantity': '10',
                'unit': 'kg',
                'state': 'Tamil Nadu',
                'city': 'Chennai',
            },
        )
        self.assertEqual(post_resp.status_code, 200)
        post_html = post_resp.content.decode('utf-8')
        self.assertIn('id="material-requirement-sync-data" type="application/json"', post_html)

    def test_camp_dashboard_modals_outside_table_responsive_and_triggers_intact(self):
        with override_settings(MEDIA_ROOT=self._media_dir.name):
            dispatched = Donation.objects.create(
                donation_code='DT-2026-8801',
                donation_type=Donation.TYPE_MATERIAL,
                item_name='Rice Bags',
                quantity=Decimal('15.00'),
                unit='kg',
                relief_camp=self.camp_a,
                requirement=self.req_a,
                status=Donation.STATUS_DISPATCHED,
                donor=self.donor,
            )
            self.client.force_login(self.camp_manager)
            resp = self.client.get(reverse('donations:camp_dashboard'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        trigger = f'data-bs-target="#receiveModal{dispatched.pk}"'
        modal_id = f'id="receiveModal{dispatched.pk}"'
        self.assertIn(trigger, html)
        self.assertIn(modal_id, html)
        self.assertIn(reverse('donations:camp_confirm_received', args=[dispatched.pk]), html)

        # Modal must appear outside any .table-responsive or incoming card container
        last_table_close = html.rfind('</table>')
        self.assertGreater(last_table_close, 0)
        self.assertGreater(html.index(modal_id), last_table_close)

    def test_coordinator_dashboard_modals_outside_tables_and_no_form_in_btn_group(self):
        with override_settings(MEDIA_ROOT=self._media_dir.name):
            money_don = Donation.objects.create(
                donation_code='DT-2026-8802',
                donation_type=Donation.TYPE_MONEY,
                amount=Decimal('500.00'),
                donor=self.donor,
                donor_name='Donor Name',
                donor_email='donor@example.com',
                status=Donation.STATUS_CREATED,
            )
            proof = PaymentProof.objects.create(
                donation=money_don,
                image=SimpleUploadedFile('proof.png', _make_png_bytes(), content_type='image/png'),
                transaction_id='UI9988776655',
                verification_status='OCR_ACCEPTED',
            )
            self.client.force_login(self.coordinator)
            resp = self.client.get(reverse('donations:coordinator_dashboard'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        self.assertNotIn('class="btn-group', html)
        trigger = f'data-bs-target="#rejectModal{proof.pk}"'
        modal_id = f'id="rejectModal{proof.pk}"'
        self.assertIn(trigger, html)
        self.assertIn(modal_id, html)
        tab_content_end = html.rindex('</div>\n\n<!-- Payment Proof Rejection Modals')
        self.assertGreater(html.index(modal_id), tab_content_end)

    def test_track_detail_and_donor_detail_responsive_media_and_tracker(self):
        with override_settings(MEDIA_ROOT=self._media_dir.name):
            mp4_header = b'\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2'
            donation = Donation.objects.create(
                donation_code='DT-2026-8803',
                donation_type=Donation.TYPE_MATERIAL,
                item_name='Emergency Blankets',
                quantity=Decimal('10.00'),
                unit='units',
                relief_camp=self.camp_b,
                requirement=self.req_b,
                donor=self.donor,
                status=Donation.STATUS_DELIVERED,
            )
            DeliveryProof.objects.create(
                donation=donation,
                uploaded_by=self.camp_manager,
                image=SimpleUploadedFile('deliv.png', _make_png_bytes(), content_type='image/png'),
                video=SimpleUploadedFile('deliv.mp4', mp4_header, content_type='video/mp4'),
                verification_status='VERIFIED',
                is_public=True,
            )

            track_resp = self.client.get(reverse('donations:track_detail', args=[donation.donation_code]))
            self.assertEqual(track_resp.status_code, 200)
            track_html = track_resp.content.decode('utf-8')
            self.assertIn('class="step-tracker-wrap"', track_html)
            self.assertIn('<div class="step-label">', track_html)
            self.assertNotIn('step-label d-none d-md-block', track_html)

            self.client.force_login(self.donor)
            donor_resp = self.client.get(reverse('donations:donor_donation_detail', args=[donation.donation_code]))
            self.assertEqual(donor_resp.status_code, 200)
            donor_html = donor_resp.content.decode('utf-8')
            self.assertIn('<video controls playsinline preload="metadata"', donor_html)

    def test_responsive_forms_grids_and_static_assets_csp_safety(self):
        reg_html = self.client.get(reverse('donations:register')).content.decode('utf-8')
        self.assertIn('col-12 col-sm-6', reg_html)
        self.assertNotIn('class="col-6"', reg_html)

        track_html = self.client.get(reverse('donations:track')).content.decode('utf-8')
        self.assertIn('d-flex flex-column flex-sm-row gap-2 mb-3', track_html)

        home_resp = self.client.get(reverse('donations:home'))
        self.assertEqual(home_resp.status_code, 200)
        home_html = home_resp.content.decode('utf-8')
        self.assertIn('row-cols-lg-5', home_html)
        csp_header = home_resp.headers.get('Content-Security-Policy', '')
        self.assertIn("connect-src 'self'", csp_header)

        base_dir = Path(settings.BASE_DIR)
        css_text = (base_dir / 'static' / 'css' / 'style.css').read_text(encoding='utf-8')
        for token in (
            '.max-w-600',
            '.max-w-700',
            '.letter-spacing-1',
            '.dt-clipboard-textarea',
            '.step-tracker-wrap',
            'min-height: 100dvh;',
            '#adminUpiIdDisplay',
            'white-space: nowrap;',
        ):
            self.assertIn(token, css_text)

        charts_js = (base_dir / 'static' / 'js' / 'charts.js').read_text(encoding='utf-8')
        self.assertIn("toLocaleString('en-IN')", charts_js)

        money_js = (base_dir / 'static' / 'js' / 'money_donation.js').read_text(encoding='utf-8')
        self.assertNotIn('alert(', money_js)
        self.assertIn('document.execCommand', money_js)

        app_js = (base_dir / 'static' / 'js' / 'app.js').read_text(encoding='utf-8')
        self.assertIn("typeof bootstrap !== 'undefined'", app_js)

        # Verify no multiline {{ ... }} tags or inline event/style attributes across templates
        for tpl in (base_dir / 'templates').rglob('*.html'):
            lines = tpl.read_text(encoding='utf-8').splitlines()
            for lineno, line in enumerate(lines, 1):
                self.assertFalse(
                    ('{{' in line and '}}' not in line) or ('}}' in line and '{{' not in line),
                    f"Multiline template variable in {tpl}:{lineno}",
                )
                lower = line.lower()
                for forbidden in ('onclick=', 'onchange=', 'onsubmit=', 'onload=', 'onerror=', 'style='):
                    self.assertNotIn(forbidden, lower, f"Inline {forbidden} in {tpl}:{lineno}")
