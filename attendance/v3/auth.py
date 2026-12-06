import io
import json
import re
import sqlite3

from flask import Blueprint, current_app, g, jsonify, request
import qrcode
import qrcode.image.svg
from webauthn import (generate_registration_options, verify_registration_response,
                      generate_authentication_options, verify_authentication_response, options_to_json)
from webauthn.helpers import bytes_to_base64url, base64url_to_bytes
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, ResidentKeyRequirement,
                                     UserVerificationRequirement, PublicKeyCredentialDescriptor)

from .audit_events import (
    ADDITIONAL_DEVICE_INVITED,
    CREDENTIAL_REVOKED,
    INVITATION_CREATED,
    LOGIN_INVALIDATION_ACTIONS,
    PASSKEY_REGISTERED,
    USER_CREATED,
)
from .common import ApiError, audit, body, client_ip, digest, limited, now, require_user, text, uid
from .db import read_snapshot, transaction, lock_resource

auth = Blueprint('v3_auth', __name__, url_prefix='/api/v3')


def invite_user(db, user_id, actor_id=None, ttl=None, purpose='initial', stamp=None):
    if purpose not in ('initial', 'recovery', 'additional_device'):
        raise ApiError('Invalid invitation purpose.')
    if ttl is None:
        ttl = int(current_app.config.get('INVITATION_TTL_SECONDS', 900))
    if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or not 60 <= ttl <= 604800:
        raise ApiError('Invitation lifetime must be between 60 and 604800 seconds.')
    lock_resource(db, 'user', user_id)
    token = uid()
    stamp = now() if stamp is None else stamp
    db.execute('UPDATE invitations SET used_at=? WHERE user_id=? AND used_at IS NULL', (stamp, user_id))
    db.execute('INSERT INTO invitations(hash,user_id,expires_at,used_at,created_at,purpose) VALUES(?,?,?,NULL,?,?)',
               (digest(token), user_id, stamp + ttl, stamp, purpose))
    audit(db, actor_id, INVITATION_CREATED, user_id, {'purpose': purpose, 'ttl_seconds': int(ttl)}, stamp=stamp)
    return token


def create_user(db, reference, name, role, actor_id=None, ttl=None, stamp=None, programme_id=None):
    if role not in ('student', 'professor', 'admin'):
        raise ApiError('Invalid role.')
    if isinstance(programme_id, str):
        programme_id = programme_id.strip() or None
    elif programme_id is not None:
        raise ApiError('programme_id must be text.')
    if programme_id is not None:
        if role != 'student':
            raise ApiError('Only student accounts can be assigned to a programme.')
        if db.execute('SELECT 1 FROM programmes WHERE id=? AND archived_at IS NULL', (programme_id,)).fetchone() is None:
            raise ApiError('Select an active programme.')
    identifier = uid()
    stamp = now() if stamp is None else stamp
    db.execute('INSERT INTO users(id,reference,name,role,created_at,programme_id) VALUES(?,?,?,?,?,?)',
               (identifier, reference, name, role, stamp, programme_id))
    details = {'role': role}
    if programme_id is not None:
        details['programme_id'] = programme_id
    audit(db, actor_id, USER_CREATED, identifier, details, stamp=stamp)
    return identifier, invite_user(db, identifier, actor_id, ttl=ttl, purpose='initial', stamp=stamp)


def auth_options(db, user_id, challenge=None, timeout=60000):
    credentials = db.execute('SELECT id FROM credentials WHERE user_id=? AND revoked=0', (user_id,)).fetchall()
    if not credentials:
        raise ApiError('No active passkey. Contact the authorised operator.', 409, 'ENROLMENT_REQUIRED')
    return generate_authentication_options(
        rp_id=current_app.config['RP_ID'], challenge=challenge, timeout=timeout,
        user_verification=UserVerificationRequirement.REQUIRED,
        allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c['id'])) for c in credentials],
    )


