import shutil
import tempfile
from datetime import timedelta
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch

from auditlog.models import LogEntry
from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.http import Http404
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from .crypto import decrypt_nin, encrypt_nin, get_fernet, hash_nin
from .forms import MAX_UPLOAD_SIZE, _validate_upload
from .models import (
    Employer,
    EmployerRequest,
    FacilityInvitation,
    FacilityMembership,
    Flag,
    HRRegistrationRequest,
    LicenceDocument,
    Notification,
    Nurse,
)
from .permissions import (
    HR,
    SUPER_ADMIN,
    SUPERVISOR,
    can_reveal_nin,
    can_view_nurse_photo,
    filter_employers_for_user,
    is_reviewer,
    nurses_for_user,
)
from .services import (
    _generate_nanm_id,
    reveal_nin,
    revoke_nurse,
    suspend_nurse,
    transition_nurse,
)
from .views import _serve_media

User = get_user_model()
TEST_KEY = Fernet.generate_key().decode()


def image_upload(name="selfie.jpg", color="blue"):
    buffer = BytesIO()
    Image.new("RGB", (20, 20), color).save(buffer, format="JPEG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")


def png_upload(name="scan.png"):
    buffer = BytesIO()
    Image.new("RGB", (20, 20), "green").save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


def pdf_upload(name="licence.pdf", extra=b""):
    content = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" + extra
    return SimpleUploadedFile(name, content, content_type="application/pdf")


@override_settings(NIN_ENCRYPTION_KEY=TEST_KEY)
class RegistryTestBase(TestCase):
    @classmethod
    def setUpClass(cls):
        cls._media_root = tempfile.mkdtemp()
        cls._media_override = override_settings(
            MEDIA_ROOT=cls._media_root,
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {
                        "location": cls._media_root,
                        "base_url": settings.MEDIA_URL,
                    },
                },
                "staticfiles": {
                    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
                },
            },
        )
        cls._media_override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._media_override.disable()
        shutil.rmtree(cls._media_root, ignore_errors=True)

    @classmethod
    def setUpTestData(cls):
        call_command("setup_groups", stdout=StringIO())

        cls.employer = Employer.objects.create(
            name="Demo Hospital",
            type=Employer.Type.HOSPITAL,
            lga="Jos North",
            approved=True,
        )
        cls.other_employer = Employer.objects.create(
            name="Other Clinic",
            type=Employer.Type.CLINIC,
            lga="Jos South",
            approved=True,
        )

        cls.reviewer = User.objects.create_user(
            username="reviewer", password="test-pass", is_staff=True
        )
        cls.reviewer.groups.add(Group.objects.get(name=SUPERVISOR))
        cls.supervisor = User.objects.create_user(
            username="supervisor", password="test-pass", is_staff=True
        )
        cls.supervisor.groups.add(Group.objects.get(name=SUPERVISOR))
        cls.super_admin = User.objects.create_user(
            username="superadmin", password="test-pass", is_staff=True
        )
        cls.super_admin.groups.add(Group.objects.get(name=SUPER_ADMIN))
        cls.hr = User.objects.create_user(username="hr", password="test-pass", is_staff=True)
        cls.hr.groups.add(Group.objects.get(name=HR))
        cls.other_hr = User.objects.create_user(
            username="other-hr", password="test-pass", is_staff=True
        )
        cls.other_hr.groups.add(Group.objects.get(name=HR))
        cls.no_group = User.objects.create_user(username="no-group", password="test-pass")
        cls.employer.hr_users.add(cls.hr)
        cls.other_employer.hr_users.add(cls.other_hr)

    def create_nurse(self, **kwargs):
        values = {
            "full_name": "Test Nurse",
            "phone": "08030000001",
            "email": "nurse@example.test",
            "licence_number": f"LIC-{Nurse.objects.count() + 1}",
            "licence_expiry": timezone.localdate() + timedelta(days=365),
            "employer": self.employer,
            "record_status": Nurse.RecordStatus.PENDING,
        }
        nin = kwargs.pop("nin", None)
        values.update(kwargs)
        nurse = Nurse(**values)
        if nin:
            nurse.set_nin(nin)
        nurse.save()
        return nurse

    def registration_data(self, **overrides):
        values = {
            "full_name": "New Nurse",
            "phone": "08031234567",
            "email": "new@example.test",
            "licence_number": "PLT-LIC-NEW",
            "licence_expiry": (timezone.localdate() + timedelta(days=365)).isoformat(),
            "specialty": "General Nursing",
            "cadre": "Nurse",
            "employer": self.employer.pk,
            "ward": "Ward 1",
            "nin": "12345678901",
            "consent": "on",
            "licence_scan": pdf_upload(),
            "selfie": image_upload(),
        }
        values.update(overrides)
        return values


