# Changelog

## 2026-11-25

- Added Schema 4 non-destructive migrations (SQLite 1/2/3 -> 4 with backup; PostgreSQL 2/3 -> 4) and updated offline SQLite-to-PostgreSQL import.
- Added multi-zone campus boundaries supporting circles and GeoJSON polygons with per-offering and per-session zone assignment.
- Added co-instructor and teaching-assistant course roles, admin-only staff deactivation with last-administrator protection, and audited in-person verification fallback for accessibility or unavailable devices.
- Added multi-device passkey inventory, individual credential revocation, additional-device invitations, bulk CSV account provisioning and course-roster import, formula-safe CSV exports, and student self-service personal-data JSON export.
- Added fullscreen projector QR mode with live verified counts and countdown timers, accessible confirmation dialogs, academic/session/user edit workflows, explicit session cancellation, student-visible review request status, and a paginated administrator audit viewer.
- Hardened concurrency and hosted operations: removed global exclusive locks on session creation/enrolment and exclusive session locks on QR rotation, batched dashboard/roster queries, added canonical multi-user lock ordering, trusted-proxy client IP extraction (`TRUSTED_PROXY_IPS`), HSTS, static asset caching, opt-in `HEALTHCHECK_HOSTS`, structured privacy-safe JSON request telemetry, configurable data-retention hooks (`apply-retention`), and opt-in OIDC SSO / IMS LTI 1.3 protocol adapters.

## 2026-11-22

- Added semesters, catalogue courses, sections and professor assignments.
- Added student and professor course dashboards with filters, direct links and attendance summaries.
- Added reusable course rosters, automatic session enrolment and a paginated course register.
- Added academic archive/restore and administrator mapping of existing sessions.
- Added schema-3 migrations that preserve existing accounts and attendance.


## 2026-11-20

- Added PostgreSQL storage with per-worker connection pools, database-clock timing and transaction locks.
- Added offline SQLite import with record verification and rollback.
- Added pagination and search for accounts, sessions and rosters.
- Added a non-root Linux image with Gunicorn and explicit hosted configuration.

## 2026-11-19

- Reduced write contention on dashboard and roster reads by using read-only snapshots where possible.
- Added browser refresh scheduling with jitter, backoff and pause-on-hidden behaviour.
- Added database readiness checks alongside application liveness checks.

## 2026-11-16

- Added session archive and restore, student deactivation and reactivation, and retained record history.
- Added schema version 2 with an offline SQLite migration and backup.
- Invalidated existing access and pending authentication when a student is deactivated.
- Added dismissible notifications, persistent checkpoint feedback and navigation to relevant page sections.

## 2026-11-14

- Added the passkey-based application alongside the older single-check-in implementation.
- Added account invitations, passkey registration and sign-in, and administrator-assisted recovery.
- Added professor-controlled START and END windows, rotating QR codes and independent verification deadlines.
- Added versioned campus boundaries, transactional checkpoint completion and attendance review.
- Added student attendance history, professor rosters and administrator account management.
- Added a Windows launcher for temporary mobile HTTPS access through Cloudflare.

See [local setup](docs/RUN_V3.md) for database upgrades and [deployment](docs/RUN_POSTGRES.md) for PostgreSQL configuration. The planned campus-scale workload has not been validated.
