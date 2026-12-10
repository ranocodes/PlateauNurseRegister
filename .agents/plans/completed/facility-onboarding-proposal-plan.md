# Proposal: Self-Service Facility Onboarding

## Status

Draft for approval. No implementation until approved.

## Problem

Facility access is split across three places:

- Public HR registration (`/hospital/register`, `HRRegistrationRequest`).
- Admin review of HR requests (`/admin/hr-users?tab=review`).
- Admin creation and editing of hospitals (`/admin/hospitals`).

This creates duplicate review paths, puts facility setup in registry hands, and models HR users as the primary entity instead of the facility.

## Recommendation

Replace the HR request flow with one facility onboarding flow:

1. A facility registers itself.
2. Its first user becomes the facility admin.
3. The facility completes its profile and at least one department/ward.
4. The work email is verified.
5. Registry staff review and approve the facility.
6. The facility admin invites additional HR users by email.

The existing `Employer` model remains the facility record to avoid breaking nurse employer references. The UI and new APIs use "facility" language. Existing `Employer.Type` choices stay.

## Product Decisions

| Area | Decision |
|---|---|
| Facility types | All existing types: hospital, clinic, primary health centre, other |
| Verification | Hybrid: verify work email, then registry manual approval |
| Pending access | Facility can finish onboarding only; no nurse data |
| First user | Becomes facility admin |
| Additional users | Email invite with time-limited link; invitee sets own password |
| Accounts per facility | One facility per user account for v1 |
| Migration | Start clean: all facilities and HR users must onboard again |
| Required onboarding | Facility profile plus at least one department/ward |
| Invitations | Optional until facility is approved |

## Comparable Patterns

- Workspace products such as Slack and Notion separate workspace creation, email/domain verification, member invitations, and role assignment.
- Platforms such as Stripe Connect collect a business profile, verify it, and restrict capabilities until review completes.
- Identity products such as Clerk and WorkOS model organizations, memberships, roles, and invitations as separate records.
- Microsoft Azure multitenant guidance uses domain verification to prevent domain ownership and tenant-name conflicts.
- Healthcare provider enrollment/credentialing uses facility identity, attestation, and manual review; email ownership alone is not treated as facility approval.

The proposal borrows those patterns without adding an onboarding dependency.

## Facility Lifecycle

```
draft
  -> pending_email_verification
  -> pending_review
  -> approved
  -> rejected
  -> changes_requested -> pending_review
```

- `draft`: profile saved, onboarding incomplete.
- `pending_email_verification`: first user created, verification email sent.
- `pending_review`: email verified and profile/departments complete.
- `approved`: registry approved; nurse data access enabled.
- `rejected`: registry rejected; reason required.
- `changes_requested`: registry needs corrections; reason required.

Keep the existing `Employer.approved` boolean as the access flag, set only by the service layer, and add an onboarding status for the fuller lifecycle. This avoids rewriting every `approved=True` query at once.

## Field Split

### Facility profile

Collected during onboarding and visible to registry staff:

- Facility name
- Facility type
- LGA
- Address
- Facility contact email
- Facility phone
- Optional registration/CAC number
- Departments/wards, with at least one required

### First user

Private account data, not public facility data:

- Full name
- Work email
- Password and confirmation

The work email is verified by link. The facility is not approved by that verification alone.

### Invited HR user

- Email
- Role (`hr`)
- Time-limited invitation
- Name and password set by the invitee

## Permissions

| Role | Access |
|---|---|
| Facility admin | Edit own facility profile, manage departments, invite/revoke HR users; no nurse data until facility approved |
| HR | Existing employer-scoped nurse access; no facility or team administration |
| Supervisor / Super Admin | Review facilities, approve/reject/request changes, override memberships, view audit |
| Super Admin only | CSV export and full audit log |

Facility admins are not registry reviewers. Existing HR field masking remains: no NIN, licence number, phone, email, ward, or address exposure outside allowed roles.

## Duplicate Rules

- Reuse `normalize_employer_name()`.
- Keep the `(lga, normalized_name)` unique constraint.
- Registration checks normalized name plus LGA before creating a facility.
- On a match, block a duplicate and offer a "claim this facility" path that requires registry review.
- Domain is not unique because one health system can own multiple facilities.
- Reviewer detail shows likely duplicates and existing nurse-linked legacy facilities.

## Data Model

### `Employer` additions

- `onboarding_status`
- `primary_contact_name`
- `primary_phone`
- `address`
- `registration_number` (optional)
- `email_domain`
- `email_verified_at`
- `onboarding_completed_at`
- `reviewed_by`
- `reviewed_at`
- `rejection_reason`
- `terms_accepted_at`

Keep `approved` and `normalized_name`.

