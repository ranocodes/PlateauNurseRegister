> Historical design notes. Current scope and behavior live in the PRD, the
> user account guide, and the API handoff. Facility onboarding replaced the old
> HR registration and hospital-admin flows described below.

# Feature Proposals

Status: **implemented** (backend + portal).  
Scope: employer linking during nurse registration, HR onboarding, role creation, notifications, and the public verification experience.

The sections below retain the original verified behaviour and proposed design. Decisions in section 10 are resolved; implementation status lives in the code, tests, and `BACKEND_API_HANDOFF.md`.

---

## 1. Executive summary

| Area | Current behaviour | Proposed direction | Risk if unchanged |
|---|---|---|---|
| Nurse employer field | Free-text name silently reuses an existing `Employer` via `get_or_create`; nurse is immediately visible to that employer's HR users | Select from approved employers only; unlisted employers become a reviewable request; never silently link | Nurses attach themselves to hospitals they do not work for; HR sees records they should not see |
| HR onboarding | Public application creates `HRRegistrationRequest`; approval creates/attaches an `Employer`, creates a Django user, adds the `HR` group | Keep the queue, but normalize employer matching, separate "employer exists" from "employer is approved", and notify both outcomes | Duplicate employers, HR users attached to unapproved records, no applicant feedback |
| Data/API changes | Models and serializers are mostly nurse-centric; employer and HR events are not first-class | Add an employer-request model and explicit API fields/endpoints; keep `services.py` authoritative | Logic leaks into views/frontend; harder to audit |
| Staff roles | Supervisors created by Super Admin only; HR users created via HR application approval; no Super Admin creation endpoint | Unified staff-account creation for Supervisor / HR / Super Admin with temp-password handling and audit | Manual shell work, inconsistent password rules, weak audit trail |
| Emails/notifications | Expiry reminders and nurse rejection emails exist; HR approve/reject and account events do not notify | Transactional email helper + templates; persist delivery outcomes; extend `Notification` only where the nurse relation fits | Silent approvals/rejections, support burden, no delivery trail |
| Public verify | Lookup by NANNM ID returns public fields; client maps status; handles 404/429/network | Tighten public field set, clarify "pending/not public" states, add safe sharing/copy affordances | Ambiguous results and accidental exposure of internal status language |

---

## 2. Area 1 — Nurse "hospital" field and silent employer/HR assignment

### 2.1 Current behaviour (verified)

- The registration wizard's Workplace step collects `employer` (a select) and `custom_employer_name` (free text) — `src/pages/NurseRegister.jsx` step 3, fields `["employer", "custom_employer_name", "ward"]`.
- The select resets `employer` to `""` when `custom` is chosen (`NurseRegister.jsx` `setField`, ~line 280) and submits `employer: ""` for the custom path.
- Backend `NurseRegistrationForm`:
  - Employer queryset is **all** employers, not just approved: `registry/forms.py:116`.
  - Validation rejects an explicitly selected unapproved employer (`registry/forms.py:162-163`), but allows a custom name.
  - `save()` does `Employer.objects.get_or_create(name=custom_employer_name, defaults={"type": HOSPITAL, "lga": ""})` — `registry/forms.py:200-204`.
- `Employer.approved` defaults to `False` (`registry/models.py:19`), but `get_or_create` does **not** filter on approval and does **not** normalize the name. If the typed name exactly matches an existing employer, the nurse is linked to that employer.
- HR nurse visibility is employer-membership based: `nurses_for_user` returns `Nurse.objects.filter(employer__hr_users=user)` (`registry/permissions.py:59-66`); `hr_nurses` uses that scope (`api/views.py:493`).
- Consequence: typing an existing hospital's name links the nurse to that employer, so its HR users see the nurse immediately. A brand-new name instead creates an unapproved employer with an empty LGA.

### 2.2 Problems

1. **Silent association**: no confirmation that the nurse works at that hospital.
2. **No duplicate control**: casing/spacing/punctuation variants create separate employers (`get_or_create(name=...)` is exact-match).
3. **Partial records**: custom employers get `lga=""` and type forced to `hospital`.
4. **Inconsistent approval semantics**: a nurse can be linked to an unapproved employer; an explicitly selected unapproved employer is rejected.
5. **Frontend/backend contract mismatch**: the public options endpoint returns approved employers only (`api/views.py:735`), while the registration form accepts all employers.

### 2.3 Proposed behaviour

