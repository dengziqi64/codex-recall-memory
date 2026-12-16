"""Persistent per-pair sync state, operation WAL queue, mappings, previews, runtime, and review items.

Stored exclusively inside the user's application data directory (e.g. %LOCALAPPDATA%\\RecallSync),
outside Git repositories and cloud backups.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .credentials import default_state_dir


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def compute_pair_id(cloud_origin: str, cloud_key_fp: str, local_root_id: str) -> str:
    """Stable namespace isolating mappings and queues per (cloud_origin, account/key, local_root)."""
    raw = f"{cloud_origin.rstrip('/').lower()}::{cloud_key_fp}::{local_root_id.lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


SCHEMA = """
CREATE TABLE IF NOT EXISTS pair_config (
  pair_id TEXT PRIMARY KEY NOT NULL,
  pair_label TEXT NOT NULL DEFAULT '',
  cloud_origin TEXT NOT NULL,
  cloud_key_fp TEXT NOT NULL,
  local_root_id TEXT NOT NULL,
  approved INTEGER NOT NULL DEFAULT 0,
  paused INTEGER NOT NULL DEFAULT 0,
  allow_inbox INTEGER NOT NULL DEFAULT 0,
  enable_local_to_cloud INTEGER NOT NULL DEFAULT 1,
  enable_cloud_to_local INTEGER NOT NULL DEFAULT 1,
  enabled_projects_json TEXT NOT NULL DEFAULT '[]',
  cloud_share_tags_json TEXT NOT NULL DEFAULT '["共享同步"]',
  local_allow_markers_json TEXT NOT NULL DEFAULT '["[允许同步]","#允许同步","sync:allow","recall-sync:allow"]',
  excluded_local_ids_json TEXT NOT NULL DEFAULT '[]',
  excluded_cloud_ids_json TEXT NOT NULL DEFAULT '[]',
  excluded_keys_json TEXT NOT NULL DEFAULT '[]',
  poll_interval_sec INTEGER NOT NULL DEFAULT 300,
  autostart_enabled INTEGER NOT NULL DEFAULT 0,
  approved_at TEXT,
  approved_preview_token TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS preview_snapshots (
  preview_token TEXT PRIMARY KEY NOT NULL,
  pair_id TEXT NOT NULL,
  scope_json TEXT NOT NULL,
  items_json TEXT NOT NULL,
  complete INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_preview_pair_created ON preview_snapshots(pair_id, created_at);

CREATE TABLE IF NOT EXISTS daemon_runtime (
  pair_id TEXT PRIMARY KEY NOT NULL,
  daemon_pid INTEGER,
  daemon_running INTEGER NOT NULL DEFAULT 0,
  daemon_started_at TEXT,
  daemon_heartbeat_at TEXT,
  last_run_mode TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_mappings (
  pair_id TEXT NOT NULL,
  mapping_id TEXT NOT NULL,
  business_key TEXT NOT NULL DEFAULT '',
  local_id TEXT,
  local_rel_path TEXT,
  local_doc_id TEXT,
  cloud_id TEXT,
  cloud_dedupe TEXT,
  origin_source TEXT NOT NULL DEFAULT '',
  base_title TEXT NOT NULL DEFAULT '',
  base_content TEXT NOT NULL DEFAULT '',
  base_content_hash TEXT NOT NULL DEFAULT '',
  base_local_version TEXT,
  base_cloud_updated_at TEXT,
  last_local_hash TEXT NOT NULL DEFAULT '',
  last_cloud_hash TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'active',
  state_reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (pair_id, mapping_id)
);

CREATE INDEX IF NOT EXISTS idx_mappings_pair_local ON sync_mappings(pair_id, local_id);
CREATE INDEX IF NOT EXISTS idx_mappings_pair_cloud ON sync_mappings(pair_id, cloud_id);
CREATE INDEX IF NOT EXISTS idx_mappings_pair_key ON sync_mappings(pair_id, business_key);

CREATE TABLE IF NOT EXISTS sync_operations (
  op_id TEXT PRIMARY KEY NOT NULL,
  pair_id TEXT NOT NULL,
  direction TEXT NOT NULL,
  action TEXT NOT NULL,
  mapping_id TEXT,
  business_key TEXT NOT NULL DEFAULT '',
  source_id TEXT NOT NULL DEFAULT '',
  target_id TEXT,
  expected_version TEXT,
  payload_json TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_retry_at TEXT,
  last_error_code TEXT NOT NULL DEFAULT '',
  last_error_msg TEXT NOT NULL DEFAULT '',
  result_target_id TEXT,
  result_version TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ops_pair_status ON sync_operations(pair_id, status, next_retry_at);

CREATE TABLE IF NOT EXISTS review_items (
  review_id TEXT PRIMARY KEY NOT NULL,
  pair_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  direction TEXT NOT NULL DEFAULT 'bidirectional',
  mapping_id TEXT,
  business_key TEXT NOT NULL DEFAULT '',
  local_id TEXT,
  cloud_id TEXT,
  reason_code TEXT NOT NULL,
  reason_text TEXT NOT NULL,
  base_json TEXT,
  local_json TEXT,
  cloud_json TEXT,
  candidates_json TEXT,
  status TEXT NOT NULL DEFAULT 'open',
  resolution TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_pair_status ON review_items(pair_id, status);

CREATE TABLE IF NOT EXISTS sync_cursors (
  pair_id TEXT NOT NULL,
  direction TEXT NOT NULL,
  cursor_value TEXT NOT NULL DEFAULT '',
  last_check_at TEXT,
  last_success_at TEXT,
  last_complete INTEGER NOT NULL DEFAULT 0,
  last_error_code TEXT NOT NULL DEFAULT '',
  last_error_msg TEXT NOT NULL DEFAULT '',
  next_retry_at TEXT,
  pending_count INTEGER NOT NULL DEFAULT 0,
  unconfirmed_count INTEGER NOT NULL DEFAULT 0,
  conflict_count INTEGER NOT NULL DEFAULT 0,
  failed_count INTEGER NOT NULL DEFAULT 0,
  excluded_count INTEGER NOT NULL DEFAULT 0,
  unverified_count INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (pair_id, direction)
);

CREATE TABLE IF NOT EXISTS sync_audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pair_id TEXT NOT NULL,
  at TEXT NOT NULL,
  event TEXT NOT NULL,
  direction TEXT NOT NULL DEFAULT '',
  code TEXT NOT NULL DEFAULT '',
  count INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT ''
);
"""


class SyncStateStore:
    """SQLite WAL state store for sync configurations, mappings, queues, previews, and reviews."""

    def __init__(self, db_path: Path | None = None, state_dir: Path | None = None) -> None:
        if db_path is not None:
            self.db_path = Path(db_path)
        else:
            root = Path(state_dir) if state_dir is not None else default_state_dir()
            self.db_path = root / "sync_state.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as db, db:
            db.executescript(SCHEMA)
            # Safe additive migrations for pre-existing local state DBs.
            cols = {r["name"] for r in db.execute("PRAGMA table_info(pair_config)").fetchall()}
            migrations = [
                ("enable_local_to_cloud", "ALTER TABLE pair_config ADD COLUMN enable_local_to_cloud INTEGER NOT NULL DEFAULT 1"),
                ("enable_cloud_to_local", "ALTER TABLE pair_config ADD COLUMN enable_cloud_to_local INTEGER NOT NULL DEFAULT 1"),
                ("approved_at", "ALTER TABLE pair_config ADD COLUMN approved_at TEXT"),
                ("approved_preview_token", "ALTER TABLE pair_config ADD COLUMN approved_preview_token TEXT"),
            ]
            for col_name, sql in migrations:
                if col_name not in cols:
                    db.execute(sql)

    # --- Pair config ---

    def ensure_pair(
        self,
        pair_id: str,
        *,
        cloud_origin: str,
        cloud_key_fp: str,
        local_root_id: str,
        pair_label: str = "",
    ) -> dict[str, Any]:
        now = utc_now()
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT OR IGNORE INTO pair_config(
                  pair_id, pair_label, cloud_origin, cloud_key_fp, local_root_id, updated_at
                ) VALUES(?,?,?,?,?,?)
                """,
                (pair_id, pair_label or "默认双库同步", cloud_origin, cloud_key_fp, local_root_id, now),
            )
            db.execute(
                """
                INSERT OR IGNORE INTO daemon_runtime(
                  pair_id, daemon_pid, daemon_running, last_run_mode, updated_at
                ) VALUES(?,NULL,0,'',?)
                """,
                (pair_id, now),
            )
            for direction in ("local_to_cloud", "cloud_to_local"):
                db.execute(
                    """
                    INSERT OR IGNORE INTO sync_cursors(pair_id, direction, updated_at)
                    VALUES(?,?,?)
                    """,
                    (pair_id, direction, now),
                )
        return self.get_pair_config(pair_id)

    def get_pair_config(self, pair_id: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM pair_config WHERE pair_id=?", (pair_id,)).fetchone()
        if not row:
            raise KeyError(f"Unknown pair_id: {pair_id}")
        return {
            "pair_id": row["pair_id"],
            "pair_label": row["pair_label"],
            "cloud_origin": row["cloud_origin"],
            "cloud_key_fp": row["cloud_key_fp"],
            "local_root_id": row["local_root_id"],
            "approved": bool(row["approved"]),
            "paused": bool(row["paused"]),
            "allow_inbox": bool(row["allow_inbox"]),
            "enable_local_to_cloud": bool(row["enable_local_to_cloud"]),
            "enable_cloud_to_local": bool(row["enable_cloud_to_local"]),
            "enabled_projects": json.loads(row["enabled_projects_json"]),
            "cloud_share_tags": json.loads(row["cloud_share_tags_json"]),
            "local_allow_markers": json.loads(row["local_allow_markers_json"]),
            "excluded_local_ids": json.loads(row["excluded_local_ids_json"]),
            "excluded_cloud_ids": json.loads(row["excluded_cloud_ids_json"]),
            "excluded_keys": json.loads(row["excluded_keys_json"]),
            "poll_interval_sec": int(row["poll_interval_sec"]),
            "autostart_enabled": bool(row["autostart_enabled"]),
            "approved_at": row["approved_at"],
            "approved_preview_token": row["approved_preview_token"],
            "updated_at": row["updated_at"],
        }

    def update_pair_config(self, pair_id: str, **changes: Any) -> dict[str, Any]:
        cfg = self.get_pair_config(pair_id)
        for key, value in changes.items():
            if key in cfg:
                cfg[key] = value
        now = utc_now()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if "approved" in changes:
                if changes["approved"]:
                    token = changes.get("approved_preview_token")
                    if not token or not db.execute(
                        "SELECT 1 FROM preview_snapshots WHERE pair_id=? AND preview_token=?",
                        (pair_id, token),
                    ).fetchone():
                        raise ValueError("预览已失效，请重新预览。")
                db.execute("DELETE FROM preview_snapshots WHERE pair_id=?", (pair_id,))
            db.execute(
                """
                UPDATE pair_config SET
                  pair_label=?, approved=?, paused=?, allow_inbox=?,
                  enable_local_to_cloud=?, enable_cloud_to_local=?,
                  enabled_projects_json=?, cloud_share_tags_json=?, local_allow_markers_json=?,
                  excluded_local_ids_json=?, excluded_cloud_ids_json=?, excluded_keys_json=?,
                  poll_interval_sec=?, autostart_enabled=?, approved_at=?, approved_preview_token=?, updated_at=?
                WHERE pair_id=?
                """,
                (
                    cfg["pair_label"],
                    int(bool(cfg["approved"])),
                    int(bool(cfg["paused"])),
                    int(bool(cfg["allow_inbox"])),
                    int(bool(cfg["enable_local_to_cloud"])),
                    int(bool(cfg["enable_cloud_to_local"])),
                    json.dumps(sorted(set(cfg["enabled_projects"])), ensure_ascii=False),
                    json.dumps(list(dict.fromkeys(cfg["cloud_share_tags"])), ensure_ascii=False),
                    json.dumps(list(dict.fromkeys(cfg["local_allow_markers"])), ensure_ascii=False),
                    json.dumps(sorted(set(cfg["excluded_local_ids"])), ensure_ascii=False),
                    json.dumps(sorted(set(cfg["excluded_cloud_ids"])), ensure_ascii=False),
                    json.dumps(sorted(set(cfg["excluded_keys"])), ensure_ascii=False),
                    max(1, int(cfg["poll_interval_sec"])),
                    int(bool(cfg["autostart_enabled"])),
                    cfg.get("approved_at"),
                    cfg.get("approved_preview_token"),
                    now,
                    pair_id,
                ),
            )
        return self.get_pair_config(pair_id)

    # --- Preview snapshots ---

    def invalidate_connections(self) -> None:
        # A state directory represents one active desktop configuration.
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM preview_snapshots")
            db.execute("UPDATE pair_config SET approved=0, approved_preview_token=NULL, approved_at=NULL")
            db.execute("""UPDATE sync_operations SET status='cancelled_revoked', next_retry_at=NULL
                          WHERE status IN ('queued','failed','paused_auth','needs_verify')""")

    def save_preview_snapshot(
        self,
        pair_id: str,
        *,
        scope: Mapping[str, Any],
        items: Mapping[str, Any],
        complete: bool,
    ) -> str:
        token = str(uuid.uuid4())
        now = utc_now()
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM preview_snapshots WHERE pair_id=?", (pair_id,))
            db.execute(
                """
                INSERT INTO preview_snapshots(preview_token, pair_id, scope_json, items_json, complete, created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (
                    token,
                    pair_id,
                    json.dumps(dict(scope), ensure_ascii=False),
                    json.dumps(dict(items), ensure_ascii=False),
                    int(bool(complete)),
                    now,
                ),
            )
        return token

    def get_preview_snapshot(self, pair_id: str, preview_token: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM preview_snapshots WHERE pair_id=? AND preview_token=?",
                (pair_id, preview_token),
            ).fetchone()
        if not row:
            return None
        return {
            "preview_token": row["preview_token"],
            "pair_id": row["pair_id"],
            "scope": json.loads(row["scope_json"]),
            "items": json.loads(row["items_json"]),
            "complete": bool(row["complete"]),
            "created_at": row["created_at"],
        }

    # --- Daemon runtime / heartbeat ---

    def get_daemon_runtime(self, pair_id: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM daemon_runtime WHERE pair_id=?", (pair_id,)).fetchone()
        if not row:
            return {
                "pair_id": pair_id,
                "daemon_pid": None,
                "daemon_running": False,
                "daemon_started_at": None,
                "daemon_heartbeat_at": None,
                "last_run_mode": "",
                "updated_at": None,
            }
        return {
            "pair_id": row["pair_id"],
            "daemon_pid": row["daemon_pid"],
            "daemon_running": bool(row["daemon_running"]),
            "daemon_started_at": row["daemon_started_at"],
            "daemon_heartbeat_at": row["daemon_heartbeat_at"],
            "last_run_mode": row["last_run_mode"] or "",
            "updated_at": row["updated_at"],
        }

    def set_daemon_runtime(self, pair_id: str, **changes: Any) -> dict[str, Any]:
        cur = self.get_daemon_runtime(pair_id)
        for key in ("daemon_pid", "daemon_running", "daemon_started_at", "daemon_heartbeat_at", "last_run_mode"):
            if key in changes:
                cur[key] = changes[key]
        now = utc_now()
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO daemon_runtime(
                  pair_id, daemon_pid, daemon_running, daemon_started_at, daemon_heartbeat_at, last_run_mode, updated_at
                ) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(pair_id) DO UPDATE SET
                  daemon_pid=excluded.daemon_pid,
                  daemon_running=excluded.daemon_running,
                  daemon_started_at=excluded.daemon_started_at,
                  daemon_heartbeat_at=excluded.daemon_heartbeat_at,
                  last_run_mode=excluded.last_run_mode,
                  updated_at=excluded.updated_at
                """,
                (
                    pair_id,
                    cur["daemon_pid"],
                    int(bool(cur["daemon_running"])),
                    cur["daemon_started_at"],
                    cur["daemon_heartbeat_at"],
                    str(cur["last_run_mode"] or ""),
                    now,
                ),
            )
        return self.get_daemon_runtime(pair_id)

    # --- Mappings ---

    def list_mappings(self, pair_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM sync_mappings WHERE pair_id=? ORDER BY updated_at DESC",
                (pair_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_mapping(self, pair_id: str, mapping_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM sync_mappings WHERE pair_id=? AND mapping_id=?",
                (pair_id, mapping_id),
            ).fetchone()
        return dict(row) if row else None

    def upsert_mapping(self, pair_id: str, mapping: Mapping[str, Any]) -> dict[str, Any]:
        now = utc_now()
        mid = str(mapping.get("mapping_id") or str(uuid.uuid4()))
        existing = self.get_mapping(pair_id, mid)
        created_at = existing["created_at"] if existing else now
        record = {
            "pair_id": pair_id,
            "mapping_id": mid,
            "business_key": str(mapping.get("business_key") or ""),
            "local_id": mapping.get("local_id"),
            "local_rel_path": mapping.get("local_rel_path"),
            "local_doc_id": mapping.get("local_doc_id"),
            "cloud_id": mapping.get("cloud_id"),
            "cloud_dedupe": mapping.get("cloud_dedupe"),
            "origin_source": str(mapping.get("origin_source") or ""),
            "base_title": str(mapping.get("base_title") or ""),
            "base_content": str(mapping.get("base_content") or ""),
            "base_content_hash": str(mapping.get("base_content_hash") or ""),
            "base_local_version": mapping.get("base_local_version"),
            "base_cloud_updated_at": mapping.get("base_cloud_updated_at"),
            "last_local_hash": str(mapping.get("last_local_hash") or ""),
            "last_cloud_hash": str(mapping.get("last_cloud_hash") or ""),
            "state": str(mapping.get("state") or "active"),
            "state_reason": str(mapping.get("state_reason") or ""),
            "created_at": created_at,
            "updated_at": now,
        }
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO sync_mappings(
                  pair_id, mapping_id, business_key, local_id, local_rel_path, local_doc_id,
                  cloud_id, cloud_dedupe, origin_source, base_title, base_content, base_content_hash,
                  base_local_version, base_cloud_updated_at, last_local_hash, last_cloud_hash,
                  state, state_reason, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(pair_id, mapping_id) DO UPDATE SET
                  business_key=excluded.business_key,
                  local_id=excluded.local_id,
                  local_rel_path=excluded.local_rel_path,
                  local_doc_id=excluded.local_doc_id,
                  cloud_id=excluded.cloud_id,
                  cloud_dedupe=excluded.cloud_dedupe,
                  origin_source=excluded.origin_source,
                  base_title=excluded.base_title,
                  base_content=excluded.base_content,
                  base_content_hash=excluded.base_content_hash,
                  base_local_version=excluded.base_local_version,
                  base_cloud_updated_at=excluded.base_cloud_updated_at,
                  last_local_hash=excluded.last_local_hash,
                  last_cloud_hash=excluded.last_cloud_hash,
                  state=excluded.state,
                  state_reason=excluded.state_reason,
                  updated_at=excluded.updated_at
                """,
                tuple(record.values()),
            )
        return record

    # --- Operations WAL queue ---

    def enqueue_operation(
        self,
        pair_id: str,
        *,
        direction: str,
        action: str,
        mapping_id: str | None,
        business_key: str,
        source_id: str,
        target_id: str | None,
        expected_version: str | None,
        payload: Mapping[str, Any],
        payload_hash: str,
        status: str = "queued",
    ) -> dict[str, Any]:
        now = utc_now()
        with closing(self._connect()) as db, db:
            existing = db.execute(
                """
                SELECT * FROM sync_operations
                WHERE pair_id=? AND direction=? AND source_id=? AND payload_hash=?
                  AND status IN ('queued','in_flight','verifying','failed','paused_auth','needs_verify')
                ORDER BY created_at DESC LIMIT 1
                """,
                (pair_id, direction, source_id, payload_hash),
            ).fetchone()
            if existing:
                return self._decode_op(existing)
            op_id = str(uuid.uuid4())
            db.execute(
                """
                INSERT INTO sync_operations(
                  op_id, pair_id, direction, action, mapping_id, business_key, source_id,
                  target_id, expected_version, payload_json, payload_hash, status,
                  attempts, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)
                """,
                (
                    op_id,
                    pair_id,
                    direction,
                    action,
                    mapping_id,
                    business_key,
                    source_id,
                    target_id,
                    expected_version,
                    json.dumps(dict(payload), ensure_ascii=False),
                    payload_hash,
                    status,
                    now,
                    now,
                ),
            )
            row = db.execute("SELECT * FROM sync_operations WHERE op_id=?", (op_id,)).fetchone()
        return self._decode_op(row)

    def _decode_op(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        return item

    def list_operations(
        self,
        pair_id: str,
        *,
        statuses: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = db.execute(
                    f"SELECT * FROM sync_operations WHERE pair_id=? AND status IN ({placeholders}) ORDER BY created_at ASC",
                    (pair_id, *statuses),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM sync_operations WHERE pair_id=? ORDER BY created_at ASC",
                    (pair_id,),
                ).fetchall()
        return [self._decode_op(r) for r in rows]

    def update_operation(self, op_id: str, **changes: Any) -> dict[str, Any]:
        allowed = {
            "status",
            "attempts",
            "next_retry_at",
            "last_error_code",
            "last_error_msg",
            "result_target_id",
            "result_version",
            "target_id",
            "expected_version",
            "mapping_id",
        }
        fields = {k: v for k, v in changes.items() if k in allowed}
        fields["updated_at"] = utc_now()
        cols = ", ".join(f"{k}=?" for k in fields)
        with closing(self._connect()) as db, db:
            db.execute(f"UPDATE sync_operations SET {cols} WHERE op_id=?", (*fields.values(), op_id))
            row = db.execute("SELECT * FROM sync_operations WHERE op_id=?", (op_id,)).fetchone()
        if not row:
            raise KeyError(f"Unknown op_id: {op_id}")
        return self._decode_op(row)

    def reset_failed_operations(self, pair_id: str) -> int:
        now = utc_now()
        with closing(self._connect()) as db, db:
            cur = db.execute(
                """
                UPDATE sync_operations
                SET status='queued', next_retry_at=NULL, last_error_code='', last_error_msg='', updated_at=?
                WHERE pair_id=? AND status IN ('failed','paused_auth')
                """,
                (now, pair_id),
            )
            return int(cur.rowcount or 0)

    def cancel_pending_operations(self, pair_id: str, *, reason_code: str, reason_msg: str) -> int:
        now = utc_now()
        with closing(self._connect()) as db, db:
            cur = db.execute(
                """
                UPDATE sync_operations
                SET status='cancelled_revoked', next_retry_at=NULL, last_error_code=?, last_error_msg=?, updated_at=?
                WHERE pair_id=? AND status IN ('queued','failed','paused_auth','needs_verify')
                """,
                (reason_code, reason_msg, now, pair_id),
            )
            return int(cur.rowcount or 0)

    # --- Review / Conflict items ---

    def upsert_review_item(
        self,
        pair_id: str,
        *,
        kind: str,
        direction: str,
        reason_code: str,
        reason_text: str,
        mapping_id: str | None = None,
        business_key: str = "",
        local_id: str | None = None,
        cloud_id: str | None = None,
        base_snapshot: Mapping[str, Any] | None = None,
        local_snapshot: Mapping[str, Any] | None = None,
        cloud_snapshot: Mapping[str, Any] | None = None,
        candidates: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with closing(self._connect()) as db, db:
            existing = db.execute(
                """
                SELECT * FROM review_items
                WHERE pair_id=? AND status='open' AND kind=?
                  AND COALESCE(mapping_id,'')=? AND COALESCE(local_id,'')=?
                  AND COALESCE(cloud_id,'')=? AND business_key=?
                LIMIT 1
                """,
                (pair_id, kind, mapping_id or "", local_id or "", cloud_id or "", business_key),
            ).fetchone()
            base_s = json.dumps(dict(base_snapshot), ensure_ascii=False) if base_snapshot else None
            local_s = json.dumps(dict(local_snapshot), ensure_ascii=False) if local_snapshot else None
            cloud_s = json.dumps(dict(cloud_snapshot), ensure_ascii=False) if cloud_snapshot else None
            cand_s = json.dumps(candidates, ensure_ascii=False) if candidates is not None else None
            if existing:
                db.execute(
                    """
                    UPDATE review_items SET
                      direction=?, reason_code=?, reason_text=?,
                      base_json=?, local_json=?, cloud_json=?, candidates_json=?, updated_at=?
                    WHERE review_id=?
                    """,
                    (direction, reason_code, reason_text, base_s, local_s, cloud_s, cand_s, now, existing["review_id"]),
                )
                row = db.execute("SELECT * FROM review_items WHERE review_id=?", (existing["review_id"],)).fetchone()
            else:
                rid = str(uuid.uuid4())
                db.execute(
                    """
                    INSERT INTO review_items(
                      review_id, pair_id, kind, direction, mapping_id, business_key,
                      local_id, cloud_id, reason_code, reason_text,
                      base_json, local_json, cloud_json, candidates_json, status, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?,?)
                    """,
                    (
                        rid,
                        pair_id,
                        kind,
                        direction,
                        mapping_id,
                        business_key,
                        local_id,
                        cloud_id,
                        reason_code,
                        reason_text,
                        base_s,
                        local_s,
                        cloud_s,
                        cand_s,
                        now,
                        now,
                    ),
                )
                row = db.execute("SELECT * FROM review_items WHERE review_id=?", (rid,)).fetchone()
        return self._decode_review(row)

    def _decode_review(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["base"] = json.loads(item.pop("base_json")) if item.get("base_json") else None
        item["local"] = json.loads(item.pop("local_json")) if item.get("local_json") else None
        item["cloud"] = json.loads(item.pop("cloud_json")) if item.get("cloud_json") else None
        item["candidates"] = json.loads(item.pop("candidates_json")) if item.get("candidates_json") else None
        return item

    def list_review_items(self, pair_id: str, status: str = "open") -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM review_items WHERE pair_id=? AND status=? ORDER BY updated_at DESC",
                (pair_id, status),
            ).fetchall()
        return [self._decode_review(r) for r in rows]

    def get_review_item(self, pair_id: str, review_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM review_items WHERE pair_id=? AND review_id=?",
                (pair_id, review_id),
            ).fetchone()
        return self._decode_review(row) if row else None

    def close_review_item(self, pair_id: str, review_id: str, resolution: str) -> None:
        now = utc_now()
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE review_items SET status='resolved', resolution=?, updated_at=? WHERE pair_id=? AND review_id=?",
                (resolution, now, pair_id, review_id),
            )

    # --- Cursors ---

    def get_cursors(self, pair_id: str) -> dict[str, dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM sync_cursors WHERE pair_id=?", (pair_id,)).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            item = dict(r)
            item["last_complete"] = bool(item["last_complete"])
            out[r["direction"]] = item
        return out

    def update_cursor(self, pair_id: str, direction: str, **changes: Any) -> dict[str, Any]:
        allowed = {
            "cursor_value",
            "last_check_at",
            "last_success_at",
            "last_complete",
            "last_error_code",
            "last_error_msg",
            "next_retry_at",
            "pending_count",
            "unconfirmed_count",
            "conflict_count",
            "failed_count",
            "excluded_count",
            "unverified_count",
        }
        fields = {k: (int(v) if k == "last_complete" else v) for k, v in changes.items() if k in allowed}
        fields["updated_at"] = utc_now()
        cols = ", ".join(f"{k}=?" for k in fields)
        with closing(self._connect()) as db, db:
            db.execute(
                f"UPDATE sync_cursors SET {cols} WHERE pair_id=? AND direction=?",
                (*fields.values(), pair_id, direction),
            )
            row = db.execute(
                "SELECT * FROM sync_cursors WHERE pair_id=? AND direction=?",
                (pair_id, direction),
            ).fetchone()
        item = dict(row)
        item["last_complete"] = bool(item["last_complete"])
        return item

    # --- Sanitized audit log (no body, title, secret, or path) ---

    def append_audit(
        self,
        pair_id: str,
        *,
        event: str,
        direction: str = "",
        code: str = "",
        count: int = 0,
        note: str = "",
    ) -> None:
        clean_note = (note or "")[:160]
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO sync_audit_log(pair_id, at, event, direction, code, count, note) VALUES(?,?,?,?,?,?,?)",
                (pair_id, utc_now(), event[:48], direction[:24], code[:48], int(count), clean_note),
            )
            db.execute(
                "DELETE FROM sync_audit_log WHERE id NOT IN (SELECT id FROM sync_audit_log ORDER BY id DESC LIMIT 500)"
            )

    def recent_audit(self, pair_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT at, event, direction, code, count, note FROM sync_audit_log WHERE pair_id=? ORDER BY id DESC LIMIT ?",
                (pair_id, max(1, min(200, int(limit)))),
            ).fetchall()
        return [dict(r) for r in rows]
