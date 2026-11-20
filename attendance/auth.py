from __future__ import annotations

import hashlib
from flask import request
from .db import get_db


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def authenticated_student():
    header = request.headers.get('Authorization', '')
    if not header.startswith('Bearer '):
        return None
    token = header[7:].strip()
    if not token:
        return None
    token_hash = hash_secret(token)
    return get_db().execute(
        'SELECT id, student_number, display_name FROM students WHERE token_hash = ?',
        (token_hash,),
    ).fetchone()