**Principle: a nurse may only be linked to an employer by explicit selection of an approved employer, or by an unlisted-employer request that does not expose the nurse to any HR user until approved.**

1. **Approved selection only**
   - Registration form queryset: `Employer.objects.filter(approved=True)`.
   - Custom path removed from the direct-link flow; replace with "My employer is not listed".
   - Frontend select shows approved employers (name + LGA + type) and a separate "not listed" action.

2. **Unlisted employer request**
   - New model `EmployerRequest` (or reuse an expanded `HRRegistrationRequest` — see open questions):
     - `nurse` FK (nullable until linked), `requested_name`, `normalized_name`, `type`, `lga`, `contact_email`, `status` (`pending|approved|rejected|merged`), `reason`, `reviewed_by`, `reviewed_at`, `created_at`.
   - On submit, create the request in the same transaction as the nurse.
   - Nurse still needs an `Employer` FK. Options:
     - (a) make `Nurse.employer` nullable and store `employer_name_raw`; or
     - (b) create a clearly marked unapproved `Employer` ("Pending review") and attach the nurse to it.
   - Recommended: (b) for minimal schema churn, but with a `pending_review` flag or `Employer.approved=False` and **no HR users**, plus an `EmployerRequest` row that staff resolve. On approval, staff either approve that employer or merge it into an existing one and repoint the nurse.
   - HR visibility must explicitly exclude nurses on unapproved employers (today it would already exclude them unless HR was manually attached).

3. **Duplicate guard**
   - Add `Employer.normalized_name` (lowercase, collapse whitespace, strip punctuation) with an index; not necessarily unique because branches/LGAs may legitimately repeat, but used for a "Did you mean…?" check.
   - On unlisted request, if a normalized match exists, block submission and show the existing employer(s) for selection.
   - Staff merge action repoints nurses and HR users, then marks the duplicate `merged`.

4. **Employer choice confirmation**
   - In the wizard review step, show the selected employer name/LGA and a confirmation checkbox ("I confirm I work at this employer").
   - Submitted value is the employer **ID**, not a free-text name.

5. **Backend enforcement**
   - `NurseRegistrationForm.clean()`: reject unapproved/nonexistent employer IDs; reject `custom_employer_name` unless an `EmployerRequest` payload is supplied.
   - `save()`: never `get_or_create` by name. Attach by ID, or attach the pending employer created alongside the request.
   - Keep `services.py` as the only place that changes approval/merge state.

### 2.4 Model / serializer / view changes

- `registry/models.py`
  - `Employer.normalized_name` (indexed), optional `pending_review` or rely on `approved=False`.
  - `EmployerRequest` as above.
  - Optional: `Nurse.employer_name_raw` if going with nullable-FK option.
- `api/serializers.py`
  - `NurseProfileSerializer`: add `employer_status` (`approved|pending`) and `employer_request_status`.
  - New `EmployerRequestSerializer` for staff review.
- `api/views.py`
  - `employer_options`: keep approved-only; add `include_pending=false` is **not** needed publicly.
  - `register_nurse`: pass structured employer payload; create request atomically.
  - New staff endpoints: list/review employer requests (approve / reject / merge).
- Frontend
  - `NurseRegister.jsx`: approved select + "not listed" sub-form (name, type, LGA, contact email) + confirmation checkbox.
  - `AdminHospitals.jsx`: pending requests tab, merge action, normalized duplicate hints.
  - `HRNurseDirectory.jsx` / HR dashboard: no change needed if scoping remains employer-membership based, but verify pending employers are excluded.

### 2.5 Open questions

1. When a nurse picks "not listed", should they be **blocked** from submitting until staff approve the employer, or allowed to submit with a pending employer and no HR visibility?
2. Should `Nurse.employer` become nullable, or is a placeholder unapproved `Employer` acceptable?
3. Can an employer have multiple branches/LGAs under one name? If yes, `normalized_name` cannot be globally unique and the duplicate guard must be suggestion-only.
4. Who resolves employer requests — Supervisor, Super Admin, or both?
5. Should HR users be able to request/claim their employer record, or is that staff-only?
6. What happens to existing nurses already linked via the old `get_or_create` path — one-time audit/merge, or leave as-is?

---

## 3. Area 2 — HR registration flow

### 3.1 Current behaviour (verified)

