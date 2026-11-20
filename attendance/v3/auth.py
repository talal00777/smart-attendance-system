import json
import secrets
import sqlite3

from flask import Blueprint, current_app, g, jsonify, request
from webauthn import (generate_registration_options, verify_registration_response,
                      generate_authentication_options, verify_authentication_response, options_to_json)
from webauthn.helpers import bytes_to_base64url, base64url_to_bytes
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, ResidentKeyRequirement,
                                     UserVerificationRequirement, PublicKeyCredentialDescriptor)

from .common import ApiError, audit, body, digest, limited, now, require_user, text, uid
from .db import get_db, transaction, lock_resource

auth = Blueprint('v3_auth', __name__, url_prefix='/api/v3')


def invite_user(db, user_id, actor_id=None):
    lock_resource(db, 'user', user_id)
    token = uid()
    db.execute('UPDATE invitations SET used_at=? WHERE user_id=? AND used_at IS NULL', (now(), user_id))
    db.execute('INSERT INTO invitations VALUES(?,?,?,NULL,?)', (digest(token), user_id, now()+900, now()))
    audit(db, actor_id, 'INVITATION_CREATED', user_id)
    return token


def create_user(db, reference, name, role, actor_id=None):
    if role not in ('student', 'professor', 'admin'):
        raise ApiError('Invalid role.')
    identifier = uid()
    db.execute('INSERT INTO users(id,reference,name,role,created_at) VALUES(?,?,?,?,?)',
               (identifier, reference, name, role, now()))
    audit(db, actor_id, 'USER_CREATED', identifier, {'role': role})
    return identifier, invite_user(db, identifier, actor_id)


def auth_options(db, user_id, challenge=None, timeout=60000):
    credentials = db.execute('SELECT id FROM credentials WHERE user_id=? AND revoked=0', (user_id,)).fetchall()
    if not credentials:
        raise ApiError('No active passkey. Contact the authorised operator.', 409, 'ENROLMENT_REQUIRED')
    return generate_authentication_options(
        rp_id=current_app.config['RP_ID'], challenge=challenge, timeout=timeout,
        user_verification=UserVerificationRequirement.REQUIRED,
        allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c['id'])) for c in credentials],
    )


def verify_assertion(db, assertion, challenge, user_id=None):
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
        raise ApiError('Passkey verification failed. Retry or request help; no absence was created.',
                       400, 'VERIFICATION_FAILED') from exc
    db.execute('UPDATE credentials SET sign_count=?,backed_up=? WHERE id=?',
               (verified.new_sign_count, int(verified.credential_backed_up), credential['id']))
    return credential['user_id']


def new_login(db, user_id):
    token, csrf = uid(), uid()
    old = request.cookies.get('attendance_session')
    if old:
        # Keep hash rows for attempt foreign keys, but revoke their validity.
        db.execute('UPDATE login_sessions SET expires_at=? WHERE hash=?', (now(), digest(old)))
    db.execute('INSERT INTO login_sessions VALUES(?,?,?,?,?)',
               (digest(token), user_id, digest(csrf), now()+current_app.config['LOGIN_TTL'], now()))
    response = jsonify({'ok': True, 'csrf': csrf})
    secure = current_app.config['ORIGIN'].startswith('https://')
    response.set_cookie('attendance_session', token, httponly=True, secure=secure, samesite='Strict',
                        max_age=current_app.config['LOGIN_TTL'])
    response.set_cookie('attendance_csrf', csrf, httponly=False, secure=secure, samesite='Strict',
                        max_age=current_app.config['LOGIN_TTL'])
    return response


@auth.post('/auth/register/options')
def register_options():
    limited('registration', request.remote_addr, current_app.config['AUTH_RATE_LIMIT'])
    data = body()
    invitation_hash = digest(text(data, 'invitation', 200))
    with transaction() as db:
        row = db.execute('''SELECT i.*,u.reference,u.name FROM invitations i JOIN users u ON u.id=i.user_id
            WHERE i.hash=? AND i.used_at IS NULL AND i.expires_at>? AND u.active=1''',
            (invitation_hash, now())).fetchone()
        if row is None:
            raise ApiError('Invitation is invalid or expired. Contact your authorised operator.', 400, 'INVALID_INVITATION')
        lock_resource(db, 'user', row['user_id'])
        row = db.execute('''SELECT i.*,u.reference,u.name FROM invitations i JOIN users u ON u.id=i.user_id
            WHERE i.hash=? AND i.used_at IS NULL AND i.expires_at>? AND u.active=1''', (invitation_hash, now())).fetchone()
        if row is None:
            raise ApiError('Invitation is invalid or expired. Contact your authorised operator.', 400, 'INVALID_INVITATION')
        options = generate_registration_options(
            rp_id=current_app.config['RP_ID'], rp_name='Smart Attendance', user_id=row['user_id'].encode(),
            user_name=row['reference'], user_display_name=row['name'],
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED, require_resident_key=True,
                user_verification=UserVerificationRequirement.REQUIRED),
            exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c['id'])) for c in
                db.execute('SELECT id FROM credentials WHERE user_id=?', (row['user_id'],))],
        )
        challenge_id = uid()
        # Latest options invalidate previous options for this invitation.
        db.execute('UPDATE auth_challenges SET used=1 WHERE invitation_hash=?', (invitation_hash,))
        db.execute('INSERT INTO auth_challenges(id,kind,user_id,invitation_hash,challenge,expires_at,used,issued_at) VALUES(?,?,?,?,?,?,0,?)',
                   (challenge_id, 'registration', row['user_id'], invitation_hash, options.challenge,
                    min(now()+60, row['expires_at']), now()))
    return jsonify({'challenge_id': challenge_id, 'options': json.loads(options_to_json(options))})


