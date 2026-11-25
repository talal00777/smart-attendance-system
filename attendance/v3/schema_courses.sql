CREATE TABLE semesters (
 id TEXT PRIMARY KEY, label TEXT NOT NULL, starts_on TEXT NOT NULL, ends_on TEXT NOT NULL,
 archived_at DOUBLE PRECISION, created_by TEXT NOT NULL REFERENCES users(id), created_at DOUBLE PRECISION NOT NULL,
 CHECK(ends_on>=starts_on)
);
CREATE TABLE courses (
 id TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE, title TEXT NOT NULL, archived_at DOUBLE PRECISION,
 created_by TEXT NOT NULL REFERENCES users(id), created_at DOUBLE PRECISION NOT NULL
);
CREATE TABLE course_offerings (
 id TEXT PRIMARY KEY, course_id TEXT NOT NULL REFERENCES courses(id), semester_id TEXT NOT NULL REFERENCES semesters(id),
 section TEXT NOT NULL, professor_id TEXT NOT NULL REFERENCES users(id), archived_at DOUBLE PRECISION,
 created_at DOUBLE PRECISION NOT NULL, UNIQUE(course_id,semester_id,section)
);
CREATE TABLE course_enrolments (
 offering_id TEXT NOT NULL REFERENCES course_offerings(id), user_id TEXT NOT NULL REFERENCES users(id),
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), joined_at DOUBLE PRECISION NOT NULL,
 updated_at DOUBLE PRECISION NOT NULL, PRIMARY KEY(offering_id,user_id)
);
CREATE INDEX offering_professor ON course_offerings(professor_id,semester_id,id);
CREATE INDEX offering_semester ON course_offerings(semester_id,course_id,id);
CREATE INDEX course_enrolment_user ON course_enrolments(user_id,offering_id,active);
