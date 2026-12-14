import secrets
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from .permissions import can_reveal_nin, is_hr, is_staff_reviewer, is_super_admin


def reveal_nin(actor, nurse):
    if not can_reveal_nin(actor):
        raise PermissionDenied("You do not have permission to reveal this NIN.")

    from auditlog import get_logentry_model

    LogEntry = get_logentry_model()
    LogEntry.objects.log_create(
        nurse,
        action=LogEntry.Action.ACCESS,
        actor=actor,
        force_log=True,
    )
    return nurse.get_nin()


ALLOWED_TRANSITIONS = {
    "pending": {"approved", "rejected", "flagged", "corrections_requested"},
    "corrections_requested": {"pending"},
    "approved": {"suspended", "revoked"},
    "suspended": {"approved", "revoked"},
    "flagged": {"approved", "rejected", "revoked"},
    "rejected": {"pending"},
    "revoked": set(),
}


def transition_nurse(actor, nurse, new_status, reason="", event=None):
    """Perform a status transition on a nurse record.

    - `actor` must have supervisor-or-above permission.
    - Every transition except ``pending -> approved`` requires a non-empty ``reason``.
    - The function is wrapped in ``transaction.atomic()`` and uses
      ``select_for_update()`` to avoid race conditions.
    - Flagging a nurse creates a ``Flag`` row.
    - All transitions write an audit ``LogEntry``.
    - Rejection sends an email (failures are caught so the transition commits).
    """
    from .models import Nurse, Flag

    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only supervisors or super admins may transition nurses.")

    reason = reason.strip()
    old_status = nurse.record_status

    if new_status not in ALLOWED_TRANSITIONS.get(old_status, set()):
        raise ValidationError(f"Invalid transition from {old_status} to {new_status}.")

    # Reason requirement: all transitions except pending->approved need a reason
    if old_status != "pending" or new_status != "approved":
        if not reason:
            raise ValidationError("A reason is required for this transition.")

    if old_status == "revoked" and new_status != "revoked":
        raise ValidationError("Revoked records cannot be reactivated.")

    with transaction.atomic():
        nurse = Nurse.objects.select_for_update().get(pk=nurse.pk)
        # Preserve an already-issued NANNM ID when re-approving
        issued_nanm_id = False
        if new_status == "approved" and not nurse.nanm_id:
            nurse.nanm_id = _generate_nanm_id()
            issued_nanm_id = True

        if new_status == "flagged":
            Flag.objects.create(
                nurse=nurse,
                reason=reason,
                raised_by=actor,
            )

        nurse.record_status = new_status
        if new_status in {
            Nurse.RecordStatus.REJECTED,
            Nurse.RecordStatus.CORRECTIONS_REQUESTED,
        }:
            nurse.general_comment = reason
        elif new_status in {Nurse.RecordStatus.APPROVED, Nurse.RecordStatus.PENDING}:
            nurse.general_comment = ""
            nurse.review_feedback = {}
        for attempt in range(10):
            try:
                with transaction.atomic():
                    nurse.save(
                        update_fields=[
                            "record_status",
                            "nanm_id",
                            "general_comment",
                            "review_feedback",
                            "updated_at",
                        ]
                    )
                break
            except IntegrityError:
                if not issued_nanm_id or attempt == 9:
                    raise
                nurse.nanm_id = _generate_nanm_id()

        # Write audit entry
        from auditlog import get_logentry_model

        LogEntry = get_logentry_model()
        LogEntry.objects.log_create(
            nurse,
            action=LogEntry.Action.UPDATE,
            actor=actor,
            changes={"record_status": [old_status, new_status]},
            additional_data={"event": event or new_status, "reason": reason},
            force_log=True,
        )

    # Send rejection email outside the transaction (cannot roll back the DB change)
    if new_status == "rejected":
        _send_rejection_email(nurse, reason)

    return nurse




def update_licence_expiry(nurse_pk, new_expiry_date, actor):
    """Update a nurse's licence expiry date."""
    nurse = Nurse.objects.get(pk=nurse_pk)
    nurse.licence_expiry = new_expiry_date
    nurse.save(update_fields=["licence_expiry", "updated_at"])
    return nurse

def _send_rejection_email(nurse, reason):
    """Send the rejection e‑mail; any exception is caught so the transition
    is not rolled back."""
    from django.core.mail import send_mail

    subject = "Your nurse registration has been rejected"
    message = (
        f"Hello {nurse.full_name},\n\n"
        "Your nurse registration has been rejected.\n\n"
        f"Reason: {reason}\n\n"
        "Contact the Plateau State NANNM office if you believe this is a mistake.\n"
    )
    try:
        send_mail(
            subject,
            message,
            "noreply@example.com",  # fallback; production uses DEFAULT_FROM_EMAIL
            [nurse.email],
            fail_silently=False,
        )
    except Exception:
        # Log and continue – the nurse record is already rejected.
        import logging
        logger = logging.getLogger(__name__)
        logger.exception("Failed to send rejection email to nurse %s", nurse.pk)


def approve_nurse(actor, nurse_pk):
    """Convenience wrapper that fetches the nurse and transitions it to ``approved``."""
    from .models import Nurse
    nurse = Nurse.objects.get(pk=nurse_pk)
    return transition_nurse(actor, nurse, "approved")


def reject_nurse(actor, nurse_pk, reason):
    """Convenience wrapper that transitions the nurse to ``rejected``."""
    from .models import Nurse
    nurse = Nurse.objects.get(pk=nurse_pk)
    return transition_nurse(actor, nurse, "rejected", reason)


def flag_nurse(actor, nurse_pk, reason):
    """Convenience wrapper that transitions the nurse to ``flagged``."""
    from .models import Nurse
    nurse = Nurse.objects.get(pk=nurse_pk)
    return transition_nurse(actor, nurse, "flagged", reason)


def suspend_nurse(actor, nurse_pk, reason):
    """Convenience wrapper that transitions the nurse to ``suspended``."""
    from .models import Nurse
    nurse = Nurse.objects.get(pk=nurse_pk)
    return transition_nurse(actor, nurse, "suspended", reason)


def revoke_nurse(actor, nurse_pk, reason):
    """Convenience wrapper that transitions the nurse to ``revoked``."""
    from .models import Nurse
    nurse = Nurse.objects.get(pk=nurse_pk)
    return transition_nurse(actor, nurse, "revoked", reason)