@auth.post('/auth/register/complete')
def register_complete():
    limited('registration-complete', request.remote_addr, current_app.config['AUTH_RATE_LIMIT'])
    data = body()
    with transaction() as db:
        identifier = text(data, 'challenge_id', 100)
        owner = db.execute("SELECT user_id FROM auth_challenges WHERE id=? AND kind='registration'", (identifier,)).fetchone()
        if owner is not None:
            lock_resource(db, 'user', owner['user_id'])
        lock_resource(db, 'challenge', identifier)
        challenge = db.execute('''SELECT c.*,i.expires_at AS invite_expiry,i.used_at FROM auth_challenges c
            JOIN invitations i ON i.hash=c.invitation_hash WHERE c.id=? AND c.kind='registration' ''',
            (text(data, 'challenge_id', 100),)).fetchone()
        if (challenge is None or challenge['used'] or challenge['used_at'] is not None
                or now() >= min(challenge['expires_at'], challenge['invite_expiry'])):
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
            raise ApiError('Passkey registration could not be verified.', 400, 'VERIFICATION_FAILED') from exc
        if now() >= min(challenge['expires_at'], challenge['invite_expiry']):
            raise ApiError('Registration deadline expired.', 400, 'CHALLENGE_EXPIRED')
        try:
            db.execute('INSERT INTO credentials VALUES(?,?,?,?,?,0,?)',
                       (bytes_to_base64url(verified.credential_id), challenge['user_id'],
                        verified.credential_public_key, verified.sign_count, int(verified.credential_backed_up), now()))
        except sqlite3.IntegrityError as exc:
            raise ApiError('Credential is already registered.', 409, 'CREDENTIAL_EXISTS') from exc
        db.execute('UPDATE auth_challenges SET used=1 WHERE id=?', (challenge['id'],))
        db.execute('UPDATE invitations SET used_at=? WHERE hash=?', (now(), challenge['invitation_hash']))
        audit(db, challenge['user_id'], 'PASSKEY_REGISTERED', challenge['user_id'])
        response = new_login(db, challenge['user_id'])
    return response


@auth.post('/auth/login/options')
def login_options():
    limited('login', request.remote_addr, current_app.config['AUTH_RATE_LIMIT'])
    options = generate_authentication_options(rp_id=current_app.config['RP_ID'],
                                              user_verification=UserVerificationRequirement.REQUIRED)
    identifier = uid()
    with transaction() as db:
        db.execute('INSERT INTO auth_challenges(id,kind,user_id,invitation_hash,challenge,expires_at,used,issued_at) VALUES(?,?,NULL,NULL,?,?,0,?)',
                   (identifier, 'login', options.challenge, now()+60, now()))
    return jsonify({'challenge_id': identifier, 'options': json.loads(options_to_json(options))})


@auth.post('/auth/login/complete')
def login_complete():
    limited('login-complete', request.remote_addr, current_app.config['AUTH_RATE_LIMIT'])
    data = body()
    with transaction() as db:
        identifier = text(data, 'challenge_id', 100)
        credential = data.get('credential')
        owner = db.execute('SELECT user_id FROM credentials WHERE id=?', (credential.get('id'),)).fetchone() if isinstance(credential, dict) and isinstance(credential.get('id'), str) else None
        if owner is not None:
            lock_resource(db, 'user', owner['user_id'])
        lock_resource(db, 'challenge', identifier)
        challenge = db.execute("SELECT * FROM auth_challenges WHERE id=? AND kind='login'",
                               (text(data, 'challenge_id', 100),)).fetchone()
        if challenge is None or challenge['used'] or now() >= challenge['expires_at']:
            raise ApiError('Login challenge expired or already used.', 400, 'CHALLENGE_EXPIRED')
        user_id = verify_assertion(db, data.get('credential'), bytes(challenge['challenge']))
        deactivated = db.execute("SELECT max(created_at) FROM audit WHERE action='STUDENT_DEACTIVATED' AND target=?", (user_id,)).fetchone()[0]
        if deactivated is not None and challenge['issued_at'] <= deactivated:
            raise ApiError('Sign-in challenge predates account deactivation. Start a fresh sign-in.', 400, 'CHALLENGE_EXPIRED')
        if now() >= challenge['expires_at']:
            raise ApiError('Login deadline expired.', 400, 'CHALLENGE_EXPIRED')
        db.execute('UPDATE auth_challenges SET used=1 WHERE id=?', (challenge['id'],))
        response = new_login(db, user_id)
    return response


@auth.get('/me')
@require_user()
def me():
    return jsonify({key: g.user[key] for key in ('id', 'reference', 'name', 'role')})


@auth.post('/auth/logout')
@require_user()
def logout():
    with transaction() as db:
        db.execute('UPDATE login_sessions SET expires_at=? WHERE hash=?', (now(), g.user['login_hash']))
    response = jsonify({'ok': True})
    response.delete_cookie('attendance_session')
    response.delete_cookie('attendance_csrf')
    return response
