PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS v3_metadata (version INTEGER PRIMARY KEY CHECK(version=2));
INSERT OR IGNORE INTO v3_metadata VALUES (2);
CREATE TABLE IF NOT EXISTS users (
 id TEXT PRIMARY KEY, reference TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('student','professor','admin')),
 active INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS invitations (
 hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
 expires_at REAL NOT NULL, used_at REAL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS credentials (
 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
 public_key BLOB NOT NULL, sign_count INTEGER NOT NULL,
 backed_up INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0,
 created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS login_sessions (
 hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
 csrf_hash TEXT NOT NULL, expires_at REAL NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_challenges (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('registration','login')),
 user_id TEXT REFERENCES users(id), invitation_hash TEXT REFERENCES invitations(hash),
 challenge BLOB NOT NULL, expires_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0, issued_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS boundaries (
 id TEXT PRIMARY KEY, label TEXT NOT NULL,
 latitude REAL NOT NULL CHECK(latitude BETWEEN -90 AND 90),
 longitude REAL NOT NULL CHECK(longitude BETWEEN -180 AND 180),
 radius_m REAL NOT NULL CHECK(radius_m>0), accuracy_limit_m REAL NOT NULL CHECK(accuracy_limit_m>0),
 created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS class_sessions (
 id TEXT PRIMARY KEY, title TEXT NOT NULL, professor_id TEXT NOT NULL REFERENCES users(id),
 cancelled INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, archived_at REAL
);
CREATE TABLE IF NOT EXISTS enrolments (
 session_id TEXT NOT NULL REFERENCES class_sessions(id), user_id TEXT NOT NULL REFERENCES users(id),
 PRIMARY KEY(session_id,user_id)
);
CREATE TABLE IF NOT EXISTS windows (
 id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES class_sessions(id),
 stage TEXT NOT NULL CHECK(stage IN ('START','END')),
 opens_at REAL NOT NULL, closes_at REAL NOT NULL CHECK(closes_at>opens_at),
 closed_at REAL, cancelled INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS window_lookup ON windows(session_id,stage,created_at);
CREATE TABLE IF NOT EXISTS qr_tokens (
 hash TEXT PRIMARY KEY, window_id TEXT NOT NULL REFERENCES windows(id),
 issued_at REAL NOT NULL, expires_at REAL NOT NULL CHECK(expires_at>issued_at AND expires_at<=issued_at+5)
);
CREATE TABLE IF NOT EXISTS attempts (
 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), session_id TEXT NOT NULL REFERENCES class_sessions(id),
 window_id TEXT NOT NULL REFERENCES windows(id), stage TEXT NOT NULL CHECK(stage IN ('START','END')),
 login_hash TEXT NOT NULL REFERENCES login_sessions(hash), boundary_id TEXT NOT NULL REFERENCES boundaries(id),
 accepted_at REAL NOT NULL, deadline REAL NOT NULL CHECK(deadline=accepted_at+60),
 challenge BLOB NOT NULL, status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','SUCCEEDED','FAILED','CANCELLED','EXPIRED')),
 outcome TEXT, geofence_result TEXT, review_required INTEGER NOT NULL DEFAULT 0, completed_at REAL
);
CREATE INDEX IF NOT EXISTS attempt_lookup ON attempts(user_id,session_id,status,deadline);
CREATE TABLE IF NOT EXISTS checkpoints (
 user_id TEXT NOT NULL REFERENCES users(id), session_id TEXT NOT NULL REFERENCES class_sessions(id),
 stage TEXT NOT NULL CHECK(stage IN ('START','END')), attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(id),
 accepted_at REAL NOT NULL, completed_at REAL NOT NULL, geofence_result TEXT NOT NULL CHECK(geofence_result='INSIDE'),
 PRIMARY KEY(user_id,session_id,stage)
);
CREATE TABLE IF NOT EXISTS attendance (
 user_id TEXT NOT NULL REFERENCES users(id), session_id TEXT NOT NULL REFERENCES class_sessions(id),
 state TEXT CHECK(state IN ('PRESENT','ABSENT','PENDING_REVIEW')),
 timing TEXT CHECK(timing IN ('ON_TIME','LATE')),
 locked INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
 PRIMARY KEY(user_id,session_id)
);
CREATE TABLE IF NOT EXISTS review_requests (
 user_id TEXT NOT NULL REFERENCES users(id), session_id TEXT NOT NULL REFERENCES class_sessions(id),
 reason TEXT NOT NULL CHECK(reason IN ('TECHNICAL_ISSUE','DISPUTED_RESULT','OTHER')),
 open INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL,
 PRIMARY KEY(user_id,session_id)
);
CREATE TABLE IF NOT EXISTS audit (
 id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id TEXT REFERENCES users(id),
 action TEXT NOT NULL, target TEXT NOT NULL, details TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rate_limits (
 key TEXT PRIMARY KEY, started_at REAL NOT NULL, count INTEGER NOT NULL
);