def confirm_employment(actor, nurse_pk):
    """Record that an HR user confirmed a nurse works for their employer."""
    from .models import Nurse

    if not is_hr(actor):
        raise PermissionDenied("Only HR users can confirm employer details.")

    with transaction.atomic():
        nurse = Nurse.objects.select_for_update().get(pk=nurse_pk)
        if not nurse.employer_id or not nurse.employer.hr_users.filter(pk=actor.pk).exists():
            raise PermissionDenied("You may only confirm nurses from your employer.")

        nurse.employer_confirmed_at = timezone.now()
        nurse.employer_confirmed_by = actor
        nurse.employer_rejected_at = None
        nurse.employer_rejected_by = None
        nurse.employer_rejection_reason = ""
        nurse.save(
            update_fields=[
                "employer_confirmed_at",
                "employer_confirmed_by",
                "employer_rejected_at",
                "employer_rejected_by",
                "employer_rejection_reason",
                "updated_at",
            ]
        )

        from auditlog import get_logentry_model

        LogEntry = get_logentry_model()
        LogEntry.objects.log_create(
            nurse,
            action=LogEntry.Action.UPDATE,
            actor=actor,
            changes={"employment": ["Pending", "Confirmed"]},
            additional_data={"event": "confirm_employment"},
            force_log=True,
        )

    return nurse


def reject_employment(actor, nurse_pk, reason):
    """Record an employer-scoped rejection without changing licence status."""
    from .models import Nurse

    if not is_hr(actor):
        raise PermissionDenied("Only HR users can reject employment claims.")

    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("A reason is required to reject an employment claim.")

    with transaction.atomic():
        nurse = Nurse.objects.select_for_update().select_related("employer").get(
            pk=nurse_pk
        )
        if not nurse.employer_id or not nurse.employer.hr_users.filter(pk=actor.pk).exists():
            raise PermissionDenied("You may only reject nurses from your employer.")
        if nurse.employer_confirmed_at:
            raise ValidationError("Confirmed employment cannot be rejected.")

        nurse.employer_rejected_at = timezone.now()
        nurse.employer_rejected_by = actor
        nurse.employer_rejection_reason = reason
        nurse.save(
            update_fields=[
                "employer_rejected_at",
                "employer_rejected_by",
                "employer_rejection_reason",
                "updated_at",
            ]
        )

        from auditlog import get_logentry_model

        LogEntry = get_logentry_model()
        LogEntry.objects.log_create(
            nurse,
            action=LogEntry.Action.UPDATE,
            actor=actor,
            changes={"employment": ["Pending", "Rejected"]},
            additional_data={"event": "reject_employment", "reason": reason},
            force_log=True,
        )

    return nurse


RESERVED_NANM_IDS = frozenset({"PLT-NUR-000104"})


def _generate_nanm_id():
    """Return a random unused ``PLT-NUR-{n:06d}`` ID.

    IDs are non-sequential so issued registry numbers cannot be guessed from
    one another. Public demo IDs are never issued. The unique database
    constraint remains the final guard.
    """
    from .models import Nurse

    for _ in range(20):
        candidate = f"PLT-NUR-{secrets.randbelow(999_999) + 1:06d}"
        if candidate in RESERVED_NANM_IDS:
            continue
        if not Nurse.objects.filter(nanm_id=candidate).exists():
            return candidate
    raise ValidationError("Could not allocate a unique NANNM ID. Try again.")


def _audit(instance, actor, event, detail="", **extra):
    from auditlog import get_logentry_model

    LogEntry = get_logentry_model()
    additional_data = {"event": event, "detail": detail}
    additional_data.update(extra)
    LogEntry.objects.log_create(
        instance,
        action=LogEntry.Action.UPDATE,
        actor=actor,
        changes={},
        additional_data=additional_data,
        force_log=True,
    )


def _notify(notification_type, message, nurse=None, user=None, channel="in_app"):
    from .models import Notification

    return Notification.objects.create(
        nurse=nurse,
        user=user,
        type=notification_type,
        channel=channel,
        message=message,
        status=Notification.Status.SENT,
        sent_at=timezone.now(),
    )


def _send_email_safe(subject, message, recipients):
    import logging

    from django.core.mail import send_mail

    try:
        send_mail(subject, message, None, recipients, fail_silently=False)
        return True
    except Exception:
        logging.getLogger(__name__).exception(
            "Failed to send email to %s", ", ".join(recipients)
        )
        return False


def _invite_url(user):
    from django.conf import settings
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    origins = getattr(settings, "FRONTEND_ORIGINS", None) or ["http://localhost:5173"]
    base = origins[0].rstrip("/")
    return f"{base}/reset-password/{uidb64}/{token}"


def _unique_username(email):
    from django.contrib.auth import get_user_model

    User = get_user_model()
    base = (email.split("@", 1)[0] or "user").lower()
    candidate = base
    counter = 1
    while User.objects.filter(username__iexact=candidate).exists():
        counter += 1
        candidate = f"{base}{counter}"
    return candidate


def request_employer(nurse, name, employer_type="hospital", lga="", contact_email=""):
    """Attach an approved employer to a nurse, or open an employer request.

    If an approved employer already matches the supplied name the nurse is linked
    directly. Otherwise an ``EmployerRequest`` is created and the nurse stays
    without an employer until a reviewer approves it.
    """
    from .models import Employer, EmployerRequest, normalize_employer_name

    name = (name or "").strip()
    if not name:
        raise ValidationError("Enter the employer name.")
    normalized = normalize_employer_name(name)

    approved = (
        Employer.objects.filter(approved=True, normalized_name=normalized)
        .order_by("id")
        .first()
    )
    if approved:
        nurse.employer = approved
        nurse.save(update_fields=["employer", "updated_at"])
        return {"status": "linked", "employer": approved, "request": None}

    existing = EmployerRequest.objects.filter(
        nurse=nurse,
        normalized_name=normalized,
        status=EmployerRequest.Status.PENDING,
    ).first()
    if existing:
        if nurse.employer_id is not None:
            nurse.employer = None
            nurse.save(update_fields=["employer", "updated_at"])
        return {"status": "pending", "employer": None, "request": existing}

    request = EmployerRequest.objects.create(
        nurse=nurse,
        requested_name=name,
        type=employer_type or Employer.Type.HOSPITAL,
        lga=(lga or "").strip(),
        contact_email=(contact_email or "").strip(),
    )
    if nurse.employer_id is not None:
        nurse.employer = None
        nurse.save(update_fields=["employer", "updated_at"])
    return {"status": "pending", "employer": None, "request": request}


