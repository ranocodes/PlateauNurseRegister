import json
import threading
import uuid
import zipfile
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from .models import (
    Employer,
    FacilityDepartment,
    FacilityInvitation,
    FacilityMembership,
    Flag,
    HRRegistrationRequest,
    LicenceDocument,
    Nurse,
    Notification,
)

try:
    from auditlog.models import LogEntry
except Exception:  # pragma: no cover
    LogEntry = None


BACKUP_DIR = Path(settings.BASE_DIR) / "backups"
RETENTION_DAYS = 7
RETENTION_KEEP = 5


def _ensure_dir():
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    return BACKUP_DIR


def _job_path(backup_id):
    return _ensure_dir() / f"{backup_id}.json"


def _zip_path(backup_id):
    return _ensure_dir() / f"{backup_id}.zip"


def _write_job(data):
    data = {**data, "updated_at": timezone.now().isoformat()}
    path = _job_path(data["id"])
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)
    return data


def _read_job(backup_id):
    path = _job_path(backup_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _serialize_queryset(qs, fields):
    rows = []
    for obj in qs:
        row = {}
        for field in fields:
            value = getattr(obj, field)
            if hasattr(value, "isoformat"):
                value = value.isoformat()
            row[field] = value
        rows.append(row)
    return rows


def _add_storage_file(zf, field_file, arcname, manifest):
    if not field_file:
        return
    name = getattr(field_file, "name", "")
    if not name:
        return
    try:
        with field_file.open("rb") as fh:
            data = fh.read()
        zf.writestr(arcname, data)
        manifest.append({"path": arcname, "source": name, "size": len(data)})
    except Exception as exc:
        manifest.append({"path": arcname, "source": name, "error": str(exc)})


def _build_payload():
    from django.contrib.auth import get_user_model

    User = get_user_model()
    users = []
    for user in User.objects.all().prefetch_related("groups", "user_permissions"):
        users.append({
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "is_active": user.is_active,
            "is_staff": user.is_staff,
            "is_superuser": user.is_superuser,
            "last_login": user.last_login.isoformat() if user.last_login else None,
            "date_joined": user.date_joined.isoformat() if user.date_joined else None,
            "groups": list(user.groups.values_list("name", flat=True)),
        })

    payload = {
        "generated_at": timezone.now().isoformat(),
        "app": "plateau-nurse-register",
        "users": users,
        "employers": _serialize_queryset(
            Employer.objects.all().order_by("id"),
            [
                "id", "name", "normalized_name", "type", "lga", "contact_email",
                "approved", "onboarding_status", "primary_contact_name",
                "primary_phone", "address", "registration_number", "email_domain",
                "email_verified_at", "onboarding_completed_at", "reviewed_by_id",
                "reviewed_at", "rejection_reason", "terms_accepted_at", "created_at",
            ],
        ),
        "facility_memberships": _serialize_queryset(
            FacilityMembership.objects.all().order_by("id"),
            ["id", "facility_id", "user_id", "role", "status", "invited_by_id",
             "invited_at", "accepted_at"],
        ),
        "facility_departments": _serialize_queryset(
            FacilityDepartment.objects.all().order_by("id"),
            ["id", "facility_id", "name", "normalized_name", "kind", "is_active", "created_at"],
        ),
        "facility_invitations": _serialize_queryset(
            FacilityInvitation.objects.all().order_by("id"),
            ["id", "facility_id", "email", "role", "status", "token_hash",
             "created_by_id", "created_at", "expires_at", "accepted_at"],
        ),
        "employer_hr_assignments": [
            {"employer_id": employer_id, "user_id": user_id}
            for employer_id, user_id in Employer.hr_users.through.objects.all().values_list("employer_id", "user_id")
        ],
        "hr_registration_requests": _serialize_queryset(
            HRRegistrationRequest.objects.all().order_by("id"),
            ["id", "email", "hospital_name", "employer_type", "lga", "contact_email",
             "status", "reason", "reviewed_by_id", "reviewed_at", "created_at", "updated_at"],
        ),
        "nurses": [],
        "licence_documents": [],
        "flags": _serialize_queryset(
            Flag.objects.all().order_by("id"),
            ["id", "nurse_id", "reason", "raised_by_id", "raised_at",
             "resolved_by_id", "resolved_at", "resolution"],
        ),
        "notifications": _serialize_queryset(
            Notification.objects.all().order_by("id"),
            ["id", "nurse_id", "type", "licence_expiry", "sent_at", "status",
             "error", "read_at"],
        ),
    }

    for nurse in Nurse.objects.select_related("employer", "user").all().order_by("id"):
        payload["nurses"].append({
            "id": nurse.id,
            "nanm_id": nurse.nanm_id,
            "full_name": nurse.full_name,
            "phone": nurse.phone,
            "email": nurse.email,
            "nin_encrypted": nurse.nin_encrypted,
            "nin_last4": nurse.nin_last4,
            "nin_hash": nurse.nin_hash,
            "photo": nurse.photo.name if nurse.photo else "",
            "licence_number": nurse.licence_number,
            "licence_expiry": nurse.licence_expiry.isoformat() if nurse.licence_expiry else None,
            "specialty": nurse.specialty,
            "cadre": nurse.cadre,
            "employer_id": nurse.employer_id,
            "ward": nurse.ward,
            "record_status": nurse.record_status,
            "review_feedback": nurse.review_feedback,
            "general_comment": nurse.general_comment,
            "consent_at": nurse.consent_at.isoformat() if nurse.consent_at else None,
            "created_by_id": nurse.created_by_id,
            "user_id": nurse.user_id,
            "employer_confirmed_at": nurse.employer_confirmed_at.isoformat() if nurse.employer_confirmed_at else None,
            "employer_confirmed_by_id": nurse.employer_confirmed_by_id,
            "employer_rejected_at": nurse.employer_rejected_at.isoformat() if nurse.employer_rejected_at else None,
            "employer_rejected_by_id": nurse.employer_rejected_by_id,
            "employer_rejection_reason": nurse.employer_rejection_reason,
            "created_at": nurse.created_at.isoformat() if nurse.created_at else None,
            "updated_at": nurse.updated_at.isoformat() if nurse.updated_at else None,
        })

    for doc in LicenceDocument.objects.select_related("nurse").all().order_by("id"):
        payload["licence_documents"].append({
            "id": doc.id,
            "nurse_id": doc.nurse_id,
            "file": doc.file.name if doc.file else "",
            "document_type": doc.document_type,
            "uploaded_at": doc.uploaded_at.isoformat() if doc.uploaded_at else None,
            "decision": doc.decision,
            "read_at": doc.read_at.isoformat() if doc.read_at else None,
        })

    if LogEntry is not None:
        entries = []
        for entry in LogEntry.objects.select_related("actor", "content_type").all().order_by("id")[:5000]:
            entries.append({
                "id": entry.id,
                "object_pk": entry.object_pk,
                "object_repr": entry.object_repr,
                "action": entry.action,
                "changes": entry.changes,
                "additional_data": getattr(entry, "additional_data", None),
                "actor_id": entry.actor_id,
                "remote_addr": entry.remote_addr,
                "timestamp": entry.timestamp.isoformat() if entry.timestamp else None,
                "content_type": str(entry.content_type) if entry.content_type_id else None,
            })
        payload["audit_log"] = entries
    else:
        payload["audit_log"] = []

    return payload


def _cleanup_old_backups():
    _ensure_dir()
    jobs = []
    for path in BACKUP_DIR.glob("*.json"):
        try:
            jobs.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            continue
    jobs.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    keep_ids = {job["id"] for job in jobs[:RETENTION_KEEP] if job.get("id")}
    cutoff = timezone.now() - timedelta(days=RETENTION_DAYS)
    for job in jobs:
        job_id = job.get("id")
        created_at = job.get("created_at")
        too_old = False
        if created_at:
            try:
                from django.utils.dateparse import parse_datetime
                dt = parse_datetime(created_at)
                if dt and dt < cutoff:
                    too_old = True
            except Exception:
                pass
        if job_id and (too_old or job_id not in keep_ids):
            for p in (_job_path(job_id), _zip_path(job_id)):
                try:
                    if p.exists():
                        p.unlink()
                except Exception:
                    pass


def generate_backup(backup_id, actor_id=None):
    from django.db import close_old_connections

    close_old_connections()
    job = _read_job(backup_id)
    if not job:
        return
    job["status"] = "running"
    job["started_at"] = timezone.now().isoformat()
    job["error"] = ""
    _write_job(job)
    try:
        payload = _build_payload()
        manifest = []
        zip_path = _zip_path(backup_id)
        tmp_zip = zip_path.with_suffix(".zip.tmp")
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("backup.json", json.dumps(payload, indent=2, ensure_ascii=False))
            for nurse in Nurse.objects.all().order_by("id"):
                if nurse.photo:
                    arc = f"media/nurse_photos/{nurse.id}_{Path(nurse.photo.name).name}"
                    _add_storage_file(zf, nurse.photo, arc, manifest)
            for doc in LicenceDocument.objects.select_related("nurse").all().order_by("id"):
                if doc.file:
                    arc = f"media/licence_documents/{doc.nurse_id}_{doc.id}_{Path(doc.file.name).name}"
                    _add_storage_file(zf, doc.file, arc, manifest)
            manifest_lines = [
                "Plateau Nurse Register Backup",
                f"Backup ID: {backup_id}",
                f"Generated at: {payload['generated_at']}",
                f"Users: {len(payload['users'])}",
                f"Nurses: {len(payload['nurses'])}",
                f"Employers: {len(payload['employers'])}",
                f"Documents: {len(payload['licence_documents'])}",
                "",
                "Files:",
            ]
            for item in manifest:
                if item.get("error"):
                    manifest_lines.append(f"- {item['path']} ERROR: {item['error']}")
                else:
                    manifest_lines.append(f"- {item['path']} ({item.get('size', 0)} bytes)")
            zf.writestr("manifest.txt", "\n".join(manifest_lines) + "\n")
        tmp_zip.replace(zip_path)
        job["status"] = "completed"
        job["completed_at"] = timezone.now().isoformat()
        job["filename"] = zip_path.name
        job["size"] = zip_path.stat().st_size
        job["file_path"] = str(zip_path)
        job["manifest_count"] = len(manifest)
        _write_job(job)
        _cleanup_old_backups()
    except Exception as exc:
        job["status"] = "failed"
        job["error"] = str(exc)
        job["completed_at"] = timezone.now().isoformat()
        _write_job(job)
    finally:
        close_old_connections()


def create_backup_job(actor):
    backup_id = uuid.uuid4().hex
    job = {
        "id": backup_id,
        "status": "pending",
        "created_at": timezone.now().isoformat(),
        "created_by_id": getattr(actor, "id", None),
        "created_by": getattr(actor, "email", "") or getattr(actor, "username", ""),
        "filename": f"nurse-registry-backup-{backup_id[:8]}.zip",
        "size": 0,
        "error": "",
    }
    _write_job(job)
    thread = threading.Thread(target=generate_backup, args=(backup_id, getattr(actor, "id", None)), daemon=True)
    thread.start()
    return job


def get_backup_job(backup_id):
    return _read_job(backup_id)


def get_backup_zip_path(backup_id):
    job = _read_job(backup_id)
    if not job or job.get("status") != "completed":
        return None, job
    path = _zip_path(backup_id)
    if not path.exists():
        return None, job
    return path, job
