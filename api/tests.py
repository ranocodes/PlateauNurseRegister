import shutil
import tempfile
from datetime import timedelta
from io import BytesIO
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core import mail, signing
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from registry.models import Employer, FacilityMembership, HRRegistrationRequest, LicenceDocument, Nurse

User = get_user_model()
TEST_KEY = Fernet.generate_key().decode()


def image_upload():
    buffer = BytesIO()
    Image.new("RGB", (20, 20), "blue").save(buffer, format="JPEG")
    return SimpleUploadedFile("selfie.jpg", buffer.getvalue(), content_type="image/jpeg")


def pdf_upload():
    return SimpleUploadedFile("licence.pdf", b"%PDF-1.4\nregistry test", content_type="application/pdf")


@override_settings(NIN_ENCRYPTION_KEY=TEST_KEY)
class RegistryAPITests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls._media_root = tempfile.mkdtemp()
        cls._storage_override = override_settings(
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
        cls._storage_override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._storage_override.disable()
        shutil.rmtree(cls._media_root, ignore_errors=True)

    def setUp(self):
        self.client = APIClient()
        self.hr_group, _ = Group.objects.get_or_create(name="HR")
        self.reviewer_group, _ = Group.objects.get_or_create(name="Supervisor")
        self.admin_group, _ = Group.objects.get_or_create(name="Super Admin")
        self.employer = Employer.objects.create(name="Approved Hospital", lga="Jos North", approved=True)
        self.other_employer = Employer.objects.create(name="Other Hospital", lga="Jos South", approved=True)
        self.hr = User.objects.create_user(username="hr", email="hr@example.test", password="password")
        self.hr.groups.add(self.hr_group)
        self.employer.hr_users.add(self.hr)
        self.reviewer = User.objects.create_user(username="reviewer", email="reviewer@example.test", password="password")
        self.reviewer.groups.add(self.reviewer_group)
        self.admin = User.objects.create_user(username="superadmin", email="admin@example.test", password="password")
        self.admin.groups.add(self.admin_group)
        self.nurse_user = User.objects.create_user(username="nurse@example.test", email="nurse@example.test", password="password")
        self.other_nurse_user = User.objects.create_user(username="other@example.test", email="other@example.test", password="password")
        self.nurse = self.make_nurse(self.employer, self.nurse_user)
        self.other_nurse = self.make_nurse(self.other_employer, self.other_nurse_user, "Other Nurse")
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.nurse_user).key}")

    def make_nurse(self, employer, user, name="Test Nurse"):
        nurse = Nurse.objects.create(
            user=user,
            full_name=name,
            phone="08030000001",
            email=user.email,
            licence_number=f"LIC-{user.pk}",
            licence_expiry=timezone.localdate() + timedelta(days=365),
            employer=employer,
            nanm_id=f"PLT-NUR-{user.pk:06d}",
            record_status=Nurse.RecordStatus.APPROVED,
        )
        return nurse

    def test_public_verify_returns_serializer_contract(self):
        response = self.client.get(f"/api/v1/verify/{self.nurse.nanm_id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["full_name"], self.nurse.full_name)
        self.assertEqual(response.data["employer"], self.employer.name)
        self.assertIn("licence_status", response.data)
        self.assertIn(
            f"/verify/{self.nurse.nanm_id}/qr/",
            response.data["qr_url"],
        )

    def test_public_card_returns_minimal_signed_payload(self):
        token = signing.dumps(
            {"nurse_id": self.nurse.pk},
            salt=settings.CARD_LINK_SALT,
        )
        response = self.client.get(f"/api/v1/cards/{token}/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["nanm_id"], self.nurse.nanm_id)
        self.assertEqual(response.data["full_name"], self.nurse.full_name)
        self.assertEqual(
            response.data["licence_expiry"],
            self.nurse.licence_expiry.isoformat(),
        )
        self.assertEqual(response.data["status"], "Licensed")
        self.assertEqual(response.data["colour"], "green")
        self.assertEqual(response.data["employer"], self.employer.name)
        self.assertTrue(response.data["signed"])
        self.assertEqual(
            response.data["direct_url"],
            f"{settings.FRONTEND_BASE_URL}/card/{token}",
        )
        self.assertIn(
            f"/verify/{self.nurse.nanm_id}/qr/",
            response.data["qr_url"],
        )
        for private_field in (
            "nin",
            "nin_encrypted",
            "licence_number",
            "phone",
            "email",
            "ward",
        ):
            self.assertNotIn(private_field, response.data)

    def test_public_card_rejects_invalid_token(self):
        response = self.client.get("/api/v1/cards/not-a-valid-token/")
        self.assertEqual(response.status_code, 400)

    @override_settings(FRONTEND_ORIGINS=["http://127.0.0.1:5175"])
    def test_cors_allows_configured_frontend_origin_and_preflight(self):
        response = self.client.options(
            "/api/v1/verify/example/",
            HTTP_ORIGIN="http://127.0.0.1:5175",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["Access-Control-Allow-Origin"], "http://127.0.0.1:5175")

    def test_nurse_profile_is_scoped_to_authenticated_user(self):
        response = self.client.get("/api/v1/nurse/profile/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], self.nurse.pk)
        self.assertEqual(response.data["employer_id"], self.employer.pk)
        self.client.credentials()
        self.assertEqual(self.client.get("/api/v1/nurse/profile/").status_code, 401)

    def test_nurse_can_update_id_card_details_immediately(self):
        response = self.client.patch(
            "/api/v1/nurse/profile/",
            {
                "full_name": "Updated Nurse",
                "cadre": "Registered Midwife",
                "photo": image_upload(),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["full_name"], "Updated Nurse")
        self.assertEqual(response.data["cadre"], "Registered Midwife")
        self.assertTrue(response.data["photo"])
        self.assertIn("?v=", response.data["photo"])
        self.nurse.refresh_from_db()
        self.assertEqual(self.nurse.full_name, "Updated Nurse")
        self.assertEqual(self.nurse.cadre, "Registered Midwife")
        self.assertTrue(self.nurse.photo)

        public_response = self.client.get(
            f"/api/v1/verify/{self.nurse.nanm_id}/"
        )
        self.assertEqual(public_response.data["full_name"], "Updated Nurse")
        self.assertIn("?v=", public_response.data["photo_url"])

    def test_nurse_profile_patch_rejects_uneditable_fields(self):
        original_licence_number = self.nurse.licence_number
        response = self.client.patch(
            "/api/v1/nurse/profile/",
            {"licence_number": "NMCN-NOT-EDITABLE"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.nurse.refresh_from_db()
        self.assertEqual(self.nurse.phone, "08030000001")
        self.assertEqual(self.nurse.licence_number, original_licence_number)

    def test_nurse_can_update_contact_details(self):
        response = self.client.patch(
            "/api/v1/nurse/profile/",
            {"phone": "08030000009", "ward": "Surgical Ward"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["phone"], "08030000009")
        self.assertEqual(response.data["ward"], "Surgical Ward")
        self.nurse.refresh_from_db()
        self.assertEqual(self.nurse.phone, "08030000009")
        self.assertEqual(self.nurse.ward, "Surgical Ward")

    @override_settings(RATELIMIT_ENABLE=False, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_password_reset_email_updates_password_and_revokes_tokens(self):
        response = self.client.post("/api/v1/auth/password-reset/", {"email": self.nurse_user.email}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        reset_path = mail.outbox[0].body.split("one-time link:\n", 1)[1].splitlines()[0]
        self.assertIn("/reset-password/", reset_path)
        self.assertTrue(Token.objects.filter(user=self.nurse_user).exists())

        uid_token_path = reset_path.rstrip("/").split("/reset-password/", 1)[1]
        uid, reset_token = uid_token_path.split("/")
        response = self.client.post(
            f"/api/v1/auth/password-reset/{uid}/{reset_token}/",
            {"new_password": "NewSecurePassword!29"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.nurse_user.refresh_from_db()
        self.assertTrue(self.nurse_user.check_password("NewSecurePassword!29"))
        self.assertFalse(Token.objects.filter(user=self.nurse_user).exists())
        self.client.credentials()
        replay = self.client.post(
            f"/api/v1/auth/password-reset/{uid}/{reset_token}/",
            {"new_password": "AnotherSecurePassword!29"},
            format="json",
        )
        self.assertEqual(replay.status_code, 400)

    @override_settings(RATELIMIT_ENABLE=False, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_password_reset_request_does_not_reveal_unknown_email(self):
        existing = self.client.post("/api/v1/auth/password-reset/", {"email": self.nurse_user.email}, format="json")
        unknown = self.client.post("/api/v1/auth/password-reset/", {"email": "missing@example.test"}, format="json")
        self.assertEqual(existing.status_code, unknown.status_code)
        self.assertEqual(existing.data, unknown.data)
        self.assertEqual(len(mail.outbox), 1)

    def test_hr_directory_only_contains_associated_employer_records(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.hr).key}")
        response = self.client.get("/api/v1/hr/nurses/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.data], [self.nurse.pk])

    def test_hr_can_confirm_only_own_employer_nurse(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.hr).key}")
        own = self.client.post(f"/api/v1/hr/nurses/{self.nurse.pk}/confirm/")
        outside = self.client.post(f"/api/v1/hr/nurses/{self.other_nurse.pk}/confirm/")
        self.assertEqual(own.status_code, 200)
        self.assertEqual(outside.status_code, 404)
        self.nurse.refresh_from_db()
        self.assertEqual(self.nurse.employer_confirmed_by, self.hr)

    def test_hr_rejection_is_scoped_and_does_not_change_licence_status(self):
        own_document = LicenceDocument.objects.create(nurse=self.nurse, file=pdf_upload())
        other_document = LicenceDocument.objects.create(nurse=self.other_nurse, file=pdf_upload())
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.hr).key}")

        rejected = self.client.post(
            f"/api/v1/hr/nurses/{self.nurse.pk}/reject-employment/",
            {"reason": "The nurse is not employed at this institution."},
            format="json",
        )
        outside = self.client.post(
            f"/api/v1/hr/nurses/{self.other_nurse.pk}/reject-employment/",
            {"reason": "Not employed here."},
            format="json",
        )
        self.assertEqual(rejected.status_code, 200)
        self.assertEqual(rejected.data["employment_status"], "Rejected")
        self.assertEqual(outside.status_code, 404)

        self.nurse.refresh_from_db()
        self.assertEqual(self.nurse.record_status, Nurse.RecordStatus.APPROVED)
        self.assertEqual(
            self.client.get(f"/api/v1/hr/documents/{own_document.pk}/content/").status_code,
            200,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/hr/documents/{other_document.pk}/content/").status_code,
            404,
        )

        confirmed = self.client.post(f"/api/v1/hr/nurses/{self.nurse.pk}/confirm/")
        self.assertEqual(confirmed.status_code, 200)
        self.nurse.refresh_from_db()
        self.assertIsNone(self.nurse.employer_rejected_at)
        self.assertEqual(self.nurse.employer_rejection_reason, "")

    def test_nurse_document_access_is_limited_to_its_owner(self):
        own_document = LicenceDocument.objects.create(nurse=self.nurse, file=pdf_upload())
        other_document = LicenceDocument.objects.create(nurse=self.other_nurse, file=pdf_upload())

        own = self.client.get(f"/api/v1/nurse/documents/{own_document.pk}/content/")
        outside = self.client.get(f"/api/v1/nurse/documents/{other_document.pk}/content/")

        self.assertEqual(own.status_code, 200)
        self.assertEqual(outside.status_code, 404)

    def test_nurse_can_resubmit_requested_corrections(self):
        self.nurse.record_status = Nurse.RecordStatus.PENDING
        self.nurse.save(update_fields=["record_status"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.reviewer).key}")

        request_corrections = self.client.post(
            f"/api/v1/admin/nurses/{self.nurse.pk}/",
            {
                "action": "request_corrections",
                "general_comment": "Please check your legal name.",
                "field_reviews": {
                    "full_name": {
                        "status": "needs_correction",
                        "comment": "Use the name shown on your identification.",
                    }
                },
            },
            format="json",
        )
        self.assertEqual(request_corrections.status_code, 200, request_corrections.data)
        self.assertEqual(
            request_corrections.data["record_status"],
            Nurse.RecordStatus.CORRECTIONS_REQUESTED,
        )
        self.assertEqual(
            request_corrections.data["flagged_fields"][0]["field_name"],
            "full_name",
        )

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get(user=self.nurse_user).key}")
        submitted = self.client.patch(
            "/api/v1/nurse/resubmit/",
            {"full_name": "Updated Test Nurse"},
            format="json",
        )
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(submitted.data["record_status"], Nurse.RecordStatus.PENDING)
        self.assertEqual(submitted.data["full_name"], "Updated Test Nurse")
        self.assertEqual(submitted.data["flagged_fields"], [])

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}")
        audit = self.client.get(
            "/api/v1/admin/audit-logs/",
            {"action": "request_corrections"},
        )
        self.assertEqual(audit.status_code, 200, audit.data)
        self.assertGreaterEqual(audit.data["count"], 1)

    def test_nurse_read_state_is_persisted_for_owned_activity(self):
        document = LicenceDocument.objects.create(nurse=self.nurse, file=pdf_upload())
        notification = self.nurse.notifications.create(
            type="expiry_reminder",
            licence_expiry=self.nurse.licence_expiry,
            status="sent",
        )

        response = self.client.post(
            "/api/v1/nurse/notifications/read/",
            {
                "document_ids": [document.pk],
                "notification_ids": [notification.pk],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["updated_documents"], 1)
        self.assertEqual(response.data["updated_notifications"], 1)
        activity = self.client.get("/api/v1/nurse/activity/")
        self.assertIsNotNone(activity.data["documents"][0]["read_at"])
        self.assertIsNotNone(activity.data["notifications"][0]["read_at"])

    def test_admin_can_manage_employers_export_and_paginate_nurses(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}")

        created = self.client.post(
            "/api/v1/admin/employers/",
            {
                "name": "New Registry Hospital",
                "type": "hospital",
                "lga": "Jos East",
                "contact_email": "contact@example.test",
                "approved": True,
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        edited = self.client.patch(
            f"/api/v1/admin/employers/{created.data['id']}/",
            {"lga": "Jos North"},
            format="json",
        )
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(edited.data["lga"], "Jos North")

        page = self.client.get("/api/v1/admin/nurses/", {"page": 1})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.data["count"], 2)
        self.assertEqual(len(page.data["results"]), 2)

        exported = self.client.get("/api/v1/admin/nurses/export/")
        self.assertEqual(exported.status_code, 200)
        self.assertTrue(exported["Content-Type"].startswith("text/csv"))

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.hr).key}")
        self.assertEqual(self.client.get("/api/v1/admin/employers/").status_code, 403)
        self.assertEqual(self.client.get("/api/v1/admin/nurses/export/").status_code, 403)

    def test_admin_nurse_list_handles_record_without_employer(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}")
        Nurse.objects.create(
            full_name="Unattached Nurse",
            phone="08030000009",
            email="unattached@example.test",
            licence_number="LIC-UNATTACHED",
            licence_expiry=timezone.localdate() + timedelta(days=365),
            employer=None,
        )
        response = self.client.get("/api/v1/admin/nurses/", {"page": 1}, secure=True)
        self.assertEqual(response.status_code, 200, response.data)
        row = next(
            item for item in response.data["results"]
            if item["full_name"] == "Unattached Nurse"
        )
        self.assertIsNone(row["employer"])

    def test_renewal_stays_pending_until_reviewer_approves(self):
        old_expiry = self.nurse.licence_expiry
        new_expiry = (timezone.localdate() + timedelta(days=730)).isoformat()
        response = self.client.post(
            "/api/v1/nurse/renew/",
            {"licence_expiry": new_expiry, "file": pdf_upload()},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        document = LicenceDocument.objects.get(pk=response.data["id"])
        self.assertEqual(document.decision, LicenceDocument.Decision.PENDING)
        self.nurse.refresh_from_db()
        self.assertEqual(self.nurse.licence_expiry, old_expiry)

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.reviewer).key}")
        queue = self.client.get("/api/v1/admin/renewals/")
        self.assertEqual(queue.status_code, 200)
        result = self.client.post(f"/api/v1/admin/renewals/{document.pk}/", {"action": "approve"})
        self.assertEqual(result.status_code, 200)
        self.nurse.refresh_from_db()
        self.assertEqual(self.nurse.licence_expiry.isoformat(), new_expiry)

    def test_legacy_hr_registration_and_review_endpoints_are_gone(self):
        payload = {"email": "legacy.hr@example.test", "hospital_name": "Legacy Hospital"}
        response = self.client.post("/api/v1/hr/register/", payload, format="json")
        self.assertEqual(response.status_code, 410)
        self.assertFalse(HRRegistrationRequest.objects.filter(email=payload["email"]).exists())

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}")
        self.assertEqual(self.client.get("/api/v1/admin/hr-registrations/").status_code, 410)
        review = self.client.post("/api/v1/admin/hr-registrations/1/", {"action": "approve"})
        self.assertEqual(review.status_code, 410)

    def test_admin_dashboard_summary_is_super_admin_only_and_live(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}")
        response = self.client.get("/api/v1/admin/summary/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total_nurses"], 2)
        self.assertEqual(response.data["active_licences"], 2)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.hr).key}")
        self.assertEqual(self.client.get("/api/v1/admin/summary/").status_code, 403)

    def test_nurse_registration_creates_pending_record_and_token(self):
        payload = {
            "full_name": "New Nurse", "email": "new.nurse@example.test", "phone": "+2348030000002",
            "nin": "12345678901", "licence_number": "NMCN-NEW-1",
            "licence_expiry": (timezone.localdate() + timedelta(days=500)).isoformat(),
            "specialty": "General", "cadre": "Registered Nurse", "employer": str(self.employer.pk),
            "ward": "Medical", "consent": "true", "password": "StrongPass123!",
        }
        response = self.client.post(
            "/api/v1/register/", {**payload, "licence_scan": pdf_upload(), "selfie": image_upload()},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        nurse = Nurse.objects.get(email=payload["email"])
        self.assertEqual(nurse.record_status, Nurse.RecordStatus.PENDING)
        self.assertEqual(nurse.user.email, payload["email"])
        self.assertTrue(Token.objects.filter(user=nurse.user).exists())
        self.assertEqual(nurse.documents.get().document_type, LicenceDocument.DocumentType.INITIAL)
        login = self.client.post("/api/v1/auth/token/", {
            "email": payload["email"], "password": payload["password"],
        }, format="json")
        self.assertEqual(login.status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {login.data['token']}")
        self.assertEqual(self.client.get("/api/v1/me/").data["role"], "nurse")

    def test_nurse_registration_allows_student_without_employer(self):
        payload = {
            "full_name": "Student Nurse", "email": "student.nurse@example.test",
            "phone": "+2348030000003", "nin": "12345678902",
            "licence_number": "NMCN-STUDENT-1",
            "licence_expiry": (timezone.localdate() + timedelta(days=500)).isoformat(),
            "specialty": "General", "cadre": "Student Nurse",
            "practice_status": "student", "ward": "", "consent": "true",
            "password": "StrongPass123!",
        }
        response = self.client.post(
            "/api/v1/register/", {**payload, "licence_scan": pdf_upload(), "selfie": image_upload()},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        nurse = Nurse.objects.get(email=payload["email"])
        self.assertIsNone(nurse.employer)
        self.assertEqual(nurse.practice_status, Nurse.PracticeStatus.STUDENT)
        self.assertEqual(response.data["nurse"]["practice_status"], "student")
        photo_url = response.data["nurse"]["photo"]
        self.assertIn("/nurse-photo/", photo_url)
        photo_response = self.client.get(urlparse(photo_url).path)
        self.assertEqual(photo_response.status_code, 200)
        self.assertEqual(photo_response["Content-Type"], "image/jpeg")

    def test_super_admin_login_returns_super_admin_role(self):
        login = self.client.post("/api/v1/auth/token/", {
            "email": self.admin.email, "password": "password",
        }, format="json")
        self.assertEqual(login.status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {login.data['token']}")
        self.assertEqual(self.client.get("/api/v1/me/").data["role"], "super_admin")

    def test_super_admin_can_log_in_with_username_identifier(self):
        login = self.client.post("/api/v1/auth/token/", {
            "identifier": self.admin.username, "password": "password",
        }, format="json")
        self.assertEqual(login.status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {login.data['token']}")
        self.assertEqual(self.client.get("/api/v1/me/").data["role"], "super_admin")

    def test_staff_can_search_nurse_records_and_supervisor_cannot_edit_them(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.reviewer).key}")
        response = self.client.get("/api/v1/admin/nurses/", {"search": "Test Nurse"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.data], [self.nurse.pk])
        self.assertEqual(response.data[0]["documents"], [])
        self.assertEqual(self.client.patch(f"/api/v1/admin/nurses/{self.nurse.pk}/", {"phone": "08039999999"}).status_code, 403)

    def test_super_admin_can_correct_nurse_profile_and_nin(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}")
        response = self.client.patch(
            f"/api/v1/admin/nurses/{self.nurse.pk}/",
            {"phone": "08039999999", "nin": "12345678901", "employer": self.other_employer.pk},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.nurse.refresh_from_db()
        self.assertEqual(self.nurse.phone, "08039999999")
        self.assertEqual(self.nurse.employer, self.other_employer)
        self.assertEqual(self.nurse.nin_last4, "8901")
        self.assertEqual(self.nurse.get_nin(), "12345678901")

    def test_super_admin_can_create_supervisor_but_hr_cannot(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.hr).key}")
        denied = self.client.post("/api/v1/admin/supervisors/", {
            "email": "new.supervisor@example.test", "password": "LongTemporaryPassword123!",
        })
        self.assertEqual(denied.status_code, 403)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}")
        created = self.client.post("/api/v1/admin/supervisors/", {
            "email": "new.supervisor@example.test", "first_name": "Review", "last_name": "Staff",
            "password": "LongTemporaryPassword123!",
        })
        self.assertEqual(created.status_code, 201, created.data)
        user = User.objects.get(email="new.supervisor@example.test")
        self.assertTrue(user.groups.filter(name="Supervisor").exists())
        edit = self.client.patch(f"/api/v1/admin/supervisors/{user.pk}/", {"is_active": "false"}, format="json")
        self.assertEqual(edit.status_code, 200, edit.data)
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertEqual(self.client.delete(f"/api/v1/admin/supervisors/{user.pk}/").status_code, 204)

    def test_super_admin_manages_super_admin_staff_accounts(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}")
        created = self.client.post("/api/v1/admin/supervisors/", {
            "email": "new.superadmin@example.test", "first_name": "Second", "last_name": "Admin",
            "password": "LongTemporaryPassword123!", "role": "super_admin",
        })
        self.assertEqual(created.status_code, 201, created.data)
        user = User.objects.get(email="new.superadmin@example.test")
        self.assertTrue(user.groups.filter(name="Super Admin").exists())
        self.assertFalse(user.groups.filter(name="Supervisor").exists())
        self.assertEqual(created.data["role"], "super_admin")
        listed = self.client.get("/api/v1/admin/supervisors/")
        self.assertEqual(listed.status_code, 200, listed.data)
        rows = listed.data.get("results", listed.data) if isinstance(listed.data, dict) else listed.data
        self.assertTrue(any(row["email"] == user.email for row in rows))
        edited = self.client.patch(
            f"/api/v1/admin/supervisors/{user.pk}/", {"first_name": "Renamed"}, format="json"
        )
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(edited.data["first_name"], "Renamed")
        denied = self.client.delete(f"/api/v1/admin/supervisors/{self.admin.pk}/")
        self.assertEqual(denied.status_code, 400, denied.data)
        self.assertEqual(self.client.delete(f"/api/v1/admin/supervisors/{user.pk}/").status_code, 204)
        self.assertFalse(User.objects.filter(email=user.email).exists())

    def test_super_admin_can_create_edit_and_delete_nurse_account(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}")
        payload = {
            "email": "created.nurse@example.test", "password": "LongTemporaryPassword123!",
            "full_name": "Created Nurse", "phone": "08030000004", "licence_number": "NMCN-CREATED-4",
            "licence_expiry": (timezone.localdate() + timedelta(days=400)).isoformat(),
            "employer": self.employer.pk,
        }
        created = self.client.post("/api/v1/admin/nurses/", payload, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        nurse = Nurse.objects.get(pk=created.data["id"])
        self.assertEqual(nurse.record_status, Nurse.RecordStatus.PENDING)
        self.assertTrue(nurse.user.check_password(payload["password"]))
        edited = self.client.patch(f"/api/v1/admin/nurses/{nurse.pk}/", {"ward": "Surgical"})
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(edited.data["ward"], "Surgical")
        self.assertEqual(self.client.delete(f"/api/v1/admin/nurses/{nurse.pk}/").status_code, 204)
        self.assertFalse(User.objects.filter(email=payload["email"]).exists())

    def test_legacy_hospital_hr_account_endpoint_is_gone(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.admin).key}")
        payload = {
            "email": "created.hr@example.test", "password": "LongTemporaryPassword123!",
            "first_name": "Hospital", "last_name": "Staff",
            "employer": {"name": "Created Hospital", "lga": "Jos East", "type": "hospital", "approved": True},
        }
        created = self.client.post("/api/v1/admin/hr-users/", payload, format="json")
        self.assertEqual(created.status_code, 410, created.data)
        self.assertFalse(User.objects.filter(email=payload["email"]).exists())
        self.assertEqual(
            self.client.patch("/api/v1/admin/hr-users/1/", {"is_active": "false"}, format="json").status_code,
            410,
        )
        self.assertEqual(self.client.delete("/api/v1/admin/hr-users/1/").status_code, 410)


@override_settings(
    NIN_ENCRYPTION_KEY=TEST_KEY,
    RATELIMIT_ENABLE=False,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class FacilityOnboardingAPITests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.reviewer_group, _ = Group.objects.get_or_create(name="Supervisor")
        self.reviewer = User.objects.create_user(
            username="facility-reviewer", email="facility-reviewer@example.test", password="password"
        )
        self.reviewer.groups.add(self.reviewer_group)

    def registration_payload(self, **overrides):
        payload = {
            "name": "Plateau Specialist Hospital",
            "type": "hospital",
            "lga": "Jos North",
            "hospital_email": "info@plateauspecialist.test",
            "registrant_name": "Ada Pam",
            "registrant_role": "HR Manager",
            "work_email": "ada@plateauspecialist.test",
            "password": "strong-pass-123",
            "terms_accepted": True,
        }
        payload.update(overrides)
        return payload

    def test_registration_creates_pending_facility_and_admin(self):
        response = self.client.post("/api/v1/facilities/register/", self.registration_payload(), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        facility = Employer.objects.get(pk=response.data["facility"]["id"])
        self.assertEqual(facility.onboarding_status, Employer.OnboardingStatus.PENDING_EMAIL_VERIFICATION)
        self.assertFalse(facility.approved)
        self.assertEqual(facility.departments.count(), 0)
        self.assertIn("token", response.data)
        admin = facility.memberships.get(role="facility_admin").user
        self.assertTrue(admin.groups.filter(name="HR").exists())
        self.assertFalse(facility.hr_users.filter(pk=admin.pk).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("/facility/verify-email/", mail.outbox[0].body)

    def test_hr_shares_facility_editing_but_has_no_staff_access(self):
        registration = self.client.post(
            "/api/v1/facilities/register/", self.registration_payload(), format="json"
        )
        facility = Employer.objects.get(pk=registration.data["facility"]["id"])
        self.assertTrue(registration.data["facility"]["is_facility_admin"])
        self.assertEqual(len(registration.data["facility"]["members"]), 1)

        hr_user = User.objects.create_user(
            username="facility-hr@example.test",
            email="facility-hr@example.test",
            password="strong-pass-123",
        )
        FacilityMembership.objects.create(
            facility=facility,
            user=hr_user,
            role=FacilityMembership.Role.HR,
            status=FacilityMembership.Status.ACTIVE,
        )
        hr_token, _ = Token.objects.get_or_create(user=hr_user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {hr_token}")

        facility_response = self.client.get("/api/v1/facilities/me/")
        self.assertEqual(facility_response.status_code, 200)
        self.assertFalse(facility_response.data["is_facility_admin"])
        self.assertEqual(facility_response.data["members"], [])
        self.assertEqual(facility_response.data["invitations"], [])

        profile = self.client.patch(
            "/api/v1/facilities/me/",
            {"address": "2 HR Road, Jos"},
            format="json",
        )
        self.assertEqual(profile.status_code, 200, profile.data)
        department = self.client.post(
            "/api/v1/facilities/me/departments/",
            {"name": "HR Ward", "kind": "ward"},
            format="json",
        )
        self.assertEqual(department.status_code, 201, department.data)
        duplicate = self.client.post(
            "/api/v1/facilities/me/departments/",
            {"name": "hr ward", "kind": "ward"},
            format="json",
        )
        self.assertEqual(duplicate.status_code, 400, duplicate.data)
        edited = self.client.patch(
            f"/api/v1/facilities/me/departments/{department.data['id']}/",
            {"name": "HR Annex", "kind": "department"},
            format="json",
        )
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(edited.data["name"], "HR Annex")

        self.assertEqual(self.client.get("/api/v1/facilities/me/members/").status_code, 403)
        self.assertEqual(
            self.client.post(
                "/api/v1/facilities/me/invitations/",
                {"email": "another-hr@example.test"},
                format="json",
            ).status_code,
            403,
        )

    def test_incomplete_onboarding_reminder_repeats_every_five_days(self):
        from registry.services import send_facility_onboarding_reminder

        registration = self.client.post(
            "/api/v1/facilities/register/", self.registration_payload(), format="json"
        )
        facility = Employer.objects.get(pk=registration.data["facility"]["id"])
        Employer.objects.filter(pk=facility.pk).update(
            created_at=timezone.now() - timedelta(days=6)
        )
        facility.refresh_from_db()
        mail.outbox = []

        self.assertTrue(send_facility_onboarding_reminder(facility))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["ada@plateauspecialist.test"])
        self.assertIn("/hr/facility", mail.outbox[0].body)
        facility.refresh_from_db()
        self.assertIsNotNone(facility.onboarding_reminder_sent_at)

        self.assertFalse(send_facility_onboarding_reminder(facility))
        self.assertEqual(len(mail.outbox), 1)

        Employer.objects.filter(pk=facility.pk).update(
            onboarding_reminder_sent_at=timezone.now() - timedelta(days=6)
        )
        facility.refresh_from_db()
        self.assertTrue(send_facility_onboarding_reminder(facility))
        self.assertEqual(len(mail.outbox), 2)

    def test_admin_can_edit_approved_facility(self):
        registration = self.client.post(
            "/api/v1/facilities/register/", self.registration_payload(), format="json"
        )
        facility = Employer.objects.get(pk=registration.data["facility"]["id"])
        facility.approved = True
        facility.onboarding_status = Employer.OnboardingStatus.APPROVED
        facility.email_verified_at = timezone.now()
        facility.save(update_fields=["approved", "onboarding_status", "email_verified_at"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {registration.data['token']}")
        response = self.client.patch(
            "/api/v1/facilities/me/",
            {"address": "3 Updated Road, Jos"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        facility.refresh_from_db()
        self.assertEqual(facility.address, "3 Updated Road, Jos")
        self.assertEqual(facility.onboarding_status, Employer.OnboardingStatus.APPROVED)

    def test_duplicate_registration_returns_claim_target(self):
        first = self.client.post("/api/v1/facilities/register/", self.registration_payload(), format="json")
        self.assertEqual(first.status_code, 201)
        duplicate = self.client.post(
            "/api/v1/facilities/register/",
            self.registration_payload(work_email="second@plateauspecialist.test"),
            format="json",
        )
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.data["code"], "duplicate_facility")
        self.assertEqual(duplicate.data["facility_id"], first.data["facility"]["id"])

    def test_pending_facility_cannot_access_nurse_data(self):
        registration = self.client.post("/api/v1/facilities/register/", self.registration_payload(), format="json")
        token = registration.data["token"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token}")
        response = self.client.get("/api/v1/hr/nurses/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_verify_then_review_approves_and_enables_access(self):
        registration = self.client.post("/api/v1/facilities/register/", self.registration_payload(), format="json")
        facility_id = registration.data["facility"]["id"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {registration.data['token']}")

        profile = self.client.patch(
            "/api/v1/facilities/me/",
            {
                "address": "1 Hospital Road, Jos",
                "primary_phone": "08030000000",
                "registration_number": "PLT-HOSP-001",
            },
            format="json",
        )
        self.assertEqual(profile.status_code, 200, profile.data)
        department = self.client.post(
            "/api/v1/facilities/me/departments/",
            {"name": "Nursing", "kind": "department"},
            format="json",
        )
        self.assertEqual(department.status_code, 201, department.data)

        from registry.services import facility_email_token

        token = facility_email_token(Employer.objects.get(pk=facility_id))
        verify = self.client.post(f"/api/v1/facilities/verify-email/{token}/", {}, format="json")
        self.assertEqual(verify.status_code, 200)
        facility = Employer.objects.get(pk=facility_id)
        self.assertEqual(facility.onboarding_status, Employer.OnboardingStatus.PENDING_REVIEW)

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.reviewer).key}")
        review = self.client.post(
            f"/api/v1/admin/facilities/{facility_id}/",
            {"action": "approve"},
            format="json",
        )
        self.assertEqual(review.status_code, 200, review.data)
        facility.refresh_from_db()
        self.assertTrue(facility.approved)
        self.assertEqual(facility.onboarding_status, Employer.OnboardingStatus.APPROVED)
        self.assertEqual(facility.hr_users.count(), 1)

    def test_reject_requires_reason_and_clears_access(self):
        registration = self.client.post("/api/v1/facilities/register/", self.registration_payload(), format="json")
        facility = Employer.objects.get(pk=registration.data["facility"]["id"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.reviewer).key}")
        missing = self.client.post(f"/api/v1/admin/facilities/{facility.pk}/", {"action": "reject"}, format="json")
        self.assertEqual(missing.status_code, 400)
        rejected = self.client.post(
            f"/api/v1/admin/facilities/{facility.pk}/",
            {"action": "reject", "reason": "Registration number could not be verified."},
            format="json",
        )
        self.assertEqual(rejected.status_code, 200, rejected.data)
        facility.refresh_from_db()
        self.assertFalse(facility.approved)
        self.assertEqual(facility.onboarding_status, Employer.OnboardingStatus.REJECTED)
        self.assertEqual(facility.hr_users.count(), 0)

    def test_invitation_acceptance_creates_hr_member(self):
        registration = self.client.post("/api/v1/facilities/register/", self.registration_payload(), format="json")
        facility = Employer.objects.get(pk=registration.data["facility"]["id"])
        facility.approved = True
        facility.onboarding_status = Employer.OnboardingStatus.APPROVED
        facility.save(update_fields=["approved", "onboarding_status"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {registration.data['token']}")
        invited = self.client.post(
            "/api/v1/facilities/me/invitations/",
            {"email": "hr@plateauspecialist.test", "role": "hr"},
            format="json",
        )
        self.assertEqual(invited.status_code, 201, invited.data)
        import re

        body = mail.outbox[-1].body
        token = re.search(r"/facility-invite/([^\s]+)", body).group(1)
        self.client.credentials()
        accepted = self.client.post(
            f"/api/v1/facility-invitations/{token}/accept/",
            {"full_name": "Grace Danjuma", "password": "another-strong-pass"},
            format="json",
        )
        self.assertEqual(accepted.status_code, 201, accepted.data)
        facility.refresh_from_db()
        member = facility.memberships.get(user__email="hr@plateauspecialist.test")
        self.assertEqual(member.status, "active")
        self.assertTrue(facility.hr_users.filter(pk=member.user_id).exists())

    def test_admin_can_create_update_and_delete_facility(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.reviewer).key}")
        created = self.client.post(
            "/api/v1/admin/facilities/",
            {
                "name": "Barkin Ladi General Hospital",
                "type": "hospital",
                "lga": "Barkin Ladi",
                "contact_email": "info@blgh.test",
                "primary_phone": "08031234567",
                "approved": True,
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        facility_id = created.data["id"]
        facility = Employer.objects.get(pk=facility_id)
        self.assertTrue(facility.approved)
        self.assertEqual(facility.onboarding_status, Employer.OnboardingStatus.APPROVED)

        updated = self.client.patch(
            f"/api/v1/admin/facilities/{facility_id}/",
            {"name": "Barkin Ladi Specialist Hospital", "primary_phone": "08039876543"},
            format="json",
        )
        self.assertEqual(updated.status_code, 200, updated.data)
        facility.refresh_from_db()
        self.assertEqual(facility.name, "Barkin Ladi Specialist Hospital")
        self.assertEqual(facility.primary_phone, "08039876543")

        deleted = self.client.delete(f"/api/v1/admin/facilities/{facility_id}/")
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(Employer.objects.filter(pk=facility_id).exists())

    def test_delete_facility_with_nurses_is_blocked(self):
        facility = Employer.objects.create(name="Mangu Clinic", lga="Mangu", approved=True)
        Nurse.objects.create(
            user=User.objects.create_user(username="facility-nurse", password="password"),
            full_name="Facility Nurse",
            email="facility-nurse@example.test",
            phone="08030000001",
            employer=facility,
            licence_expiry=timezone.localdate() + timedelta(days=365),
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.reviewer).key}")
        response = self.client.delete(f"/api/v1/admin/facilities/{facility.pk}/")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertTrue(Employer.objects.filter(pk=facility.pk).exists())

    def test_admin_can_resend_facility_verification_email(self):
        facility = Employer.objects.create(
            name="Pankshin Clinic",
            lga="Pankshin",
            contact_email="info@pankshin.test",
            approved=False,
            onboarding_status=Employer.OnboardingStatus.PENDING_EMAIL_VERIFICATION,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.reviewer).key}")
        before = len(mail.outbox)
        response = self.client.post(
            f"/api/v1/admin/facilities/{facility.pk}/",
            {"action": "resend_email"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(mail.outbox), before + 1)
        self.assertIn("/facility/verify-email/", mail.outbox[-1].body)

    def test_claim_requires_existing_facility(self):
        legacy = Employer.objects.create(name="Legacy Clinic", lga="Jos South", approved=True)
        payload = self.registration_payload(
            name="Legacy Clinic",
            type="clinic",
            lga="Jos South",
            work_email="claim@legacyclinic.test",
            hospital_email="info@legacyclinic.test",
            claim_facility_id=legacy.pk,
        )
        response = self.client.post("/api/v1/facilities/claim/", payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        legacy.refresh_from_db()
        self.assertFalse(legacy.approved)
        self.assertEqual(legacy.onboarding_status, Employer.OnboardingStatus.PENDING_EMAIL_VERIFICATION)


class FacilityEmailVerificationTransactionTests(TransactionTestCase):
    def test_verification_succeeds_outside_testcase_transaction(self):
        from registry.services import facility_email_token

        facility = Employer.objects.create(
            name="Verification Clinic",
            lga="Jos North",
            contact_email="verify@example.test",
            approved=False,
            onboarding_status=Employer.OnboardingStatus.PENDING_EMAIL_VERIFICATION,
        )
        token = facility_email_token(facility)
        response = APIClient().post(
            f"/api/v1/facilities/verify-email/{token}/", {}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        facility.refresh_from_db()
        self.assertIsNotNone(facility.email_verified_at)
        self.assertEqual(facility.onboarding_status, Employer.OnboardingStatus.DRAFT)
