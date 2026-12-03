from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand

from registry.permissions import ALL_GROUPS, HR, SUPER_ADMIN, SUPERVISOR


class Command(BaseCommand):
    help = "Create registry groups and assign their permissions."

    def handle(self, *args, **options):
        registry_permissions = Permission.objects.filter(content_type__app_label="registry")
        auditlog_permissions = Permission.objects.filter(content_type__app_label="auditlog")

        supervisor_codenames = {
            "view_nurse",
            "add_nurse",
            "change_nurse",
            "view_licencedocument",
            "add_licencedocument",
            "change_licencedocument",
            "view_employer",
            "view_flag",
            "add_flag",
            "change_flag",
            "delete_flag",
            "view_notification",
        }
        hr_codenames = {"view_nurse", "view_employer"}

        assignments = {
            SUPERVISOR: registry_permissions.filter(codename__in=supervisor_codenames),
            SUPER_ADMIN: registry_permissions | auditlog_permissions,
            HR: registry_permissions.filter(codename__in=hr_codenames),
        }

        Group.objects.filter(name="Officer").delete()

        for group_name in ALL_GROUPS:
            group, _ = Group.objects.get_or_create(name=group_name)
            group.permissions.set(assignments[group_name])
            self.stdout.write(self.style.SUCCESS(f"{group_name}: permissions updated"))

        self.stdout.write(self.style.SUCCESS("Registry groups are ready."))