def review_employer_request(actor, request_pk, approve, reason="", lga="", employer_type=""):
    """Approve or reject an ``EmployerRequest`` on behalf of a reviewer."""
    from .models import Employer, EmployerRequest

    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only supervisors or super admins may review employer requests.")

    reason = (reason or "").strip()

    with transaction.atomic():
        request = (
            EmployerRequest.objects.select_for_update()
            .select_related("nurse")
            .get(pk=request_pk)
        )
        if request.status != EmployerRequest.Status.PENDING:
            raise ValidationError("This employer request has already been reviewed.")

        request.reviewed_by = actor
        request.reviewed_at = timezone.now()

        if approve:
            target_lga = (lga or request.lga or "").strip()
            if not target_lga:
                raise ValidationError("An LGA is required to approve this employer.")
            target_type = employer_type or request.type or Employer.Type.HOSPITAL

            employer = (
                Employer.objects.select_for_update()
                .filter(lga=target_lga, normalized_name=request.normalized_name)
                .first()
            )
            if employer is None:
                employer = Employer.objects.create(
                    name=request.requested_name,
                    type=target_type,
                    lga=target_lga,
                    contact_email=request.contact_email,
                    approved=True,
                )
            elif not employer.approved:
                employer.approved = True
                employer.save(update_fields=["approved", "normalized_name"])

            request.status = EmployerRequest.Status.APPROVED
            request.employer = employer
            request.reason = reason
            request.save(
                update_fields=[
                    "status",
                    "employer",
                    "reason",
                    "reviewed_by",
                    "reviewed_at",
                    "updated_at",
                    "normalized_name",
                ]
            )

            nurse = request.nurse
            if nurse is not None:
                nurse.employer = employer
                nurse.save(update_fields=["employer", "updated_at"])
                _notify(
                    nurse=nurse,
                    notification_type="employer_request_approved",
                    message=f"Your employer '{employer.name}' has been approved.",
                )

            _audit(
                employer,
                actor,
                "employer_request_approved",
                detail=f"Employer request for {request.requested_name} approved.",
            )
        else:
            if not reason:
                raise ValidationError("A reason is required to reject an employer request.")
            request.status = EmployerRequest.Status.REJECTED
            request.reason = reason
            request.save(
                update_fields=[
                    "status",
                    "reason",
                    "reviewed_by",
                    "reviewed_at",
                    "updated_at",
                ]
            )
            if request.nurse is not None:
                _notify(
                    nurse=request.nurse,
                    notification_type="employer_request_rejected",
                    message=(
                        f"Your employer request for '{request.requested_name}' was rejected. "
                        f"Reason: {reason}"
                    ),
                )
            _audit(
                request,
                actor,
                "employer_request_rejected",
                detail=reason,
            )

    return request


def merge_employers(actor, source_pk, target_pk):
    """Move nurses, HR users and references from one employer into another."""
    from .models import Employer, EmployerRequest, HRRegistrationRequest, Nurse

    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only supervisors or super admins may merge employers.")
    if source_pk == target_pk:
        raise ValidationError("Choose two different employers.")

    with transaction.atomic():
        source = Employer.objects.select_for_update().get(pk=source_pk)
        target = Employer.objects.select_for_update().get(pk=target_pk)

        moved = Nurse.objects.filter(employer=source).update(employer=target)
        for hr_user in source.hr_users.all():
            target.hr_users.add(hr_user)
        EmployerRequest.objects.filter(employer=source).update(employer=target)
        HRRegistrationRequest.objects.filter(employer=source).update(employer=target)
        source_name = source.name
        source.delete()

        _audit(
            target,
            actor,
            "employer_merged",
            detail=f"Merged '{source_name}' into '{target.name}' ({moved} nurse(s) moved).",
        )

    return target