def verify_assertion(db, assertion, challenge, user_id=None, stamp=None, *, return_credential=False):
    if not isinstance(assertion, dict) or not isinstance(assertion.get('id'), str):
        raise ApiError('Invalid passkey assertion.', 400, 'VERIFICATION_FAILED')
    owner = db.execute('SELECT user_id FROM credentials WHERE id=?', (assertion['id'],)).fetchone()
    if owner is not None and user_id is not None and owner['user_id'] != user_id:
        raise ApiError('Passkey does not belong to this active account.', 403, 'VERIFICATION_FAILED')
    if owner is not None:
        lock_resource(db, 'user', owner['user_id'])
    credential = db.execute('''SELECT c.* FROM credentials c JOIN users u ON u.id=c.user_id
        WHERE c.id=? AND c.revoked=0 AND u.active=1''', (assertion['id'],)).fetchone()
    if credential is None or user_id is not None and credential['user_id'] != user_id:
        raise ApiError('Passkey does not belong to this active account.', 403, 'VERIFICATION_FAILED')
    try:
        handle = assertion.get('response', {}).get('userHandle')
        if handle is not None and base64url_to_bytes(handle) != credential['user_id'].encode():
            raise ValueError('Wrong user handle')
        verified = verify_authentication_response(
            credential=assertion, expected_challenge=challenge,
            expected_rp_id=current_app.config['RP_ID'], expected_origin=current_app.config['ORIGIN'],
            credential_public_key=bytes(credential['public_key']),
            credential_current_sign_count=credential['sign_count'], require_user_verification=True,
        )
    except Exception as exc:
        g._error_reason = type(exc).__name__[:40]
        raise ApiError('Passkey verification failed. Retry or request help; no absence was created.',
                       400, 'VERIFICATION_FAILED') from exc
    used_at = now() if stamp is None else stamp
    db.execute('UPDATE credentials SET sign_count=?,backed_up=?,last_used_at=? WHERE id=?',
               (verified.new_sign_count, int(verified.credential_backed_up), used_at, credential['id']))
    return (credential['user_id'], credential['id']) if return_credential else credential['user_id']


def new_login(db, user_id, stamp=None, credential_id=None):
    token, csrf = uid(), uid()
    stamp = now() if stamp is None else stamp
    old = request.cookies.get('attendance_session')
    if old:
        # Keep hash rows for attempt foreign keys, but revoke their validity.
        db.execute('UPDATE login_sessions SET expires_at=CASE WHEN expires_at<? THEN expires_at ELSE ? END WHERE hash=?',
                   (stamp, stamp, digest(old)))
    db.execute('INSERT INTO login_sessions(hash,user_id,csrf_hash,expires_at,created_at,credential_id) VALUES(?,?,?,?,?,?)',
               (digest(token), user_id, digest(csrf), stamp + current_app.config['LOGIN_TTL'], stamp, credential_id))
    response = jsonify({'ok': True, 'csrf': csrf})
    secure = current_app.config['ORIGIN'].startswith('https://')
    response.set_cookie('attendance_session', token, httponly=True, secure=secure, samesite='Strict',
                        max_age=current_app.config['LOGIN_TTL'])
    response.set_cookie('attendance_csrf', csrf, httponly=False, secure=secure, samesite='Strict',
                        max_age=current_app.config['LOGIN_TTL'])
    return response


