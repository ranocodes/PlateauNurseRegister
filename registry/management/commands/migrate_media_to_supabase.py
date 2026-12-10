from pathlib import Path

from django.conf import settings
from django.core.files import File
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError

from registry.models import LicenceDocument, Nurse


class Command(BaseCommand):
    help = "Copy locally stored nurse photos and licence scans into Supabase Storage."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List files that would be uploaded without changing storage.",
        )

    def handle(self, *args, **options):
        if not settings.SUPABASE_STORAGE_BUCKET:
            raise CommandError("SUPABASE_STORAGE_BUCKET is not configured.")

        names = set()
        for model, field in ((Nurse, "photo"), (LicenceDocument, "file")):
            for name in model.objects.exclude(**{field: ""}).values_list(
                field, flat=True
            ):
                if name:
                    names.add(name)

        media_root = Path(settings.MEDIA_ROOT)
        uploaded = 0
        skipped = 0
        missing = 0

        for name in sorted(names):
            local_path = media_root / name
            if not local_path.is_file():
                missing += 1
                self.stderr.write(f"missing local file: {name}")
                continue

            if default_storage.exists(name):
                skipped += 1
                continue

            if options["dry_run"]:
                self.stdout.write(f"would upload: {name}")
                continue

            with local_path.open("rb") as handle:
                saved_name = default_storage.save(name, File(handle))
            if saved_name != name:
                self.stderr.write(
                    f"uploaded as {saved_name}; database still references {name}"
                )
            uploaded += 1
            self.stdout.write(f"uploaded: {name}")

        action = "ready" if options["dry_run"] else "uploaded"
        self.stdout.write(
            self.style.SUCCESS(
                f"{action}: {uploaded}, already present: {skipped}, missing: {missing}"
            )
        )