- Public form `src/pages/HRRegistration.jsx` collects `email`, `hospital_name`, `employer_type` (default `"hospital"`), `lga`, `contact_email`, `password`, `password_confirm`.
- It posts the payload minus `password_confirm` to `registerHR`, which calls `register_hr` (`api/views.py:725`) using `HRRegistrationForm` (`registry/forms.py:215`). Response `{id, status}` 201; UI shows a pending-review card.
- Staff queue: `hr_review_queue` (`api/views.py:741`) lists pending `HRRegistrationRequest`s; `review_hr_registration` (`api/views.py:752`) approves/rejects.
- Approval currently:
  - `Employer.objects.get_or_create(name=application.hospital_name, defaults={type, lga, contact_email, approved: True})` — `api/views.py:763-767`.
  - Creates or reuses a `User`, copies the stored password hash, sets `is_staff=True`, adds the `HR` group, and attaches the user to `employer.hr_users` — `api/views.py:768-783`.
  - Marks the request approved; rejection stores a free-text reason — `api/views.py:785-790`.
- No applicant email is sent on approve or reject. The applicant's password is hashed at rest by `HRRegistrationRequest.save()`, and that stored hash is copied onto the `User` at approval (no forced reset or expiry).

### 3.2 Problems

1. **Duplicate employers**: `get_or_create(name=...)` is case/spacing sensitive, same normalization gap as Area 1.
2. **Approval state mismatch**: if a matching employer already exists but is unapproved, `get_or_create` returns it and the `defaults` (including `approved=True`) are **not applied**; HR is attached to an unapproved employer.
3. **No notifications**: applicants cannot tell whether they were approved or rejected without retrying login.
4. **Password handling**: the request keeps a reusable, never-expiring credential hash that is copied straight to the `User` at approval; there is no forced reset or expiry.
5. **No employer confirmation**: approval silently attaches HR to an employer based on typed name.
6. **Limited review data**: the queue exposes only basic fields; no duplicate hints or "existing employer" context.

### 3.3 Proposed behaviour

1. **Normalize and match explicitly**
   - On submit, compute `normalized_name`; if a match exists, return a structured conflict: existing employer(s), approval status, LGA.
   - Applicant chooses an existing employer (sends `employer_id`) or continues with a new-employer request.
   - Store `employer_id` (nullable) on `HRRegistrationRequest` plus `requested_employer_name`/`normalized_name`.

2. **Separate account approval from employer approval**
   - Approving HR should require an **approved** employer. If the employer is new/unapproved, the reviewer either approves it first or merges it.
   - `review_hr_registration` must not rely on `get_or_create` defaults for approval state; use explicit branches:
     - existing approved employer → attach;
     - existing unapproved employer → approve or reject as a distinct decision;
     - new employer → create with explicit `approved=True` only after reviewer confirmation.
   - Use `Employer.hr_users.add(user)` only after employer approval.

3. **Account creation**
   - Prefer creating the user at application time with `is_active=False`, or keep pending-request storage but **do not store a reusable password**; instead issue a one-time set-password token on approval.
   - Minimum password length should match staff creation (currently HR form vs `admin_supervisors` differ; see Area 4).
   - Set `is_staff=True` only for users who need Django admin; HR portal access is group-based. Decide whether HR should be `is_staff` at all.

4. **Notifications**
   - On submit: acknowledgement email ("application received").
   - On approve: welcome email with login link and password-set token.
   - On reject: reason email.
   - On employer merge/approval: notify affected HR users.

5. **Review UI**
   - `HRRegistrationReview.jsx`: show normalized name, duplicate candidates, existing employer status, LGA/type mismatch warnings, and a diff between requested and matched employer.
   - Actions: `approve` (attach to selected employer), `approve_and_create_employer`, `reject` (reason required), `merge` (choose target employer).

### 3.4 Model / serializer / view changes

- `HRRegistrationRequest` (`registry/models.py:339`): add `employer` FK nullable, `normalized_name`, `review_notes`, and either `password_set_token`/`token_expires_at` or drop the stored password. `reviewed_by`/`reviewed_at` already exist.
- `HRRegistrationForm`: normalize name, accept `employer_id`, validate LGA/type, password policy.
- `review_hr_registration`: explicit branches, transaction, audit, emails; return the resulting employer/user IDs.
- `hr_review_queue`: include duplicate candidates and employer status.
- Frontend: `HRRegistration.jsx` employer search/select with "not listed"; `HRRegistrationReview.jsx` richer review panel.

### 3.5 Open questions

