"""Opt-in, zero-dependency OIDC/SSO and IMS LTI 1.3 Advantage adapter boundaries.

Both integrations remain disabled unless explicitly configured with institutional
issuer and client identifiers. Uses the already-installed cryptography library
for RS256/ES256 JWS verification; makes no automatic external network calls.
"""
import base64
import json
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils
from flask import Blueprint, current_app, jsonify

from .common import ApiError, require_user

integrations_api = Blueprint('v3_integrations', __name__, url_prefix='/api/v3')

ALLOWED_ALGS = {'RS256', 'ES256'}
LTI_MSG_TYPE = 'https://purl.imsglobal.org/spec/lti/claim/message_type'
LTI_VERSION = 'https://purl.imsglobal.org/spec/lti/claim/version'
LTI_DEPLOYMENT = 'https://purl.imsglobal.org/spec/lti/claim/deployment_id'
LTI_ROLES = 'https://purl.imsglobal.org/spec/lti/claim/roles'
LTI_CONTEXT = 'https://purl.imsglobal.org/spec/lti/claim/context'
LTI_NRPS = 'https://purl.imsglobal.org/spec/lti-nrps/claim/namesroleservice'
LTI_AGS = 'https://purl.imsglobal.org/spec/lti-ags/claim/endpoint'


def _b64url_decode(segment: str) -> bytes:
    if not isinstance(segment, str) or not segment:
        raise ValueError('Invalid base64url segment.')
    pad = '=' * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def _public_key_from_jwk(jwk: dict):
    kty = jwk.get('kty')
    if kty == 'RSA':
        n = int.from_bytes(_b64url_decode(jwk['n']), 'big')
        e = int.from_bytes(_b64url_decode(jwk['e']), 'big')
        return rsa.RSAPublicNumbers(e, n).public_key()
    if kty == 'EC' and jwk.get('crv') == 'P-256':
        x = int.from_bytes(_b64url_decode(jwk['x']), 'big')
        y = int.from_bytes(_b64url_decode(jwk['y']), 'big')
        return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    raise ValueError('Unsupported JWK key type; only RSA and EC P-256 are accepted.')


def verify_jwt(token: str, jwk: dict, *, expected_issuer: str, expected_audience: str,
               expected_nonce: str | None = None, now_stamp: float | None = None, leeway: int = 30) -> dict:
    """Verify an RS256 or ES256 signed JWT against an explicit JWK and expected claims."""
    if not isinstance(token, str) or token.count('.') != 2:
        raise ValueError('Malformed JWT.')
    raw_header, raw_payload, raw_sig = token.split('.')
    header = json.loads(_b64url_decode(raw_header))
    alg = header.get('alg')
    if alg not in ALLOWED_ALGS:
        raise ValueError('Unsupported or forbidden JWT signing algorithm.')
    signing_input = f'{raw_header}.{raw_payload}'.encode('ascii')
    signature = _b64url_decode(raw_sig)
    key = _public_key_from_jwk(jwk)
    if alg == 'RS256':
        if not isinstance(key, rsa.RSAPublicKey):
            raise ValueError('RS256 requires an RSA public key.')
        key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    else:
        if not isinstance(key, ec.EllipticCurvePublicKey) or len(signature) != 64:
            raise ValueError('ES256 requires a P-256 public key and 64-byte raw signature.')
        r = int.from_bytes(signature[:32], 'big')
        s = int.from_bytes(signature[32:], 'big')
        key.verify(utils.encode_dss_signature(r, s), signing_input, ec.ECDSA(hashes.SHA256()))

    claims = json.loads(_b64url_decode(raw_payload))
    if not isinstance(claims, dict):
        raise ValueError('Invalid JWT claims.')
    stamp = time.time() if now_stamp is None else now_stamp
    if claims.get('iss') != expected_issuer:
        raise ValueError('JWT issuer mismatch.')
    aud = claims.get('aud')
    aud_list = aud if isinstance(aud, list) else [aud]
    if expected_audience not in aud_list:
        raise ValueError('JWT audience mismatch.')
    exp = claims.get('exp')
    if not isinstance(exp, (int, float)) or stamp >= exp + leeway:
        raise ValueError('JWT has expired.')
    nbf = claims.get('nbf')
    if nbf is not None and (not isinstance(nbf, (int, float)) or stamp + leeway < nbf):
        raise ValueError('JWT is not yet valid.')
    if expected_nonce is not None and claims.get('nonce') != expected_nonce:
        raise ValueError('JWT nonce mismatch.')
    return claims


class OIDCAdapter:
    """University SSO (OIDC) verification seam for future campus-wide identity proofing."""

    def __init__(self, config):
        self.issuer = (config.get('OIDC_ISSUER') or '').strip()
        self.client_id = (config.get('OIDC_CLIENT_ID') or '').strip()
        self.reference_claim = (config.get('OIDC_REFERENCE_CLAIM') or 'preferred_username').strip()

    @property
    def enabled(self) -> bool:
        return bool(self.issuer and self.client_id)

    def verify_id_token(self, id_token: str, jwk: dict, *, expected_nonce: str, now_stamp: float | None = None) -> dict:
        if not self.enabled:
            raise ApiError('OIDC SSO adapter is not configured.', 501, 'INTEGRATION_DISABLED')
        claims = verify_jwt(id_token, jwk, expected_issuer=self.issuer, expected_audience=self.client_id,
                            expected_nonce=expected_nonce, now_stamp=now_stamp)
        reference = claims.get(self.reference_claim) or claims.get('sub')
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError('Verified OIDC token is missing a student/staff reference claim.')
        return {
            'subject': claims.get('sub'),
            'reference': reference.strip(),
            'name': (claims.get('name') or reference).strip(),
        }