def approve_hr_registration(
    actor,
    request_pk,
    employer_pk=None,
    lga="",
    employer_type="",
    notes="",
):
    """Approve an HR registration, linking an approved employer and inviting the user."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Group

    from .models import Employer, HRRegistrationRequest

    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only supervisors or super admins may review HR registrations.")

    notes = (notes or "").strip()

    with transaction.atomic():
        application = (
            HRRegistrationRequest.objects.select_for_update()
            .get(pk=request_pk)
        )
        if application.status != HRRegistrationRequest.Status.PENDING:
            raise ValidationError("This application has already been reviewed.")

        if employer_pk:
            employer = Employer.objects.filter(pk=employer_pk, approved=True).first()
            if employer is None:
                raise ValidationError("Choose an approved employer.")
        else:
            target_lga = (lga or application.lga or "").strip()
            if not target_lga:
                raise ValidationError("An LGA is required to create a new employer.")
            employer = (
                Employer.objects.select_for_update()
                .filter(lga=target_lga, normalized_name=application.normalized_name)
                .first()
            )
            if employer is None:
                employer = Employer.objects.create(
                    name=application.hospital_name,
                    type=employer_type or application.employer_type,
                    lga=target_lga,
                    contact_email=application.contact_email,
                    approved=True,
                )
            elif not employer.approved:
                employer.approved = True
                employer.save(update_fields=["approved", "normalized_name"])

        User = get_user_model()
        user = User.objects.filter(email__iexact=application.email).first()
        created = False
        if user is None:
            user = User.objects.create_user(
                username=_unique_username(application.email),
                email=application.email,
                password=None,
            )
            user.set_unusable_password()
            user.save(update_fields=["password"])
            created = True

        hr_group, _ = Group.objects.get_or_create(name="HR")
        user.groups.add(hr_group)
        if not user.is_active:
            user.is_active = True
            user.save(update_fields=["is_active"])
        employer.hr_users.add(user)

        application.status = HRRegistrationRequest.Status.APPROVED
        application.employer = employer
        application.reviewed_by = actor
        application.reviewed_at = timezone.now()
        application.review_notes = notes
        application.save(
            update_fields=[
                "status",
                "employer",
                "reviewed_by",
                "reviewed_at",
                "review_notes",
                "updated_at",
            ]
        )

        _audit(
            employer,
            actor,
            "hr_registration_approved",
            detail=f"HR access approved for {application.email}.",
        )

    invite = _invite_url(user) if created else None
    subject = "Your Plateau nurse registry HR access was approved"
    lines = [
        "Hello,",
        "",
        f"Your HR access for {employer.name} has been approved.",
    ]
    if invite:
        lines += ["", f"Set your password using this link: {invite}"]
    lines += ["", "If you did not request this, contact the NANNM Plateau office."]
    _send_email_safe(subject, "\n".join(lines), [user.email])

    return application


def reject_hr_registration(actor, request_pk, reason, notes=""):
    """Reject an HR registration and email the applicant."""
    from .models import HRRegistrationRequest

    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only supervisors or super admins may review HR registrations.")

    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("A reason is required to reject an HR registration.")

    with transaction.atomic():
        application = (
            HRRegistrationRequest.objects.select_for_update()
            .get(pk=request_pk)
        )
        if application.status != HRRegistrationRequest.Status.PENDING:
            raise ValidationError("This application has already been reviewed.")

        application.status = HRRegistrationRequest.Status.REJECTED
        application.reviewed_by = actor
        application.reviewed_at = timezone.now()
        application.reason = reason
        application.review_notes = (notes or "").strip()
        application.save(
            update_fields=[
                "status",
                "reviewed_by",
                "reviewed_at",
                "reason",
                "review_notes",
                "updated_at",
            ]
        )

        _audit(application, actor, "hr_registration_rejected", detail=reason)

    _send_email_safe(
        "Your Plateau nurse registry HR application was rejected",
        "Hello,\n\n"
        "Your HR access application was rejected.\n\n"
        f"Reason: {reason}\n\n"
        "Contact the NANNM Plateau office if you believe this is a mistake.",
        [application.email],
    )

    return application


STAFF_ROLES = {"supervisor", "hr", "super_admin"}
STAFF_GROUPS = {
    "supervisor": "Supervisor",
    "hr": "HR",
    "super_admin": "Super Admin",
}


def create_staff_account(actor, email, role, employer_ids=None, password=None):
    """Create a staff account with role-appropriate permissions."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Group

    from .models import Employer

    if not (is_super_admin(actor) or actor.is_superuser):
        raise PermissionDenied("Only super admins may create staff accounts.")

    role = (role or "").strip().lower()
    if role not in STAFF_ROLES:
        raise ValidationError("Choose a valid staff role.")
    email = (email or "").strip().lower()
    if not email:
        raise ValidationError("An email address is required.")

    User = get_user_model()
    if User.objects.filter(email__iexact=email).exists():
        raise ValidationError("An account already exists for this email.")

    employers = []
    if role == "hr":
        employer_ids = list(employer_ids or [])
        if not employer_ids:
            raise ValidationError("Assign at least one approved employer.")
        employers = list(Employer.objects.filter(pk__in=employer_ids, approved=True))
        if len(employers) != len(set(employer_ids)):
            raise ValidationError("Choose an approved employer.")

    if password:
        if len(password) < 12:
            raise ValidationError("Use a password with at least 12 characters.")
    else:
        password = None

    with transaction.atomic():
        user = User.objects.create_user(
            username=_unique_username(email),
            email=email,
            password=password,
        )
        if password is None:
            user.set_unusable_password()
            user.save(update_fields=["password"])

        group, _ = Group.objects.get_or_create(name=STAFF_GROUPS[role])
        user.groups.add(group)
        user.is_staff = role in {"supervisor", "super_admin"}
        user.save(update_fields=["is_staff"])

        for employer in employers:
            employer.hr_users.add(user)

        _audit(
            user,
            actor,
            "staff_account_change",
            detail=f"Created {role} account {email}.",
        )

    if password is None:
        invite = _invite_url(user)
        _send_email_safe(
            "Your Plateau nurse registry staff account",
            "Hello,\n\n"
            f"A {role.replace('_', ' ')} account has been created for you.\n\n"
            f"Set your password using this link: {invite}\n\n"
            "If you did not expect this, contact the NANNM Plateau office.",
            [user.email],
        )

    return user


class DuplicateFacility(ValidationError):
    """Raised when a facility name/LGA pair already exists."""

    def __init__(self, message, facility_id=None):
        super().__init__(message)
        self.facility_id = facility_id


def _hash_facility_token(token):
    import hashlib

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def facility_email_token(facility):
    from django.core import signing

    return signing.dumps({"facility_id": facility.pk}, salt="facility-email-verify")


def _send_facility_email(subject, lines, recipients):
    _send_email_safe(subject, "\n".join(lines), recipients)


def _facility_frontend_url(path):
    from django.conf import settings

    origins = getattr(settings, "FRONTEND_ORIGINS", None) or ["http://localhost:5173"]
    return f"{origins[0].rstrip('/')}{path}"


def facility_onboarding_missing_fields(facility):
    from .models import FacilityDepartment

    checks = [
        ("name", "Hospital name"),
        ("type", "Facility type"),
        ("lga", "Local government area"),
        ("contact_email", "Hospital email"),
        ("address", "Street address"),
        ("primary_phone", "Primary phone"),
        ("registration_number", "Registration number"),
        ("primary_contact_name", "Primary contact name"),
    ]
    missing = [label for field, label in checks if not getattr(facility, field, "")]
    if not FacilityDepartment.objects.filter(facility=facility, is_active=True).exists():
        missing.append("At least one department or ward")
    return missing


def _facility_is_complete(facility):
    return not facility_onboarding_missing_fields(facility)


def send_facility_onboarding_reminder(facility, now=None):
    """Email facility admins when onboarding stays incomplete for five days."""
    from django.conf import settings
    from django.db.models import Q

    from .models import Employer, FacilityMembership

    now = now or timezone.now()
    threshold = now - timedelta(days=5)

    if facility.approved or facility.onboarding_status == Employer.OnboardingStatus.APPROVED:
        return False
    if not facility_onboarding_missing_fields(facility):
        return False
    if (
        facility.onboarding_reminder_sent_at
        and facility.onboarding_reminder_sent_at > threshold
    ):
        return False
    if facility.onboarding_reminder_sent_at is None and facility.created_at > threshold:
        return False

    recipients = list(
        FacilityMembership.objects.filter(
            facility=facility,
            status=FacilityMembership.Status.ACTIVE,
            role=FacilityMembership.Role.FACILITY_ADMIN,
            user__email__gt="",
        )
        .values_list("user__email", flat=True)
        .distinct()
    )
    if not recipients and facility.contact_email:
        recipients = [facility.contact_email]
    if not recipients:
        return False

    previous_sent_at = facility.onboarding_reminder_sent_at
    claimed = (
        Employer.objects.filter(pk=facility.pk, approved=False)
        .filter(
            Q(onboarding_reminder_sent_at__isnull=True, created_at__lte=threshold)
            | Q(onboarding_reminder_sent_at__lte=threshold)
        )
        .update(onboarding_reminder_sent_at=now)
    )
    if not claimed:
        return False

    facility.onboarding_reminder_sent_at = now
    missing = facility_onboarding_missing_fields(facility)
    missing_text = "\n".join(f"- {item}" for item in missing)
    completion_url = f"{settings.FRONTEND_BASE_URL.rstrip('/')}/hr/facility"
    sent = _send_email_safe(
        "Finish setting up your hospital on the Plateau nurse registry",
        "\n".join(
            [
                "Hello,",
                "",
                f"{facility.name} has not completed onboarding on the Plateau nurse registry.",
                "",
                "Still needed:",
                missing_text,
                "",
                f"Sign in and finish your facility setup: {completion_url}",
                "",
                "This reminder repeats every five days until the facility is approved.",
            ]
        ),
        recipients,
    )
    if not sent:
        Employer.objects.filter(
            pk=facility.pk, onboarding_reminder_sent_at=now
        ).update(onboarding_reminder_sent_at=previous_sent_at)
        facility.onboarding_reminder_sent_at = previous_sent_at
        return False
    return True


