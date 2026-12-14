from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from registry.models import Employer
from registry.services import send_facility_onboarding_reminder


class Command(BaseCommand):
    help = "Remind facilities with incomplete onboarding every five days."

    def handle(self, *args, **options):
        now = timezone.now()
        cutoff = now - timedelta(days=5)
        facilities = (
            Employer.objects.filter(approved=False)
            .prefetch_related("memberships__user")
            .order_by("created_at")
        )

        sent = 0
        skipped = 0
        for facility in facilities:
            last = facility.onboarding_reminder_sent_at
            if last is None and facility.created_at > cutoff:
                skipped += 1
                continue
            if last is not None and last > cutoff:
                skipped += 1
                continue
            if send_facility_onboarding_reminder(facility, now=now):
                sent += 1
            else:
                skipped += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Onboarding reminders processed: sent={sent}, skipped={skipped}."
            )
        )
