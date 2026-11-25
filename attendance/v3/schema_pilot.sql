CREATE TABLE IF NOT EXISTS offering_instructors (
 offering_id TEXT NOT NULL REFERENCES course_offerings(id),
 user_id TEXT NOT NULL REFERENCES users(id),
 role TEXT NOT NULL CHECK(role IN ('co_instructor','ta')),
 added_by TEXT NOT NULL REFERENCES users(id),
 created_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(offering_id,user_id)
);
CREATE INDEX IF NOT EXISTS offering_instructor_user ON offering_instructors(user_id,offering_id);
CREATE TABLE IF NOT EXISTS in_person_verifications (
 user_id TEXT NOT NULL REFERENCES users(id),
 session_id TEXT NOT NULL REFERENCES class_sessions(id),
 stage TEXT NOT NULL CHECK(stage IN ('START','END')),
 reason TEXT NOT NULL CHECK(reason IN ('ACCESSIBILITY','DEVICE_UNAVAILABLE','TECHNICAL_FAILURE')),
 verified_by TEXT NOT NULL REFERENCES users(id),
 created_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(user_id,session_id,stage)
);
CREATE INDEX IF NOT EXISTS in_person_session ON in_person_verifications(session_id,user_id);
