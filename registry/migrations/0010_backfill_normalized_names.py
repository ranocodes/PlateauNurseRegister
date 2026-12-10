import re

from django.db import migrations


def normalize(name):
    value = re.sub(r"[^a-z0-9]+", " ", (name or "").lower())
    return " ".join(value.split())


def forwards(apps, schema_editor):
    Employer = apps.get_model("registry", "Employer")
    HRRegistrationRequest = apps.get_model("registry", "HRRegistrationRequest")

    seen = {}
    for employer in Employer.objects.order_by("id").iterator():
        base = normalize(employer.name)
        key = (employer.lga, base)
        if key in seen:
            normalized = f"{base}-{employer.pk}"
        else:
            normalized = base
            seen[key] = employer.pk
        Employer.objects.filter(pk=employer.pk).update(normalized_name=normalized)

    for request in HRRegistrationRequest.objects.order_by("id").iterator():
        HRRegistrationRequest.objects.filter(pk=request.pk).update(
            normalized_name=normalize(request.hospital_name)
        )


def backwards(apps, schema_editor):
    Employer = apps.get_model("registry", "Employer")
    HRRegistrationRequest = apps.get_model("registry", "HRRegistrationRequest")
    Employer.objects.update(normalized_name="")
    HRRegistrationRequest.objects.update(normalized_name="")


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0009_employer_request_notifications"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