class LTI13Adapter:
    """IMS LTI 1.3 Advantage launch verification, NRPS roster normalizer and AGS payload builder."""

    def __init__(self, config):
        self.issuer = (config.get('LTI_ISSUER') or '').strip()
        self.client_id = (config.get('LTI_CLIENT_ID') or '').strip()
        self.deployment_id = (config.get('LTI_DEPLOYMENT_ID') or '').strip()

    @property
    def enabled(self) -> bool:
        return bool(self.issuer and self.client_id)

    def verify_launch(self, id_token: str, jwk: dict, *, expected_nonce: str, now_stamp: float | None = None) -> dict:
        if not self.enabled:
            raise ApiError('IMS LTI 1.3 integration is not configured.', 501, 'INTEGRATION_DISABLED')
        claims = verify_jwt(id_token, jwk, expected_issuer=self.issuer, expected_audience=self.client_id,
                            expected_nonce=expected_nonce, now_stamp=now_stamp)
        if claims.get(LTI_MSG_TYPE) != 'LtiResourceLinkRequest' or claims.get(LTI_VERSION) != '1.3.0':
            raise ValueError('Invalid LTI 1.3 message type or version.')
        if self.deployment_id and claims.get(LTI_DEPLOYMENT) != self.deployment_id:
            raise ValueError('LTI deployment_id mismatch.')
        raw_roles = set(claims.get(LTI_ROLES) or [])
        role = 'student'
        if any('Instructor' in r for r in raw_roles):
            role = 'professor'
        elif any('TeachingAssistant' in r for r in raw_roles):
            role = 'ta'
        context = claims.get(LTI_CONTEXT) or {}
        nrps = claims.get(LTI_NRPS) or {}
        ags = claims.get(LTI_AGS) or {}
        return {
            'subject': claims.get('sub'),
            'reference': (claims.get('lis_person_sourcedid') or claims.get('preferred_username') or claims.get('sub') or '').strip(),
            'name': (claims.get('name') or '').strip(),
            'mapped_role': role,
            'course_label': context.get('label'),
            'course_title': context.get('title'),
            'nrps_url': nrps.get('context_memberships_url'),
            'ags_lineitems_url': ags.get('lineitems'),
        }

    @staticmethod
    def parse_nrps_members(payload: dict) -> list[dict]:
        """Normalise an IMS LTI NRPS membership container into roster entries."""
        if not isinstance(payload, dict) or not isinstance(payload.get('members'), list):
            raise ValueError('NRPS payload must contain a members list.')
        members = []
        for entry in payload['members']:
            if not isinstance(entry, dict):
                continue
            status = (entry.get('status') or 'Active').lower()
            ref = (entry.get('lis_person_sourcedid') or entry.get('user_id') or '').strip()
            if not ref:
                continue
            roles = entry.get('roles') or []
            mapped = 'professor' if any('Instructor' in r for r in roles) else (
                'ta' if any('TeachingAssistant' in r for r in roles) else 'student')
            members.append({
                'reference': ref,
                'name': (entry.get('name') or ref).strip(),
                'role': mapped,
                'active': status == 'active',
            })
        return members

    @staticmethod
    def build_ags_summary_payload(offering_summary: list[dict], *, timestamp_iso: str) -> list[dict]:
        """Build descriptive LTI AGS payloads without inventing an institutional grade/percentage."""
        items = []
        for entry in offering_summary:
            items.append({
                'userId': entry['reference'],
                'activityProgress': 'Completed',
                'gradingProgress': 'PendingManual',
                'timestamp': timestamp_iso,
                'comment': (
                    f"Present: {entry['present']} (Late subset: {entry['late']}), "
                    f"Reviewed absent: {entry['absent']}, Pending review: {entry['pending']}, "
                    f"Incomplete: {entry['incomplete']}."
                ),
            })
        return items


@integrations_api.get('/integrations/status')
@require_user('admin')
def integrations_status():
    oidc = OIDCAdapter(current_app.config)
    lti = LTI13Adapter(current_app.config)
    return jsonify({
        'oidc_sso': {'enabled': oidc.enabled, 'issuer': oidc.issuer or None},
        'lti_1_3': {'enabled': lti.enabled, 'issuer': lti.issuer or None},
        'retention_days': {
            'attempts': current_app.config.get('RETENTION_ATTEMPTS_DAYS'),
            'attendance': current_app.config.get('RETENTION_ATTENDANCE_DAYS'),
            'audit': current_app.config.get('RETENTION_AUDIT_DAYS'),
        },
    })
