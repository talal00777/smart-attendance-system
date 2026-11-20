# Security and privacy

The application combines short-lived QR codes, registered passkeys and a campus boundary check. These provide attendance evidence, but they do not prove continuous presence or prevent all forms of proxy attendance. This document describes the implemented controls and their limits; it is not an independent security audit.

## Accounts and passkeys

Accounts are provisioned by an operator or administrator. A single-use invitation permits registration of a passkey for that account. The institution must check the person's identity before issuing an invitation or approving recovery.

The server verifies each passkey response against its challenge, expected origin, relying-party ID and credential owner. Attendance requires fresh device user verification, even when the student is already signed in. Challenges are bound to their account and operation and cannot be reused for another attempt.

A passkey proves use of an enrolled credential. It does not identify a specific finger or establish that the person initially enrolled was the rightful account owner. Device verification can use a fingerprint, face or PIN, and synced passkeys may be available on more than one device. Shared unlock methods and deliberate cooperation remain risks.

Recovery revokes previous credentials, login sessions and unfinished attempts before issuing a replacement invitation. Operator shell and database access must be restricted because they can provision and recover accounts.

## QR codes and timing

QR tokens are unpredictable, expire within five seconds and belong to a specific session, stage and window. The server uses its own time rather than a timestamp supplied by the browser. Reopened windows do not accept tokens from an earlier window.

An accepted scan receives a separate completion deadline of less than 60 seconds. Normal QR expiry or window closure does not invalidate that accepted attempt. Successful completion consumes its authentication challenge and records the checkpoint atomically. Duplicate retries return the saved result.

Short validity reduces reuse of old screenshots. It cannot prevent someone from relaying a live token quickly enough to another student.

## Location

The server evaluates each sample against the boundary version recorded when the scan was accepted. It checks coordinate validity, reported accuracy and whether the uncertainty area fits within the boundary. Missing or uncertain location remains retryable or subject to review; it does not automatically mark the student absent.

Browser coordinates and accuracy are client-reported data. A compromised or cooperating client can fabricate them. Being inside campus also does not establish presence in a particular classroom. A remote student who receives a live QR code, uses their own passkey and fabricates location may satisfy all baseline checks.

The application does not collect Wi-Fi access-point lists, cell-tower identifiers or continuous location history.

## Data handling

- Student coordinates are used for the current location calculation and are not stored by the attendance flow.
- Passkey public keys and credential metadata are stored; fingerprints, biometric templates and private keys are not.
- Attendance, checkpoint progress, derived location outcomes and review audit entries are retained.
- Configured campus coordinates describe the boundary, not a student's movement history.
- Invitations, usable QR tokens, authentication payloads and precise location must be kept out of shared logs and screenshots.

Do not put sensitive location or biometric details in free-text review notes. The institution must set retention periods for account, attendance and audit records. The cleanup command removes expired QR tokens, authentication challenges and rate counters; it does not implement a general records-retention policy.

## Permissions and transport

Students can view their permitted records and request review, but cannot change confirmed attendance. Assigned professors and administrators manage sessions and reviews within their permissions. Account provisioning, student deactivation and boundary management require administrator access. Changes are checked on the server and recorded where applicable.

Hosted use requires HTTPS and the configured application hostname. Modifying requests also require the expected origin. Browser resources are served locally, and response headers restrict framing, referrers and resource loading. A publicly accessible login page does not grant access to protected records.

Keep the database private and give repository, hosting and operator access only to authorised maintainers. The older bearer-token application is separate and must not be exposed as an alternative check-in route for this deployment.

## Before institutional use

Establish identity and recovery procedures, accessible alternatives, a review policy, retention periods and a backup/restore process. Review rate limits for a campus network where many students may share one public IP. Confirm behaviour on supported phones and browsers and measure the expected class-start and class-end traffic.

The planned 50,000-student workload has not been validated. A working small deployment does not establish capacity, failover behaviour or institutional readiness.
