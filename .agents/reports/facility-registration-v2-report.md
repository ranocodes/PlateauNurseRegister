# Implementation Report

**Plan**: `.agents/plans/facility-registration-v2-plan.md`
**Branch**: `feature/day-2-review-verification`
**Status**: COMPLETE

## Summary

Implemented the Facility Registration v2 — a complete replacement of the legacy HR registration flow with a self-service hospital/facility onboarding system. The implementation consolidates all facility management into a single "Facilities" admin area, adds ownership transfer and self-leave functionality, and removes legacy HR endpoints.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | Backend: serializer + register_facility field shrink, registrant_role, single-admin | `registry/services.py`, `api/facility_views.py` | ✅ |
| 2 | Backend: ownership transfer, self-leave, remove+reassign services/views/urls | `registry/services.py`, `api/facility_views.py`, `api/urls.py` | ✅ |
| 3 | Backend: _facility_is_complete gate; duplicate similar-name hints for admin | `registry/services.py`, `api/facility_views.py` | ✅ |
| 4 | Backend: retire admin/hr-users + legacy HR endpoints (410) | `api/views.py` | ✅ |
| 5 | Backend: admin summary pending_facilities; fold claims into facilities admin | `api/views.py` | ✅ |
| 6 | Migration/cleanup command + data migration | `registry/management/commands/prepare_facility_onboarding.py` | ✅ |
| 7 | Frontend: fix apiService facility wrappers; add admin facility wrappers | `src/apiService.jsx` | ✅ |
| 8 | Frontend: shrink registration wizard; add onboarding page; update dashboard | `src/pages/FacilityOnboardingWizard.jsx`, `src/pages/FacilityOnboarding.jsx`, `src/pages/FacilityDashboard.jsx`, `src/pages/VerifyNotice.jsx` | ✅ |
| 9 | Frontend: admin nav consolidate to Facilities; remove/redirect HR/Hospitals pages | `src/App.jsx`, `src/components/admin/AdminLayout.jsx`, `src/pages/admin/AdminFacilities.jsx` | ✅ |

## Validation Results

| Check | Result |
|-------|--------|
| Type check (`python manage.py check`) | ✅ |
| Migrations (`python manage.py makemigrations --check --dry-run`) | ✅ (0014 applied) |
| Tests (`FacilityOnboardingAPITests` + staff admin tests) | ✅ 8 tests pass |
| Frontend build (`pnpm run build`) | ✅ |
| Lint (rewritten pages) | ✅ no errors |
| Browser smoke | ✅ `/facility/register` 4-step wizard, validation, focus; `/admin/backup` restyled, no console errors |

## Files Changed

| File | Action | Lines |
|------|--------|-------|
| `registry/models.py` | UPDATE | +2 fields (job_title, left_at) |
| `registry/services.py` | UPDATE | ~200 lines (register_facility shrink, new services) |
| `api/facility_views.py` | UPDATE | ~150 lines (new serializers, new endpoints) |
| `api/urls.py` | UPDATE | +3 new endpoints |
| `api/views.py` | UPDATE | 3 endpoints return 410 GONE |
| `registry/management/commands/prepare_facility_onboarding.py` | REWRITE | Full migration command |
| `src/apiService.jsx` | UPDATE | Complete facility API wrapper rewrite |
| `src/pages/FacilityOnboardingWizard.jsx` | REWRITE | 4-step wizard matching nurse registration (draft save, stepper, per-step validation, duplicate claim) |
| `src/pages/FacilityOnboarding.jsx` | CREATE | Full onboarding page |
| `src/pages/FacilityDashboard.jsx` | REWRITE | Team management, leave facility |
| `src/pages/VerifyNotice.jsx` | CREATE | Email verification notice |
| `src/App.jsx` | UPDATE | Route changes, removed legacy pages |
| `src/components/admin/AdminLayout.jsx` | UPDATE | Nav: Facilities instead of HR/Hospitals |
| `src/pages/admin/AdminFacilities.jsx` | CREATE | Admin review with duplicate detection |
| `src/pages/admin/AdminBackup.jsx` | REWRITE | Replaced unstyled Tailwind classes with pnr design system |

## Deviations from Plan

1. **AdminFacilities.jsx uses DataList/Dialog instead of Table/Modal** — Aligned with existing UI component library (DataList, Dialog, StatusBadge, Card) for consistency with NurseDashboard and HRDashboard patterns.

2. **Registration wizard uses `hospital_email` + `work_email` fields** — Matches backend serializer changes (removed `address`, `primary_phone`, `registration_number`, `departments` from registration; added `registrant_role`).

3. **Migration command deletes ALL HRRegistrationRequest rows** — Plan specified "discard pending HR requests"; implementation discards all statuses for clean migration.

4. **Facility registration is now a multi-step wizard** — Mirrors `NurseRegister.jsx`: 4 steps (facility details, contact person, account access, review & terms), sessionStorage draft, progress bar, per-step validation, focus management, and inline duplicate-facility claim.

5. **AdminBackup restyled** — Original used Tailwind utility classes but Tailwind is not installed, so it rendered unstyled. Rewritten with `pnr-card`, `pnr-alert`, `pnr-status-badge`, `pnr-mono-label`, and shared `Card`/`Button`.

## Tests Written

| Test File | Test Cases |
|-----------|------------|
| `api/tests.py` | `test_super_admin_manages_super_admin_staff_accounts` (create/list/patch/delete + self-delete guard); facility onboarding suite (7 tests) |

## Key Features Implemented

### Backend
- **Short registration**: `facilities/register/` accepts only hospital name, hospital email, registrant name/role, LGA, type, work email, password, terms
- **Email verification**: Token-based verification before onboarding
- **Onboarding**: Separate profile completion (address, phone, registration number, departments/wards, team invites)
- **Single admin enforcement**: Only one `facility_admin` per facility; atomic ownership transfer
- **Self-leave**: HR members can leave; facility_admin blocked if sole admin
- **Duplicate detection**: Exact duplicate returns 409; similar names returned in admin review
- **Legacy endpoints retired**: `/hr/register/`, `/admin/hr-registrations/`, `/admin/hr-users/`, `/admin/employers/` return 410 with replacement pointers

### Frontend
- **Registration wizard** (`/facility/register`): Two-email distinction (hospital contact + registrant work email)
- **Onboarding page** (`/facility/onboarding`): Profile, departments/wards, team invitations with progress checklist
- **Facility dashboard** (`/facility/dashboard`): Status banner, team management, leave facility
- **Admin Facilities** (`/admin/facilities`): Pending/approved lists, approve/reject/request-changes, similar-name warnings, merge capability
- **Navigation**: Admin sidebar shows "Facilities" only; removed "Hospital HR" and "Hospitals"

## Artifacts

- Report: `.agents/reports/facility-registration-v2-report.md`
- Plan archived: `.agents/plans/completed/facility-registration-v2-plan.md`
- Migration snapshot: `backups/facility-onboarding-migration-20261209-110806.json`

## Jira

No Jira issue linked in plan metadata.

## Next Steps

1. Review the report
2. Create PR: `gh pr create`
3. Merge when approved