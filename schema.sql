CREATE TABLE IF NOT EXISTS profile (
  id INTEGER PRIMARY KEY CHECK(id=1),
  content TEXT NOT NULL DEFAULT '',
  updated_at TEXT
);

INSERT OR IGNORE INTO profile(id) VALUES(1);

CREATE TABLE IF NOT EXISTS profile_revisions (
  row_id INTEGER PRIMARY KEY AUTOINCREMENT,
  content TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(updated_at,content)
);

CREATE TRIGGER IF NOT EXISTS remember_previous_profile
BEFORE UPDATE ON profile
WHEN OLD.content != '' AND OLD.content != NEW.content
BEGIN
  INSERT OR IGNORE INTO profile_revisions(content,updated_at)
  VALUES(OLD.content,COALESCE(OLD.updated_at,strftime('%Y-%m-%dT%H:%M:%fZ','now')));
END;

CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY NOT NULL,
  dedupe TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  tags TEXT NOT NULL,
  pinned INTEGER NOT NULL CHECK(pinned IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  deleted_at TEXT,
  normalized TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS memory_order ON memories(deleted_at,pinned DESC,updated_at DESC,id DESC);

CREATE TABLE IF NOT EXISTS memory_revisions (
  row_id INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL,
  dedupe TEXT NOT NULL,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  tags TEXT NOT NULL,
  pinned INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  deleted_at TEXT,
  normalized TEXT NOT NULL DEFAULT '',
  UNIQUE(id,updated_at)
);

CREATE TRIGGER IF NOT EXISTS remember_previous
BEFORE UPDATE ON memories
BEGIN
  INSERT OR IGNORE INTO memory_revisions
    (id,dedupe,title,content,tags,pinned,created_at,updated_at,deleted_at,normalized)
  VALUES
    (OLD.id,OLD.dedupe,OLD.title,OLD.content,OLD.tags,OLD.pinned,OLD.created_at,OLD.updated_at,OLD.deleted_at,OLD.normalized);
END;

CREATE TABLE IF NOT EXISTS oauth_grants (
  digest TEXT PRIMARY KEY NOT NULL,
  kind TEXT NOT NULL,
  client TEXT NOT NULL,
  challenge TEXT NOT NULL,
  scope TEXT NOT NULL,
  expires INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS oauth_expiry ON oauth_grants(expires);

CREATE TABLE IF NOT EXISTS archive_attachments (
  memory_id TEXT NOT NULL REFERENCES memories(id),
  sha256 TEXT NOT NULL,
  shard INTEGER NOT NULL,
  name TEXT NOT NULL,
  normalized_name TEXT NOT NULL,
  parts INTEGER NOT NULL,
  size INTEGER NOT NULL,
  PRIMARY KEY(memory_id,sha256,name)
) WITHOUT ROWID;
