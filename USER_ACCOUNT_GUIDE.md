# User account guide

The registry has four account types: Super Admin, Supervisor, Hospital HR, and
Nurse. Public verification does not require an account.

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

## Hospital HR

Use either flow:

**Administrator-created account**

1. Sign in as a Super Admin and open **Admin → HR users** (`/admin/hr-users`).
2. Choose **Add HR account** and enter the HR user's name, work email,
   temporary password (at least 12 characters), and employer details.
3. The portal creates and approves the employer, links the HR account, and
   assigns the HR role. Send the temporary password securely and ask the user
   to change it after signing in.

**HR registration request**

1. The HR user submits `/hospital/register` with work email, employer details,
   and a private password they choose.
2. A Supervisor or Super Admin reviews the request under
   **Admin → HR users → Registration review**.
3. Approval creates or links the employer and activates the HR account.

Hospital HR users sign in at `/hospital/login`.

## Nurse

1. The nurse opens `/nurse/register` and submits email, password, personal and
   licence details, identity documents, and employer information.
2. If the employer is not listed, the nurse can enter its name for review, or a
   Super Admin can add the employer first under **Admin → Hospitals**
   (`/admin/hospitals`).
3. Registration creates the nurse's sign-in account and a pending nurse record.
   A Supervisor or Super Admin reviews the record before approval.

Nurses sign in at `/nurse/login`. A nurse account is linked to its nurse
record; do not create a separate staff-group account for a nurse.

## Access and credential handling

- Use the portal account-management screens for HR and Supervisor accounts so
  roles, employer links, and audit events are set correctly.
- Do not create shared accounts or reuse temporary passwords.
- Never send passwords in email or store them in this guide. Use a secure
  channel for temporary credentials and have each user change their password.
- Public verifiers do not need accounts. Never create a generic public login.
