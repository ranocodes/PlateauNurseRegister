# CLAUDE.md

This file provides guidance to Claude Code when working in this repository.

## Project Overview

Plateau State Nurse Registry and Licence Verification Platform for the NANNM Plateau Chapter. The React/Vite frontend serves nurses, hospital HR, registry supervisors, and the public; Django provides the API, authentication, admin, and data services. Nurses can manage profiles and ID cards, HR confirms employment, registry staff review records, and the public verifies registration and licence status by NANNM ID or QR.

The PRD is the source of truth: `.agents/PRDs/PRD.md`. Work items are `PNR-01` through `PNR-30` in `.agents/stories/plateau-nurse-register-stories.md` and GitHub issues on `ranocodes/PlateauNurseRegister`.

---

## Tech Stack

| Technology | Purpose |
|---|---|
| Python 3.12+ | Runtime |
| Django | Auth, admin, ORM, migrations, forms, email, test runner |
| Django templates | Django admin action confirmation |
| Django REST Framework | `/api/v1/` API used by the React frontend |
| DRF TokenAuthentication | Frontend API auth; Django admin also uses sessions |
| React + Vite | Separate responsive portal frontend |
| SQLite / PostgreSQL | SQLite locally; PostgreSQL via `DATABASE_URL` when hosted |
| Supabase Storage | Optional private media storage configured through backend environment variables |
| django-auditlog | Audit trail; no custom audit table |
| django-ratelimit | Public verification throttling |
| qrcode + Pillow | In-process QR generation |
| cryptography (Fernet) | NIN encryption at rest |
| django-environ | Environment configuration |
| Django SMTP email backend | Expiry reminders through any SMTP provider |
| Redis | Optional shared cache via `CACHE_URL`; local runs use in-memory cache |

**Not used:** Docker, Celery, S3/`django-storages`, WeasyPrint/xhtml2pdf, Sentry, JWT packages.

**Dependency policy:** Django built-ins first. Add a maintained package only where Django has no built-in. Do not hand-roll audit, rate limiting, QR, encryption, or env parsing. Justify every new dependency.

---

## Commands

```bash
# Activate the existing environment
source .venv/bin/activate

# Development
python manage.py migrate
python manage.py runserver

# Tests
python manage.py test

# Reminders and local demo data
python manage.py send_expiry_reminders
python manage.py send_onboarding_reminders
python manage.py seed_demo_accounts

# Validation before committing
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test
```

Lint is optional and not configured yet. If `ruff` is added, run `ruff check .`.

---

## Architecture

```
config/                  # Django project settings and root URLs
registry/                # Core domain app
  models.py              # Nurse, LicenceDocument, Employer, Flag, Notification
  admin.py               # Django admin actions and HR scoping
  forms.py               # Registration and upload validation
  views.py               # Frontend redirects and protected media/document views
  services.py            # Approve, reject, flag, suspend, revoke, renew, status
  urls.py
  management/commands/   # setup_groups, send_expiry_reminders, send_onboarding_reminders, seed_demo_accounts
  tests.py
api/                     # DRF serializers, views, URLs, middleware, tests
templates/               # Django admin review confirmation
media/                   # Private uploads; never under the web root
manage.py
requirements.txt
.env.example
README.md
```

**Data flow:** React frontend → `/api/v1/` with DRF token auth → `services.py` for state transitions → ORM → SQLite/PostgreSQL. Django admin remains available at `/django-admin/`. Public verification and QR links use the same minimal public record fields. Email goes through Django's SMTP backend. Management commands run manually or by cron.

**Current state:** the backend and separate React portal are implemented. Use the README for local setup, API handoff documentation for endpoint contracts, and the PRD/stories for product history and scope.

---

## Code Patterns

### Django conventions
- Use Django built-ins: `User`, groups, permissions, sessions, admin, forms, ORM, migrations, email, test runner.
- Keep views thin. Put approve, reject, flag, suspend, revoke, renew, and status computation in `registry/services.py`.
- Wrap multi-step state changes in `transaction.atomic()`.
- Do not edit `record_status` directly in admin; expose admin actions only.
- Require a reason for every transition except `pending → approved`.
- Never store computed licence colour. Derive it from `licence_expiry` and `now()`.
- Use `TextChoices` for statuses and document types.

