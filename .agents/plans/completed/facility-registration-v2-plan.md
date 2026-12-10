# Facility Registration v2 — Implementation Plan

Status: DRAFT — awaiting review before code changes.
Supersedes: `.agents/plans/completed/facility-onboarding-proposal-plan.md` (extended, not replaced).

## 1. Objective

Replace the legacy HR-registration flow and the separate admin "HR requests" + "Hospitals" pages with one self-service **hospital registration + onboarding** flow, and one **Facilities** review area in admin.

A hospital registers itself with a short form, verifies email, completes onboarding (profile, departments/wards, team invites), and waits for manual registry approval before any nurse data is visible.

## 2. Decisions (confirmed)

| Topic | Decision |
|---|---|
| Emails | Two: hospital shared inbox (`Employer.contact_email`) + registrant work email (login `User.email`). |
| Nurse-data gate | Manual registry approval required. No nurse data before `approved`. |
| Domain verification | Manual only. No automatic email-domain match or DNS check; registry verifies by hand. `email_domain` may still be stored as an admin hint. |
| Facility admins | **Single** active `facility_admin` per facility. |
| HR permissions | Non-admin HR: view nurse directory, confirm employment, reject employment, view licence documents. No team management. |
| Employment claims | Fold `EmployerRequest` review into the Facilities admin area. |
| HR user leaves | Revoke membership + reassign pending employment confirmations + allow self-leave (blocked if last admin). |
| Legacy pending `HRRegistrationRequest` | Discard. |
| Gate order | Onboarding before approval; approval unlocks nurse data. |
| Duplicate handling | Manual by superadmin/supervisor. Exact DB constraint stays; similar names are flagged for admin, not auto-blocked. |
| SMTP | Configured; verification + invite emails send. |
| Process | Write plan first, review, then implement. |

## 3. Target flow

1. **Register** (public, short): hospital name, hospital email, registrant name, registrant role, LGA, hospital type (default hospital), registrant work email, password, terms.
2. **Verify email** (signed token link) → `onboarding_status = pending_review` after onboarding complete.
3. **Onboarding** (facility admin, resumable): address, phone, registration/licence number, departments/wards, optional HR invites.
4. **Registry review** (superadmin/supervisor): approve / reject / request changes, with duplicate comparison.
5. **Approved** → `Employer.approved = True` → nurse data unlocked; HR users onboarded via invite accepted.
6. **Team**: single facility admin; invited HR users get own accounts and set their own passwords.

## 4. Registration vs onboarding fields

**Registration (server `FacilityRegistrationSerializer`)**
- `name` (hospital name)
- `hospital_email` (→ `Employer.contact_email`)
- `registrant_name`
- `registrant_role` (→ `FacilityMembership.job_title`)
- `lga`
- `type` (optional, default `hospital`)
- `work_email` (→ `User.email`, login)
- `password`
- `terms_accepted`

Remove from registration: `address`, `primary_phone`, `registration_number`, `departments` (move to onboarding).

**Onboarding (`FacilityProfileUpdateSerializer` + departments endpoint)**
- `address`, `primary_phone`, `registration_number`, `primary_contact_name`
- departments/wards (≥ 1 required before approval, not before registration)
- team invitations (optional)
- optional logo/description (out of scope unless requested)

## 5. Data model changes

`registry/models.py`
- `FacilityMembership`: add `job_title = CharField(max_length=120, blank=True)`; add `left_at = DateTimeField(null=True, blank=True)`.
- Enforce single admin in services (not DB constraint): only one `FacilityMembership` with `role=facility_admin, status=active`.
- `HRRegistrationRequest`: keep table for now; delete rows in data migration; stop all reads/writes. Optional later cleanup migration to drop model.
- `Employer`: no schema change required beyond existing onboarding fields; `email_domain` retained as admin hint only.
- Duplicate: keep `UniqueConstraint(lga, normalized_name)`. Add computed similar-name list for admin review (no schema field).

## 6. Backend endpoints (final)

Base `/api/v1/`.