@auth.post('/auth/register/options')
def register_options():
    limited('registration', client_ip(), current_app.config['AUTH_RATE_LIMIT'])
    data = body()
    invitation_hash = digest(text(data, 'invitation', 200))
    limited('registration-invite', invitation_hash, current_app.config['ACCOUNT_AUTH_RATE_LIMIT'])
    with transaction() as db:
        stamp = now()
        row = db.execute('''SELECT i.*,u.reference,u.name FROM invitations i JOIN users u ON u.id=i.user_id
            WHERE i.hash=? AND i.used_at IS NULL AND i.expires_at>? AND u.active=1''',
            (invitation_hash, stamp)).fetchone()
        if row is None:
            raise ApiError('Invitation is invalid or expired. Contact your authorised operator.', 400, 'INVALID_INVITATION')
        lock_resource(db, 'user', row['user_id'])
        stamp = now()
        row = db.execute('''SELECT i.*,u.reference,u.name FROM invitations i JOIN users u ON u.id=i.user_id
            WHERE i.hash=? AND i.used_at IS NULL AND i.expires_at>? AND u.active=1''', (invitation_hash, stamp)).fetchone()
        if row is None:
            raise ApiError('Invitation is invalid or expired. Contact your authorised operator.', 400, 'INVALID_INVITATION')
        ceremony_ttl = int(current_app.config.get('AUTH_CEREMONY_TTL_SECONDS', 180))
        options = generate_registration_options(
            rp_id=current_app.config['RP_ID'], rp_name='Smart Attendance', user_id=row['user_id'].encode(),
            user_name=row['reference'], user_display_name=row['name'],
            timeout=ceremony_ttl * 1000,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED, require_resident_key=True,
                user_verification=UserVerificationRequirement.REQUIRED),
            exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c['id'])) for c in
                db.execute('SELECT id FROM credentials WHERE user_id=? AND revoked=0', (row['user_id'],))],
        )
        challenge_id = uid()
        # Latest options invalidate previous options for this invitation.
        db.execute('UPDATE auth_challenges SET used=1 WHERE invitation_hash=?', (invitation_hash,))
        db.execute('INSERT INTO auth_challenges(id,kind,user_id,invitation_hash,challenge,expires_at,used,issued_at) VALUES(?,?,?,?,?,?,0,?)',
                   (challenge_id, 'registration', row['user_id'], invitation_hash, options.challenge,
                    min(stamp + ceremony_ttl, row['expires_at']), stamp))
    return jsonify({'challenge_id': challenge_id, 'purpose': row['purpose'], 'options': json.loads(options_to_json(options))})


@auth.get('/trial/programmes')
def trial_programmes():
    if not current_app.config.get('ENABLE_TRIAL_SIGNUP'):
        raise ApiError('Self-registration is disabled.', 403, 'TRIAL_DISABLED')
    limited('trial-meta', client_ip(), current_app.config['AUTH_RATE_LIMIT'])
    with read_snapshot() as db:
        rows = db.execute(
            'SELECT id,code,name,level FROM programmes WHERE archived_at IS NULL ORDER BY level,code,id'
        ).fetchall()
    return jsonify({'programmes': [dict(r) for r in rows]})


