from __future__ import annotations

import argparse
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, jsonify, render_template, request

from attendance.auth import authenticated_student, hash_secret
from attendance.db import get_db, init_app as init_db_app, init_db
from attendance.service import process_checkin


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    default_db = Path(app.instance_path) / 'attendance.db'
    app.config.from_mapping(
        DATABASE=os.environ.get('ATTENDANCE_DB', str(default_db)),
        JSON_SORT_KEYS=False,
    )
    if test_config:
        app.config.update(test_config)
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    init_db_app(app)

    @app.get('/')
    def index():
        return render_template('index.html')

    @app.get('/health')
    def health():
        return jsonify({'status': 'ok'})

    @app.post('/api/check-in')
    def check_in():
        student = authenticated_student()
        if student is None:
            return jsonify({'state': 'AUTH_REQUIRED', 'message': 'Valid student authentication is required.'}), 401
        data = request.get_json(silent=True) or {}
        result = process_checkin(student=student, data=data)
        return jsonify(result.payload), result.status_code

    return app


def _seed_demo(app: Flask) -> tuple[str, str]:
    """Create a development-only student/session and return generated credentials once."""
    student_token = secrets.token_urlsafe(24)
    class_code = secrets.token_hex(3).upper()
    now = datetime.now(timezone.utc)
    with app.app_context():
        db = get_db()
        db.execute(
            """INSERT INTO students (student_number, display_name, token_hash, created_at)
               VALUES (?, ?, ?, ?)""",
            ('DEMO001', 'Demo Student', hash_secret(student_token), now.isoformat()),
        )
        db.execute(
            """INSERT INTO sessions
               (course_name, code_hash, starts_at, ends_at, code_expires_at, revoked,
                center_lat, center_lon, radius_m, created_at)
               VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?)""",
            (
                'Human-Centered AI Demo', hash_secret(class_code),
                (now - timedelta(minutes=2)).isoformat(),
                (now + timedelta(minutes=30)).isoformat(),
                (now + timedelta(minutes=10)).isoformat(),
                47.5316, 21.6273, 75.0, now.isoformat(),
            ),
        )
        db.commit()
    return student_token, class_code


def main() -> None:
    parser = argparse.ArgumentParser(description='Smart Attendance System')
    parser.add_argument('command', choices=['run', 'init-db', 'init-demo'])
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=5000)
    args = parser.parse_args()

    app = create_app()
    if args.command == 'init-db':
        with app.app_context():
            init_db()
        print('Database initialized.')
        return
    if args.command == 'init-demo':
        token, code = _seed_demo(app)
        print('Development credentials generated for this local database:')
        print(f'Student bearer token: {token}')
        print(f'Class code: {code}')
        print('These values are not written to source files. Save them only for the local demo session.')
        return
    app.run(host=args.host, port=args.port, debug=False)


if __name__ == '__main__':
    main()
