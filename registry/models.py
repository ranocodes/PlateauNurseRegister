import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


def normalize_employer_name(name):
    """Normalize an employer name for uniqueness and duplicate detection."""
    value = re.sub(r"[^a-z0-9]+", " ", (name or "").lower())
    return " ".join(value.split())


class Employer(models.Model):
    class Type(models.TextChoices):
        HOSPITAL = "hospital", "Hospital"
        PRIMARY_HEALTH_CENTRE = "primary_health_centre", "Primary health centre"
        CLINIC = "clinic", "Clinic"
        OTHER = "other", "Other"
        UNEMPLOYED = "unemployed", "Unemployed"

    class OnboardingStatus(models.TextChoices):
        DRAFT = "draft", "Draft"
        PENDING_EMAIL_VERIFICATION = "pending_email_verification", "Pending email verification"
        PENDING_REVIEW = "pending_review", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        CHANGES_REQUESTED = "changes_requested", "Changes requested"

    name = models.CharField(max_length=255)
    normalized_name = models.CharField(max_length=255, blank=True, default="", db_index=True)
    type = models.CharField(max_length=32, choices=Type.choices, default=Type.HOSPITAL)
    lga = models.CharField(max_length=120)
    contact_email = models.EmailField(blank=True)
    approved = models.BooleanField(default=False)
    onboarding_status = models.CharField(
        max_length=32,
        choices=OnboardingStatus.choices,
        default=OnboardingStatus.APPROVED,
        db_index=True,
    )
    primary_contact_name = models.CharField(max_length=255, blank=True)
    primary_phone = models.CharField(max_length=32, blank=True)
    address = models.TextField(blank=True)
    registration_number = models.CharField(max_length=120, blank=True)
    email_domain = models.CharField(max_length=255, blank=True)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    onboarding_completed_at = models.DateTimeField(null=True, blank=True)
    onboarding_reminder_sent_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="reviewed_facilities",
        null=True,
        blank=True,
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)
    terms_accepted_at = models.DateTimeField(null=True, blank=True)
    hr_users = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="employers",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["lga", "normalized_name"],
                name="unique_employer_per_lga",
            )
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.normalized_name = normalize_employer_name(self.name)
        super().save(*args, **kwargs)


class FacilityMembership(models.Model):
    class Role(models.TextChoices):
        FACILITY_ADMIN = "facility_admin", "Facility admin"
        HR = "hr", "HR"

    class Status(models.TextChoices):
        INVITED = "invited", "Invited"
        ACTIVE = "active", "Active"
        REVOKED = "revoked", "Revoked"

    facility = models.ForeignKey(Employer, on_delete=models.CASCADE, related_name="memberships")
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="facility_membership",
    )
    role = models.CharField(max_length=24, choices=Role.choices, default=Role.HR)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    job_title = models.CharField(max_length=120, blank=True)
    left_at = models.DateTimeField(null=True, blank=True)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="sent_facility_memberships",
        null=True,
        blank=True,
    )
    invited_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["facility", "role", "user__email"]

    def __str__(self):
        return f"{self.user} at {self.facility} ({self.role})"


class FacilityDepartment(models.Model):
    class Kind(models.TextChoices):
        DEPARTMENT = "department", "Department"
        WARD = "ward", "Ward"

    facility = models.ForeignKey(Employer, on_delete=models.CASCADE, related_name="departments")
    name = models.CharField(max_length=120)
    normalized_name = models.CharField(max_length=120, blank=True, default="", db_index=True)
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.DEPARTMENT)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["facility", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["facility", "normalized_name"],
                name="unique_department_per_facility",
            )
        ]

    def __str__(self):
        return f"{self.name} ({self.get_kind_display()})"

    def save(self, *args, **kwargs):
        self.normalized_name = normalize_employer_name(self.name)
        super().save(*args, **kwargs)


