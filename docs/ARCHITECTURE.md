# Architecture

The application uses a Flask API, a browser interface and either SQLite or PostgreSQL. [app_v3.py](../app_v3.py) creates the application and exposes its management commands. [wsgi.py](../wsgi.py) is the hosted entry point; [Gunicorn](../gunicorn.conf.py) runs it inside the deployment image.

The older [app.py](../app.py) is a separate application. Its bearer-token check-in route is not registered in the current application.

## Components

| Component | Responsibility |
|---|---|
| [Authentication](../attendance/v3/auth.py) | Invitations, passkey registration and sign-in, login sessions and credential recovery |
| [Checkpoint service](../attendance/v3/attendance.py) | QR redemption, verification attempts, checkpoint completion and attendance calculation |
| [Management API](../attendance/v3/management.py) | Accounts, campus boundaries, sessions, enrolment, review and archiving |
| [Timing helpers](../attendance/checkpoints.py) | Window boundaries, QR expiry and accepted-attempt deadlines |
| [Geofence calculation](../attendance/geo.py) | Distance and uncertainty for a single location sample |
| [Database layer](../attendance/v3/db.py) | Connections, transactions, read snapshots and schema management |
| [PostgreSQL adapter](../attendance/v3/postgres.py) | Connection pools, parameter binding and transaction locks |
| [Browser interface](../static/v3.js) | Role-specific controls, QR scanning, passkey prompts and results |

The browser collects input and displays results. The server checks permissions, credential ownership, timing and location before recording attendance.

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

[SQLite](../attendance/v3/schema.sql) is the default local backend. Setting `ATTENDANCE_DATABASE_URL` selects [PostgreSQL](../attendance/v3/schema_postgres.sql). Both use schema version 2 and enforce one successful checkpoint per student/session/stage and one attendance record per student/session.

SQLite serializes writes with `BEGIN IMMEDIATE`. PostgreSQL uses a bounded connection pool per worker and transaction-scoped locks. Account and challenge locks protect authentication changes. Shared class locks allow different students to complete concurrently; management operations take exclusive class locks. Mutable state is read again after acquiring the relevant lock.

PostgreSQL supplies the server clock for hosted timing checks. Pool and lock failures produce retryable errors rather than automatic absence. Transactions are not automatically replayed.

Dashboard reads use consistent read-only snapshots. When a time-driven attendance transition needs saving, the application recalculates it inside a write transaction. Browser refreshes pause when the page is hidden or offline, use jitter and backoff, and do not overlap.

## Boundary versions and privacy

Administrators configure a circular campus boundary and an accuracy limit. Each accepted attempt keeps the boundary version in effect at acceptance, so an edit cannot change an in-progress result.

For distance `d`, reported accuracy `a` and radius `r`, `d + a <= r` is inside and `d - a > r` is outside. An uncertainty area that overlaps the edge requires review. Samples exceeding the accuracy limit are not accepted as confidently inside.

Raw student coordinates are evaluated transiently. Stored records contain derived location outcomes, not movement history. Passkey storage contains public keys and credential metadata; biometric data and private keys remain outside the application.

## Record management

Sessions can be archived after their acceptance windows and live attempts have ended. Archive retains attendance and review history; restore does not revive old tokens or attempts.

Administrators can deactivate students with a recorded reason. Deactivation revokes access, invalidates invitations and cancels unfinished verification while preserving history. Reactivation requires a fresh sign-in. Permanent deletion and staff deactivation are not implemented.

## Deployment boundaries

Hosted startup requires PostgreSQL and an explicit HTTPS origin. Requests must match the configured host, and modifying requests must carry the expected origin. The image does not run migrations or seed users automatically.

`/health` checks whether the app is responding. `/ready` also checks database access and schema compatibility. Both require the configured hostname. See [deployment](RUN_POSTGRES.md) for operational details and [security and privacy](SECURITY_REVIEW.md) for assurance limits.