def send_facility_onboarding_reminder_for_user(user, now=None):
    from .models import FacilityMembership

    membership = (
        FacilityMembership.objects.select_related("facility")
        .filter(user=user, status=FacilityMembership.Status.ACTIVE)
        .first()
    )
    if membership is None:
        return False
    return send_facility_onboarding_reminder(membership.facility, now=now)


def _refresh_facility_onboarding_status(facility, save=True):
    from .models import Employer

    if facility.onboarding_status in {
        Employer.OnboardingStatus.APPROVED,
        Employer.OnboardingStatus.REJECTED,
    }:
        return facility
    if not _facility_is_complete(facility):
        if (
            facility.email_verified_at
            and facility.onboarding_status == Employer.OnboardingStatus.PENDING_EMAIL_VERIFICATION
        ):
            facility.onboarding_status = Employer.OnboardingStatus.DRAFT
            if save:
                facility.save(update_fields=["onboarding_status", "normalized_name"])
        return facility
    if facility.email_verified_at:
        if facility.onboarding_status not in {
            Employer.OnboardingStatus.PENDING_REVIEW,
            Employer.OnboardingStatus.CHANGES_REQUESTED,
        }:
            facility.onboarding_status = Employer.OnboardingStatus.PENDING_REVIEW
            facility.onboarding_completed_at = timezone.now()
            if save:
                facility.save(update_fields=["onboarding_status", "onboarding_completed_at", "normalized_name"])
    elif facility.onboarding_status == Employer.OnboardingStatus.DRAFT:
        facility.onboarding_status = Employer.OnboardingStatus.PENDING_EMAIL_VERIFICATION
        if save:
            facility.save(update_fields=["onboarding_status", "normalized_name"])
    return facility


