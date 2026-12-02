# PostgreSQL deployment

The application supports PostgreSQL alongside the local SQLite backend. This guide covers configuration, initialization and importing an existing database. See [architecture](ARCHITECTURE.md) for transaction behaviour and [security and privacy](SECURITY_REVIEW.md) for deployment requirements.

## Runtime image

Build the image from the repository root:

```powershell
docker build -t smart-attendance:local .
```

The [Dockerfile](../Dockerfile) installs pinned [runtime dependencies](../requirements-production.txt), copies the application and starts Gunicorn as a non-root user. Local databases, secrets and development tools are excluded from the build context.

The server listens on `0.0.0.0`, using `PORT` or 8080 by default. It does not initialize the database or create accounts on startup. The image uses Linux; Windows local development uses the commands in the [local guide](RUN_V3.md).

## Environment variables

Configure these privately in the hosting service or deployment environment:

| Variable | Meaning |
|---|---|
| `ATTENDANCE_ENV=production` | Requires PostgreSQL and an explicit HTTPS origin; disables the development server and demo seeding |
| `ATTENDANCE_ORIGIN` | Exact public HTTPS origin, without a page path; also determines the passkey hostname |
| `ATTENDANCE_DATABASE_URL` | PostgreSQL connection URI |
| `ATTENDANCE_DB_SCHEMA` | Schema name; defaults to `public` |
| `PORT` | Listening port; defaults to `8080` |
| `WEB_CONCURRENCY` | Gunicorn workers; defaults to `2` |
| `WEB_THREADS` | Threads per worker; defaults to `4` |
| `ATTENDANCE_DB_POOL_MAX` | Maximum connections per worker; defaults to `8` |
| `ATTENDANCE_DB_POOL_MAX_WAITING` | Maximum queued pool requests; defaults to `64` |
| `ATTENDANCE_DB_POOL_TIMEOUT` | Connection acquisition timeout in seconds; defaults to `2` |
| `ATTENDANCE_DB_LOCK_TIMEOUT_MS` | Database lock timeout; defaults to `2000` |
| `ATTENDANCE_DB_STATEMENT_TIMEOUT_MS` | Statement timeout; defaults to `5000` |
| `TRUSTED_PROXY_IPS` | Explicit trusted upstream proxy IPs/CIDRs used to extract client IP from `X-Forwarded-For`; empty by default |
| `HEALTHCHECK_HOSTS` | Optional comma-separated probe hostnames allowed narrowly on `GET /health` and `GET /ready` only (for example `healthcheck.railway.app`); empty by default |
| `ATTENDANCE_INVITATION_TTL` | Default single-use invitation lifetime in seconds (`60..259200`); defaults to `900` |
| `ATTENDANCE_AUTH_RATE_LIMIT` | Per-minute public authentication limit per client IP; defaults to `120` |
| `ATTENDANCE_TELEMETRY_LOG` | Emit privacy-safe JSON route/status/latency lines to stderr (`1` in production by default; never logs IDs, tokens or coordinates) |
| `ATTENDANCE_AUTO_PRUNE_INTERVAL` | Opportunistic ephemeral cleanup interval in seconds; defaults to `300` (`0` disables) |

Keep the database on a private network and use verified TLS for remote database connections. Do not put a database URI containing credentials in source code, screenshots or command arguments.

Budget database connections across replicas and workers: replicas times workers times pool size, plus operational reserve. One worker, two threads and a pool of two connections are a starting point for a few testers, not a capacity guarantee. The 100-student by 500-class target still needs load measurements and infrastructure sizing.

## Initialize and provision

With the environment configured, run this command inside the application container or its deployment pre-start task:

```bash
python app_v3.py init-db
```

It creates schema version 5 in an empty compatible schema and preserves an existing current application database. It refuses incompatible schemas rather than overwriting tables. Future schema upgrades need a planned migration; `init-db` is not a general migration command.

Create the first administrator from a trusted operator shell:

```bash
python app_v3.py create-user --reference test-admin --name "Test Administrator" --role admin
```

Use the printed invitation within 15 minutes to register on the public HTTPS address. Provision subsequent accounts through the administrator interface. Do not put account creation in an automatically repeated deployment command.