class FacilityInvitation(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACCEPTED = "accepted", "Accepted"
        REVOKED = "revoked", "Revoked"
        EXPIRED = "expired", "Expired"

    facility = models.ForeignKey(Employer, on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField()
    role = models.CharField(
        max_length=24,
        choices=FacilityMembership.Role.choices,
        default=FacilityMembership.Role.HR,
    )
    token_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sent_facility_invitations",
    )
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.email} invited to {self.facility}"


class Nurse(models.Model):
    class RecordStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        CORRECTIONS_REQUESTED = "corrections_requested", "Corrections requested"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        FLAGGED = "flagged", "Flagged"
        SUSPENDED = "suspended", "Suspended"
        REVOKED = "revoked", "Revoked"

    class PracticeStatus(models.TextChoices):
        EMPLOYED = "employed", "Employed"
        STUDENT = "student", "Student"
        UNEMPLOYED = "unemployed", "Unemployed"

    nanm_id = models.CharField(max_length=32, unique=True, null=True, blank=True)
    full_name = models.CharField(max_length=255)
    phone = models.CharField(max_length=32)
    email = models.EmailField()
    nin_encrypted = models.TextField(blank=True)
    nin_last4 = models.CharField(max_length=4, blank=True)
    nin_hash = models.CharField(max_length=64, blank=True, db_index=True)
    photo = models.ImageField(upload_to="nurse_photos/", blank=True)
    licence_number = models.CharField(max_length=120)
    licence_expiry = models.DateField()
    specialty = models.CharField(max_length=120, blank=True)
    cadre = models.CharField(max_length=120, blank=True)
    employer = models.ForeignKey(
        Employer,
        on_delete=models.PROTECT,
        related_name="nurses",
        null=True,
        blank=True,
    )
    ward = models.CharField(max_length=120, blank=True)
    practice_status = models.CharField(
        max_length=20,
        choices=PracticeStatus.choices,
        default=PracticeStatus.EMPLOYED,
    )
    record_status = models.CharField(
        max_length=24,
        choices=RecordStatus.choices,
        default=RecordStatus.PENDING,
    )
    review_feedback = models.JSONField(default=dict, blank=True)
    general_comment = models.TextField(blank=True)
    consent_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_nurses",
        null=True,
        blank=True,
    )
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="nurse_profile",
        null=True,
        blank=True,
    )
    employer_confirmed_at = models.DateTimeField(null=True, blank=True)
    employer_confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="confirmed_nurses",
        null=True,
        blank=True,
    )
    employer_rejected_at = models.DateTimeField(null=True, blank=True)
    employer_rejected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="rejected_employment_claims",
        null=True,
        blank=True,
    )
    employer_rejection_reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["licence_expiry"], name="nurse_expiry_idx"),
            models.Index(fields=["record_status"], name="nurse_status_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    record_status__in=[
                        "pending",
                        "corrections_requested",
                        "approved",
                        "rejected",
                        "flagged",
                        "suspended",
                        "revoked",
                    ]
                ),
                name="valid_nurse_record_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(record_status="approved", nanm_id__isnull=False)
                    | ~models.Q(record_status="approved")
                ),
                name="approved_nurse_requires_nanm_id",
            ),
        ]

    def __str__(self):
        return self.nanm_id or self.full_name

    @property
    def reference(self):
        return f"REQ-{self.pk:06d}"

    @property
    def nin_masked(self):
        return f"*******{self.nin_last4}" if self.nin_last4 else ""

    def set_nin(self, raw_nin):
        from .crypto import encrypt_nin, hash_nin

        raw_nin = (raw_nin or "").strip()
        if not raw_nin:
            self.nin_encrypted = ""
            self.nin_last4 = ""
            self.nin_hash = ""
            return
        self.nin_encrypted = encrypt_nin(raw_nin)
        self.nin_last4 = raw_nin[-4:]
        self.nin_hash = hash_nin(raw_nin)

    def get_nin(self):
        from .crypto import decrypt_nin

        return decrypt_nin(self.nin_encrypted)

    def save(self, *args, **kwargs):
        # Enforce that the NANNM ID cannot be changed once issued
        if self.pk:
            try:
                original = Nurse.objects.get(pk=self.pk)
                if original.nanm_id and original.nanm_id != self.nanm_id:
                    raise ValidationError(
                        {"nanm_id": "The NANNM ID is immutable once issued."}
                    )
            except Nurse.DoesNotExist:
                pass
        super().save(*args, **kwargs)

    @property
    def licence_status_level(self):
        """Return a normalized internal state for UI and filtering: green, yellow, red, grey, black."""
        from django.utils import timezone

        today = timezone.localdate()
        if self.record_status in {
            self.RecordStatus.PENDING,
            self.RecordStatus.CORRECTIONS_REQUESTED,
        }:
            return "grey"
        if self.record_status == self.RecordStatus.REJECTED:
            return "grey"
        if self.record_status == self.RecordStatus.FLAGGED:
            return "black"
        if self.record_status == self.RecordStatus.SUSPENDED:
            return "red"
        if self.record_status == self.RecordStatus.REVOKED:
            return "black"
        if self.licence_expiry < today:
            return "red"
        if (self.licence_expiry - today).days <= settings.LICENCE_EXPIRY_WARNING_DAYS:
            return "yellow"
        return "green"

    @property
    def licence_status_band(self):
        """Return a normalized status band: green / yellow / red / grey / black."""
        from django.utils import timezone

        today = timezone.localdate()
        if self.record_status in {"pending", "corrections_requested"}:
            return "grey"
        if self.record_status == "rejected":
            return "grey"
        if self.record_status == "flagged":
            return "black"
        if self.record_status in {"suspended", "revoked"}:
            return "red"
        if self.record_status != "approved":
            return "grey"
        if self.licence_expiry < today:
            return "red"
        if (self.licence_expiry - today).days <= settings.LICENCE_EXPIRY_WARNING_DAYS:
            return "yellow"
        return "green"

    @property
    def public_licence_status(self):
        from django.utils import timezone

        today = timezone.localdate()
        if self.record_status in {"flagged", "suspended", "revoked"}:
            return self.get_record_status_display()
        if self.record_status in {"pending", "corrections_requested"}:
            return "Pending"
        if self.record_status == "rejected":
            return "Rejected"
        if self.licence_expiry < today:
            return "Expired"
        if (self.licence_expiry - today).days <= settings.LICENCE_EXPIRY_WARNING_DAYS:
            return "Expiring soon"
        return "Licensed"

    @property
    def public_state(self):
        """Public verification bucket: valid / expiring / expired / not_public."""
        from django.utils import timezone

        if self.record_status != self.RecordStatus.APPROVED:
            return "not_public"
        today = timezone.localdate()
        if self.licence_expiry is None or self.licence_expiry < today:
            return "expired"
        if (self.licence_expiry - today).days <= settings.LICENCE_EXPIRY_WARNING_DAYS:
            return "expiring"
        return "valid"


class EmployerRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        MERGED = "merged", "Merged"

    nurse = models.ForeignKey(
        Nurse,
        on_delete=models.SET_NULL,
        related_name="employer_requests",
        null=True,
        blank=True,
    )
    requested_name = models.CharField(max_length=255)
    normalized_name = models.CharField(max_length=255, blank=True, default="", db_index=True)
    type = models.CharField(max_length=32, choices=Employer.Type.choices, default=Employer.Type.HOSPITAL)
    lga = models.CharField(max_length=120)
    contact_email = models.EmailField(blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    reason = models.TextField(blank=True)
    employer = models.ForeignKey(
        Employer,
        on_delete=models.SET_NULL,
        related_name="employer_requests",
        null=True,
        blank=True,
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="reviewed_employer_requests",
        null=True,
        blank=True,
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.requested_name} ({self.status})"

    def save(self, *args, **kwargs):
        self.normalized_name = normalize_employer_name(self.requested_name)
        super().save(*args, **kwargs)


class LicenceDocument(models.Model):
    class DocumentType(models.TextChoices):
        INITIAL = "initial", "Initial"
        RENEWAL = "renewal", "Renewal"

    class Decision(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    nurse = models.ForeignKey(Nurse, on_delete=models.CASCADE, related_name="documents")
    file = models.FileField(upload_to="licence_scans/%Y/%m/")
    proposed_expiry = models.DateField(null=True, blank=True)
    document_type = models.CharField(
        max_length=16,
        choices=DocumentType.choices,
        default=DocumentType.INITIAL,
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="reviewed_documents",
        null=True,
        blank=True,
    )
    decision = models.CharField(
        max_length=16,
        choices=Decision.choices,
        default=Decision.PENDING,
    )
    reason = models.TextField(blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-uploaded_at"]

    def __str__(self):
        return f"{self.nurse} - {self.get_document_type_display()}"


class Flag(models.Model):
    nurse = models.ForeignKey(Nurse, on_delete=models.CASCADE, related_name="flags")
    reason = models.TextField()
    raised_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="raised_flags",
    )
    raised_at = models.DateTimeField(auto_now_add=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="resolved_flags",
        null=True,
        blank=True,
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution = models.TextField(blank=True)

    class Meta:
        ordering = ["-raised_at"]

    def __str__(self):
        return f"Flag for {self.nurse}"


class Notification(models.Model):
    class Type(models.TextChoices):
        EXPIRY_REMINDER = "expiry_reminder", "Expiry reminder"
        ACCOUNT_CREATED = "account_created", "Account created"
        HR_APPLICATION_RECEIVED = "hr_application_received", "HR application received"
        HR_APPLICATION_APPROVED = "hr_application_approved", "HR application approved"
        HR_APPLICATION_REJECTED = "hr_application_rejected", "HR application rejected"
        EMPLOYER_REQUEST_RECEIVED = "employer_request_received", "Employer request received"
        EMPLOYER_REQUEST_APPROVED = "employer_request_approved", "Employer request approved"
        EMPLOYER_REQUEST_REJECTED = "employer_request_rejected", "Employer request rejected"
        NURSE_APPROVED = "nurse_approved", "Registration approved"
        NURSE_REJECTED = "nurse_rejected", "Registration rejected"
        CORRECTIONS_REQUESTED = "corrections_requested", "Corrections requested"
        NURSE_SUSPENDED = "nurse_suspended", "Registration suspended"
        NURSE_REVOKED = "nurse_revoked", "Registration revoked"
        RENEWAL_APPROVED = "renewal_approved", "Renewal approved"
        RENEWAL_REJECTED = "renewal_rejected", "Renewal rejected"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    nurse = models.ForeignKey(
        Nurse,
        on_delete=models.CASCADE,
        related_name="notifications",
        null=True,
        blank=True,
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
        null=True,
        blank=True,
    )
    type = models.CharField(max_length=32, choices=Type.choices)
    channel = models.CharField(max_length=16, default="email")
    message = models.TextField(blank=True)
    licence_expiry = models.DateField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    error = models.TextField(blank=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["nurse", "type", "licence_expiry"],
                name="unique_nurse_notification",
            )
        ]

    def __str__(self):
        subject = self.nurse or self.user or "unknown recipient"
        return f"{self.get_type_display()} for {subject}"


class HRRegistrationRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    email = models.EmailField(unique=True)
    hospital_name = models.CharField(max_length=255)
    normalized_name = models.CharField(max_length=255, blank=True, default="", db_index=True)
    employer_type = models.CharField(max_length=32, choices=Employer.Type.choices, default=Employer.Type.HOSPITAL)
    lga = models.CharField(max_length=120)
    contact_email = models.EmailField(blank=True)
    employer = models.ForeignKey(
        Employer,
        on_delete=models.SET_NULL,
        related_name="hr_registration_requests",
        null=True,
        blank=True,
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="reviewed_hr_registrations",
        null=True,
        blank=True,
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True)
    review_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.email} ({self.status})"

    def save(self, *args, **kwargs):
        self.normalized_name = normalize_employer_name(self.hospital_name)
        super().save(*args, **kwargs)