@auth.post('/auth/trial-register/options')
def trial_register_options():
    if not current_app.config.get('ENABLE_TRIAL_SIGNUP'):
        raise ApiError('Self-registration is disabled.', 403, 'TRIAL_DISABLED')
    limited('registration', client_ip(), current_app.config['AUTH_RATE_LIMIT'])
    data = body()
    name = text(data, 'name', 120)
    reference = text(data, 'reference', 30).upper()
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9_-]{2,29}', reference):
        raise ApiError('Neptun code must be 3 to 30 letters or digits (A-Z, 0-9).')
    raw_pid = data.get('programme_id')
    if isinstance(raw_pid, str):
        programme_id = raw_pid.strip() or None
    elif raw_pid is None:
        programme_id = None
    else:
        raise ApiError('Invalid programme selection.')
    limited('trial-ref', reference, current_app.config['ACCOUNT_AUTH_RATE_LIMIT'])
    with transaction() as db:
        lock_resource(db, 'trial_ref', reference)
        if programme_id is not None:
            if db.execute('SELECT 1 FROM programmes WHERE id=? AND archived_at IS NULL', (programme_id,)).fetchone() is None:
                raise ApiError('Select an active programme.')
        stamp = now()
        existing = db.execute('SELECT id,role,active FROM users WHERE UPPER(reference)=?', (reference,)).fetchone()
        if existing is not None:
            if existing['role'] != 'student' or not existing['active']:
                raise ApiError('This code cannot be registered here. Contact your instructor.', 409, 'CONFLICT')
            lock_resource(db, 'user', existing['id'])
            has_cred = db.execute('SELECT 1 FROM credentials WHERE user_id=? LIMIT 1', (existing['id'],)).fetchone()
            if has_cred is not None:
                raise ApiError('This Neptun code is already registered. Use Sign in with a passkey instead.', 409, 'ALREADY_REGISTERED')
            user_id = existing['id']
            if programme_id is not None:
                db.execute('UPDATE users SET name=?,programme_id=? WHERE id=?', (name, programme_id, user_id))
            else:
                db.execute('UPDATE users SET name=? WHERE id=?', (name, user_id))
            db.execute("UPDATE auth_challenges SET used=1 WHERE user_id=? AND kind='registration' AND used=0", (user_id,))
            token = invite_user(db, user_id, actor_id=None, ttl=120, purpose='initial', stamp=stamp)
        else:
            user_id, token = create_user(
                db, reference, name, 'student', actor_id=None, ttl=120, stamp=stamp, programme_id=programme_id,
            )
        invitation_hash = digest(token)
        options = generate_registration_options(
            rp_id=current_app.config['RP_ID'], rp_name='Smart Attendance', user_id=user_id.encode(),
            user_name=reference, user_display_name=name,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED, require_resident_key=True,
                user_verification=UserVerificationRequirement.REQUIRED),
        )
        challenge_id = uid()
        db.execute('INSERT INTO auth_challenges(id,kind,user_id,invitation_hash,challenge,expires_at,used,issued_at) VALUES(?,?,?,?,?,?,0,?)',
                   (challenge_id, 'registration', user_id, invitation_hash, options.challenge, stamp + 60, stamp))
    return jsonify({'challenge_id': challenge_id, 'reference': reference, 'options': json.loads(options_to_json(options))})


@auth.get('/trial/landing-qr')
@require_user('admin', 'professor')
def trial_landing_qr():
    if not current_app.config.get('ENABLE_TRIAL_SIGNUP'):
        raise ApiError('Self-registration is disabled.', 403, 'TRIAL_DISABLED')
    url = current_app.config['ORIGIN'] + '/'
    image = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, border=4)
    stream = io.BytesIO()
    image.save(stream)
    return jsonify({'url': url, 'svg': stream.getvalue().decode()})


@auth.post('/auth/register/complete')
def register_complete():
    limited('registration-complete', client_ip(), current_app.config['AUTH_RATE_LIMIT'])
    data = body()
    identifier = text(data, 'challenge_id', 100)
    raw_label = data.get('label', '')
    if raw_label is None:
        raw_label = ''
    if not isinstance(raw_label, str) or len(raw_label.strip()) > 80:
        raise ApiError('Device label must be at most 80 characters.')
    label = raw_label.strip()
    limited('registration-challenge', identifier, current_app.config['ACCOUNT_AUTH_RATE_LIMIT'])
    with transaction() as db:
        owner = db.execute("SELECT user_id FROM auth_challenges WHERE id=? AND kind='registration'", (identifier,)).fetchone()
        if owner is not None:
            lock_resource(db, 'user', owner['user_id'])
        lock_resource(db, 'challenge', identifier)
        challenge = db.execute('''SELECT c.*,i.expires_at AS invite_expiry,i.used_at,i.purpose FROM auth_challenges c
            JOIN invitations i ON i.hash=c.invitation_hash WHERE c.id=? AND c.kind='registration' ''',
            (identifier,)).fetchone()
        pre_stamp = now()
        if (challenge is None or challenge['used'] or challenge['used_at'] is not None
                or pre_stamp >= min(challenge['expires_at'], challenge['invite_expiry'])):
            raise ApiError('Registration challenge expired or already used.', 400, 'CHALLENGE_EXPIRED')
        if db.execute('SELECT 1 FROM users WHERE id=? AND active=1', (challenge['user_id'],)).fetchone() is None:
            raise ApiError('Account is inactive. Contact the administrator.', 403, 'ACCOUNT_INACTIVE')
        try:
            verified = verify_registration_response(
                credential=data.get('credential'), expected_challenge=bytes(challenge['challenge']),
                expected_rp_id=current_app.config['RP_ID'], expected_origin=current_app.config['ORIGIN'],
                require_user_verification=True,
            )
        except Exception as exc:
            g._error_reason = type(exc).__name__[:40]
            raise ApiError('Passkey registration could not be verified.', 400, 'VERIFICATION_FAILED') from exc
        stamp = now()
        if stamp >= min(challenge['expires_at'], challenge['invite_expiry']):
            raise ApiError('Registration deadline expired.', 400, 'CHALLENGE_EXPIRED')
        cred_id = bytes_to_base64url(verified.credential_id)
        try:
            db.execute('''INSERT INTO credentials(id,user_id,public_key,sign_count,backed_up,revoked,created_at,label,last_used_at,revoked_at,revoked_by)
                VALUES(?,?,?,?,?,0,?,?,?,NULL,NULL)''',
                       (cred_id, challenge['user_id'], verified.credential_public_key,
                        verified.sign_count, int(verified.credential_backed_up), stamp, label, stamp))
        except sqlite3.IntegrityError as exc:
            raise ApiError('Credential is already registered.', 409, 'CREDENTIAL_EXISTS') from exc
        db.execute('UPDATE auth_challenges SET used=1 WHERE id=?', (challenge['id'],))
        db.execute('UPDATE invitations SET used_at=? WHERE hash=?', (stamp, challenge['invitation_hash']))
        audit(db, challenge['user_id'], PASSKEY_REGISTERED, challenge['user_id'],
              {'purpose': challenge['purpose'], 'backed_up': bool(verified.credential_backed_up)}, stamp=stamp)
        response = new_login(db, challenge['user_id'], stamp=stamp, credential_id=cred_id)
    return response


