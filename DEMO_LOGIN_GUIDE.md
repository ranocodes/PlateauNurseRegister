# Demo login guide

Use these accounts only on a local or isolated demo database. The current
hosted demo was intentionally reset to these demo records. Do not use this
password or these accounts for real nurse data.

## Prepare the local demo database

From the backend directory:

```bash
export DATABASE_URL=sqlite:////home/albasheer/Desktop/Silicon\ Plateau/db.sqlite3
export DJANGO_DEBUG=True

python manage.py migrate
python manage.py flush --noinput
python manage.py setup_groups
DEMO_PASSWORD='<demo-password>' python manage.py seed_demo_accounts
```

The seed command refuses to run on a non-SQLite database unless `--force` is
passed. It reads the password from `DEMO_PASSWORD` or `--password`, then writes
the account list to `.demo-credentials` in the backend directory. That file is
gitignored and must not be committed or shared.

## Accounts

| Role | Email | Portal |
|---|---|---|
| Super Admin | `demo.superadmin@example.com` | `/admin/login` |
| Supervisor | `demo.supervisor@example.com` | `/admin/login` |
| Facility Admin | `demo.facilityadmin@example.com` | `/hospital/login` |
| HR | `demo.hr@example.com` | `/hospital/login` |
| Nurse | `demo.nurse@example.com` | `/nurse/login` |

The current demo password is listed in `.demo-credentials` and is not stored in
tracked files.

## Hosted demo

URL: `https://plateaunurseregister.pxxlspace.cv`

The hosted demo database was reset and seeded with these same five accounts.
All five have been verified through the production login API. The password is
kept in `.demo-credentials`, not in this repository. Change or remove these
accounts before storing real registry data.

## Local URLs

Frontend: `http://127.0.0.1:5173`

Backend API: `http://127.0.0.1:8000/api/v1/`

Start both:

```bash
# Backend
export DATABASE_URL=sqlite:////home/albasheer/Desktop/Silicon\ Plateau/db.sqlite3
export DJANGO_DEBUG=True
python manage.py runserver 127.0.0.1:8000

# Frontend
pnpm dev --host 127.0.0.1 --port 5173
```

## What each demo role can test

- **Super Admin**: dashboard, nurse review, renewals, facilities, supervisors,
  audit log, backup.
- **Supervisor**: dashboard, nurse review, renewals, facilities.
- **Facility Admin**: facility profile, departments, members, invitations,
  nurses, employment verification, reports.
- **HR**: nurses, employment verification, licences, reports, facility view.
- **Nurse**: profile, licence renewal, activity, ID card.

The demo facility is **Demo Teaching Hospital** in Jos North, with General
Medicine and Maternity departments. The demo nurse is approved and linked to
that facility.

## Reset

Re-run `flush` and `seed_demo_accounts`. This deletes local demo data only when
`DATABASE_URL` points at the local SQLite file. Confirm the target first. Never
run `flush` against the hosted database without a fresh backup and explicit
authorization:

```bash
python manage.py shell -c "from django.conf import settings; print(settings.DATABASES['default']['NAME'])"
```