| # | Endpoint | Method | Request | Response | Models |
|---|---|---|---|---|---|
| 1 | `facilities/register/` | POST | short registration payload (above) | `{token, facility}` 201; exact duplicate → 409 `{code:"duplicate_facility", facility_id}` | `Employer`, `FacilityMembership`, `User`, `Group` |
| 2 | `facilities/verify-email/<token>/` | POST | `{}` | `{status:"verified", onboarding_status}` | `Employer` |
| 3 | `facilities/me/` | GET/PATCH | profile fields | facility + `can_access_nurse_data` | `Employer` |
| 4 | `facilities/me/departments/` | GET/POST | `{name, kind}` | list/item | `FacilityDepartment` |
| 5 | `facilities/me/departments/<id>/` | PATCH/DELETE | `{name?, kind?, is_active?}` | item/204 | `FacilityDepartment` |
| 6 | `facilities/me/members/` | GET | — | list (roles, status, job_title) | `FacilityMembership` |
| 7 | `facilities/me/members/<id>/` | DELETE | — | 204 (revoke + reassign) | `FacilityMembership`, `Nurse` |
| 8 | `facilities/me/members/self/leave/` | POST | — | `{detail}` or 400 if last admin | `FacilityMembership` |
| 9 | `facilities/me/ownership/` | POST | `{user_id}` | `{detail}` (promote target, demote self, atomic) | `FacilityMembership` |
| 10 | `facilities/me/invitations/` | GET/POST | `{email}` (role forced `hr`) | list/item | `FacilityInvitation` |
| 11 | `facilities/me/invitations/<id>/` | DELETE / POST | POST `{action:"resend"\|"revoke"}` | item/204 | `FacilityInvitation` |
| 12 | `facility-invitations/<token>/accept/` | POST | `{full_name, password}` | `{token}` 201 | `FacilityInvitation`, `FacilityMembership`, `User` |
| 13 | `admin/facilities/` | GET | `?status=pending\|all&q=` | list + similar-name hints | `Employer`, `FacilityMembership` |
| 14 | `admin/facilities/<id>/` | GET/POST | POST `{action:"approve"\|"reject"\|"request_changes", reason?}` | facility | `Employer` |
| 15 | `admin/employer-requests/` | GET/POST | existing claim review | existing | `EmployerRequest` |
| 16 | `admin/employers/merge/` | POST | `{source,target}` | `{detail}` | `Employer` |

Retire (return 410 with replacement pointer; keep until frontend removed):
- `hr/register/` → replacement `facilities/register/`
- `admin/hr-registrations/`, `admin/hr-registrations/<id>/`
- `admin/hr-users/`, `admin/hr-users/<id>/` (legacy HR account admin)

## 7. Service changes (`registry/services.py`)

- `register_facility(...)`: drop `address`, `primary_phone`, `registration_number`, `departments` requirements; add `registrant_role`; store `job_title`; set `onboarding_status=PENDING_EMAIL_VERIFICATION`.
- `FacilityRegistrationSerializer`: matching field changes; `departments` removed.
- `_facility_is_complete`: require ≥ 1 department/ward and required profile fields **before** status can become `PENDING_REVIEW`; registration alone does not block.
- `invite_facility_member`: role forced `hr`.
- Add `transfer_facility_ownership(actor, target_user)` — atomic promote/demote, single-admin invariant.
- Add `leave_facility(actor)` — block if active admin; revoke, reassign pending employment claims.
- `remove_facility_member`: revoke + reassign pending confirmations; block removing sole admin.
- Duplicate: exact → `DuplicateFacility`; similar names computed (normalize + `difflib.SequenceMatcher`) and returned to admin only.
- Audit every approval, rejection, membership change, ownership transfer, leave.

## 8. Migration / cleanup (management command + data migration)

Idempotent, dry-run default.

1. Backfill `FacilityMembership` from `Employer.hr_users`: first → `facility_admin`, rest → `hr`, `active`.
2. Pick exactly one active admin per facility; extra admins demoted to `hr` (log).
3. Set `onboarding_status` from `approved` where unset.
4. Delete `HRRegistrationRequest` rows (discard). Keep model/table temporarily.
5. Do not touch `Nurse.employer` or `EmployerRequest`.
6. Ensure only `approved` facilities can list/confirm nurses (verify services).
7. Log counts; run on staging first.

Extend/replace `registry/management/commands/prepare_facility_onboarding.py`.

## 9. Admin consolidation

