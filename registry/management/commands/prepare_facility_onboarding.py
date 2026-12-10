import json
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from registry.models import (
    Employer,
    EmployerRequest,
    FacilityInvitation,
    FacilityMembership,
    HRRegistrationRequest,
)
from registry.permissions import HR


RESET_REASON = "Migrated to self-service facility onboarding."


class Command(BaseCommand):
    help = (
        "Migrate legacy HR data to new facility onboarding model. "
        "Backfills FacilityMembership from Employer.hr_users, deletes HRRegistrationRequest rows, "
        "sets onboarding_status, and enforces single admin per facility."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Apply the migration. Without this flag the command only reports what it would change.",
        )
        parser.add_argument(
            "--skip-backup",
            action="store_true",
            help="Do not write the JSON snapshot before applying changes.",
        )
        parser.add_argument(
            "--backup-dir",
            default=None,
            help="Directory for the JSON snapshot. Defaults to <BASE_DIR>/backups.",
        )

    def handle(self, *args, **options):
        apply = options["yes"]
        pending_hr = HRRegistrationRequest.objects.filter(status=HRRegistrationRequest.Status.PENDING).count()
        pending_requests = EmployerRequest.objects.filter(status=EmployerRequest.Status.PENDING).count()
        employers = Employer.objects.count()
        memberships = FacilityMembership.objects.count()
        invitations = FacilityInvitation.objects.count()
        hr_users = _hr_users().count()
        hr_requests = HRRegistrationRequest.objects.count()

        if not apply:
            self.stdout.write(
                "Dry run. Pass --yes to apply. This would:\n"
                f"  - snapshot {employers} employer(s), {hr_requests} HR registration request(s), "
                f"{pending_requests} pending employer request(s)\n"
                f"  - delete {hr_requests} HRRegistrationRequest row(s) (all statuses)\n"
                f"  - backfill {employers} employer(s) memberships from hr_users\n"
                f"  - enforce single admin per facility\n"
                f"  - set onboarding_status for {employers} employer(s)\n"
                f"  - clear {memberships} existing facility membership(s) and {invitations} invitation(s)\n"
                f"  - remove HR access from {hr_users} user(s)\n"
            )
            return

        if not options["skip_backup"]:
            path = _write_snapshot(options["backup_dir"])
            self.stdout.write(self.style.SUCCESS(f"Snapshot written to {path}"))

        now = timezone.now()
        stats = {
            "hr_requests_deleted": 0,
            "memberships_created": 0,
            "admins_demoted": 0,
            "onboarding_status_set": 0,
            "memberships_cleared": 0,
            "invitations_cleared": 0,
            "hr_access_removed": 0,
        }

        with transaction.atomic():
            # Delete ALL HRRegistrationRequest rows (discard legacy)
            hr_request_count = HRRegistrationRequest.objects.count()
            if hr_request_count:
                HRRegistrationRequest.objects.all().delete()
                stats["hr_requests_deleted"] = hr_request_count
                self.stdout.write(f"Deleted {hr_request_count} HRRegistrationRequest row(s)")

            # Clear existing memberships and invitations
            stats["memberships_cleared"] = FacilityMembership.objects.count()
            stats["invitations_cleared"] = FacilityInvitation.objects.count()
            FacilityMembership.objects.all().delete()
            FacilityInvitation.objects.all().delete()

            # Backfill FacilityMembership from Employer.hr_users
            for employer in Employer.objects.prefetch_related("hr_users").all():
                hr_users_list = list(employer.hr_users.all())
                for idx, user in enumerate(hr_users_list):
                    role = FacilityMembership.Role.FACILITY_ADMIN if idx == 0 else FacilityMembership.Role.HR
                    FacilityMembership.objects.create(
                        facility=employer,
                        user=user,
                        role=role,
                        status=FacilityMembership.Status.ACTIVE,
                        job_title="",
                        invited_at=now,
                        accepted_at=now,
                    )
                    stats["memberships_created"] += 1

            # Enforce single admin per facility (demote extras to HR)
            from django.db.models import Count
            multi_admin_facilities = FacilityMembership.objects.filter(
                role=FacilityMembership.Role.FACILITY_ADMIN,
                status=FacilityMembership.Status.ACTIVE,
            ).values("facility_id").annotate(count=Count("id")).filter(count__gt=1)

            for item in multi_admin_facilities:
                facility_id = item["facility_id"]
                admins = FacilityMembership.objects.filter(
                    facility_id=facility_id,
                    role=FacilityMembership.Role.FACILITY_ADMIN,
                    status=FacilityMembership.Status.ACTIVE,
                ).order_by("invited_at", "accepted_at", "id")
                # Keep first, demote rest
                for admin in admins[1:]:
                    admin.role = FacilityMembership.Role.HR
                    admin.save(update_fields=["role"])
                    stats["admins_demoted"] += 1

            # Set onboarding_status based on approved flag
            for employer in Employer.objects.all():
                if employer.approved and employer.onboarding_status == Employer.OnboardingStatus.DRAFT:
                    employer.onboarding_status = Employer.OnboardingStatus.APPROVED
                    employer.onboarding_completed_at = now
                    employer.save(update_fields=["onboarding_status", "onboarding_completed_at", "normalized_name"])
                    stats["onboarding_status_set"] += 1
                elif not employer.approved and employer.onboarding_status == Employer.OnboardingStatus.DRAFT:
                    employer.onboarding_status = Employer.OnboardingStatus.PENDING_EMAIL_VERIFICATION
                    employer.save(update_fields=["onboarding_status", "normalized_name"])
                    stats["onboarding_status_set"] += 1

            # Clear legacy hr_users M2M
            hr_group = Group.objects.filter(name=HR).first()
            if hr_group:
                stats["hr_access_removed"] = hr_group.user_set.count()
                hr_group.user_set.clear()

            Employer.hr_users.through.objects.all().delete()

        self.stdout.write(
            self.style.SUCCESS(
                f"Facility onboarding migration complete:\n"
                f"  - HRRegistrationRequest deleted: {stats['hr_requests_deleted']}\n"
                f"  - FacilityMembership created: {stats['memberships_created']}\n"
                f"  - Extra admins demoted: {stats['admins_demoted']}\n"
                f"  - Onboarding status set: {stats['onboarding_status_set']}\n"
                f"  - Old memberships cleared: {stats['memberships_cleared']}\n"
                f"  - Old invitations cleared: {stats['invitations_cleared']}\n"
                f"  - Legacy HR access removed: {stats['hr_access_removed']}"
            )
        )


def _hr_users():
    return get_user_model().objects.filter(groups__name=HR).distinct()


def _write_snapshot(backup_dir):
    root = Path(backup_dir) if backup_dir else Path(settings.BASE_DIR) / "backups"
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.UTC).strftime("%Y%m%d-%H%M%S")
    path = root / f"facility-onboarding-migration-{stamp}.json"

    hr_group = Group.objects.filter(name=HR).first()
    payload = {
        "created_at": timezone.now().isoformat(),
        "employers": list(Employer.objects.values()),
        "employer_hr_users": list(
            Employer.hr_users.through.objects.values("employer_id", "user_id")
        ),
        "facility_memberships": list(FacilityMembership.objects.values()),
        "facility_invitations": list(FacilityInvitation.objects.values()),
        "hr_registration_requests": list(HRRegistrationRequest.objects.values()),
        "employer_requests": list(EmployerRequest.objects.values()),
        "hr_group_user_ids": list(
            hr_group.user_set.values_list("pk", flat=True) if hr_group else []
        ),
    }
    try:
        from auditlog.models import LogEntry

        payload["audit_entries"] = list(LogEntry.objects.values())
    except Exception:  # pragma: no cover - auditlog is optional at runtime
        payload["audit_entries"] = []

    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return path