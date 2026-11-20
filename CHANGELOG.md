# Changelog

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
