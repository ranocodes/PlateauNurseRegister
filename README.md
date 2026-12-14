# Plateau Nurse Register

The Django API and React portal for the Plateau State nurse registry and licence
verification platform.

## Backend setup

```bash
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Set the generated key as `NIN_ENCRYPTION_KEY` in `.env`, then initialize the
schema and account roles:

```bash
python manage.py migrate
python manage.py setup_groups
python manage.py runserver
```

## Frontend setup

```bash
cd ../plateau-nurse-registry
npm install
npm run dev
```

The portal opens at `http://localhost:5173/`; the API runs at
`http://127.0.0.1:8000/`. Django administration is at `/django-admin/`.

## Account creation

Follow [USER_ACCOUNT_GUIDE.md](./USER_ACCOUNT_GUIDE.md) to create the initial
super administrator and provision supervisor, facility team, and nurse accounts.

For local evaluation, seed one account per role plus a demo facility:

```bash
export DATABASE_URL=sqlite:////home/albasheer/Desktop/Silicon\ Plateau/db.sqlite3
export DJANGO_DEBUG=True
python manage.py migrate
python manage.py flush --noinput
python manage.py setup_groups
python manage.py seed_demo_accounts
```

The gitignored `.demo-credentials` file lists the accounts and current demo
password. See [DEMO_LOGIN_GUIDE.md](./DEMO_LOGIN_GUIDE.md). The current hosted
demo has also been reset to these accounts; never place real nurse data on it
while demo credentials remain active.

## Email

Password recovery and expiry notices use Django's configured email backend. For
Gmail, set `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` (a Google App Password), and
`DEFAULT_FROM_EMAIL` in `.env`. Set `FRONTEND_BASE_URL` to the public React app
URL. For another provider, configure the corresponding SMTP host and TLS
settings.

Schedule `python manage.py send_expiry_reminders` and
`python manage.py send_onboarding_reminders` daily from cron. Onboarding
reminders self-limit to one message per facility every five days.

## Validation

```bash
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test
```

## Production routing

Build the React app with `npm run build` and serve its `dist` directory.
`deploy/nginx.conf.example` shows same-origin routing for React deep links,
`/api/v1/`, and `/django-admin/`. Do not expose `/media/` directly: nurse photos
are served through the public verification API, and licence documents require
authenticated access.

Production requires a unique `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=False`, secure
hosts/origins and cookies, HTTPS, and a positive `SECURE_HSTS_SECONDS`. Use a
shared Redis `CACHE_URL` across workers and set
`RATELIMIT_IP_META_KEY=HTTP_X_REAL_IP` only behind a trusted reverse proxy.