Frontend:
- Remove nav: `Hospital HR` (`/admin/hr-users`) and `Hospitals` (`/admin/hospitals`).
- Add nav: `Facilities` → `/admin/facilities`.
- New `AdminFacilities.jsx`: pending/approved lists, approve/reject/request-changes, similar-name warnings, merge, plus an **Employment claims** section (folds `EmployerRequest`).
- Remove `HRRegistrationReview` usage in `AdminHRUsers.jsx`; replace page or delete.
- Redirect old routes `/admin/hr-users`, `/admin/hospitals` → `/admin/facilities`.
- Update admin summary notifications: `pending_hr_registrations` → `pending_facilities`.
- Backend `admin_dashboard_summary`: keep `pending_facilities`, drop `pending_hr_registrations` (or keep 0 during transition).

## 10. Frontend changes (portal)

- `src/apiService.jsx`: **fix facility wrappers** — remove `/api/v1` prefix, use `request(path, { token, method, body })` signature; add `token` parameter to each; add `adminListFacilities`, `adminFacilityDetail`, `transferOwnership`, `leaveFacility`, `updateMember`.
- `src/pages/FacilityOnboardingWizard.jsx`: registration step to collect: hospital name, hospital email, registrant name, registrant role, LGA, type, work email, password, terms (two emails distinct). After success → verify-email notice.
- New `src/pages/FacilityOnboarding.jsx`: profile fields + departments/wards + invites; progress checklist; nurse-data locked banner until approved.
- New/updated `FacilityDashboard`: status, onboarding progress, team, departments; admin-only team controls.
- `HRLayout`: keep `Facility` tab; role label for `facility_admin` vs `hr`.
- Remove legacy `HRRegistration.jsx` and its route; `/hospital/register` already redirects to `/facility/register`.
- `RoleGuard`: `facility-admin` → `/facility/dashboard` (already).

## 11. Duplicate handling (manual)

- Exact same LGA + normalized name → DB constraint → 409 with `facility_id`; UI offers "claim / contact registry".
- Similar name (same or other LGA) → allowed to register, but flagged in admin review with match score and candidate list.
- Superadmin/supervisor decides: approve, request change, or merge (`admin/employers/merge/`).
- No automatic fuzzy hard-block.

## 12. Tests

Backend (`registry/tests.py`, `api/tests.py`):
- Short registration succeeds without address/phone/departments; facility not `approved`.
- Register requires terms, work email, password; duplicate exact → 409.
- `_facility_is_complete` blocks `pending_review` until ≥1 department.
- Approve unlocks nurse data; reject/request-changes keep locked.
- Single-admin invariant; ownership transfer; remove admin blocked; self-leave blocked for sole admin; HR self-leave revokes + reassigns claims.
- Invite accept creates own account, role `hr`.
- Legacy HR endpoints 410; legacy admin pages removed/redirected.
- EmployerRequest review reachable from facilities admin area.
- Cleanup command: backfill memberships, demote extra admins, delete HRRegistrationRequests (dry-run + apply).

Frontend:
- `pnpm build` passes; no `react-hook-form` dependency.
- Registration → onboarding → dashboard navigation works.

## 13. Validation

```bash
source "/home/albasheer/Desktop/Silicon Plateau/.venv/bin/activate"
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test --keepdb --noinput
cd /home/albasheer/Desktop/plateau-nurse-registry && pnpm run build
```

## 14. Task checklist

1. [ ] Backend: serializer + `register_facility` field shrink, `registrant_role`, single-admin.
2. [ ] Backend: ownership transfer, self-leave, remove+reassign services/views/urls.
3. [ ] Backend: `_facility_is_complete` gate; duplicate similar-name hints for admin.
4. [ ] Backend: retire `admin/hr-users` + legacy HR endpoints (410).
5. [ ] Backend: admin summary `pending_facilities`; fold claims into facilities admin.
6. [ ] Migration/cleanup command + data migration (discard HR requests, backfill memberships).
7. [ ] Frontend: fix `apiService` facility wrappers; add admin facility wrappers.
8. [ ] Frontend: shrink registration wizard; add onboarding page; update dashboard.
9. [ ] Frontend: admin nav consolidate to `Facilities`; remove/redirect HR/Hospitals pages.
10. [ ] Tests + build + write report; archive plan.

## 15. Risks / open

- Single-admin means admin departure needs transfer or registry intervention; confirm acceptable.
- "Manual only" domain verification increases registry workload and weakens spoof resistance; accepted.
- Discarding pending HR requests loses those leads; accepted.
- Dropping DB unique constraint not planned; exact-duplicate registrant must use claim path.
- `HRRegistrationRequest` model kept (unused) to avoid destructive table drop; optional later cleanup.