@auth.post('/auth/login/options')
def login_options():
    limited('login', client_ip(), current_app.config['AUTH_RATE_LIMIT'])
    request.get_json(silent=True)
    ceremony_ttl = int(current_app.config.get('AUTH_CEREMONY_TTL_SECONDS', 180))
    options = generate_authentication_options(rp_id=current_app.config['RP_ID'],
                                              timeout=ceremony_ttl * 1000,
                                              user_verification=UserVerificationRequirement.REQUIRED)
    identifier = uid()
    with transaction() as db:
        stamp = now()
        db.execute('INSERT INTO auth_challenges(id,kind,user_id,invitation_hash,challenge,expires_at,used,issued_at) VALUES(?,?,NULL,NULL,?,?,0,?)',
                   (identifier, 'login', options.challenge, stamp + ceremony_ttl, stamp))
    return jsonify({'challenge_id': identifier, 'options': json.loads(options_to_json(options))})


@auth.post('/auth/login/complete')
def login_complete():
    limited('login-complete', client_ip(), current_app.config['AUTH_RATE_LIMIT'])
    data = body()
    identifier = text(data, 'challenge_id', 100)
    credential = data.get('credential')
    if isinstance(credential, dict) and isinstance(credential.get('id'), str):
        limited('login-credential', credential['id'], current_app.config['ACCOUNT_AUTH_RATE_LIMIT'])
    with transaction() as db:
        owner = db.execute('SELECT user_id FROM credentials WHERE id=?', (credential.get('id'),)).fetchone() if isinstance(credential, dict) and isinstance(credential.get('id'), str) else None
        if owner is not None:
            lock_resource(db, 'user', owner['user_id'])
        lock_resource(db, 'challenge', identifier)
        challenge = db.execute("SELECT * FROM auth_challenges WHERE id=? AND kind='login'",
                               (identifier,)).fetchone()
        if challenge is None or challenge['used'] or now() >= challenge['expires_at']:
            raise ApiError('Login challenge expired or already used.', 400, 'CHALLENGE_EXPIRED')
        stamp = now()
        user_id, cred_id = verify_assertion(db, credential, bytes(challenge['challenge']), stamp=stamp, return_credential=True)
        action_ph = ','.join('?' for _ in LOGIN_INVALIDATION_ACTIONS)
        audit_inv = db.execute(
            f'SELECT max(created_at) FROM audit WHERE target=? AND action IN ({action_ph})',
            (user_id, *LOGIN_INVALIDATION_ACTIONS),
        ).fetchone()[0]
        cred_inv = db.execute(
            'SELECT max(revoked_at) FROM credentials WHERE user_id=? AND revoked=1',
            (user_id,),
        ).fetchone()[0]
        inv_stamps = [val for val in (audit_inv, cred_inv) if val is not None]
        latest_invalidation = max(inv_stamps) if inv_stamps else None
        if latest_invalidation is not None and challenge['issued_at'] <= latest_invalidation:
            raise ApiError(
                'Sign-in challenge predates account deactivation or credential revocation. Start a fresh sign-in.',
                400,
                'CHALLENGE_EXPIRED',
            )
        stamp = now()
        if stamp >= challenge['expires_at']:
            raise ApiError('Login deadline expired.', 400, 'CHALLENGE_EXPIRED')
        db.execute('UPDATE auth_challenges SET used=1 WHERE id=?', (challenge['id'],))
        response = new_login(db, user_id, stamp=stamp, credential_id=cred_id)
    return response