class CoreModelTests(RegistryTestBase):
    def test_tables_and_reference(self):
        nurse = self.create_nurse(nin="12345678901")
        self.assertEqual(nurse.reference, f"REQ-{nurse.pk:06d}")
        self.assertTrue(Nurse._meta.db_table)
        for model in (Employer, Nurse, LicenceDocument, Flag, Notification):
            self.assertTrue(model._meta.db_table)

    def test_approved_nurse_requires_nanm_id(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Nurse.objects.create(
                    full_name="No ID",
                    phone="08030000002",
                    email="noid@example.test",
                    licence_number="LIC-NOID",
                    licence_expiry=timezone.localdate(),
                    employer=self.employer,
                    record_status=Nurse.RecordStatus.APPROVED,
                )

    def test_invalid_record_status_is_rejected(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Nurse.objects.create(
                    full_name="Bad Status",
                    phone="08030000003",
                    email="bad@example.test",
                    licence_number="LIC-BAD",
                    licence_expiry=timezone.localdate(),
                    employer=self.employer,
                    record_status="bogus",
                )

    def test_approval_issues_random_nanm_id(self):
        nurse = self.create_nurse(full_name="Random ID Nurse")
        transition_nurse(self.supervisor, nurse, "approved")
        nurse.refresh_from_db()
        self.assertRegex(nurse.nanm_id, r"^PLT-NUR-\d{6}$")

    def test_nanm_id_generation_uses_random_value(self):
        self.create_nurse(
            nanm_id="PLT-NUR-000123",
            record_status=Nurse.RecordStatus.APPROVED,
        )
        with patch("registry.services.secrets.randbelow", side_effect=[122, 455]):
            self.assertEqual(_generate_nanm_id(), "PLT-NUR-000456")

    def test_nanm_id_generation_skips_demo_id(self):
        with patch("registry.services.secrets.randbelow", side_effect=[103, 455]):
            self.assertEqual(_generate_nanm_id(), "PLT-NUR-000456")

    def test_nanm_id_is_unique(self):
        self.create_nurse(
            nanm_id="PLT-NUR-000001",
            record_status=Nurse.RecordStatus.APPROVED,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_nurse(
                    nanm_id="PLT-NUR-000001",
                    record_status=Nurse.RecordStatus.APPROVED,
                )

    def test_notification_is_unique_per_nurse_type_and_expiry(self):
        nurse = self.create_nurse()
        Notification.objects.create(
            nurse=nurse,
            type=Notification.Type.EXPIRY_REMINDER,
            licence_expiry=nurse.licence_expiry,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Notification.objects.create(
                    nurse=nurse,
                    type=Notification.Type.EXPIRY_REMINDER,
                    licence_expiry=nurse.licence_expiry,
                )


class CryptoAndAuditTests(RegistryTestBase):
    def test_encryption_round_trip_and_masking(self):
        nurse = self.create_nurse(nin="12345678901")
        self.assertNotEqual(nurse.nin_encrypted, "12345678901")
        self.assertEqual(nurse.nin_last4, "8901")
        self.assertEqual(nurse.nin_masked, "*******8901")
        self.assertEqual(nurse.get_nin(), "12345678901")
        self.assertEqual(decrypt_nin(nurse.nin_encrypted), "12345678901")

    def test_hash_is_stable_and_not_plaintext(self):
        first = hash_nin("12345678901")
        second = hash_nin("12345678901")
        other = hash_nin("12345678902")
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertNotIn("12345678901", first)

    def test_missing_and_invalid_key_raise_clear_error(self):
        with override_settings(NIN_ENCRYPTION_KEY=""):
            with self.assertRaises(ImproperlyConfigured):
                get_fernet()
        with override_settings(NIN_ENCRYPTION_KEY="not-a-key"):
            with self.assertRaises(ImproperlyConfigured):
                get_fernet()

    def test_reveal_nin_is_audited_for_reviewer(self):
        nurse = self.create_nurse(nin="12345678901")
        self.assertEqual(reveal_nin(self.reviewer, nurse), "12345678901")
        self.assertTrue(
            LogEntry.objects.filter(
                actor=self.reviewer,
                action=LogEntry.Action.ACCESS,
            ).exists()
        )

    def test_reveal_nin_denied_for_hr(self):
        nurse = self.create_nurse(nin="12345678901")
        with self.assertRaises(PermissionDenied):
            reveal_nin(self.hr, nurse)
        self.assertFalse(
            LogEntry.objects.filter(
                actor=self.hr,
                action=LogEntry.Action.ACCESS,
            ).exists()
        )


class PermissionTests(RegistryTestBase):
    def test_groups_exist_with_permissions(self):
        for group_name in (SUPERVISOR, SUPER_ADMIN, HR):
            self.assertTrue(Group.objects.filter(name=group_name).exists())
            self.assertGreater(Group.objects.get(name=group_name).permissions.count(), 0)

    def test_role_helpers(self):
        self.assertTrue(can_reveal_nin(self.reviewer))
        self.assertTrue(can_reveal_nin(self.supervisor))
        self.assertTrue(can_reveal_nin(self.super_admin))
        self.assertFalse(can_reveal_nin(self.hr))
        self.assertTrue(is_reviewer(self.supervisor))
        self.assertFalse(is_reviewer(self.no_group))

    def test_hr_scoping(self):
        own = self.create_nurse(full_name="Own Employer")
        other = self.create_nurse(full_name="Other Employer", employer=self.other_employer)

        self.assertEqual(list(nurses_for_user(self.hr)), [own])
        self.assertEqual(list(nurses_for_user(self.other_hr)), [other])
        self.assertEqual(nurses_for_user(self.no_group).count(), 0)
        self.assertEqual(nurses_for_user(self.reviewer).count(), 2)
        self.assertEqual(list(filter_employers_for_user(self.hr)), [self.employer])
        self.assertEqual(filter_employers_for_user(self.no_group).count(), 0)

    def test_hr_photo_access_is_employer_scoped(self):
        nurse = self.create_nurse()
        self.assertTrue(can_view_nurse_photo(self.hr, nurse))
        self.assertFalse(can_view_nurse_photo(self.other_hr, nurse))
        self.assertTrue(can_view_nurse_photo(self.reviewer, nurse))


class ProtectedMediaTests(RegistryTestBase):
    def setUp(self):
        self.nurse = self.create_nurse(nin="12345678901")
        self.nurse.photo.save("selfie.jpg", image_upload(), save=True)
        self.document = LicenceDocument.objects.create(
            nurse=self.nurse,
            file=pdf_upload(),
            document_type=LicenceDocument.DocumentType.INITIAL,
        )

    def test_files_live_under_media_root(self):
        self.assertTrue(Path(self.nurse.photo.path).is_relative_to(settings.MEDIA_ROOT))
        self.assertTrue(Path(self.document.file.path).is_relative_to(settings.MEDIA_ROOT))
        self.assertIn("nurse_photos/", self.nurse.photo.name)
        self.assertIn("licence_scans/", self.document.file.name)

    def test_direct_media_path_is_not_routed(self):
        response = self.client.get(settings.MEDIA_URL + self.nurse.photo.name)
        self.assertEqual(response.status_code, 404)

    def test_anonymous_document_access_redirects_to_login(self):
        response = self.client.get(
            reverse("registry:protected_document", args=[self.document.pk])
        )
        self.assertEqual(response.status_code, 302)

    def test_hr_cannot_view_licence_document(self):
        self.client.force_login(self.hr)
        response = self.client.get(
            reverse("registry:protected_document", args=[self.document.pk])
        )
        self.assertEqual(response.status_code, 403)

    def test_reviewer_can_view_licence_document(self):
        self.client.force_login(self.reviewer)
        response = self.client.get(
            reverse("registry:protected_document", args=[self.document.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"%PDF-", b"".join(response.streaming_content))

    def test_hr_can_view_own_employer_photo_only(self):
        self.client.force_login(self.hr)
        response = self.client.get(
            reverse("registry:protected_nurse_photo", args=[self.nurse.pk])
        )
        self.assertEqual(response.status_code, 200)

        self.client.force_login(self.other_hr)
        response = self.client.get(
            reverse("registry:protected_nurse_photo", args=[self.nurse.pk])
        )
        self.assertEqual(response.status_code, 403)

    def test_unreadable_storage_file_returns_404(self):
        class MissingFile:
            name = "missing.jpg"

            def open(self, mode="rb"):
                raise OSError("missing")

        with self.assertRaises(Http404):
            _serve_media(MissingFile())


class RegistrationTests(RegistryTestBase):
    def test_legacy_registration_route_redirects_to_react(self):
        response = self.client.get(reverse("registry:register"))
        self.assertRedirects(
            response,
            f"{settings.FRONTEND_BASE_URL}/nurse/register",
            fetch_redirect_response=False,
        )

    def test_hr_cannot_submit_legacy_registration(self):
        self.client.force_login(self.hr)
        response = self.client.post(
            reverse("registry:register"),
            self.registration_data(),
        )
        self.assertRedirects(
            response,
            f"{settings.FRONTEND_BASE_URL}/nurse/register",
            fetch_redirect_response=False,
        )
        self.assertFalse(Nurse.objects.filter(full_name="New Nurse").exists())

    def test_registration_success_redirects_to_dashboard(self):
        nurse = self.create_nurse()
        response = self.client.get(
            reverse("registry:registration_success", args=[nurse.pk])
        )
        self.assertRedirects(
            response,
            f"{settings.FRONTEND_BASE_URL}/nurse/dashboard",
            fetch_redirect_response=False,
        )

    def test_api_registration_creates_pending_nurse_with_consent(self):
        client = APIClient()
        data = self.registration_data(
            email="new@example.test",
            password="SecurePass123!",
        )
        response = client.post("/api/v1/register/", data, format="multipart")

        self.assertEqual(response.status_code, 201)
        nurse = Nurse.objects.get(full_name="New Nurse")
        self.assertEqual(nurse.record_status, Nurse.RecordStatus.PENDING)
        self.assertIsNotNone(nurse.consent_at)
        self.assertEqual(nurse.get_nin(), "12345678901")
        self.assertTrue(nurse.photo)
        self.assertEqual(nurse.documents.count(), 1)

    def test_api_registration_requires_consent(self):
        client = APIClient()
        data = self.registration_data(
            email="new@example.test",
            password="SecurePass123!",
        )
        data.pop("consent")
        response = client.post("/api/v1/register/", data, format="multipart")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Nurse.objects.filter(full_name="New Nurse").exists())

    def test_api_duplicate_nin_warns_and_can_be_confirmed(self):
        existing = self.create_nurse(nin="11111111111", licence_number="EXISTING-LIC")
        client = APIClient()
        data = self.registration_data(
            email="new@example.test",
            password="SecurePass123!",
            nin="11111111111",
            licence_number="NEW-LIC",
        )

        response = client.post("/api/v1/register/", data, format="multipart")
        self.assertEqual(response.status_code, 400)
        self.assertIn("confirm_duplicate", response.data)
        self.assertEqual(Nurse.objects.count(), 1)

        data = self.registration_data(
            email="new@example.test",
            password="SecurePass123!",
            nin="11111111111",
            licence_number="NEW-LIC",
            confirm_duplicate="on",
        )
        response = client.post("/api/v1/register/", data, format="multipart")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Nurse.objects.count(), 2)
        self.assertNotEqual(Nurse.objects.get(full_name="New Nurse").pk, existing.pk)

    def test_api_duplicate_licence_number_warns(self):
        self.create_nurse(nin="11111111111", licence_number="DUP-LIC")
        client = APIClient()
        response = client.post(
            "/api/v1/register/",
            self.registration_data(
                email="new@example.test",
                password="SecurePass123!",
                nin="22222222222",
                licence_number="dup-lic",
            ),
            format="multipart",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("confirm_duplicate", response.data)
        self.assertEqual(Nurse.objects.count(), 1)

    def test_api_no_duplicate_creates_nurse(self):
        client = APIClient()
        response = client.post(
            "/api/v1/register/",
            self.registration_data(
                email="new@example.test",
                password="SecurePass123!",
                nin="33333333333",
                licence_number="UNIQUE-LIC",
            ),
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(Nurse.objects.filter(full_name="New Nurse").exists())


class UploadValidationTests(RegistryTestBase):
    def test_pdf_jpg_and_png_are_accepted(self):
        uploads = [
            pdf_upload(),
            image_upload("scan.jpg"),
            png_upload(),
        ]
        for upload in uploads:
            with self.subTest(name=upload.name):
                self.assertIs(_validate_upload(upload, "Scan", allow_pdf=True), upload)

    def test_invalid_pdf_header_is_rejected(self):
        upload = SimpleUploadedFile(
            "scan.pdf",
            b"not a pdf",
            content_type="application/pdf",
        )
        with self.assertRaisesMessage(Exception, "not a valid PDF"):
            _validate_upload(upload, "Scan", allow_pdf=True)

    def test_oversized_upload_is_rejected(self):
        upload = pdf_upload(extra=b"0" * (MAX_UPLOAD_SIZE + 1))
        with self.assertRaisesMessage(Exception, "10 MB or smaller"):
            _validate_upload(upload, "Scan", allow_pdf=True)

    def test_unsupported_extension_is_rejected(self):
        upload = SimpleUploadedFile(
            "scan.exe",
            b"MZ",
            content_type="application/octet-stream",
        )
        with self.assertRaisesMessage(Exception, "must be one of"):
            _validate_upload(upload, "Scan", allow_pdf=True)

    def test_invalid_image_is_rejected(self):
        upload = SimpleUploadedFile("selfie.jpg", b"not an image", content_type="image/jpeg")
        with self.assertRaisesMessage(Exception, "not a valid image"):
            _validate_upload(upload, "Selfie", allow_pdf=False)

    def test_legacy_registration_page_redirects_to_react(self):
        response = self.client.get(reverse("registry:register"))
        self.assertRedirects(
            response,
            f"{settings.FRONTEND_BASE_URL}/nurse/register",
            fetch_redirect_response=False,
        )

    def test_oversized_scan_returns_field_error(self):
        client = APIClient()
        data = self.registration_data(
            email="new@example.test",
            password="SecurePass123!",
            licence_scan=pdf_upload(extra=b"0" * (MAX_UPLOAD_SIZE + 1)),
        )
        response = client.post("/api/v1/register/", data, format="multipart")
        self.assertEqual(response.status_code, 400)
        self.assertIn("10 MB or smaller", str(response.data))
        self.assertFalse(Nurse.objects.filter(full_name="New Nurse").exists())


class AdminTests(RegistryTestBase):
    def test_superuser_can_open_admin_and_models_are_registered(self):
        self.client.force_login(self.super_admin)
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)
        for model in (Employer, Nurse, LicenceDocument, Flag, Notification):
            self.assertIn(model, admin.site._registry)

    def test_non_staff_user_is_denied_admin(self):
        self.client.force_login(self.no_group)
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 302)

    def test_duplicate_marker_and_preview(self):
        first = self.create_nurse(
            nin="11111111111",
            licence_number="DUP-LIC",
            nanm_id="PLT-NUR-000001",
            record_status=Nurse.RecordStatus.APPROVED,
        )
        second = self.create_nurse(
            nin="11111111111",
            licence_number="OTHER-LIC",
            nanm_id="PLT-NUR-000002",
            record_status=Nurse.RecordStatus.APPROVED,
        )
        document = LicenceDocument.objects.create(nurse=first, file=pdf_upload())

        nurse_admin = admin.site._registry[Nurse]
        document_admin = admin.site._registry[LicenceDocument]
        self.assertTrue(nurse_admin.possible_duplicate(second))
        self.assertIn(
            reverse("registry:protected_document", args=[document.pk]),
            str(document_admin.preview(document)),
        )

    def test_nin_and_status_are_read_only_in_admin(self):
        nurse_admin = admin.site._registry[Nurse]
        self.assertIn("nin_last4", nurse_admin.readonly_fields)
        self.assertIn("record_status", nurse_admin.readonly_fields)

    def test_hr_can_access_admin_with_restricted_scope(self):
        self.client.force_login(self.hr)
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)

        nurse_own = self.create_nurse(full_name="Own Nurse")
        nurse_other = self.create_nurse(full_name="Other Nurse", employer=self.other_employer)
        self.assertEqual(list(nurses_for_user(self.hr)), [nurse_own])
        self.assertEqual(list(nurses_for_user(self.other_hr)), [nurse_other])

        response = self.client.get(reverse("admin:registry_nurse_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, nurse_own.full_name)
        self.assertNotContains(response, nurse_other.full_name)

        response = self.client.get(reverse("admin:registry_nurse_change", args=[nurse_own.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="readonly"')
        self.assertNotContains(response, 'name="_save"')

    def test_hr_admin_listing_is_employer_scoped(self):
        own = self.create_nurse(full_name="Own Employer")
        other = self.create_nurse(full_name="Other Employer", employer=self.other_employer)

        self.client.force_login(self.hr)
        response = self.client.get(reverse("admin:registry_nurse_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, own.full_name)
        self.assertNotContains(response, other.full_name)

    def test_hr_admin_detail_is_read_only_and_restricted(self):
        own = self.create_nurse(full_name="Own Employer")
        other = self.create_nurse(full_name="Other Employer", employer=self.other_employer)

        self.client.force_login(self.hr)
        own_url = reverse("admin:registry_nurse_change", args=[own.pk])
        other_url = reverse("admin:registry_nurse_change", args=[other.pk])

        response = self.client.get(own_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="readonly"')

        response = self.client.get(other_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/django-admin/", response["Location"])

    def test_hr_is_not_allowed_to_edit_from_admin(self):
        nurse = self.create_nurse()
        self.client.force_login(self.hr)
        response = self.client.get(reverse("admin:registry_nurse_change", args=[nurse.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="readonly"')

    def test_super_admin_can_export_selected_nurses_csv(self):
        nurse = self.create_nurse(full_name="Exportable Nurse")
        self.client.force_login(self.super_admin)
        changelist_url = reverse("admin:registry_nurse_changelist")
        response = self.client.post(
            changelist_url,
            {"action": "export_csv", "_selected_action": [str(nurse.pk)]},
            follow=False,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])
        self.assertIn("nanm_id", response.content.decode())
        self.assertIn("Exportable Nurse", response.content.decode())

    def test_super_admin_export_is_not_available_to_hr(self):
        self.client.force_login(self.hr)
        response = self.client.get(reverse("admin:registry_nurse_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Export selected nurses as CSV")

    @override_settings(
        RATELIMIT_ENABLE=False,
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    )
    def test_expiry_reminder_command_is_deduplicated(self):
        nurse = self.create_nurse(
            full_name="Reminder Nurse",
            licence_expiry=timezone.localdate() + timedelta(days=30),
            record_status=Nurse.RecordStatus.APPROVED,
            nanm_id="PLT-NUR-000099",
        )
        call_command("send_expiry_reminders")
        first_count = Notification.objects.filter(
            nurse=nurse,
            type=Notification.Type.EXPIRY_REMINDER,
            licence_expiry=nurse.licence_expiry,
        ).count()
        call_command("send_expiry_reminders")
        second_count = Notification.objects.filter(
            nurse=nurse,
            type=Notification.Type.EXPIRY_REMINDER,
            licence_expiry=nurse.licence_expiry,
        ).count()

        self.assertEqual(first_count, 1)
        self.assertEqual(second_count, 1)
        self.assertEqual(Notification.objects.filter(nurse=nurse).count(), 1)

    def test_licence_status_band_and_reactivation_guard(self):
        nurse = self.create_nurse(
            full_name="Status Check Nurse",
            licence_expiry=timezone.localdate() + timedelta(days=30),
            record_status=Nurse.RecordStatus.APPROVED,
            nanm_id="PLT-NUR-000010",
        )
        self.assertEqual(nurse.licence_status_band, "yellow")
        self.assertEqual(nurse.public_licence_status, "Expiring soon")

        revoked = self.create_nurse(
            full_name="Revoked Nurse",
            licence_expiry=timezone.localdate() + timedelta(days=365),
            record_status=Nurse.RecordStatus.REVOKED,
            nanm_id="PLT-NUR-000011",
        )
        self.assertEqual(revoked.licence_status_band, "red")
        self.assertEqual(revoked.public_licence_status, "Revoked")

        with self.assertRaises(ValidationError):
            transition_nurse(self.supervisor, revoked, "approved", "reactivating")

    def test_suspend_and_revoke_helpers_accept_reason(self):
        nurse = self.create_nurse(
            full_name="Action Nurse",
            licence_expiry=timezone.localdate() + timedelta(days=365),
            record_status=Nurse.RecordStatus.APPROVED,
            nanm_id="PLT-NUR-000012",
        )
        suspend_nurse(self.supervisor, nurse.pk, "misuse of licence")
        nurse.refresh_from_db()
        self.assertEqual(nurse.record_status, Nurse.RecordStatus.SUSPENDED)

        revoke_nurse(self.supervisor, nurse.pk, "serious breach")
        nurse.refresh_from_db()
        self.assertEqual(nurse.record_status, Nurse.RecordStatus.REVOKED)


class HRWorkflowTests(RegistryTestBase):
    def test_legacy_hr_registration_route_redirects_without_creating_request(self):
        response = self.client.post(
            reverse("registry:hr_registration"),
            {
                "email": "hr@plateauhospital.test",
                "hospital_name": "Plateau Health Centre",
                "employer_type": Employer.Type.HOSPITAL,
                "lga": "Jos North",
                "contact_email": "contact@plateauhospital.test",
                "password": "StrongPass123!",
            },
        )
        self.assertRedirects(
            response,
            f"{settings.FRONTEND_BASE_URL}/hospital/register",
            fetch_redirect_response=False,
        )
        self.assertFalse(
            HRRegistrationRequest.objects.filter(email="hr@plateauhospital.test").exists()
        )

    def test_hr_registration_api_is_closed(self):
        response = self.client.post(
            "/api/v1/hr/register/",
            {
                "email": "hr@plateauhospital.test",
                "hospital_name": "Plateau Health Centre",
                "employer_type": Employer.Type.HOSPITAL,
                "lga": "Jos North",
                "contact_email": "contact@plateauhospital.test",
                "password": "StrongPass123!",
            },
        )
        self.assertEqual(response.status_code, 410)
        self.assertFalse(
            HRRegistrationRequest.objects.filter(email="hr@plateauhospital.test").exists()
        )

    def test_legacy_hr_review_endpoint_is_closed(self):
        registration = HRRegistrationRequest.objects.create(
            email="approvedhr@plateauhospital.test",
            hospital_name="Approved Hospital",
            employer_type=Employer.Type.HOSPITAL,
            lga="Jos North",
            contact_email="admin@approvedhospital.test",
        )
        self.client.force_login(self.super_admin)
        legacy_response = self.client.get(
            reverse("registry:approve_hr_registration", args=[registration.pk])
        )
        self.assertRedirects(
            legacy_response,
            f"{settings.FRONTEND_BASE_URL}/admin/facilities?tab=review",
            fetch_redirect_response=False,
        )
        response = self.client.post(
            f"/api/v1/admin/hr-registrations/{registration.pk}/",
            {"action": "approve"},
        )
        self.assertEqual(response.status_code, 410)
        self.assertFalse(User.objects.filter(username="approvedhr").exists())
        registration.refresh_from_db()
        self.assertEqual(registration.status, HRRegistrationRequest.Status.PENDING)

    def test_reviewers_are_not_publicly_self_service(self):
        response = self.client.get(reverse("registry:register"))
        self.assertRedirects(
            response,
            f"{settings.FRONTEND_BASE_URL}/nurse/register",
            fetch_redirect_response=False,
        )

    def test_hr_can_verify_any_nurse_by_explicit_id(self):
        nurse = self.create_nurse(full_name="Other Employer Nurse", employer=self.other_employer, nanm_id="PLT-NUR-999999", record_status=Nurse.RecordStatus.APPROVED)
        self.client.force_login(self.hr)
        response = self.client.get(f"/api/v1/verify/{nurse.nanm_id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["full_name"], nurse.full_name)
        self.assertEqual(response.json()["nanm_id"], nurse.nanm_id)



class SmokeTests(RegistryTestBase):
    """Smoke test suite for core workflows."""
    
    def test_public_verification(self):
        """Test public verification endpoint."""
        from django.test import Client
        client = Client()
        response = client.get('/verify/')
        self.assertRedirects(
            response,
            f"{settings.FRONTEND_BASE_URL}/verify",
            fetch_redirect_response=False,
        )
    
    def test_admin_access(self):
        """Test admin access."""
        from django.test import Client
        client = Client()
        client.force_login(self.super_admin)
        response = client.get('/django-admin/')
        self.assertEqual(response.status_code, 200)


class FeatureWorkflowTests(RegistryTestBase):
    def test_unlisted_employer_creates_request_without_linking(self):
        from .models import EmployerRequest
        from .services import request_employer

        nurse = self.create_nurse()
        result = request_employer(nurse, "Brand New Clinic", lga="Jos East")
        nurse.refresh_from_db()
        self.assertEqual(result["status"], "pending")
        self.assertIsNone(nurse.employer)
        request = EmployerRequest.objects.get(nurse=nurse)
        self.assertEqual(request.normalized_name, "brand new clinic")
        self.assertEqual(request.status, EmployerRequest.Status.PENDING)

    def test_approved_employer_name_links_directly(self):
        from .services import request_employer

        nurse = self.create_nurse()
        result = request_employer(nurse, "  DEMO   hospital ")
        nurse.refresh_from_db()
        self.assertEqual(result["status"], "linked")
        self.assertEqual(nurse.employer, self.employer)

    def test_review_employer_request_approves_and_links(self):
        from .models import EmployerRequest
        from .services import request_employer, review_employer_request

        nurse = self.create_nurse()
        result = request_employer(nurse, "Fresh Health Post", lga="Jos East")
        record = review_employer_request(self.supervisor, result["request"].pk, True)
        nurse.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual(record.status, EmployerRequest.Status.APPROVED)
        self.assertTrue(nurse.employer.approved)
        self.assertEqual(nurse.employer.name, "Fresh Health Post")
        self.assertTrue(
            Notification.objects.filter(nurse=nurse, type="employer_request_approved").exists()
        )

    def test_merge_employers_moves_nurses_and_hr(self):
        from .services import merge_employers

        source = Employer.objects.create(name="Old Branch", lga="Jos East", approved=True)
        source.hr_users.add(self.other_hr)
        nurse = self.create_nurse(employer=source)
        target = merge_employers(self.super_admin, source.pk, self.employer.pk)
        nurse.refresh_from_db()
        self.assertEqual(nurse.employer, target)
        self.assertTrue(target.hr_users.filter(pk=self.other_hr.pk).exists())
        self.assertFalse(Employer.objects.filter(pk=source.pk).exists())

    def test_public_state_values(self):
        today = timezone.localdate()
        valid = self.create_nurse(
            nanm_id="PLT-NUR-900001",
            record_status=Nurse.RecordStatus.APPROVED,
            licence_expiry=today + timedelta(days=365),
        )
        expiring = self.create_nurse(
            nanm_id="PLT-NUR-900002",
            record_status=Nurse.RecordStatus.APPROVED,
            licence_expiry=today + timedelta(days=30),
        )
        expired = self.create_nurse(
            nanm_id="PLT-NUR-900003",
            record_status=Nurse.RecordStatus.APPROVED,
            licence_expiry=today - timedelta(days=1),
        )
        pending = self.create_nurse(nanm_id="PLT-NUR-900004")
        self.assertEqual(valid.public_state, "valid")
        self.assertEqual(expiring.public_state, "expiring")
        self.assertEqual(expired.public_state, "expired")
        self.assertEqual(pending.public_state, "not_public")

    def test_registration_with_unlisted_employer_opens_request(self):
        from .models import EmployerRequest

        client = APIClient()
        data = self.registration_data(
            employer="",
            custom_employer_name="Unlisted Health Centre",
            password="StrongPass123!",
        )
        response = client.post("/api/v1/register/", data, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        nurse = Nurse.objects.get(full_name="New Nurse")
        self.assertIsNone(nurse.employer)
        self.assertTrue(
            EmployerRequest.objects.filter(
                nurse=nurse, requested_name="Unlisted Health Centre"
            ).exists()
        )


class PrepareFacilityOnboardingCommandTests(TestCase):
    def setUp(self):
        self.hr_group, _ = Group.objects.get_or_create(name=HR)
        self.hr_user = User.objects.create_user(
            username="legacy-hr",
            email="legacy-hr@example.test",
            password="password",
        )
        self.hr_user.groups.add(self.hr_group)
        self.employer = Employer.objects.create(
            name="Legacy General Hospital",
            lga="Jos North",
            approved=True,
            onboarding_status=Employer.OnboardingStatus.APPROVED,
            email_verified_at=timezone.now(),
        )
        self.employer.hr_users.add(self.hr_user)
        FacilityMembership.objects.create(
            facility=self.employer,
            user=self.hr_user,
            role=FacilityMembership.Role.FACILITY_ADMIN,
        )
        FacilityInvitation.objects.create(
            facility=self.employer,
            email="invitee@example.test",
            token_hash="a" * 64,
            created_by=self.hr_user,
            expires_at=timezone.now() + timedelta(days=7),
        )
        self.nurse = Nurse.objects.create(
            full_name="Legacy Nurse",
            phone="08030000000",
            email="legacy-nurse@example.test",
            licence_number="NMCN-LEGACY-1",
            licence_expiry=timezone.localdate() + timedelta(days=365),
            employer=self.employer,
        )
        self.hr_request = HRRegistrationRequest.objects.create(
            email="pending-hr@example.test",
            hospital_name="Legacy General Hospital",
            lga="Jos North",
        )
        self.employer_request = EmployerRequest.objects.create(
            requested_name="Another Clinic",
            lga="Jos South",
            nurse=self.nurse,
        )

    def test_dry_run_reports_without_changes(self):
        output = StringIO()
        call_command("prepare_facility_onboarding", stdout=output)
        self.employer.refresh_from_db()
        self.assertTrue(self.employer.approved)
        self.assertTrue(self.hr_user.groups.filter(name=HR).exists())
        self.assertIn("Dry run", output.getvalue())

    def test_reset_preserves_employers_and_nurses_but_revokes_hr_access(self):
        call_command(
            "prepare_facility_onboarding",
            "--yes",
            "--skip-backup",
            stdout=StringIO(),
        )
        self.employer.refresh_from_db()
        self.nurse.refresh_from_db()
        self.hr_user.refresh_from_db()
        self.hr_request.refresh_from_db()
        self.employer_request.refresh_from_db()

        self.assertFalse(self.employer.approved)
        self.assertEqual(self.employer.onboarding_status, Employer.OnboardingStatus.DRAFT)
        self.assertIsNone(self.employer.email_verified_at)
        self.assertEqual(self.employer.hr_users.count(), 0)
        self.assertEqual(FacilityMembership.objects.count(), 0)
        self.assertEqual(FacilityInvitation.objects.count(), 0)

        self.assertEqual(self.nurse.employer_id, self.employer.pk)
        self.assertTrue(User.objects.filter(pk=self.hr_user.pk).exists())
        self.assertFalse(self.hr_user.groups.filter(name=HR).exists())

        self.assertEqual(self.hr_request.status, HRRegistrationRequest.Status.REJECTED)
        self.assertIn("onboarding", self.hr_request.reason)
        self.assertEqual(self.employer_request.status, EmployerRequest.Status.REJECTED)
        self.assertIn("onboarding", self.employer_request.reason)