For operational deployments, separate schema-maintenance privileges from the application's normal database privileges.

## Readiness and host configuration

Open these paths on the configured public origin:

- `/health` returns application liveness without querying the database.
- `/ready` checks database access and schema version, returning 503 if unavailable or incompatible.

Both endpoints enforce the configured hostname unless an explicit probe hostname is listed in `HEALTHCHECK_HOSTS` (narrowly scoped to `GET /health` and `GET /ready` only; all other routes strictly enforce `ATTENDANCE_ORIGIN`). For Railway's automatic probe, set `HEALTHCHECK_HOSTS=healthcheck.railway.app` and configure the platform Healthcheck Path to `/ready`.

Leave `TRUSTED_PROXY_IPS` empty unless you know the exact upstream proxy CIDR(s); never configure wide open ranges that allow arbitrary `X-Forwarded-For` spoofing. For multi-student campus deployments behind a shared Wi-Fi NAT, pin `TRUSTED_PROXY_IPS` to the platform proxy CIDR and review `ATTENDANCE_AUTH_RATE_LIMIT` alongside the per-account rate limits.

To run an isolated staging service inside a single hosting project without touching an existing `public` schema, either attach a separate PostgreSQL service or create an empty schema (`CREATE SCHEMA pilot_staging;`) and set `ATTENDANCE_DB_SCHEMA=pilot_staging` before running `python app_v3.py init-db`.

Set the service's target port to the same value as `PORT`. Use a stable HTTPS domain before registering passkeys. Database copying does not make credentials registered for another hostname valid on the new one; arrange controlled re-registration or recovery.

A successful readiness response confirms database connectivity and schema compatibility, not classroom capacity or an institutional security review.

## Upgrade an existing PostgreSQL installation

This version requires schema 5. Before upgrading a schema-2, schema-3, or schema-4 installation, take a PostgreSQL backup and verify that it can be restored. Stop application activity and use a maintenance window; old code must not continue writing while the migration runs.

Run the new image's management command against the intended database:

```bash
python app_v3.py migrate-db
```

The migration creates missing academic/pilot tables and adds nullable/defaulted columns (including `login_sessions.credential_id`) in one transaction. It preserves account IDs, credentials, attendance and audit history. Repeating the command on schema 5 makes no changes. Existing sessions remain unmapped until an administrator assigns them.

Start the new application only after migration succeeds, then check `/ready`, sign-in and historical attendance before creating courses. Keep the backup until those checks pass. A rollback requires the matching database backup and application version; redeploying older code alone is insufficient.

Do not replace the regular pre-deploy initialization command with an unattended migration on a running installation. Perform the first upgrade as a separate maintenance operation.

## Import an existing SQLite database

The importer accepts a v3 SQLite database at schema version 5 and an empty PostgreSQL destination. First:

1. Stop both source and destination applications.
2. Keep a verified backup of the source.
3. Confirm the destination connection and schema in the environment.
4. Confirm there are no application records in the destination.

Run from an environment that can access the offline source and the destination:

```bash
python scripts/import_postgres.py --source "ABSOLUTE_PATH_TO_SQLITE_DATABASE" --source-offline
```

Replace the path with the actual source file. The command does not stop either application for you.

Import reads a consistent source snapshot, copies records and public-key bytes, restores ordering sequences and verifies row counts and record digests before committing. The source remains read-only. A failed copy rolls back imported rows; destination schema initialization may already have occurred.

This is an offline transfer, not replication. Rehearse it with disposable data before a real cutover. Preserve the old database until the new installation and recovery plan have been checked.

## Errors and recovery

Pool exhaustion and lock failures return a retryable 503. Failed transactions roll back; the server does not automatically replay them. After a lost response, check the submitted result before retrying. An accepted attempt retains its original deadline.

Use PostgreSQL backup tools or the hosting provider's backup facilities, store backups outside the application container and verify that they can be restored. An application restart should retain records in PostgreSQL; deleting its database volume does not.

Before real-student use, establish retention, backup and recovery objectives, supported-device procedures, rate limits and attendance review policy. The current default authentication rate limit is per public IP, so shared campus networks need particular attention.
