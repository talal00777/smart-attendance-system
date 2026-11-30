# Architecture

The application uses a Flask API, a browser interface and either SQLite or PostgreSQL. [app_v3.py](../app_v3.py) creates the application and exposes its management commands. [wsgi.py](../wsgi.py) is the hosted entry point; [Gunicorn](../gunicorn.conf.py) runs it inside the deployment image. Legacy bearer-token check-in routes are not registered in this application.

## Components

| Component | Responsibility |
|---|---|
| [Authentication](../attendance/v3/auth.py) | Invitations, passkey registration and sign-in, login sessions and credential recovery |
| [Checkpoint service](../attendance/v3/attendance.py) | QR redemption, verification attempts, checkpoint completion and attendance calculation |
| [Academic management](../attendance/v3/academics.py) | Semesters, courses, offerings, rosters, summaries and registers |
| [Management API](../attendance/v3/management.py) | Accounts, multi-zone boundaries, sessions, enrolment, review, cancellation, archiving and audit viewer |
| [Bulk & export API](../attendance/v3/bulk_export.py) | Bulk CSV provisioning/enrolment, bounded/rate-limited/streamed formula-safe CSV exports and lazy self-service personal-data export |
| [Audit events registry](../attendance/v3/audit_events.py) | Shared canonical audit action names and category mappings across recording and filtering |
| [Protocol & retention helpers](../attendance/v3/adapters.py) | Opt-in OIDC SSO / IMS LTI 1.3 verification seams; coordinated opt-in retention lifecycle in [retention.py](../attendance/v3/retention.py) |
| [Timing helpers](../attendance/checkpoints.py) | Window boundaries, QR expiry and accepted-attempt deadlines |
| [Geofence calculation](../attendance/geo.py) | Unified circle and GeoJSON polygon distance/uncertainty evaluation for a single sample |
| [Database layer](../attendance/v3/db.py) | Connections, transactions, read snapshots and schema management |
| [PostgreSQL adapter](../attendance/v3/postgres.py) | Connection pools, parameter binding and transaction locks |
| [Browser interface](../static/v3.js) | Role-specific controls, QR scanning, passkey prompts and results |

The browser collects input and displays results. The server checks permissions, credential ownership, timing and location before recording attendance.

## Academic structure

Catalogue courses are offered in a semester and section, with one responsible professor per offering. Course enrolment records hold current membership; session enrolments retain the roster used for each class. Creating a course session copies the active roster in the same transaction. Class dates are validated against the semester date range and do not automatically open checkpoints.

Administrators create semesters, catalogue courses and offerings and assign professors. Assigned professors and administrators manage offering rosters and new sessions. Students see their own records. After professor reassignment, future sessions use the new owner while existing sessions keep their original owner and permissions. A former professor can still reach their historical sessions but cannot manage the current offering roster.

The [course interface](../static/courses.js) provides dashboard navigation and direct links. Course filters and selected sessions are stored in URLs, while records remain in the database. Returning to a URL always rechecks account permissions. Login expiry and checkpoint authentication are unchanged.

Course summaries derive unresolved results using the same timing and review conditions as session attendance. Late is included in present. Incomplete records remain separate from reviewed absence; no official attendance percentage is calculated. Summary queries group a bounded page of offerings. Course overviews compute totals over the full authorised dataset and paginate both student rows and class sessions. Registers return at most 25 students and 10 class dates per request; CSV and personal exports enforce bounded limits, dedicated rate/concurrency caps, lazy section loading, and database connection release before chunked streaming.

## Checkpoint flow

1. A signed-in professor opens a START or END window for their session.
2. The server issues a session- and stage-specific QR token. The display refreshes every four seconds; token validity is at most five seconds and cannot extend past the window's closing time.
3. A signed-in student submits the token. The server validates the token, enrolment, window and current time.
4. The server creates an attempt bound to the student, login context, session, stage and current boundary version. It records the acceptance time and a deadline 60 seconds later.
5. The browser requests a fresh passkey assertion, then a location sample.
6. The server verifies the assertion, user verification, credential ownership, attempt status, deadline and geofence result.
7. A successful transaction consumes the challenge, records the checkpoint and updates attendance. A retry of an already successful attempt returns the existing result.

The classroom QR is shared: one student's scan does not consume it for everyone. Each student's authentication challenge is separate and single-use.

## Timing

There are three independent clocks:

| Clock | Enforcement |
|---|---|
| Professor's acceptance window | New scans are accepted from opening time up to, but not including, closing time |
| QR validity | A token expires within five seconds, or sooner if its window closes |
| Accepted attempt | Completion must commit strictly before acceptance time plus 60 seconds |

Normal window closure stops new scans but allows accepted attempts to finish before their deadlines. Explicit cancellation stops those attempts. A retry or window extension does not reset an attempt's deadline. Reopening a checkpoint creates a new window identity and new QR tokens.

## Attendance records

Checkpoint progress, attendance state and timing are separate fields. Both successful checkpoints produce `PRESENT` with `ON_TIME`. END alone can produce `PRESENT` with `LATE`, but classification waits while START is open or an eligible START attempt is unresolved. Technical problems affecting a missing START can require review.

START alone remains incomplete. The application does not infer absence or misconduct from a missing check, failed device prompt or uncertain location. Confirmed records can be corrected only through an authorised review with a reason and audit entry.

## Storage and concurrency

[SQLite](../attendance/v3/schema.sql) is the default local backend. Setting `ATTENDANCE_DATABASE_URL` selects [PostgreSQL](../attendance/v3/schema_postgres.sql). Both use schema version 5, bind login sessions to their authenticating passkey (`credential_id`), and enforce one cryptographic checkpoint per student/session/stage, separate audited in-person fallback evidence, and one attendance record per student/session.

SQLite serializes writes with `BEGIN IMMEDIATE`. PostgreSQL uses a bounded connection pool per worker and transaction-scoped advisory locks in canonical order (`user` sorted by ID -> `challenge` -> `academic:structure` -> `offering` -> `session`). Session creation, course enrolment and QR issuance take shared locks rather than stalling concurrent classes or students; administrative archive operations take exclusive structure locks. Mutable state is read again after acquiring the relevant lock. Dashboard and roster reads use consistent batched read-only snapshots.

PostgreSQL supplies the server clock for hosted timing checks. Pool and lock failures produce retryable errors rather than automatic absence. Transactions are not automatically replayed.

Dashboard reads use consistent read-only snapshots. When a time-driven attendance transition needs saving, the application recalculates it inside a write transaction. Browser refreshes pause when the page is hidden or offline, use jitter and backoff, and do not overlap.

## Boundary versions and privacy

Administrators configure named campus or building boundary zones using either a circle or a GeoJSON polygon, along with an accuracy limit. Offerings and sessions can inherit the default campus zone or select a specific zone. Each accepted attempt keeps the boundary version in effect at acceptance, so an edit cannot change an in-progress result.

For circles (`d + a <= r` inside, `d - a > r` outside) and polygons (validated non-self-intersecting bounded rings projected onto a fixed 3D spherical-centroid local tangent plane with spherical envelope rejection before planar edge evaluation; inside with edge distance `>= a`, outside with edge distance `> a`), an uncertainty area overlapping the boundary edge requires review. Samples exceeding the accuracy limit are not accepted as confidently inside.

Raw student coordinates are evaluated transiently. Stored records contain derived location outcomes, not movement history. Passkey storage contains public keys and credential metadata; biometric data and private keys remain outside the application.

## Record management

Semesters, courses and offerings can be archived after descendant windows and live attempts end. Archived parents block new activity while retaining history and authorised review. Restoring a parent does not reopen old windows.

Sessions can be archived after their acceptance windows and live attempts have ended. Archive retains attendance and review history; restore does not revive old tokens or attempts.

Administrators can deactivate student, professor or administrator accounts with a recorded reason (with self-deactivation and last-active-administrator protection). Deactivation revokes access, invalidates invitations and cancels unfinished verification while preserving history. Reactivation requires a fresh sign-in. Permanent deletion is not implemented.

Existing schema-1/2/3/4 SQLite and schema-2/3/4 PostgreSQL databases require an offline migration. Unmapped sessions retain their IDs, owners and records under Existing sessions. Administrators can map an idle session to an offering with a matching professor and course membership for every enrolled student.

## Deployment boundaries

Hosted startup requires PostgreSQL and an explicit HTTPS origin. Requests must match the configured host, and modifying requests must carry the expected origin. The image does not run migrations or seed users automatically.

`/health` checks whether the app is responding. `/ready` also checks database access and schema compatibility. Both require the configured hostname unless an explicit probe hostname is allowlisted via `HEALTHCHECK_HOSTS`. See [deployment](RUN_POSTGRES.md) for operational details and [security and privacy](SECURITY_REVIEW.md) for assurance limits.
