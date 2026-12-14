import os
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from registry.models import Employer, FacilityDepartment, FacilityMembership, Nurse
from registry.permissions import HR, SUPER_ADMIN, SUPERVISOR
from registry.services import transition_nurse


DEMO_ACCOUNTS = {
    "superadmin": {
        "email": "demo.superadmin@example.com",
        "first_name": "Demo",
        "last_name": "Super Admin",
        "group": SUPER_ADMIN,
        "is_staff": True,
        "is_superuser": True,
    },
    "supervisor": {
        "email": "demo.supervisor@example.com",
        "first_name": "Demo",
        "last_name": "Supervisor",
        "group": SUPERVISOR,
        "is_staff": True,
        "is_superuser": False,
    },
    "facility_admin": {
        "email": "demo.facilityadmin@example.com",
        "first_name": "Demo",
        "last_name": "Facility Admin",
        "group": HR,
        "is_staff": False,
        "is_superuser": False,
        "membership_role": FacilityMembership.Role.FACILITY_ADMIN,
    },
    "hr": {
        "email": "demo.hr@example.com",
        "first_name": "Demo",
        "last_name": "HR Officer",
        "group": HR,
        "is_staff": False,
        "is_superuser": False,
        "membership_role": FacilityMembership.Role.HR,
    },
    "nurse": {
        "email": "demo.nurse@example.com",
        "first_name": "Demo",
        "last_name": "Nurse",
        "group": None,
        "is_staff": False,
        "is_superuser": False,
    },
}


class Command(BaseCommand):
    help = "Create demo accounts and a demo facility for an isolated demo database."

    def add_arguments(self, parser):
        parser.add_argument(
            "--force",
            action="store_true",
            help="Allow seeding when the database is not SQLite.",
        )
        parser.add_argument(
            "--password",
            default=os.environ.get("DEMO_PASSWORD", ""),
            help="Password for every demo account. Defaults to DEMO_PASSWORD.",
        )

    def handle(self, *args, **options):
        if connection.vendor != "sqlite" and not options["force"]:
            raise CommandError(
                "Refusing to seed demo accounts into a non-SQLite database. "
                "Use an isolated demo database, or pass --force only if you are certain."
            )

        demo_password = options["password"]
        if not demo_password:
            raise CommandError(
                "Set DEMO_PASSWORD or pass --password before seeding demo accounts."
            )

        credentials_path = Path(settings.BASE_DIR) / ".demo-credentials"
        now = timezone.now()

        with transaction.atomic():
            users = {}
            for key, config in DEMO_ACCOUNTS.items():
                user, _ = get_user_model().objects.get_or_create(
                    username=config["email"],
                    defaults={"email": config["email"]},
                )
                user.email = config["email"]
                user.first_name = config["first_name"]
                user.last_name = config["last_name"]
                user.is_active = True
                user.is_staff = config["is_staff"]
                user.is_superuser = config["is_superuser"]
                user.set_password(demo_password)
                user.save()

                user.groups.clear()
                if config["group"]:
                    group, _ = Group.objects.get_or_create(name=config["group"])
                    user.groups.add(group)
                users[key] = (user, demo_password)

            facility, _ = Employer.objects.get_or_create(
                lga="Jos North",
                normalized_name="demo teaching hospital",
                defaults={"name": "Demo Teaching Hospital"},
            )
            facility.name = "Demo Teaching Hospital"
            facility.type = Employer.Type.HOSPITAL
            facility.lga = "Jos North"
            facility.contact_email = "demo.facility@example.com"
            facility.primary_contact_name = "Demo Facility Admin"
            facility.primary_phone = "08000000000"
            facility.address = "1 Demo Road, Jos"
            facility.registration_number = "DEMO-FAC-001"
            facility.approved = True
            facility.onboarding_status = Employer.OnboardingStatus.APPROVED
            facility.email_verified_at = now
            facility.onboarding_completed_at = now
            facility.terms_accepted_at = now
            facility.reviewed_by = users["superadmin"][0]
            facility.reviewed_at = now
            facility.save()

            for key in ("facility_admin", "hr"):
                config = DEMO_ACCOUNTS[key]
                membership, _ = FacilityMembership.objects.get_or_create(
                    user=users[key][0],
                    defaults={"facility": facility},
                )
                membership.facility = facility
                membership.role = config["membership_role"]
                membership.status = FacilityMembership.Status.ACTIVE
                membership.accepted_at = now
                membership.save()
                facility.hr_users.add(users[key][0])

            FacilityDepartment.objects.get_or_create(
                facility=facility,
                normalized_name="general medicine",
                defaults={"name": "General Medicine", "kind": FacilityDepartment.Kind.DEPARTMENT},
            )
            FacilityDepartment.objects.get_or_create(
                facility=facility,
                normalized_name="maternity",
                defaults={"name": "Maternity", "kind": FacilityDepartment.Kind.WARD},
            )

            nurse_user = users["nurse"][0]
            nurse, _ = Nurse.objects.get_or_create(
                user=nurse_user,
                defaults={
                    "full_name": "Demo Nurse",
                    "phone": "08000000001",
                    "email": "demo.nurse@example.com",
                    "licence_number": "DEMO-LIC-001",
                    "licence_expiry": timezone.localdate() + timedelta(days=730),
                    "employer": facility,
                    "ward": "General Medicine",
                },
            )
            nurse.full_name = "Demo Nurse"
            nurse.phone = "08000000001"
            nurse.email = "demo.nurse@example.com"
            nurse.licence_number = "DEMO-LIC-001"
            nurse.licence_expiry = timezone.localdate() + timedelta(days=730)
            nurse.employer = facility
            nurse.ward = "General Medicine"
            nurse.practice_status = Nurse.PracticeStatus.EMPLOYED
            nurse.consent_at = now
            nurse.employer_confirmed_at = now
            nurse.employer_confirmed_by = users["hr"][0]
            nurse.created_by = users["superadmin"][0]
            nurse.save()
            if nurse.record_status != Nurse.RecordStatus.APPROVED:
                nurse = transition_nurse(users["superadmin"][0], nurse, "approved")

        lines = [
            "# Local demo credentials. Never commit this file.",
            f"# Generated: {now.isoformat()}",
            "",
        ]
        labels = {
            "superadmin": "Super Admin",
            "supervisor": "Supervisor",
            "facility_admin": "Facility Admin",
            "hr": "HR",
            "nurse": "Nurse",
        }
        for key, (user, password) in users.items():
            lines.append(f"{labels[key]}\t{user.email}\t{password}")
        credentials_path.write_text("\n".join(lines) + "\n")
        credentials_path.chmod(0o600)

        self.stdout.write(
            self.style.SUCCESS(
                f"Demo data ready. Credentials: {credentials_path}"
            )
        )