### Naming
- Python: `snake_case`; classes: `PascalCase`; constants: `UPPER_SNAKE_CASE`.
- Templates: `snake_case.html`; URL names: `snake_case`.
- NANNM ID format: `PLT-NUR-` plus a zero-padded sequence, e.g. `PLT-NUR-000417`. Immutable after issue.
- QR encodes `PUBLIC_BASE_URL/verify/<nanm_id>`. Generate on request; never store QR files.

### Permissions
- Groups: `Supervisor`, `Super Admin`, `HR`.
- HR scoping comes from `Employer.hr_users`; filter querysets, never trust a URL.
- Supervisors and Super Admins review records and perform privileged status transitions.
- Super Admin alone exports CSV and sees the full audit log.

### Security
- Encrypt NIN with Fernet before saving; store `nin_encrypted` and `nin_last4` only. Never store plaintext.
- Reveal NIN only to Supervisor or Super Admin; audit every reveal.
- Never expose NIN, licence number, phone, email, ward, or address publicly or to HR.
- Serve media only through permission-checked Django views. No public media URLs, no path traversal.
- Validate upload content type, extension, size, and image/PDF parsing server-side.
- Rate-limit public verification; keep the honeypot; no public list or search-by-name endpoint.
- Use `DEBUG=False` outside local runs. Secrets live in `.env`, never in the repo.
- Never create shared/default passwords or seed placeholder personal records.

### Frontend
- The separate React/Vite app owns user-facing screens; avoid adding duplicate server-rendered portal pages.
- Keep forms usable on narrow screens and show API validation errors to users.
- Keep role-based access enforced by the API, not only hidden frontend controls.

### API
- Version under `/api/v1/`.
- DRF `TokenAuthentication`.
- Reuse `services.py`; do not duplicate business logic in API views.
- Public verification returns only the approved public fields.
- Nurse profile corrections, employment decisions, notifications, documents, audit events, and exports have explicit API contracts; keep `BACKEND_API_HANDOFF.md` aligned with changes.

### Status rules
- Stored: `pending`, `corrections_requested`, `approved`, `rejected`, `flagged`, `suspended`, `revoked`.
- Computed colour: green > 180 days, yellow ≤ 180 days, red expired, grey pending, black flagged/suspended/revoked.
- Valid transitions: `pending → approved|rejected|flagged|corrections_requested`; `corrections_requested → pending`; `approved → suspended|revoked`; `suspended → approved|revoked`; `flagged → approved|rejected|revoked`; `rejected → pending` on resubmission; `revoked` is terminal.

---

## Testing

- **Run:** `python manage.py test`
- **Location:** `registry/tests.py`, `api/tests.py`
- **Approach:** Django `TestCase`; cover registration, approval, public verification, HR scoping, renewal, reminders, audit, and CSV export.
- **Smoke path:** register → approve → print card → scan QR → verify → HR view → renewal → reminder → export.
- Tests must not depend on network access, real SMTP, or real PII.

---

## Validation

Run before committing:

```bash
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test
```

Also confirm:
- No secrets, real NINs, or real nurse data are staged.
- `db.sqlite3` and `media/` are not committed.
- Privileged actions still write audit entries.
- The main portal flows still work end to end.

---

## Key Files

| File | Purpose |
|---|---|
| `config/settings.py` | Settings, env parsing, database, email, media, cache |
| `config/urls.py` | Root URL configuration |
| `manage.py` | Django entry point |
| `api/urls.py` | Versioned API routes |
| `BACKEND_API_HANDOFF.md` | Frontend API contracts |
| `.agents/PRDs/PRD.md` | Product requirements and data model |
| `.agents/stories/plateau-nurse-register-stories.md` | 30 implementation stories, dependencies, cut order |
| `.claude/commands/` | Project workflow commands |
| `.env.example` | Backend environment variable template |
| `requirements.txt` | Backend dependencies |

---

## On-Demand Context

| Topic | File |
|---|---|
| Product scope, security, API, phases | `.agents/PRDs/PRD.md` |
| Story acceptance criteria and dependencies | `.agents/stories/plateau-nurse-register-stories.md` |
| Original interview notes | `.agents/PlateauNurseRegister.md` |
| GitHub epic and issues | `https://github.com/ranocodes/PlateauNurseRegister/issues` |

---

## Notes

- Keep account creation and review flows simple, auditable, and production-safe.
- Use only the infrastructure configured for the current environment.
- Keep `media/`, local databases, secrets, and generated build output out of source control.
- Do not commit unless explicitly asked.