1. Should HR applicants select an existing employer, or always type a name and let staff match?
2. Should HR accounts be `is_staff=True` (Django admin) or portal-only group members?
3. Password at application time, or invite/set-password after approval?
4. Is one HR user allowed to manage multiple employers? Current M2M supports it, but the form implies one.
5. Should rejection reasons be visible to the applicant verbatim, or use curated templates?
6. Who can approve HR — Supervisor, Super Admin, or both (current: staff reviewer)?

---

## 4. Area 3 — Consolidated model / serializer / view changes

### 4.1 Models

| Model | Change | Reason |
|---|---|---|
| `Employer` | `normalized_name` (indexed); optional `pending_review`; merge metadata (`merged_into`, `merged_at`) | Duplicate control, safe unlisted flow |
| `EmployerRequest` (new) | nurse, requested fields, status, reviewer, timestamps | First-class unlisted-employer workflow |
| `Nurse` | optional `employer_name_raw` if employer becomes nullable | Preserve applicant input |
| `HRRegistrationRequest` | employer FK, normalized name, review notes, token fields; reconsider stored password | Match/approval correctness, security |
| `Notification` | add types for account/employer events, or keep nurse-only and add a separate `AccountEmailLog` | Delivery audit without abusing the nurse FK |
| `AuditLog` / `LogEntry` | ensure employer/HR/staff actions are logged with actor + reason | Traceability |

### 4.2 Serializers

- `PublicNurseSerializer`: keep minimal public fields; no raw internal status leakage (see Area 6).
- `NurseProfileSerializer`: add employer status/request status; expose `employer_id` only.
- New `EmployerRequestSerializer`, `HRRegistrationRequestDetailSerializer` (review context), `StaffAccountSerializer` (create/update).
- `AdminEmployerSerializer`: add `normalized_name`, `pending_review`, duplicate/merge info.

### 4.3 Views / services

- Keep state transitions in `registry/services.py`; views stay thin.
- New service functions:
  - `request_employer(...)`, `approve_employer_request(...)`, `reject_employer_request(...)`, `merge_employers(...)`.
  - `approve_hr_registration(...)`, `reject_hr_registration(...)` (move logic out of `review_hr_registration`).
  - `create_staff_account(...)`, `update_staff_account(...)`, `deactivate_staff_account(...)`.
- New endpoints:
  - `POST /api/v1/employer-requests/`
  - `GET/POST /api/v1/admin/employer-requests/`, `POST /api/v1/admin/employer-requests/<id>/<action>/`
  - `GET/POST /api/v1/admin/hr-registrations/`, `POST /api/v1/admin/hr-registrations/<id>/<action>/`
  - `GET/POST/PATCH/DELETE /api/v1/admin/staff/` (role-scoped)
- Maintain `BACKEND_API_HANDOFF.md` alongside any accepted change.

### 4.4 Frontend

- `NurseRegister.jsx`: approved employer select + not-listed request + confirmation.
- `HRRegistration.jsx`: employer search/select + not-listed request.
- `HRRegistrationReview.jsx`: duplicate/merge review.
- `AdminHospitals.jsx`: pending employer requests, merge tool.
- `AdminHRUsers.jsx` / `AdminSupervisors.jsx`: share a staff-account form component.
- `PublicVerify.jsx`: copy/share + state clarity.

---

## 5. Area 4 — Staff role creation

### 5.1 Current behaviour (verified)

- `admin_supervisors` (`api/views.py:1513`) is Super Admin only:
  - GET lists users in `Supervisor`; PATCH updates email/names/`is_active`/password; DELETE removes the group and deletes the user if they have no other groups and are not a superuser.
  - POST validates email and a **minimum 12-character** password, creates a user with `is_staff=True`, adds `Supervisor`.
  - Every create/update/delete writes `_log_admin_event(..., "staff_account_change", ...)`.
- `admin_hr_users` (`api/views.py:1411`) is Super Admin only and manages users in the `HR` group; the GET payload includes employer membership.
  - POST creates a **new `Employer` unconditionally (no dedupe)** with `approved = body.get("approved", True)` (client-controlled), requires `name` and `lga`, uses the email verbatim as the username, and creates the user with `is_staff=True` plus the `HR` group.
  - PATCH updates user fields and mutates **only the first linked employer** with raw values, including `approved`.
  - DELETE removes every employer link and the `HR` group, then deletes the user only if they have no other groups and are not a superuser. No `_log_admin_event` audit on these paths.
