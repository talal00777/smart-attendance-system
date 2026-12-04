CREATE TABLE programmes (
 id TEXT PRIMARY KEY,
 code TEXT NOT NULL,
 name TEXT NOT NULL,
 level TEXT NOT NULL CHECK(level IN ('Foundation','Diploma','BSc','BA','MSc','MA','PhD')),
 archived_at DOUBLE PRECISION,
 created_by TEXT NOT NULL REFERENCES users(id),
 created_at DOUBLE PRECISION NOT NULL,
 UNIQUE(code,level)
);
CREATE INDEX programme_level_code ON programmes(level,code,id);
