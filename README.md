# Smart Attendance System

Smart Attendance is a university attendance web application. Professors display a rotating QR code at two checkpoints, and students scan it with their phones. Each scan requires a registered passkey and a location check against the configured campus boundary.

The application runs on Flask with SQLite for local use or PostgreSQL for hosted deployments. Students have a course dashboard for each semester. Professors manage their assigned courses, rosters and class sessions. Administrators maintain the course catalogue, semester offerings and account access.

## Courses and semesters

A catalogue course can be offered in several semesters and sections. Each offering has one responsible professor and a reusable student roster. A professor can teach several offerings, and a student can take several courses. New class sessions copy the offering roster; later membership changes preserve earlier records.

Students can view their own history and request corrections. Professors can view a paginated course register and review attendance for sessions they own. Records survive refresh, sign-in and application restart.

## How attendance works

1. A professor opens the START checkpoint and chooses its duration.
2. A student signs in, scans the current QR code and completes device and location verification.
3. The professor opens END when the class is ready for its second checkpoint.
4. Both successful checkpoints produce `PRESENT` with `ON_TIME`. END alone can produce `PRESENT` with `LATE` once START has closed and outstanding START attempts have resolved. Technical problems can require review.

QR codes expire within five seconds. Once the server accepts a scan, the student has less than 60 seconds to complete verification. QR rotation and normal checkpoint closure do not shorten that deadline. START alone remains incomplete; missing checks do not automatically create an absence.

## Features

- Single-use account invitations (15 minutes to 72 hours), bulk CSV provisioning, passkey sign-in, multi-device enrolment with individual key revocation, and administrator-assisted recovery.
- Separate student, professor (including co-instructors and teaching assistants) and administrator permissions, plus account deactivation across roles with last-administrator protection.
- Camera and image scanning, fullscreen lecture-hall projector QR display with live verified-student counts and countdown timers.
- Multi-zone versioned campus boundaries (circles and GeoJSON polygons) assignable per course offering or class session.
- Audited attendance review, structured in-person accessibility/device fallback verification, explicit session cancellation, and a paginated administrator audit viewer.
- Semester filters, course summaries, bounded course registers, bulk CSV roster import, formula-safe CSV exports, and student self-service personal-data export.
- Course rosters, academic archive/restore, edit workflows, PostgreSQL connection pooling, trusted-proxy rate limiting, automated ephemeral cleanup, and opt-in OIDC SSO / IMS LTI 1.3 protocol adapters.

## Run locally

Use Python 3.12 or newer and a project-local virtual environment. From the project root in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-production.txt
.\.venv\Scripts\python.exe app_v3.py init-db
.\.venv\Scripts\python.exe app_v3.py demo
.\.venv\Scripts\python.exe app_v3.py run
```

Open **http://localhost:5000/**. Run `demo` only once per fresh development database. It prints invitations for an administrator, professor and student; each invitation expires after 15 minutes by default. Existing installations can reuse their virtual environment and accounts, but schema-1/2/3 databases must be migrated offline before starting this version. See the [upgrade instructions](docs/RUN_V3.md#upgrade-an-existing-v3-database).

The [local setup guide](docs/RUN_V3.md) covers registration, session management, database upgrades and troubleshooting. For phone access, use [trusted HTTPS](docs/HTTPS_SETUP.md). A plain HTTP address on your local network is not sufficient for mobile passkeys.

Demo accounts start with no assigned courses. Use Administration to create a semester and course offering, assign the professor, then enrol the student once in that offering. Older standalone classes remain under Existing sessions.

## Deployment

The [Dockerfile](Dockerfile) starts the application with Gunicorn. Hosted deployments require PostgreSQL and a stable HTTPS origin. Database initialization and account provisioning are separate commands; starting the web server does not create accounts.

Follow the [PostgreSQL deployment guide](docs/RUN_POSTGRES.md) for configuration, readiness checks and importing an existing database. The intended workload is 100 students per class across 500 simultaneous classes, but that capacity has not been validated. A small functional deployment should not be treated as evidence of campus-scale performance.

## Privacy and limitations

The attendance flow evaluates student coordinates without storing them. It stores passkey public keys and credential metadata, not fingerprints or private keys. Location is requested during verification, not tracked continuously.

Passkeys verify use of an enrolled credential. Device verification may use a fingerprint, face or PIN. Browser coordinates can be falsified, live QR codes can be relayed, and two checkpoints cannot establish continuous classroom presence. See [security and privacy](docs/SECURITY_REVIEW.md) for the controls and remaining limitations.

Use synthetic accounts for evaluation. Before using real student records, the institution must establish identity checks, review procedures, retention periods, supported devices and operating requirements.

## Documentation

- [Local setup and account management](docs/RUN_V3.md)
- [PostgreSQL and deployment](docs/RUN_POSTGRES.md)
- [Mobile HTTPS setup](docs/HTTPS_SETUP.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Security and privacy](docs/SECURITY_REVIEW.md)
- [Changelog](CHANGELOG.md)

The application entry point is [app_v3.py](app_v3.py). Hosted deployments run through [wsgi.py](wsgi.py) and Gunicorn.