def register_facility(
    *,
    name,
    facility_type,
    lga,
    contact_email,
    primary_contact_name="",
    registration_number="",
    registrant_role="",
    email,
    password,
    terms_accepted=False,
    claim_facility_id=None,
):
    """Register a facility and its first facility-admin user."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Group

    from .models import Employer, FacilityMembership

    name = (name or "").strip()
    lga = (lga or "").strip()
    email = (email or "").strip().lower()
    primary_contact_name = (primary_contact_name or "").strip()
    registrant_role = (registrant_role or "").strip()

    if not name:
        raise ValidationError("Enter the facility name.")
    if not lga:
        raise ValidationError("Enter the facility LGA.")
    if not contact_email:
        raise ValidationError("Enter the facility contact email.")
    if not primary_contact_name:
        raise ValidationError("Enter the registrant name.")
    if not email:
        raise ValidationError("Enter your work email.")
    if len(password or "") < 8:
        raise ValidationError("Use a password with at least 8 characters.")
    if not terms_accepted:
        raise ValidationError("Accept the terms to continue.")

    normalized = __import__("registry.models", fromlist=["normalize_employer_name"]).normalize_employer_name(name)
    existing = Employer.objects.filter(lga=lga, normalized_name=normalized).first()
    if existing and not claim_facility_id:
        raise DuplicateFacility(
            "A facility with this name already exists in this LGA. Submit a claim for review.",
            facility_id=existing.pk,
        )

    User = get_user_model()
    if User.objects.filter(email__iexact=email).exists():
        raise ValidationError("An account already exists for this email.")

    with transaction.atomic():
        if claim_facility_id:
            facility = Employer.objects.select_for_update().filter(pk=claim_facility_id).first()
            if facility is None:
                raise ValidationError("The facility to claim was not found.")
            if facility.memberships.filter(status=FacilityMembership.Status.ACTIVE).exists():
                raise ValidationError("This facility already has an active team. Contact the registry.")
            facility.hr_users.clear()
            facility.name = name
            facility.type = facility_type or facility.type
            facility.lga = lga
            facility.contact_email = contact_email
            facility.primary_contact_name = primary_contact_name
            facility.registration_number = registration_number.strip()
            facility.email_verified_at = None
            facility.reviewed_by = None
            facility.reviewed_at = None
            facility.rejection_reason = ""
            facility.approved = False
            facility.onboarding_status = Employer.OnboardingStatus.PENDING_EMAIL_VERIFICATION
            facility.save()
        else:
            facility = Employer.objects.create(
                name=name,
                type=facility_type or Employer.Type.HOSPITAL,
                lga=lga,
                contact_email=contact_email,
                primary_contact_name=primary_contact_name,
                registration_number=registration_number.strip(),
                email_domain=email.rsplit("@", 1)[-1] if "@" in email else "",
                terms_accepted_at=timezone.now(),
                approved=False,
                onboarding_status=Employer.OnboardingStatus.PENDING_EMAIL_VERIFICATION,
            )

        user = User.objects.create_user(
            username=_unique_username(email),
            email=email,
            password=password,
            first_name=primary_contact_name.split(" ")[0][:150],
            last_name=" ".join(primary_contact_name.split(" ")[1:])[:150],
        )
        hr_group, _ = Group.objects.get_or_create(name="HR")
        user.groups.add(hr_group)
        FacilityMembership.objects.create(
            facility=facility,
            user=user,
            role=FacilityMembership.Role.FACILITY_ADMIN,
            status=FacilityMembership.Status.ACTIVE,
            job_title=registrant_role,
            accepted_at=timezone.now(),
        )
        _refresh_facility_onboarding_status(facility)

        token = facility_email_token(facility)
        verify_url = _facility_frontend_url(f"/facility/verify-email/{token}")
        _send_facility_email(
            "Verify your facility email",
            [
                "Hello,",
                "",
                f"Confirm your work email for {facility.name} using this link:",
                verify_url,
                "",
                "After verification, the NANNM Plateau registry will review the facility.",
            ],
            [email],
        )
        _audit(facility, user, "facility_registered", detail=f"Facility registered by {email}.")

    return facility, user


def verify_facility_email(token):
    from django.core import signing

    from .models import Employer

    try:
        payload = signing.loads(token, salt="facility-email-verify", max_age=60 * 60 * 24 * 7)
    except (signing.BadSignature, TypeError, ValueError) as exc:
        raise ValidationError("This verification link is invalid or has expired.") from exc

    facility_id = payload.get("facility_id")
    if not facility_id:
        raise ValidationError("This verification link is invalid or has expired.")

    with transaction.atomic():
        try:
            facility = Employer.objects.select_for_update().get(pk=facility_id)
        except Employer.DoesNotExist as exc:
            raise ValidationError("This verification link is invalid or has expired.") from exc
        if facility.email_verified_at is None:
            facility.email_verified_at = timezone.now()
            facility.save(update_fields=["email_verified_at", "normalized_name"])
            _audit(facility, None, "facility_email_verified")
        _refresh_facility_onboarding_status(facility)
    return facility


def _facility_recipients(facility):
    from .models import FacilityMembership

    emails = list(
        facility.memberships.filter(
            status=FacilityMembership.Status.ACTIVE,
        )
        .exclude(user__email="")
        .values_list("user__email", flat=True)
    )
    if not emails and facility.contact_email:
        emails = [facility.contact_email]
    return sorted({email.strip().lower() for email in emails if email})


def resend_facility_email(actor, facility):
    """Resend the email-verification link or the onboarding reminder."""
    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only registry staff may resend facility emails.")

    recipients = _facility_recipients(facility)
    if not recipients:
        raise ValidationError("This facility has no email address on file.")

    if facility.email_verified_at is None:
        token = facility_email_token(facility)
        verify_url = _facility_frontend_url(f"/facility/verify-email/{token}")
        _send_facility_email(
            "Verify your facility email",
            [
                "Hello,",
                "",
                f"Confirm your work email for {facility.name} using this link:",
                verify_url,
                "",
                "This link expires in 7 days.",
            ],
            recipients,
        )
        event = "facility_verification_resent"
    else:
        dashboard_url = _facility_frontend_url("/facility/dashboard")
        _send_facility_email(
            f"{facility.name} onboarding reminder",
            [
                "Hello,",
                "",
                f"Your work email is verified. Continue {facility.name} onboarding here:",
                dashboard_url,
                "",
                "Contact the NANNM Plateau registry if you need help.",
            ],
            recipients,
        )
        event = "facility_reminder_sent"

    _audit(facility, actor, event, detail=", ".join(recipients))
    return recipients


def admin_save_facility(actor, payload, facility=None):
    """Create or update a facility from the registry dashboard."""
    from django.db import IntegrityError

    from .models import Employer, normalize_employer_name

    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only registry staff may manage facilities.")

    payload = payload or {}
    name = (payload.get("name") or (facility.name if facility else "")).strip()
    lga = (payload.get("lga") or (facility.lga if facility else "")).strip()
    if not name:
        raise ValidationError("Enter the facility name.")
    if not lga:
        raise ValidationError("Enter the facility LGA.")

    normalized = normalize_employer_name(name)
    duplicate = Employer.objects.filter(
        lga=lga,
        normalized_name=normalized,
    ).exclude(pk=facility.pk if facility else None)
    if duplicate.exists():
        raise ValidationError("A facility with this name already exists in this LGA.")

    fields = (
        "type",
        "contact_email",
        "primary_phone",
        "primary_contact_name",
        "address",
        "registration_number",
    )
    with transaction.atomic():
        created = facility is None
        if created:
            facility = Employer(name=name, lga=lga, approved=True)
        facility.name = name
        facility.lga = lga
        for field in fields:
            if field in payload:
                value = payload[field]
                setattr(facility, field, value.strip() if isinstance(value, str) else value)
        if "approved" in payload:
            approved = bool(payload["approved"])
            facility.approved = approved
            if approved:
                facility.onboarding_status = Employer.OnboardingStatus.APPROVED
                facility.reviewed_by = actor
                facility.reviewed_at = timezone.now()
                facility.rejection_reason = ""
            elif facility.onboarding_status == Employer.OnboardingStatus.APPROVED:
                facility.onboarding_status = Employer.OnboardingStatus.PENDING_REVIEW
        try:
            facility.save()
        except IntegrityError as exc:
            raise ValidationError("A facility with this name already exists in this LGA.") from exc
        _sync_facility_members(facility)
        _audit(
            facility,
            actor,
            "facility_created_by_admin" if created else "facility_updated_by_admin",
        )
    return facility


def admin_delete_facility(actor, facility):
    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only registry staff may delete facilities.")
    if facility.nurses.exists():
        raise ValidationError(
            "This facility still has nurse records. Reassign them before deleting."
        )
    with transaction.atomic():
        _audit(facility, actor, "facility_deleted_by_admin", detail=facility.name)
        facility.delete()


def require_facility_member(user):
    from .models import FacilityMembership

    membership = (
        FacilityMembership.objects.select_related("facility")
        .filter(
            user=user,
            status=FacilityMembership.Status.ACTIVE,
        )
        .first()
    )
    if membership is None:
        raise PermissionDenied("You are not attached to a facility.")
    return membership


def require_facility_admin(user):
    from .models import FacilityMembership

    membership = (
        FacilityMembership.objects.select_related("facility")
        .filter(
            user=user,
            status=FacilityMembership.Status.ACTIVE,
            role=FacilityMembership.Role.FACILITY_ADMIN,
        )
        .first()
    )
    if membership is None:
        raise PermissionDenied("Only facility admins may manage facility onboarding.")
    return membership


def update_facility_profile(actor, payload):
    from .models import Employer

    membership = require_facility_member(actor)
    facility = membership.facility

    with transaction.atomic():
        for field in (
            "name", "type", "lga", "address", "contact_email", "primary_phone",
            "primary_contact_name", "registration_number",
        ):
            if field in payload:
                value = payload[field]
                setattr(facility, field, value.strip() if isinstance(value, str) else value)
        if facility.onboarding_status in {
            Employer.OnboardingStatus.CHANGES_REQUESTED,
            Employer.OnboardingStatus.REJECTED,
        }:
            facility.onboarding_status = Employer.OnboardingStatus.PENDING_REVIEW
            facility.rejection_reason = ""
        facility.save()
        _refresh_facility_onboarding_status(facility)
        _audit(facility, actor, "facility_profile_updated")
    return facility


def save_facility_department(actor, department=None, payload=None):
    from .models import FacilityDepartment

    membership = require_facility_member(actor)
    facility = membership.facility
    payload = payload or {}
    name = (payload.get("name") or "").strip()
    if not name:
        raise ValidationError("Enter a department or ward name.")
    from .models import normalize_employer_name

    duplicate = facility.departments.filter(normalized_name=normalize_employer_name(name))
    if department is not None:
        duplicate = duplicate.exclude(pk=department.pk)
    if duplicate.exists():
        raise ValidationError("This department or ward already exists.")
    with transaction.atomic():
        created = department is None
        if created:
            department = FacilityDepartment(facility=facility)
        department.name = name
        department.kind = payload.get("kind") or FacilityDepartment.Kind.DEPARTMENT
        if "is_active" in payload:
            department.is_active = bool(payload["is_active"])
        department.save()
        _refresh_facility_onboarding_status(facility)
        _audit(
            facility,
            actor,
            "facility_department_added" if created else "facility_department_updated",
            detail=name,
        )
    return department


def delete_facility_department(actor, department):
    membership = require_facility_member(actor)
    if department.facility_id != membership.facility_id:
        raise PermissionDenied("This department does not belong to your facility.")
    name = department.name
    department.delete()
    _refresh_facility_onboarding_status(membership.facility)
    _audit(membership.facility, actor, "facility_department_deleted", detail=name)
    return membership.facility


def invite_facility_member(actor, email):
    from .models import FacilityInvitation, FacilityMembership

    membership = require_facility_admin(actor)
    facility = membership.facility
    email = (email or "").strip().lower()
    if not email:
        raise ValidationError("Enter an email address to invite.")
    if facility.memberships.filter(user__email__iexact=email, status=FacilityMembership.Status.ACTIVE).exists():
        raise ValidationError("This person is already on the facility team.")
    if facility.invitations.filter(
        email__iexact=email,
        status=FacilityInvitation.Status.PENDING,
        expires_at__gt=timezone.now(),
    ).exists():
        raise ValidationError("An invitation is already pending for this email.")

    raw_token = secrets.token_urlsafe(32)
    invitation = FacilityInvitation.objects.create(
        facility=facility,
        email=email,
        role=FacilityMembership.Role.HR,
        token_hash=_hash_facility_token(raw_token),
        created_by=actor,
        expires_at=timezone.now() + timezone.timedelta(days=7),
    )
    accept_url = _facility_frontend_url(f"/facility-invite/{raw_token}")
    _send_facility_email(
        f"Join {facility.name} on the Plateau nurse registry",
        [
            "Hello,",
            "",
            f"You have been invited to join {facility.name} as {invitation.get_role_display()}.",
            f"Accept the invitation and set your password: {accept_url}",
            "",
            "This invitation expires in seven days.",
        ],
        [email],
    )
    _audit(facility, actor, "facility_invitation_sent", detail=email)
    return invitation


def revoke_facility_invitation(actor, invitation):
    from .models import FacilityInvitation

    membership = require_facility_admin(actor)
    if invitation.facility_id != membership.facility_id:
        raise PermissionDenied("This invitation does not belong to your facility.")
    invitation.status = FacilityInvitation.Status.REVOKED
    invitation.save(update_fields=["status"])
    return invitation


def remove_facility_member(actor, member):
    from .models import FacilityMembership, Nurse

    membership = require_facility_admin(actor)
    if member.facility_id != membership.facility_id:
        raise PermissionDenied("This member does not belong to your facility.")
    if member.pk == membership.pk:
        if membership.facility.memberships.filter(
            role=FacilityMembership.Role.FACILITY_ADMIN,
            status=FacilityMembership.Status.ACTIVE,
        ).count() <= 1:
            raise ValidationError("A facility must keep at least one active facility admin.")
    with transaction.atomic():
        member.status = FacilityMembership.Status.REVOKED
        member.left_at = timezone.now()
        member.save(update_fields=["status", "left_at"])
        member.facility.hr_users.remove(member.user)
        # Reassign pending employment confirmations
        Nurse.objects.filter(
            employer=member.facility,
            employer_confirmed_at__isnull=True,
            employer_rejected_at__isnull=True,
            employer_confirmed_by=member.user,
        ).update(employer_confirmed_by=None)
        Nurse.objects.filter(
            employer=member.facility,
            employer_rejected_by=member.user,
        ).update(employer_rejected_by=None, employer_rejection_reason="")
        _audit(member.facility, actor, "facility_member_removed", detail=member.user.email)
    return member


def accept_facility_invitation(token, full_name, password):
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Group

    from .models import FacilityInvitation, FacilityMembership

    token_hash = _hash_facility_token(token or "")
    with transaction.atomic():
        invitation = (
            FacilityInvitation.objects.select_for_update()
            .select_related("facility")
            .filter(token_hash=token_hash)
            .first()
        )
        if invitation is None:
            raise ValidationError("This invitation link is invalid.")
        if invitation.status != FacilityInvitation.Status.PENDING:
            raise ValidationError("This invitation has already been used or revoked.")
        if invitation.expires_at < timezone.now():
            invitation.status = FacilityInvitation.Status.EXPIRED
            invitation.save(update_fields=["status"])
            raise ValidationError("This invitation has expired. Ask your facility admin for a new one.")
        full_name = (full_name or "").strip()
        if not full_name:
            raise ValidationError("Enter your full name.")
        if len(password or "") < 8:
            raise ValidationError("Use a password with at least 8 characters.")

        User = get_user_model()
        if User.objects.filter(email__iexact=invitation.email).exists():
            raise ValidationError("An account already exists for this email. Sign in instead.")

        user = User.objects.create_user(
            username=_unique_username(invitation.email),
            email=invitation.email,
            password=password,
            first_name=full_name.split(" ")[0][:150],
            last_name=" ".join(full_name.split(" ")[1:])[:150],
        )
        group, _ = Group.objects.get_or_create(name="HR")
        user.groups.add(group)
        FacilityMembership.objects.create(
            facility=invitation.facility,
            user=user,
            role=invitation.role,
            status=FacilityMembership.Status.ACTIVE,
            invited_by=invitation.created_by,
            accepted_at=timezone.now(),
        )
        if invitation.facility.approved:
            invitation.facility.hr_users.add(user)
        invitation.status = FacilityInvitation.Status.ACCEPTED
        invitation.accepted_at = timezone.now()
        invitation.save(update_fields=["status", "accepted_at"])
        _audit(invitation.facility, user, "facility_invitation_accepted", detail=invitation.email)

    return user


def _sync_facility_members(facility):
    from .models import FacilityMembership

    if not facility.approved:
        facility.hr_users.clear()
        return
    users = [
        membership.user
        for membership in facility.memberships.select_related("user").filter(
            status=FacilityMembership.Status.ACTIVE
        )
    ]
    facility.hr_users.set(users)


def approve_facility(actor, facility, notes=""):
    from .models import Employer, FacilityMembership

    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only supervisors or super admins may approve facilities.")
    with transaction.atomic():
        facility = Employer.objects.select_for_update().get(pk=facility.pk)
        if facility.onboarding_status == Employer.OnboardingStatus.APPROVED:
            return facility
        if not facility.email_verified_at:
            raise ValidationError("The facility work email must be verified before approval.")
        facility.approved = True
        facility.onboarding_status = Employer.OnboardingStatus.APPROVED
        facility.reviewed_by = actor
        facility.reviewed_at = timezone.now()
        facility.rejection_reason = ""
        facility.save(update_fields=[
            "approved", "onboarding_status", "reviewed_by", "reviewed_at",
            "rejection_reason", "normalized_name",
        ])
        _sync_facility_members(facility)
        admins = facility.memberships.filter(
            role=FacilityMembership.Role.FACILITY_ADMIN,
            status=FacilityMembership.Status.ACTIVE,
        ).values_list("user__email", flat=True)
        _audit(facility, actor, "facility_approved", detail=notes)
    _send_facility_email(
        f"{facility.name} has been approved",
        [
            "Hello,",
            "",
            f"{facility.name} is now approved. Facility admins can invite HR team members and access nurse data.",
        ],
        list(admins),
    )
    return facility


def reject_facility(actor, facility, reason):
    from .models import Employer

    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only supervisors or super admins may reject facilities.")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("A reason is required to reject a facility.")
    with transaction.atomic():
        facility = Employer.objects.select_for_update().get(pk=facility.pk)
        facility.approved = False
        facility.onboarding_status = Employer.OnboardingStatus.REJECTED
        facility.reviewed_by = actor
        facility.reviewed_at = timezone.now()
        facility.rejection_reason = reason
        facility.save(update_fields=[
            "approved", "onboarding_status", "reviewed_by", "reviewed_at",
            "rejection_reason", "normalized_name",
        ])
        facility.hr_users.clear()
        _audit(facility, actor, "facility_rejected", detail=reason)
    return facility


def request_facility_changes(actor, facility, reason):
    from .models import Employer

    if not (is_staff_reviewer(actor) or actor.is_superuser):
        raise PermissionDenied("Only supervisors or super admins may request changes.")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("A reason is required to request changes.")
    with transaction.atomic():
        facility = Employer.objects.select_for_update().get(pk=facility.pk)
        facility.approved = False
        facility.onboarding_status = Employer.OnboardingStatus.CHANGES_REQUESTED
        facility.reviewed_by = actor
        facility.reviewed_at = timezone.now()
        facility.rejection_reason = reason
        facility.save(update_fields=[
            "approved", "onboarding_status", "reviewed_by", "reviewed_at",
            "rejection_reason", "normalized_name",
        ])
        facility.hr_users.clear()
        _audit(facility, actor, "facility_changes_requested", detail=reason)
    return facility


def transfer_facility_ownership(actor, target_user):
    """Transfer facility admin ownership to another user atomically."""
    from .models import FacilityMembership

    membership = require_facility_admin(actor)
    facility = membership.facility

    target_membership = FacilityMembership.objects.filter(
        facility=facility,
        user=target_user,
        status=FacilityMembership.Status.ACTIVE,
    ).first()
    if not target_membership:
        raise ValidationError("Target user is not an active member of this facility.")

    if target_membership.pk == membership.pk:
        raise ValidationError("You are already the facility admin.")

    with transaction.atomic():
        membership.role = FacilityMembership.Role.HR
        membership.save(update_fields=["role"])
        target_membership.role = FacilityMembership.Role.FACILITY_ADMIN
        target_membership.save(update_fields=["role"])
        _audit(
            facility,
            actor,
            "facility_ownership_transferred",
            detail=f"Transferred from {actor.email} to {target_user.email}",
        )
    return facility


def leave_facility(actor):
    """Allow a facility member to leave, blocking if they are the sole admin."""
    from .models import FacilityMembership, Nurse

    membership = FacilityMembership.objects.select_related("facility").filter(
        user=actor,
        status=FacilityMembership.Status.ACTIVE,
    ).first()
    if not membership:
        raise ValidationError("You are not a member of any facility.")

    facility = membership.facility
    is_admin = membership.role == FacilityMembership.Role.FACILITY_ADMIN

    if is_admin:
        admin_count = facility.memberships.filter(
            role=FacilityMembership.Role.FACILITY_ADMIN,
            status=FacilityMembership.Status.ACTIVE,
        ).count()
        if admin_count <= 1:
            raise ValidationError("You cannot leave as the sole facility admin. Transfer ownership first.")

    with transaction.atomic():
        membership.status = FacilityMembership.Status.REVOKED
        membership.left_at = timezone.now()
        membership.save(update_fields=["status", "left_at"])
        facility.hr_users.remove(actor)
        # Reassign pending employment confirmations
        Nurse.objects.filter(
            employer=facility,
            employer_confirmed_at__isnull=True,
            employer_rejected_at__isnull=True,
            employer_confirmed_by=actor,
        ).update(employer_confirmed_by=None)
        Nurse.objects.filter(
            employer=facility,
            employer_rejected_by=actor,
        ).update(employer_rejected_by=None, employer_rejection_reason="")
        _audit(facility, actor, "facility_member_left", detail=actor.email)
    return facility


def get_similar_facilities(facility):
    """Return similar facilities for admin duplicate review."""
    import difflib
    from .models import Employer, normalize_employer_name

    similar = []
    all_facilities = Employer.objects.exclude(pk=facility.pk)
    for other in all_facilities:
        ratio = difflib.SequenceMatcher(
            None, facility.normalized_name, other.normalized_name
        ).ratio()
        if ratio >= 0.7:
            similar.append({
                "id": other.pk,
                "name": other.name,
                "lga": other.lga,
                "similarity": round(ratio, 2),
            })
    similar.sort(key=lambda x: x["similarity"], reverse=True)
    return similar[:10]
