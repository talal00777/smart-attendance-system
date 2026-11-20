# Mobile HTTPS setup

Passkeys and camera access on a phone require a trusted HTTPS origin. The Windows launcher creates a temporary Cloudflare Quick Tunnel for trying the local application on Android without a USB connection or certificate installation.

Each launch creates a new URL and a separate SQLite database with synthetic accounts. Use a stable hosted domain for ongoing client access; temporary tunnel URLs and their passkeys do not carry over between launches.

## First launch

Install the Python dependencies using the [local setup guide](RUN_V3.md). From the project root, check the launcher prerequisites:

```powershell
.\.venv\Scripts\python.exe scripts/mobile_https.py --check
```

This check does not download software or start a tunnel. To download the Cloudflare executable and start the application:

```powershell
.\.venv\Scripts\python.exe scripts/mobile_https.py --download --start
```

This contacts Cloudflare's release service, downloads the Windows executable into the local tools directory and verifies its published SHA-256 digest. The tunnel makes the test application's URL publicly reachable. Invitations, passkeys and role permissions still control application access; the URL itself is not an access credential.

App requests, including location submissions, pass through Cloudflare. Use synthetic accounts and obtain any required permission before exposing a local service.

## Later launches

Reuse the downloaded executable with:

```powershell
.\start-mobile-https.cmd
```

Or run the Python launcher directly:

```powershell
.\.venv\Scripts\python.exe scripts/mobile_https.py --start
```

Keep the terminal open and the computer awake while testing. The launcher starts the backend on a free loopback port, configures the generated HTTPS origin and checks it before printing the URL and fresh invitations. It ignores inherited PostgreSQL settings and does not modify the default local database.

Press **Ctrl+C** when finished. The launcher stops its own backend and tunnel processes. Previous demo databases remain on disk, but a new launch uses a new database and hostname. Invitations appear only in the invoking terminal; keep them private.

## Use the application on Android

1. Open the printed HTTPS URL in a normal Chrome tab. It should load without a certificate warning.
2. Register an account with its invitation and the phone's passkey provider.
3. As administrator, configure the boundary and provision any additional test accounts.
4. As professor, create a session and enrol the student.
5. Display the professor's QR code on another screen. Sign in as the student on the phone, allow camera and location access, and complete each checkpoint.

Both devices need internet access, but they do not need to share Wi-Fi. Router port forwarding is unnecessary. If the laptop has no suitable authenticator, use a supported cross-device passkey flow or another device for the professor account. HTTPS does not add authenticator hardware to a computer.

## Connection problems

### Cloudflare error 1033

This usually means the tunnel connector is unavailable. Check that the launcher is still running and the computer is awake and online. If it stopped, launch it again and use the newly printed URL and invitations. Refreshing an old URL does not restore a stopped connector.

### DNS lookup failure

Some networks may not resolve a newly issued tunnel name immediately. The launcher's health check can retry through Cloudflare DNS-over-HTTPS for that hostname while preserving TLS certificate verification. It does not change Windows DNS settings. A phone can still have a separate DNS problem; trying mobile data helps distinguish it from an application failure.

### Passkey registration fails

Use the current tunnel URL and an unexpired invitation. Passkeys registered under an earlier tunnel hostname will not work under a new one. Check the browser error and elapsed time before recovering an account. See the [passkey troubleshooting guide](RUN_V3.md#passkey-timeout-or-cancellation).

## Limits

The launcher is intended for temporary testing. It does not install a background service, change system certificates or configure router forwarding. A failed checksum or HTTPS health check prevents startup from continuing.

For persistent access, use a stable HTTPS origin and PostgreSQL as described in the [deployment guide](RUN_POSTGRES.md).