@auth.get('/me')
@require_user()
def me():
    payload = {key: g.user[key] for key in ('id', 'reference', 'name', 'role')}
    with read_snapshot() as db:
        row = db.execute('''SELECT u.programme_id, p.code AS programme_code, p.name AS programme_name, p.level AS programme_level
            FROM users u LEFT JOIN programmes p ON p.id=u.programme_id WHERE u.id=?''', (g.user['id'],)).fetchone()
    if row is not None:
        for key in ('programme_id', 'programme_code', 'programme_name', 'programme_level'):
            payload[key] = row[key]
    return jsonify(payload)


@auth.get('/me/credentials')
@require_user()
def my_credentials():
    with read_snapshot() as db:
        rows = db.execute('''SELECT id,label,backed_up,revoked,created_at,last_used_at,revoked_at
            FROM credentials WHERE user_id=? ORDER BY created_at DESC''', (g.user['id'],)).fetchall()
    return jsonify({'credentials': [dict(r) for r in rows]})


@auth.get('/users/<user_id>/credentials')
@require_user('admin')
def user_credentials(user_id):
    with read_snapshot() as db:
        if db.execute('SELECT 1 FROM users WHERE id=?', (user_id,)).fetchone() is None:
            raise ApiError('User not found.', 404, 'NOT_FOUND')
        rows = db.execute('''SELECT id,label,backed_up,revoked,created_at,last_used_at,revoked_at,revoked_by
            FROM credentials WHERE user_id=? ORDER BY created_at DESC''', (user_id,)).fetchall()
    return jsonify({'credentials': [dict(r) for r in rows]})