### `FacilityMembership`

Replace the plain `Employer.hr_users` M2M with a through model:

- `facility`
- `user`
- `role`: `facility_admin` or `hr`
- `status`: `invited`, `active`, `revoked`
- `invited_by`
- `invited_at`
- `accepted_at`

Enforce one facility per user for v1 with a unique constraint on `user`.

### `FacilityDepartment`

- `facility`
- `name`
- `kind`: `department` or `ward`
- `is_active`

Unique per facility and normalized name.

### `FacilityInvitation`

- `facility`
- `email`
- `role`
- `token_hash`
- `created_by`
- `expires_at`
- `accepted_at`
- `status`

Store only a hash of the invitation token. Use Django signing/token utilities and the existing SMTP backend; do not add an invitations package.

## API Changes

### Public onboarding

- `POST /api/v1/facilities/register/`
- `POST /api/v1/facilities/verify-email/<token>/`
- `POST /api/v1/facility-invitations/<token>/accept/`

### Facility admin, authenticated

- `GET/PATCH /api/v1/facilities/me/`
- `GET/POST /api/v1/facilities/me/departments/`
- `PATCH/DELETE /api/v1/facilities/me/departments/<id>/`
- `GET /api/v1/facilities/me/members/`
- `POST /api/v1/facilities/me/invitations/`
- `DELETE /api/v1/facilities/me/invitations/<id>/`
- `DELETE /api/v1/facilities/me/members/<id>/`

### Registry review

- `GET /api/v1/admin/facilities/?status=`
- `POST /api/v1/admin/facilities/<id>/approve/`
- `POST /api/v1/admin/facilities/<id>/reject/`
- `POST /api/v1/admin/facilities/<id>/request-changes/`
- `POST /api/v1/admin/facilities/<id>/claim/`
- Existing merge flow stays.

Move approve/reject/claim logic into `registry/services.py` inside `transaction.atomic()`. Views stay thin.

Remove or return `410` for:

- `POST /api/v1/hr/register/`
- `GET /api/v1/admin/hr-registrations/`
- `POST /api/v1/admin/hr-registrations/<id>/`
- Employer-request endpoints that only existed for HR signup

## Frontend Changes

- Replace `/hospital/register` with a multi-step onboarding wizard:
  1. Facility profile
  2. Departments/wards
  3. First admin account
  4. Email verification
  5. Pending review
- Rename the hospital login prompt from "Request HR account" to "Register your facility."
- Replace the admin "HR requests" tab with a facility review queue.
- Keep "Hospitals" as the approved-facility management view, renamed "Facilities."
- Add facility dashboard pages:
  - Overview with review status
  - Facility profile
  - Departments
  - Team members and invitations
- Disable nurse-data screens until the facility is approved, with a clear status message.
- Add invitation acceptance page for invited HR users.
- Keep controls responsive and show API validation errors inline.

## Clean-Start Migration

"Start clean" must not delete facility rows that nurses reference. `Nurse.employer` uses `PROTECT`.

Pre-launch:

1. Back up `Employer`, `HRRegistrationRequest`, `EmployerRequest`, HR group memberships, and audit data.
2. Close or delete pending `HRRegistrationRequest` and `EmployerRequest` rows.
3. Keep existing `Employer` rows, set `approved=False`, mark them unclaimed, and clear HR memberships.
4. Remove HR access from existing HR users; require them to onboard again.
5. Let a new facility registration claim the matching legacy facility by normalized name and LGA after review.
6. Preserve nurse employer links so approved nurses and public verification remain intact.

This forces every facility and HR user through onboarding without breaking nurse records.

## Tests

- Facility registration creates facility, first admin, membership, and pending status.
- Profile and one department are required before review.
- Email verification transitions to pending review.
- Pending facility cannot access nurse endpoints.
- Approval enables facility-scoped HR access.
- Rejection and changes-requested require a reason.
- Duplicate name/LGA is blocked; claim path reuses the legacy facility.
- One user cannot belong to two facilities.
- Invite, accept, expire, revoke, and role checks work.
- Facility admin cannot invite supervisors or registry staff.
- Clean-start migration preserves nurse employer references and revokes HR access.
- Existing nurse, public verification, HR scoping, renewal, reminder, audit, and export tests still pass.

## Open Risks

- "Start clean" is destructive to facility access. The migration above resets access but preserves nurse-linked rows; deleting `Employer` rows would violate `PROTECT`.
- Domain verification proves email ownership, not facility ownership. Manual review remains mandatory.
- A facility with multiple branches needs a future parent/group model; v1 keeps one facility per account.
- Legacy unclaimed facilities need a reviewer-friendly matching view to avoid duplicates during re-onboarding.