- Super Admin group members are not creatable through an API; only `is_superuser`/existing group membership grants it (`registry/permissions.py` `is_super_admin`).
- HR accounts are normally created through HR application approval, not the staff endpoint.

### 5.2 Problems

1. Three different creation paths (HR application, Supervisor endpoint, shell) with inconsistent password rules and fields.
2. No Super Admin creation flow.
3. HR created via application is `is_staff=True` by default; the reason is unclear.
4. Delete semantics differ: Supervisor delete may delete the user; HR delete unlinks all employers and deletes only when no groups remain. Needs one policy.
5. Role changes are only partially audited: Supervisor CRUD writes `staff_account_change`, HR CRUD writes nothing.

### 5.3 Proposed behaviour

1. **One staff-account service** with role-specific validation:
   - Roles: `Supervisor`, `HR`, `Super Admin`.
   - HR requires at least one employer (or an explicit "pending employer" assignment).
   - Super Admin creation is Super-Admin-only and should require a second confirmation / strong password.
2. **Password policy**
   - Minimum 12 characters for all staff, consistent with `admin_supervisors`.
   - Prefer invite/set-password token over admin-chosen passwords.
   - Add "must change password on first login" if feasible with Django's auth (custom flag or `PasswordReset` flow).
3. **Account flags**
   - `is_staff=True` only for roles that need Django admin. If HR only uses the React portal, keep `is_staff=False`.
   - `is_active` toggles access without deleting history.
4. **Delete/deactivate policy**
   - Default to **deactivate** (remove group or set `is_active=False`), preserving audit and FK integrity.
   - Hard delete only for accounts with no linked records, and only Super Admin.
5. **UI**
   - Shared `StaffAccountDialog` used by `AdminSupervisors.jsx`, `AdminHRUsers.jsx`, and a new Super Admin section.
   - Show generated temporary credentials once, copy action, password visibility toggle (existing pattern in `AdminSupervisors.jsx`).
   - Employer multi-select for HR, with approved-only options.
6. **Audit**
   - Log create/update/deactivate/role-change/employer-assignment with actor, target, role, and reason.

### 5.4 Open questions

1. Should Super Admin accounts be creatable in-app, or remain shell-only for safety?
2. Should HR be `is_staff=True`? Does HR need Django admin at all?
3. Is one HR user allowed multiple employers in the UI?
4. Hard delete vs deactivate for staff who leave?
5. Who can create Supervisors — Super Admin only (current), or also Supervisors?
6. Do staff accounts need email invitations, or are hand-delivered temporary passwords acceptable?

---

## 6. Area 5 — Emails and notifications

### 6.1 Current behaviour (verified)

- Expiry reminders: `registry/management/commands/send_expiry_reminders.py` looks at `APPROVED` nurses with `licence_expiry` between today and `today + REMINDER_DAYS`, dedupes per `(nurse, licence_expiry)` via `Notification(type=EXPIRY_REMINDER, licence_expiry=...)`, creates `PENDING`, sends, then marks `SENT` with `sent_at`; failures are recorded.
- Nurse rejection sends email inside `transition_nurse`, with send failures caught (`registry/services.py`).
- `Notification` is nurse-centric: `type`, `licence_expiry`, `sent_at`, `status`, `error`, `read_at`.
- HR approve/reject, employer request outcomes, account creation, and password resets do not all produce durable notification records. Password reset likely uses Django email directly (still to confirm).
- SMTP is configured through `.env` (`config/settings.py:143-154`); tests must override it.

### 6.2 Problems

1. No applicant-facing HR decision emails.
2. No admin/HR notification when an employer request or HR application arrives.
3. Delivery outcomes are only tracked for expiry reminders.
4. `Notification` cannot represent non-nurse events without a nullable nurse FK.
5. Email templates are inline strings, not reusable/manageable.

### 6.3 Proposed behaviour

1. **Email helper**
   - `registry/notifications.py` (or `emails.py`) with `send_templated_email(event, to, context, *, related_nurse=None, related_user=None)`.
   - Use Django templates (`templates/emails/*.txt` + `.html`), `send_mail`/`EmailMultiAlternatives`.
   - Never raise from request path; log failures and persist status.
