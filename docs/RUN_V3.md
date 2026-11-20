# Local setup and account management

This guide runs the current application with SQLite on a Windows development machine. For a hosted installation, use the [PostgreSQL guide](RUN_POSTGRES.md).

## Install dependencies

Use Python 3.12 or newer. From the project root in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-production.txt
```

Existing installations can reuse their virtual environment. The runtime dependency file also includes Gunicorn for Linux hosting; the local Windows commands below use Flask's development server instead.

The QR scanner is already included under [static/vendor](../static/vendor/). Node.js is not required to run the application. To refresh the scanner package, use the pinned [npm lockfile](../package-lock.json) and follow its [asset notes](../static/vendor/README.md).

## Start a fresh local database

Local defaults select SQLite and `http://localhost:5000`. If this PowerShell session was used for hosted configuration, remove those overrides before creating a local demo:

```powershell
Remove-Item Env:ATTENDANCE_DATABASE_URL -ErrorAction SilentlyContinue
Remove-Item Env:ATTENDANCE_ENV -ErrorAction SilentlyContinue
Remove-Item Env:ATTENDANCE_ORIGIN -ErrorAction SilentlyContinue
Remove-Item Env:ATTENDANCE_V3_DATABASE -ErrorAction SilentlyContinue
```

Then run:

```powershell
.\.venv\Scripts\python.exe app_v3.py init-db
.\.venv\Scripts\python.exe app_v3.py demo
.\.venv\Scripts\python.exe app_v3.py run
```

Open **http://localhost:5000/** using that exact hostname. The default database is stored under the local instance directory. Initialization preserves existing records and rejects an incompatible database. If it reports that migration is required, follow the upgrade instructions below.

Run `demo` only once per fresh database. It creates `demo-admin`, `demo-professor` and `demo-student` and prints a single-use invitation for each. Invitations expire after 15 minutes. Keep them out of shared logs and screenshots.

The development server binds to loopback by default. Do not expose it directly to the internet. Phone access needs [trusted HTTPS](HTTPS_SETUP.md).

## Register accounts and record attendance

1. Open separate browser profiles for the three roles, or sign out before switching accounts.
2. In **Register your device**, enter the account's invitation and register a passkey. Device verification may use a fingerprint, face or PIN.
3. As administrator, save a campus boundary with a label, centre coordinates, radius and maximum uncertainty. Use the location of the intended test area.
4. As professor, create a class session, open **Manage session** and enrol `demo-student`.
5. Choose a START duration, open the checkpoint and display its QR code.
6. As student, select **Open camera** and scan the displayed code. After acceptance, finish device verification and the location request in under 60 seconds. START alone shows progress, not completed attendance.
7. Close START when ready. Open END and repeat the scan. Both successful checkpoints produce `PRESENT` and `ON_TIME`.

END alone can produce `PRESENT` and `LATE` after START has closed and outstanding START attempts have resolved. Technical problems may require review. Students can request review; only authorised staff can save a correction with a reason.

**Close** stops new scans while accepted attempts keep their deadlines. **Cancel attempts** also prevents unfinished attempts from completing. A boundary edit applies to new attempts; existing attempts retain their original boundary version.

## Manage accounts and sessions

Administrators use **Provision an account** to create additional users and invitations. Issue invitations shortly before registration. For an expired invitation or lost passkey, use **Credential recovery** after checking the person's identity. Recovery revokes the account's old credentials, login sessions and unfinished attempts.

Administrators can deactivate or reactivate a student from **Student accounts**, with a reason. Deactivation blocks access and retains attendance history. Reactivation requires a new sign-in. Staff deactivation and permanent deletion are not available.

Archive a session after its windows have closed and live attempts have finished. Archived sessions remain available through the session filters. Restoring a session does not reopen checkpoints or revive old tokens.

## Console provisioning and recovery

An operator with trusted shell access can create an account:

```powershell
.\.venv\Scripts\python.exe app_v3.py create-user --reference student-test --name "Test Student" --role student
```

For an existing account, after an identity check:

```powershell
.\.venv\Scripts\python.exe app_v3.py recover-user --reference demo-admin --identity-checked --reason "Identity checked by the account administrator"
```

Both commands print a 15-minute invitation. Recovery is also the route for an expired initial invitation; do not create a duplicate account with the same reference.

## Upgrade an existing v3 database

Stop the backend using the database before upgrading. For the default local database:

```powershell
.\.venv\Scripts\python.exe app_v3.py migrate-db
.\.venv\Scripts\python.exe app_v3.py run
```

Migration upgrades schema 1 to 2 in a transaction and creates a SQLite backup beside the selected database. Running it on schema 2 makes no changes. Backups contain account and attendance data and should remain private.

For another database, set `ATTENDANCE_V3_DATABASE` to its exact path before running the command. Preserve the matching `ATTENDANCE_ORIGIN` when restarting, because passkeys belong to that hostname. Do not use the legacy entry point for this upgrade.

## Configuration

| Setting | Default or behaviour |
|---|---|
| `ATTENDANCE_V3_DATABASE` | SQLite database under the local instance directory |
| `ATTENDANCE_ORIGIN` | `http://localhost:5000`; also determines the passkey relying-party hostname |
| `ATTENDANCE_DATABASE_URL` | Selects PostgreSQL when set |
| `ATTENDANCE_ENV` | `development`; hosted mode uses `production` |
| Checkpoint duration | Selected by the professor, from 1 second to 24 hours |
| QR validity | At most 5 seconds |
| Accepted attempt | Must finish before acceptance plus 60 seconds |
| Login session | 8 hours |
| Invitation | Single-use, valid for 15 minutes |
| Rate limits | 120 per minute per public authentication operation/IP; 30 per minute per student redemption/completion operation |

Review rate limits before campus use, especially where many users share a public IP. For another local port, set the same port in `ATTENDANCE_ORIGIN` and pass it to `run --port`.

## Troubleshooting

### Invalid host

Open the exact URL configured in `ATTENDANCE_ORIGIN`. With the defaults, `http://127.0.0.1:5000` is not interchangeable with `http://localhost:5000`.

### Passkey timeout or cancellation

?The operation either timed out or was not allowed? is a general browser error. It does not mean a fingerprint was rejected. Check the operation and elapsed time shown by the interface, use the current HTTPS address and keep the tab in the foreground. Complete any device passkey-provider setup before retrying.

An unused, unexpired invitation can be retried. A successful registration requires sign-in with that credential; do not repeatedly recover an account just because a device prompt appeared.

### Location not confirmed

As administrator, use **Check this boundary on this device** to preview the form's boundary against one location sample. The preview stays in the browser and does not submit attendance. Save intentional boundary changes separately, then scan a fresh QR as the student.

Attendance uses a new sample and the saved boundary, so its accuracy can differ from the preview. The uncertainty area must fit inside the boundary and meet the accuracy limit. Permission denial, unavailable location and an overlapping boundary need retry or review.

### QR image not detected

A decoding error means no token reached the server. Use an image containing the entire QR code and its white border. A clearly decoded but expired token produces a different server response.

The display hides expired codes and retries temporary refresh failures. A student's 60-second timeout does not close the professor's window.

## Routine cleanup

Run the following against the intended database to remove expired QR tokens, authentication challenges and old rate counters:

```powershell
.\.venv\Scripts\python.exe app_v3.py prune-ephemeral
```

This does not delete attendance or audit records. Set institution-specific retention and backup procedures before using real student data. See [security and privacy](SECURITY_REVIEW.md).
