PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS v3_metadata (version INTEGER PRIMARY KEY CHECK(version=6));
INSERT OR IGNORE INTO v3_metadata VALUES (6);
CREATE TABLE IF NOT EXISTS users (
 id TEXT PRIMARY KEY, reference TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('student','professor','admin')),
 active INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL,
 programme_id TEXT REFERENCES programmes(id)
);
CREATE TABLE IF NOT EXISTS invitations (
 hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
 expires_at REAL NOT NULL, used_at REAL, created_at REAL NOT NULL,
 purpose TEXT NOT NULL DEFAULT 'initial' CHECK(purpose IN ('initial','recovery','additional_device'))
);
CREATE TABLE IF NOT EXISTS credentials (
 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
 public_key BLOB NOT NULL, sign_count INTEGER NOT NULL,
 backed_up INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0,
 created_at REAL NOT NULL,
 label TEXT NOT NULL DEFAULT '', last_used_at REAL, revoked_at REAL,
 revoked_by TEXT REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS login_sessions (
 hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
 csrf_hash TEXT NOT NULL, expires_at REAL NOT NULL, created_at REAL NOT NULL,
 credential_id TEXT REFERENCES credentials(id)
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
 created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL,
 zone_key TEXT NOT NULL DEFAULT 'campus',
 shape TEXT NOT NULL DEFAULT 'circle' CHECK(shape IN ('circle','polygon')),
 polygon_json TEXT,
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
);
CREATE INDEX IF NOT EXISTS boundary_zone_order ON boundaries(zone_key,created_at DESC);
CREATE TABLE IF NOT EXISTS programmes (
 id TEXT PRIMARY KEY, code TEXT NOT NULL, name TEXT NOT NULL,
 level TEXT NOT NULL CHECK(level IN ('Foundation','Diploma','BSc','BA','MSc','MA','PhD')),
 archived_at DOUBLE PRECISION, created_by TEXT NOT NULL REFERENCES users(id), created_at DOUBLE PRECISION NOT NULL,
 UNIQUE(code,level)
);
CREATE INDEX IF NOT EXISTS programme_level_code ON programmes(level,code,id);
CREATE TABLE IF NOT EXISTS semesters (
 id TEXT PRIMARY KEY, label TEXT NOT NULL, starts_on TEXT NOT NULL, ends_on TEXT NOT NULL,
 archived_at DOUBLE PRECISION, created_by TEXT NOT NULL REFERENCES users(id), created_at DOUBLE PRECISION NOT NULL,
 CHECK(ends_on>=starts_on)
);
CREATE TABLE IF NOT EXISTS courses (
 id TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE, title TEXT NOT NULL, archived_at DOUBLE PRECISION,
 created_by TEXT NOT NULL REFERENCES users(id), created_at DOUBLE PRECISION NOT NULL,
 programme_id TEXT REFERENCES programmes(id)
);
CREATE TABLE IF NOT EXISTS course_offerings (
 id TEXT PRIMARY KEY, course_id TEXT NOT NULL REFERENCES courses(id), semester_id TEXT NOT NULL REFERENCES semesters(id),
 section TEXT NOT NULL, professor_id TEXT NOT NULL REFERENCES users(id), archived_at DOUBLE PRECISION,
 created_at DOUBLE PRECISION NOT NULL, boundary_zone TEXT NOT NULL DEFAULT 'campus',
 UNIQUE(course_id,semester_id,section)
);
CREATE TABLE IF NOT EXISTS offering_instructors (
 offering_id TEXT NOT NULL REFERENCES course_offerings(id), user_id TEXT NOT NULL REFERENCES users(id),
 role TEXT NOT NULL CHECK(role IN ('co_instructor','ta')),
 added_by TEXT NOT NULL REFERENCES users(id), created_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(offering_id,user_id)
);
CREATE INDEX IF NOT EXISTS offering_instructor_user ON offering_instructors(user_id,offering_id);
CREATE TABLE IF NOT EXISTS course_enrolments (
 offering_id TEXT NOT NULL REFERENCES course_offerings(id), user_id TEXT NOT NULL REFERENCES users(id),
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), joined_at DOUBLE PRECISION NOT NULL,
 updated_at DOUBLE PRECISION NOT NULL, cross_programme INTEGER NOT NULL DEFAULT 0 CHECK(cross_programme IN (0,1)),
 PRIMARY KEY(offering_id,user_id)
);
CREATE INDEX IF NOT EXISTS offering_professor ON course_offerings(professor_id,semester_id,id);
CREATE INDEX IF NOT EXISTS offering_semester ON course_offerings(semester_id,course_id,id);
CREATE INDEX IF NOT EXISTS course_enrolment_user ON course_enrolments(user_id,offering_id,active);
CREATE TABLE IF NOT EXISTS class_sessions (
 id TEXT PRIMARY KEY, title TEXT NOT NULL, professor_id TEXT NOT NULL REFERENCES users(id),
 cancelled INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, archived_at REAL,
 offering_id TEXT REFERENCES course_offerings(id), held_on TEXT, boundary_zone TEXT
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
CREATE TABLE IF NOT EXISTS in_person_verifications (
 user_id TEXT NOT NULL REFERENCES users(id), session_id TEXT NOT NULL REFERENCES class_sessions(id),
 stage TEXT NOT NULL CHECK(stage IN ('START','END')),
 reason TEXT NOT NULL CHECK(reason IN ('ACCESSIBILITY','DEVICE_UNAVAILABLE','TECHNICAL_FAILURE')),
 verified_by TEXT NOT NULL REFERENCES users(id), created_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(user_id,session_id,stage)
);
CREATE INDEX IF NOT EXISTS in_person_session ON in_person_verifications(session_id,user_id);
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

CREATE INDEX IF NOT EXISTS session_offering ON class_sessions(offering_id,held_on,id);
CREATE INDEX IF NOT EXISTS attempt_window ON attempts(window_id,status);
CREATE INDEX IF NOT EXISTS review_session_open ON review_requests(session_id,open);
CREATE INDEX IF NOT EXISTS qr_expires ON qr_tokens(expires_at);
CREATE INDEX IF NOT EXISTS challenge_expires ON auth_challenges(expires_at);
CREATE INDEX IF NOT EXISTS rate_started ON rate_limits(started_at);
CREATE INDEX IF NOT EXISTS login_credential ON login_sessions(user_id,credential_id,expires_at);
CREATE INDEX IF NOT EXISTS course_programme ON courses(programme_id,code,id);
CREATE INDEX IF NOT EXISTS user_programme_role ON users(role,programme_id,active,name,id);