2. **Event catalogue**
   - Nurse: submitted, approved, rejected, corrections requested, suspended, revoked, renewal approved/rejected, expiry reminder (existing).
   - HR: application received, approved, rejected, employer merged.
   - Employer request: received, approved, rejected, merged.
   - Staff: account created, role changed, deactivated, password reset.
3. **Persistence**
   - Option A: extend `Notification` with nullable `nurse`, `user`, `event_type`, `subject`, `status`, `error`, `sent_at`, `read_at`.
   - Option B: keep `Notification` nurse-only and add `AccountEmailLog` for non-nurse events.
   - Recommend A only if the team is comfortable migrating the existing table; otherwise B is lower risk.
4. **Admin visibility**
   - Surface failed sends in the admin UI (filter by `status=FAILED`) and in `AdminAuditLog`.
   - Add a resend action for failed notifications (idempotent per event key).
5. **Testing**
   - `locmem` email backend + `RATELIMIT_ENABLE=False` in tests (already used in `registry/tests.py` and `api/tests.py`).
   - Cover dedupe, failure recording, and no-network guarantees.

### 6.4 Open questions

1. One `Notification` table with nullable relations, or a separate email log?
2. Should failed emails retry automatically (management command/cron) or only manually?
3. Which events are mandatory vs optional (e.g., nurse submission acknowledgement)?
4. Who receives admin alerts — all Super Admins, a configurable address, or both?
5. Are HTML emails required, or plain text only for the first pass?

---

## 7. Area 6 — Public verify page

### 7.1 Current behaviour (verified)

- `verify_nurse` (`api/views.py:53`) is `AllowAny`, looks up by `nanm_id`, returns `PublicNurseSerializer` or 404 `{"detail": "Not registered"}`.
- `PublicNurseSerializer` (`api/serializers.py:21`) returns `nanm_id`, `full_name`, `photo_url`, `licence_status`, `licence_expiry`, `employer`, `record_status`.
- Photo endpoint `verify_nurse_photo` (`api/views.py:119`); card links use signed tokens with `CARD_LINK_SALT`/`CARD_LINK_MAX_AGE`.
- Frontend `PublicVerify.jsx`:
  - Reads `nanmId` from the route and `?nanmId=` query, uppercases/trims.
  - Calls `verifyNursePublic(clean)`, maps status via `getPublicVerifyStatus(licence_status || status, record_status)`.
  - Handles `rate_limited` (429), `not_found` (404), `network_error`, and `unverified` when status metadata is missing.
  - Shows name, NANNM ID, status badge, expiry, employer, photo in a result card.
- Rate limiting gap (verified): the API endpoints `verify_nurse` (`api/views.py:53`) and `verify_nurse_photo` (`api/views.py:119`) have **no** `@ratelimit` decorator. Only the server-rendered public views (`registry/views.py:110`, `:118`) are throttled; the other `@ratelimit` decorators in `api/views.py` sit on unrelated endpoints (`:164`, `:214`, `:267`). The frontend still handles `429` defensively, but the API public verify path is currently unprotected.

### 7.2 Problems

1. `record_status` is returned publicly; the UI may translate it, but the raw internal vocabulary is exposed to API consumers.
2. "Not registered" and "registered but not publicly verifiable" can look similar; `unverified` is client-side only.
3. No copy/share affordance for the verification result (useful for HR/employers checking a card).
4. Photo endpoint has **no rate limit** today (`verify_nurse_photo` has no `@ratelimit`), so it allows enumeration/harvesting if NANNM IDs are guessable.
5. No explicit "last checked" timestamp or verification reference.
6. QR/card deep links may land on a URL that does not prefill correctly in all cases.

### 7.3 Proposed behaviour

1. **Public contract**
   - Keep only: `nanm_id`, `full_name`, `photo_url`, `licence_status` (public label/key), `licence_expiry`, `employer`, `verified_at`.
   - Drop or rename `record_status` in the public payload; if needed, map server-side to a public state such as `valid|expiring|expired|not_public`.
   - Use a single explicit `public_state` field so clients do not re-derive internal statuses.
2. **Semantics**
   - `404` = no such NANNM ID.
   - `200` with `public_state=not_public` = record exists but is pending/flagged/suspended/revoked and must not be presented as valid.
   - Never imply a nurse is "unregistered" when the record exists but is not public.
3. **Rate limiting**
   - Apply the same limiter to `verify_nurse`, `verify_nurse_photo`, and card detail; return a consistent 429 body.
   - Consider per-IP and per-ID limits; keep the honeypot if present.