@auth.post('/users/<user_id>/credentials/<cred_id>/revoke')
@require_user('admin')
def revoke_single_credential(user_id, cred_id):
    data = body()
    reason = text(data, 'reason', 300)
    with transaction(extra_users=[user_id]) as db:
        cred = db.execute('SELECT id,revoked FROM credentials WHERE id=? AND user_id=?', (cred_id, user_id)).fetchone()
        if cred is None:
            raise ApiError('Credential not found for this account.', 404, 'NOT_FOUND')
        if cred['revoked']:
            return jsonify({'ok': True, 'unchanged': True})
        remaining = db.execute(
            'SELECT count(*) FROM credentials WHERE user_id=? AND revoked=0 AND id!=?',
            (user_id, cred_id),
        ).fetchone()[0]
        if remaining == 0:
            if user_id == g.user['id']:
                raise ApiError('You cannot revoke your own last active passkey.', 409, 'SELF_LOCKOUT_BLOCKED')
            target_user = db.execute('SELECT role,active FROM users WHERE id=?', (user_id,)).fetchone()
            if target_user is not None and target_user['role'] == 'admin' and target_user['active'] == 1:
                other_admins = db.execute(
                    '''SELECT count(DISTINCT u.id) FROM users u
                       JOIN credentials c ON c.user_id=u.id
                       WHERE u.role='admin' AND u.active=1 AND u.id!=? AND c.revoked=0''',
                    (user_id,),
                ).fetchone()[0]
                if other_admins < 1:
                    raise ApiError(
                        'Cannot revoke the last active passkey of the sole active administrator.',
                        409,
                        'LAST_ADMIN_PROTECTED',
                    )
        stamp = now()
        db.execute('UPDATE credentials SET revoked=1,revoked_at=?,revoked_by=? WHERE id=?',
                   (stamp, g.user['id'], cred_id))
        revoked_sessions = db.execute(
            'UPDATE login_sessions SET expires_at=? WHERE user_id=? AND (credential_id=? OR credential_id IS NULL) AND expires_at>?',
            (stamp, user_id, cred_id, stamp),
        ).rowcount
        db.execute('UPDATE auth_challenges SET used=1 WHERE user_id=? AND used=0', (user_id,))
        cancelled_attempts = db.execute(
            """UPDATE attempts SET status='CANCELLED',outcome='VERIFICATION_FAILED',review_required=1
               WHERE user_id=? AND status='OPEN'
                 AND login_hash IN (
                     SELECT hash FROM login_sessions
                     WHERE user_id=? AND (credential_id=? OR credential_id IS NULL)
                 )""",
            (user_id, user_id, cred_id),
        ).rowcount
        caller_session_revoked = (user_id == g.user['id']) and (g.user['login_credential_id'] in (cred_id, None))
        audit(
            db,
            g.user['id'],
            CREDENTIAL_REVOKED,
            user_id,
            {
                'credential_id': cred_id[:24],
                'reason': reason,
                'revoked_sessions': revoked_sessions,
                'cancelled_attempts': cancelled_attempts,
            },
            stamp=stamp,
        )
    response = jsonify({
        'ok': True,
        'revoked_sessions': revoked_sessions,
        'cancelled_attempts': cancelled_attempts,
        'session_revoked': caller_session_revoked,
    })
    if caller_session_revoked:
        secure = current_app.config['ORIGIN'].startswith('https://')
        response.delete_cookie('attendance_session', secure=secure, samesite='Strict')
        response.delete_cookie('attendance_csrf', secure=secure, samesite='Strict')
    return response


@auth.post('/users/<user_id>/invite-device')
@require_user('admin')
def invite_additional_device(user_id):
    data = body()
    if data.get('identity_checked') is not True:
        raise ApiError('An authorised identity recheck is required.')
    reason = text(data, 'reason', 300)
    ttl = data.get('ttl_seconds')
    with transaction(extra_users=[user_id]) as db:
        if db.execute('SELECT 1 FROM users WHERE id=? AND active=1', (user_id,)).fetchone() is None:
            raise ApiError('Active user not found.', 404)
        stamp = now()
        token = invite_user(db, user_id, g.user['id'], ttl=ttl, purpose='additional_device', stamp=stamp)
        audit(db, g.user['id'], ADDITIONAL_DEVICE_INVITED, user_id, {'reason': reason}, stamp=stamp)
    effective_ttl = int(ttl if ttl is not None else current_app.config.get('INVITATION_TTL_SECONDS', 900))
    return jsonify({'invitation': token, 'purpose': 'additional_device', 'expires_in': effective_ttl})


@auth.post('/auth/logout')
@require_user()
def logout():
    request.get_json(silent=True)
    with transaction() as db:
        stamp = now()
        db.execute('UPDATE login_sessions SET expires_at=CASE WHEN expires_at<? THEN expires_at ELSE ? END WHERE hash=?',
                   (stamp, stamp, g.user['login_hash']))
    response = jsonify({'ok': True})
    secure = current_app.config['ORIGIN'].startswith('https://')
    response.delete_cookie('attendance_session', secure=secure, samesite='Strict')
    response.delete_cookie('attendance_csrf', secure=secure, samesite='Strict')
    return response
