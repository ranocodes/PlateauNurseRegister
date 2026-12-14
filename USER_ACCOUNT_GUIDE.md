# User account guide

The registry has five account types: Super Admin, Supervisor, Facility Admin,
HR, and Nurse. Public verification does not require an account.

## Initial setup

Run these commands from the backend repository with `DATABASE_URL` pointing at
the target database:

```bash
python manage.py migrate
python manage.py setup_groups
python manage.py createsuperuser
```

`createsuperuser` prompts for the initial Super Admin's username, email, and
password. Use a unique work email and a strong password.

Open the portal at `/admin/login` (local: `http://localhost:5173/admin/login`).
A Django superuser receives the Super Admin role. `setup_groups` creates the
`Supervisor`, `Super Admin`, and `HR` groups and their permissions; it is safe
to rerun.

## Super Admin

Create each Super Admin with `createsuperuser`. There is no portal screen for
promoting another account to Super Admin. Do not share superuser credentials;
create a separate account for each administrator.

## Supervisor

1. Sign in as a Super Admin at `/admin/login`.
2. Open **Admin → Supervisors** (`/admin/supervisors`).
3. Choose **Add supervisor**, enter the person's name and work email, and set a
   unique temporary password of at least 12 characters.
4. Share the temporary password through a secure channel and ask the user to
   change it after signing in.

The portal creates the account with the Supervisor role and reviewer
permissions. Supervisors sign in at `/admin/login`.

## Hospital HR and Facility Admin

Facilities self-register and manage their own team:

1. The facility's first user opens `/facility/register`, completes the
   onboarding wizard, verifies the facility email, and chooses a password.
2. A Supervisor or Super Admin reviews the facility under
   **Admin → Facilities** (`/admin/facilities`).
3. Once approved, the first user becomes the Facility Admin and signs in at
   `/hospital/login`.
4. The Facility Admin adds HR colleagues from **Facility → Members**
   (`/hr/facility`) or invites them by email. Invited users choose their own
   password through the invitation link.

Facility Admins and HR users both sign in at `/hospital/login`. Facility Admins
can edit the facility profile, departments, and members; HR users can review
nurses and confirm employment.

## Nurse

1. The nurse opens `/nurse/register` and submits email, password, personal and
   licence details, identity documents, and employer information.
2. If the facility is not listed, the nurse can request it during
   registration. A Supervisor or Super Admin approves facilities under
   **Admin → Facilities** (`/admin/facilities`).
3. Registration creates the nurse's sign-in account and a pending nurse record.
   A Supervisor or Super Admin reviews the record before approval.

Nurses sign in at `/nurse/login`. A nurse account is linked to its nurse
record; do not create a separate staff-group account for a nurse.

## Access and credential handling

- Use the portal account-management screens for Supervisor and facility team
  accounts so roles, facility links, and audit events are set correctly.
- For local evaluation, run `python manage.py seed_demo_accounts` against a
  local SQLite database and see `DEMO_LOGIN_GUIDE.md`.
- Do not create shared accounts or reuse temporary passwords.
- Never send passwords in email or store them in this guide. Use a secure
  channel for temporary credentials and have each user change their password.
- Public verifiers do not need accounts. Never create a generic public login.