4. **UI**
   - Prefill from route/query; keep manual entry.
   - Add "Copy result", "Share link", and "Verified at <timestamp>" (client-formatted).
   - Make the status explanation explicit for `not_public` and `expired`.
   - Keep the "only public name and licence status" privacy note, but make it accurate to the actual fields.
5. **Accessibility/UX**
   - Announce result changes via `aria-live` (already partially present).
   - Ensure error cards have retry and clear next steps.
6. **Security**
   - No NIN, licence number, phone, email, ward, or address in public responses.
   - Cache headers: public verify may be cacheable briefly; photo/card responses should be `no-store` if they include signed access.

### 7.4 Open questions

1. Should `record_status` be removed from the public payload, or kept for API compatibility?
2. What exact public states and labels should the registry use (`valid`, `expiring`, `expired`, `not public`)?
3. Should suspended/revoked records return 200 with `not_public`, or 404?
4. Is a "verified at" timestamp acceptable, or does it create false assurance?
5. Should public verification include employer name at all, or only licence status?
6. What are the rate-limit thresholds, and should they differ for ID lookup vs photo fetch?

---

## 8. Cross-cutting security and privacy

- **Never** expose NIN, licence number, phone, email, ward, or address publicly or to HR.
- NIN stays Fernet-encrypted; reveals are Supervisor/Super Admin only and audited (`reveal_nin`).
- Media only through permission-checked views; validate type/extension/size and parse images/PDFs server-side.
- HR scoping comes from `Employer.hr_users`; filter querysets, never trust URL IDs.
- Keep `DEBUG=False` outside local runs; secrets stay in `.env`.
- Employer/HR merges and staff role changes must be atomic and audited.
- Public endpoints must keep rate-limit parity (API `verify_nurse`/`verify_nurse_photo` need `@ratelimit` to match the server-rendered views) and must not add list/search-by-name endpoints.

---

## 9. Suggested phasing

1. **Phase 1 — Correctness and safety (highest impact)**
   - Stop silent `get_or_create` linking; approved-only employer selection.
   - Normalize employer names; add duplicate guard.
   - Fix HR approval to require an approved employer.
   - Add HR approve/reject emails.
2. **Phase 2 — First-class requests**
   - `EmployerRequest` model + staff review endpoints/UI.
   - HR registration employer selection and richer review.
   - Notification/email persistence.
3. **Phase 3 — Role management**
   - Unified staff-account service and UI; Super Admin creation decision.
   - Deactivate-vs-delete policy and audit coverage.
4. **Phase 4 — Public verification polish**
   - Public payload cleanup (`public_state`), rate-limit parity, copy/share, timestamp.
5. **Phase 5 — Tests and documentation**
   - Service-level tests for every transition, employer merge, HR approval, notification dedupe.
   - Update `BACKEND_API_HANDOFF.md` and admin docs.
   - `RegistryAPITests` hang resolved; the full suite passes with the temp SQLite database.

---

## 10. Decisions (resolved)

1. Employer linking: **approved-only select + unlisted request**; submitting with an unlisted name creates an `EmployerRequest` and the nurse is saved with employer pending.
2. `Nurse.employer`: **nullable** until matched/approved.
3. Employer name uniqueness: **per-LGA normalized unique**.
4. Reviewers for employer requests and HR applications: **staff reviewers** (Supervisor + Super Admin).
5. HR account model: **portal-only + invite set-password** (no `is_staff`; no credential stored on the request).
6. Super Admin creation: **in-app by an existing Super Admin**.
7. Notification architecture: **extend `Notification`** (channel/message/status) for reminders and account events.
8. Public payload: **drop `record_status`; add `public_state`; 404 only for unknown ID, 200 `not_public` for existing-but-hidden**.
9. Rate limits (per IP): **lookup 10/min, photo 10/min**.
10. Old custom-employer links: **flag for review, keep links** until a reviewer confirms or reassigns.

---

## 11. Verification notes for the implementer

- Run `python manage.py check`, `python manage.py makemigrations --check --dry-run`, and `python manage.py test` before committing.
- Use `DATABASE_URL=sqlite:////tmp/opencode/pnr_test.sqlite3` for tests to avoid the Supabase pooler hang.
- Override `EMAIL_BACKEND` to `locmem` and disable rate limiting in tests.
- Confirm privileged actions write audit entries.
- Keep `db.sqlite3`, `media/`, `backups/`, and build output out of commits.
