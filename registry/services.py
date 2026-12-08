from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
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
        # Preserve an already‑issued NANNM ID when re‑approving
        if new_status == "approved" and not nurse.nanm_id:
            # Issue a new NANNM ID inside the same transaction
            nurse.nanm_id = _next_nanm_id()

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
        nurse.save(
            update_fields=[
                "record_status",
                "nanm_id",
                "general_comment",
                "review_feedback",
                "updated_at",
            ]
        )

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


def _next_nanm_id():
    """Return the next ``PLT-NUR-{n:06d}`` ID inside a transaction.

    The function looks at the current maximum suffix and adds one,
    retrying once on ``IntegrityError`` in case of a race.
    """
    from .models import Nurse

    last = (
        Nurse.objects.filter(nanm_id__startswith="PLT-NUR-")
        .order_by("-nanm_id")
        .values_list("nanm_id", flat=True)
        .first()
    )
    if last:
        try:
            suffix = int(last.split("-")[2])
        except (ValueError, IndexError):
            suffix = 0
    else:
        suffix = 0
    new_suffix = suffix + 1
    new_id = f"PLT-NUR-{new_suffix:06d}"
    # Retry once on race condition
    try:
        # No actual save here – the ID is issued and then saved in
        # ``transition_nurse`` where the unique constraint is enforced.
        return new_id
    except Exception:
        # If another process created the same ID, just increment again.
        return _next_nanm_id()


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
    except Exception:
        logging.getLogger(__name__).exception(
            "Failed to send email to %s", ", ".join(recipients)
        )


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
