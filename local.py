"""Recall: loopback SQLite service, allow-list extraction and reviewed synchronization."""

import argparse
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import unicodedata
import uuid
import warnings
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parent
DEFAULT_DB = "private/local.sqlite3"
ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")
PUBLIC_FIELDS = "id,dedupe,title,content,tags,pinned,created_at,updated_at,deleted_at"
FIELDS = PUBLIC_FIELDS + ",normalized"
# Keep Python identity keys in sync with ECMAScript trim() and /\s+/gu, including pasted BOMs.
WHITESPACE = " \t\n\r\f\v\u00a0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff" + "".join(map(chr, range(0x2000, 0x200b)))
SPACE_RUN = re.compile(f"[{WHITESPACE}]+")
PUBLIC_ASSETS = {
    "/": ("console.html", "text/html"),
    "/privacy": ("privacy.html", "text/html"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def check(ok, message="参数格式不正确"):
    if not ok:
        raise ApiError(400, "invalid_input", message)


def check_revision(data, old):
    if "expected_updated_at" in data and data["expected_updated_at"] != (old or {}).get("updated_at"):
        raise ApiError(409, "conflict", "内容已在其他位置更新，请刷新后重新核对。")


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def decode(raw):
    def invalid(_):
        raise ValueError()
    try:
        value = json.loads(raw.decode("utf-8-sig"), parse_constant=invalid)
        encode(value).encode("utf-8")
        return value
    except (ValueError, RecursionError, OverflowError):
        raise ApiError(400, "invalid_json", "无法解析 JSON，请检查文件内容与 UTF-8 编码。") from None


def normalize(value):
    return unicodedata.normalize("NFKC", value.strip(WHITESPACE)).lower()


def string(value, limit, required=False):
    check(isinstance(value, str) and "\x00" not in value, "请使用不含空字符的文本。")
    value = value.strip(WHITESPACE)
    check(len(value) <= limit and (not required or value), f"请填写不超过 {limit} 字的有效文本。")
    return value


def identifier(value):
    check(isinstance(value, str) and ID.fullmatch(value), "记忆编号无效。")
    return value


def date(value, *, current_import=False):
    check(isinstance(value, str) and STAMP.fullmatch(value), "时间戳应为带毫秒的 UTC 时间。")
    check(not (current_import and value.startswith("9999-")), "当前记录的更新时间不能超过 9998 年。")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise ApiError(400, "invalid_time", "时间戳无效。") from None


def now(previous=None):
    current = datetime.now(timezone.utc)
    # Imported maximum-year values in legacy databases must remain editable.
    if previous and not previous.startswith("9999-"):
        current = max(current, date(previous) + timedelta(milliseconds=1))
    return current.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def memory(row):
    return {
        "id": row["id"], "key": row["dedupe"][2:] if row["dedupe"].startswith("k:") else "",
        "title": row["title"], "content": row["content"], "tags": json.loads(row["tags"]),
        "pinned": bool(row["pinned"]), "created_at": row["created_at"],
        "updated_at": row["updated_at"], "deleted_at": row["deleted_at"],
    }


def identity(data, previous=None):
    check(isinstance(data, dict))
    content = string(data.get("content"), 12000, True)
    key = normalize(string(data.get("key", (previous or {}).get("key", "")), 128))
    check(len(key) <= 128, "规范化后的记忆标识超过 128 字。")
    dedupe = "k:" + key if key else "c:" + SPACE_RUN.sub(" ", normalize(content))
    return content, dedupe


def values(data, previous=None, importing=False):
    old = previous or {}
    content, dedupe = identity(data, previous)
    title = string(data.get("title", old.get("title", "")), 160)
    tags = data.get("tags", old.get("tags", []))
    check(isinstance(tags, list) and len(tags) <= 16, "标签最多 16 个。")
    tags = list(filter(None, dict.fromkeys(string(tag, 40) for tag in tags)))
    pinned = data.get("pinned", old.get("pinned", False))
    check(type(pinned) is bool, "置顶状态必须为布尔值。")
    item_id = identifier(old.get("id", data.get("id", str(uuid.uuid4()))))
    updated = data["updated_at"] if importing and "updated_at" in data else now(old.get("updated_at"))
    deleted = None
    if importing:
        created = data.get("created_at", old.get("created_at", updated))
        deleted = data.get("deleted_at")
        check(date(created) <= date(updated), "创建时间不能晚于更新时间。")
        if deleted is not None:
            check(date(created) <= date(deleted) <= date(updated), "归档时间超出记忆的有效范围。")
    else:
        created = min(old.get("created_at", updated), updated)
    normalized = normalize(" ".join([title, content, *tags]))
    return item_id, dedupe, title, content, encode(tags), int(pinned), created, updated, deleted, normalized


def page_number(value, start, end):
    if isinstance(value, str):
        check(re.fullmatch(r"[0-9]{1,10}", value), "分页参数必须为正整数或零。")
        value = int(value)
    check(type(value) is int and start <= value <= end, f"分页参数应介于 {start} 和 {end} 之间。")
    return value


class Store:
    def __init__(self, connection):
        self.db = connection
        self.db.row_factory = sqlite3.Row

    def get_profile(self):
        row = self.db.execute("SELECT content,updated_at FROM profile WHERE id=1").fetchone()
        return dict(row) if row else {"content": "", "updated_at": None}

    def profile_revisions(self):
        return [dict(row) for row in self.db.execute(
            "SELECT content,updated_at FROM profile_revisions ORDER BY updated_at DESC,row_id DESC"
        )]

    def update_profile(self, data, importing=False):
        check(isinstance(data, dict))
        content = string(data.get("content"), 24000)
        old = self.get_profile()
        if not importing:
            check_revision(data, old)
        if importing and data.get("updated_at") is not None:
            updated = data["updated_at"]
            date(updated, current_import=True)
            if old["updated_at"] == updated and old["content"] != content:
                raise ApiError(409, "conflict", "同一更新时间存在不同的核心画像，请先核对两个版本。")
            if old["updated_at"] and old["updated_at"] >= updated:
                return old
        else:
            if importing and (old["updated_at"] is not None or not content):
                return old
            updated = now(old["updated_at"])
        # Schema initialization guarantees id=1. An UPSERT overrides the history trigger's OR IGNORE.
        self.db.execute(
            "UPDATE profile SET content=?,updated_at=? WHERE id=1",
            (content, updated),
        )
        return self.get_profile()

    def search(self, args, match_topic=False):
        query = normalize(string(args.get("q", ""), 256))
        limit = page_number(args.get("limit", 30), 1, 100)
        offset = page_number(args.get("offset", 0), 0, 2147483647)
        archived = args.get("archived", "0")
        check(archived in ("0", "1", "true", "false"), "归档参数应为 0、1、true 或 false。")
        where = "deleted_at IS NOT NULL" if archived in ("1", "true") else "deleted_at IS NULL"
        pinned_only = False
        if "pinned" in args:
            pinned = args["pinned"]
            check(pinned in ("0", "1", "true", "false", True, False), "置顶筛选参数应为 0、1、true 或 false。")
            if pinned in ("1", "true", True):
                pinned_only = True
                where += " AND pinned=1"
        if "exclude_pinned" in args:
            exclude_pinned = args["exclude_pinned"]
            check(exclude_pinned in ("0", "1", "true", "false", True, False), "非置顶筛选参数应为 0、1、true 或 false。")
            if exclude_pinned in ("1", "true", True):
                check(not pinned_only, "置顶与非置顶筛选不能同时启用。")
                where += " AND pinned=0"
        terms = []
        ranking = []
        order = "pinned DESC,updated_at DESC,id DESC"
        if "sort" in args and args["sort"] != "":
            sort_mode = args["sort"]
            check(sort_mode in ("updated_desc", "created_desc", "created_asc"), "排序参数无效。")
            if sort_mode == "created_desc":
                order = "pinned DESC,created_at DESC,id DESC"
            elif sort_mode == "created_asc":
                order = "pinned DESC,created_at ASC,id ASC"
        has_transcript = "transcript" in args
        has_group = "group" in args
        check(not (has_transcript and has_group), "对话筛选参数不能同时使用。")
        if has_transcript:
            check(archived in ("1", "true") and isinstance(args["transcript"], str)
                  and re.fullmatch(r"chatlog_[a-f0-9]{16}", args["transcript"]), "请使用有效的归档对话编号。")
            order = "id DESC"
        if has_group:
            check(isinstance(args["group"], str)
                  and re.fullmatch(r"chatlog_[a-f0-9]{16}", args["group"]), "请使用有效的对话编号。")
            order = "id DESC"
        if query:
            pieces = re.split(f"[{WHITESPACE}，。；：、！？,!?;:]+", query)
            skip = {"", "and", "or", "the", "a", "an", "is", "of", "to"}
            words = list(dict.fromkeys([p for p in pieces if p not in skip][:8]))
            terms = list(dict.fromkeys([query, *words]))
            tests = ["instr(normalized,?)>0"] * len(terms)
            if match_topic:
                tests.append("EXISTS(SELECT 1 FROM json_each(memories.tags) "
                             "WHERE length(value)>=2 AND instr(?,lower(value))>0)")
                terms.append(query)
            elif self.has_attachments_table():
                tests.append("EXISTS(SELECT 1 FROM archive_attachments a WHERE a.memory_id=memories.id "
                             "AND a.name NOT LIKE '.recall-original-%' AND instr(a.normalized_name,?)>0)")
                terms.append(query)
            where += " AND (" + " OR ".join(tests) + ")"
            scores = ["(instr(normalized,?)>0) DESC"]
            ranking.append(query)
            if len(words) >= 2:
                scores.append("(" + " + ".join(["(instr(normalized,?)>0)"] * len(words)) + ") DESC")
                ranking.extend(words)
            scores.append("(instr(lower(title),?)>0) DESC")
            ranking.append(words[0] if words else query)
            order = ",".join([*scores, order])
        if has_transcript:
            where += " AND id GLOB ?"
            terms.append(args["transcript"] + "_[0-9][0-9][0-9][0-9]")
        if has_group:
            where += " AND id GLOB ?"
            terms.append(args["group"] + "_[0-9][0-9][0-9][0-9]")
        total = self.db.execute("SELECT count(*) FROM memories WHERE " + where, terms).fetchone()[0]
        rows = self.db.execute(
            f"SELECT {PUBLIC_FIELDS} FROM memories WHERE " + where + " ORDER BY " + order + " LIMIT ? OFFSET ?",
            [*terms, *ranking, limit, offset],
        )
        result = {"items": [memory(row) for row in rows], "total": total}
        if has_transcript:
            counts = self.db.execute(
                "SELECT COALESCE(SUM(CASE WHEN deleted_at IS NULL THEN 1 ELSE 0 END), 0) AS active,"
                " COALESCE(SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS archived"
                " FROM memories WHERE id GLOB ?",
                (args["transcript"] + "_[0-9][0-9][0-9][0-9]",),
            ).fetchone()
            result["transcript_counts"] = {
                "active": int(counts["active"] or 0),
                "archived": int(counts["archived"] or 0),
            }
        return result

    def list_tags(self, args):
        archived = args.get("archived", "0")
        check(archived in ("0", "1", "true", "false", True, False), "归档参数应为 0、1、true 或 false。")
        where = "deleted_at IS NOT NULL" if archived in ("1", "true", True) else "deleted_at IS NULL"
        limit = page_number(args.get("limit", 24), 1, 50)
        rows = self.db.execute(
            "SELECT j.value AS tag, COUNT(*) AS count FROM memories, json_each(memories.tags) AS j "
            f"WHERE {where} GROUP BY j.value ORDER BY count DESC, j.value ASC LIMIT ?",
            (limit,),
        )
        return {"items": [{"tag": row["tag"], "count": int(row["count"] or 0)} for row in rows]}

    SUPPORTS_MEDIA = False

    def has_attachments_table(self):
        return bool(self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_attachments'"
        ).fetchone())

    def include_attachments(self, page):
        items = page.get("items") or []
        if not items or not self.has_attachments_table():
            return page
        by_id = {item["id"]: item for item in items}
        rows = self.db.execute(
            "SELECT memory_id,sha256,shard,name,parts,size FROM archive_attachments "
            "WHERE memory_id IN (SELECT value FROM json_each(?)) "
            "AND name NOT LIKE '.recall-original-%' ORDER BY name,sha256",
            (encode(list(by_id)),),
        )
        for row in rows:
            owner = by_id.get(row["memory_id"])
            if owner is not None:
                owner.setdefault("attachments", []).append({
                    "sha256": row["sha256"],
                    "shard": row["shard"],
                    "name": row["name"],
                    "parts": row["parts"],
                    "size": row["size"],
                    "downloadable": self.SUPPORTS_MEDIA,
                })
        return page

    def bootstrap(self, args):
        def preview(item):
            if len(item["content"]) > 1000:
                item["content"] = item["content"][:1000] + "…〔节选，请检索原文〕"
            return item

        topic = string(args.get("topic", ""), 256)
        pinned = self.db.execute(
            f"SELECT {PUBLIC_FIELDS} FROM memories WHERE deleted_at IS NULL AND pinned=1 ORDER BY updated_at DESC,id DESC LIMIT 10"
        ).fetchall()
        recent = self.db.execute(
            f"SELECT {PUBLIC_FIELDS} FROM memories WHERE deleted_at IS NULL ORDER BY updated_at DESC,id DESC LIMIT 8"
        ).fetchall()
        return {
            "profile": self.get_profile(), "pinned": [preview(memory(row)) for row in pinned],
            "recent": [preview(memory(row)) for row in recent],
            "related": [preview(item) for item in self.search(
                {"q": topic, "limit": 8}, match_topic=True)["items"]] if topic else [],
        }

    def find(self, item_id):
        row = self.db.execute(f"SELECT {PUBLIC_FIELDS} FROM memories WHERE id=?", (identifier(item_id),)).fetchone()
        return memory(row) if row else None

    def require(self, item_id):
        item = self.find(item_id)
        if not item:
            raise ApiError(404, "not_found", "找不到这条记忆。")
        return item

    def check_version(self, data, fields, seen):
        # A matching timestamp is safe to skip only if the supplied fields also match.
        version = (fields[0], fields[7])
        current = memory(dict(zip(FIELDS.split(","), fields)))
        supplied = {k: current[k] for k in current.keys() & data.keys()}
        prior = seen.setdefault(version, {})
        rows = self.db.execute(
            f"SELECT {FIELDS} FROM memories WHERE id=?1 AND updated_at=?2 UNION ALL "
            f"SELECT {FIELDS} FROM memory_revisions WHERE id=?1 AND updated_at=?2", version,
        )
        for known in [prior, *(memory(row) for row in rows)]:
            if any(known[k] != supplied[k] for k in known.keys() & supplied.keys()):
                raise ApiError(409, "conflict", "同一编号及时间存在不同的记忆，请核对当前内容和历史版本。")
        prior.update(supplied)

    def save(self, data, importing=False, seen=None):
        check(isinstance(data, dict))
        old = None
        if "id" in data:
            old = self.find(data["id"]) if importing else self.require(data["id"])
        _, dedupe = identity(data, old)
        hit = self.db.execute(f"SELECT {PUBLIC_FIELDS} FROM memories WHERE dedupe=?", (dedupe,)).fetchone()
        if hit is not None:
            if "id" in data and hit["id"] != data["id"]:
                raise ApiError(409, "conflict", "记忆标识或正文与另一条记忆重复。")
            old = memory(hit)
        if not importing:
            check_revision(data, old)
        fields = values(data, old, importing)
        if importing and "updated_at" in data:
            date(data["updated_at"], current_import=True)
            self.check_version(data, fields, seen if seen is not None else {})
        if importing and old and ("updated_at" not in data or fields[7] <= old["updated_at"]):
            return None
        if old:
            self.db.execute(
                "UPDATE memories SET dedupe=?,title=?,content=?,tags=?,pinned=?,created_at=?,"
                "updated_at=?,deleted_at=?,normalized=? WHERE id=?", (*fields[1:], fields[0]),
            )
        else:
            self.db.execute(f"INSERT INTO memories({FIELDS}) VALUES(?,?,?,?,?,?,?,?,?,?)", fields)
        return self.require(fields[0])

    def archive(self, item_id, args=None):
        old = self.require(item_id)
        check_revision(args or {}, old)
        if not old["deleted_at"]:
            timestamp = now(old["updated_at"])
            self.db.execute(
                "UPDATE memories SET updated_at=?,deleted_at=?,created_at=min(created_at,?) WHERE id=?",
                (timestamp, timestamp, timestamp, item_id),
            )
        return self.require(item_id)

    def revisions(self, item_id):
        self.require(item_id)
        rows = self.db.execute(
            f"SELECT {PUBLIC_FIELDS} FROM memory_revisions WHERE id=? ORDER BY updated_at DESC", (item_id,),
        )
        return {"items": [memory(row) for row in rows]}

    def export(self):
        # A read-only sync-up can open an older local database before its first migration.
        has_history = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_revisions'"
        ).fetchone()
        return {
            "version": 1, "exported_at": now(), "profile": self.get_profile(),
            "profile_revisions": self.profile_revisions() if has_history else [],
            "memories": [memory(row) for row in self.db.execute(f"SELECT {PUBLIC_FIELDS} FROM memories ORDER BY id")],
            "revisions": [memory(row) for row in self.db.execute(
                f"SELECT {PUBLIC_FIELDS} FROM memory_revisions ORDER BY id,updated_at DESC"
            )],
        }

    def restore(self, data):
        check(isinstance(data, dict) and type(data.get("version", 1)) is int and data.get("version", 1) == 1,
              "备份格式无效或版本不兼容。")
        check("profile" in data or "memories" in data or "profile_revisions" in data,
              "请提供画像、画像历史或记忆清单。")
        items = data.get("memories", [])
        revisions = data.get("revisions", [])
        history = data.get("profile_revisions", [])
        check(all(isinstance(v, list) for v in (items, revisions, history)), "记忆和历史记录必须为数组。")
        if "profile" in data:
            self.update_profile(data["profile"], importing=True)
        # Insert oldest first to preserve order when multiple records share a timestamp.
        for prior in reversed(history):
            check(isinstance(prior, dict), "画像历史记录格式无效。")
            content = string(prior.get("content"), 24000, True)
            date(prior.get("updated_at"))
            self.db.execute(
                "INSERT OR IGNORE INTO profile_revisions(content,updated_at) VALUES(?,?)",
                (content, prior["updated_at"]),
            )
        seen = {}
        imported = sum(self.save(item, importing=True, seen=seen) is not None for item in items)
        for rev in revisions:
            check(isinstance(rev, dict) and rev.get("id") and rev.get("updated_at"), "缺少历史记录编号或时间。")
            self.require(rev["id"])
            fields = values(rev, importing=True)
            self.check_version(rev, fields, seen)
            self.db.execute(
                f"INSERT OR IGNORE INTO memory_revisions({FIELDS}) VALUES(?,?,?,?,?,?,?,?,?,?)",
                fields,
            )
        return {"imported": imported, "skipped": len(items) - imported}

    SYNC_STATUS_STATES = frozenset({
        "synced", "synced_one_way", "manual_synced", "stopped", "source_unreadable",
        "syncing", "pending", "conflict", "offline",
        "failed", "paused", "auth_error", "unconfigured", "unknown",
    })
    SYNC_STATUS_KEYS = frozenset({
        "schema_version", "state", "reported_state", "mode", "paused", "daemon_running", "run_mode", "stale",
        "pair_label", "scope_summary",
        "coverage_note", "updated_at", "stale_after_sec", "last_check_at", "last_success_at",
        "next_retry_at", "pending_count", "unconfirmed_count", "conflict_count", "failed_count",
        "excluded_count", "unverified_count", "last_error_code", "last_error_message",
        "local_to_cloud", "cloud_to_local", "can_control", "capabilities",
    })
    SYNC_DIR_KEYS = frozenset({
        "enabled", "scope_label", "capability_note", "last_check_at", "last_success_at",
        "pending_count", "unconfirmed_count", "conflict_count", "failed_count",
        "excluded_count", "unverified_count", "next_retry_at", "complete",
        "error_code", "error_message",
    })
    SYNC_FORBIDDEN_RE = re.compile(
        r"(?i)(?:[A-Z]:\\|file:///|/Users/|/home/|bearer\s+\S{8,}|sk-[A-Za-z0-9_-]{12,}|"
        r"gh[pousr]_[A-Za-z0-9]{16,}|-----BEGIN|password\s*[:=]|memory_api_key)"
    )
    SYNC_ISO_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3})?Z$")

    def _sync_short(self, value, limit):
        if value is None:
            return ""
        text = string(value, limit)
        check(not self.SYNC_FORBIDDEN_RE.search(text), "状态摘要不得包含路径、正文或敏感凭据。")
        return text

    def _sync_stamp(self, value):
        if value is None or value == "":
            return None
        check(isinstance(value, str) and bool(self.SYNC_ISO_RE.fullmatch(value)), "状态摘要时间戳格式无效。")
        try:
            datetime.fromisoformat(value[:-1] + "+00:00")
        except ValueError:
            raise ApiError(400, "invalid_input", "状态摘要时间戳无效。") from None
        return value

    def _sync_count(self, value, limit=1_000_000):
        check(type(value) is int and 0 <= value <= limit, "状态摘要计数无效。")
        return value

    def _validate_sync_dir(self, raw):
        check(isinstance(raw, dict), "方向同步摘要格式无效。")
        check(set(raw.keys()) <= self.SYNC_DIR_KEYS, "方向同步摘要包含未允许字段。")
        return {
            "enabled": True if "enabled" not in raw else bool(raw.get("enabled")),
            "scope_label": self._sync_short(raw.get("scope_label", ""), 120),
            "capability_note": self._sync_short(raw.get("capability_note", ""), 120),
            "last_check_at": self._sync_stamp(raw.get("last_check_at")),
            "last_success_at": self._sync_stamp(raw.get("last_success_at")),
            "pending_count": self._sync_count(raw.get("pending_count", 0)),
            "unconfirmed_count": self._sync_count(raw.get("unconfirmed_count", 0)),
            "conflict_count": self._sync_count(raw.get("conflict_count", 0)),
            "failed_count": self._sync_count(raw.get("failed_count", 0)),
            "excluded_count": self._sync_count(raw.get("excluded_count", 0)),
            "unverified_count": self._sync_count(raw.get("unverified_count", 0)),
            "next_retry_at": self._sync_stamp(raw.get("next_retry_at")),
            "complete": bool(raw.get("complete", False)),
            "error_code": self._sync_short(raw.get("error_code", ""), 64),
            "error_message": self._sync_short(raw.get("error_message", ""), 160),
        }

    def _validate_sync_summary(self, raw):
        check(isinstance(raw, dict), "同步状态摘要格式无效。")
        check(set(raw.keys()) <= self.SYNC_STATUS_KEYS, "同步状态摘要包含未允许字段。")
        state = raw.get("state")
        check(isinstance(state, str) and state in self.SYNC_STATUS_STATES, "同步状态枚举无效。")
        stale_after = self._sync_count(raw.get("stale_after_sec", 720), 86400)
        check(stale_after >= 30, "状态过期阈值不能小于 30 秒。")
        run_mode = "" if raw.get("run_mode") is None else str(raw.get("run_mode"))
        check(run_mode in ("", "daemon", "manual"), "同步运行模式无效。")
        caps = {}
        if "capabilities" in raw and raw["capabilities"] is not None:
            check(isinstance(raw["capabilities"], dict), "能力字段格式无效。")
            allowed_caps = {"local_in_place_update", "local_full_list_api", "cloud_in_place_update"}
            check(set(raw["capabilities"].keys()) <= allowed_caps, "能力字段包含未允许键。")
            caps = {k: bool(v) for k, v in raw["capabilities"].items()}
        updated_at = self._sync_stamp(raw.get("updated_at")) or now()
        return {
            "schema_version": 1,
            "state": state,
            "mode": "summary",
            "paused": bool(raw.get("paused", False)),
            "daemon_running": True if "daemon_running" not in raw else bool(raw.get("daemon_running")),
            "run_mode": run_mode,
            "pair_label": self._sync_short(raw.get("pair_label", ""), 80),
            "scope_summary": self._sync_short(raw.get("scope_summary", ""), 160),
            "coverage_note": self._sync_short(raw.get("coverage_note", ""), 200),
            "updated_at": updated_at,
            "stale_after_sec": stale_after,
            "last_check_at": self._sync_stamp(raw.get("last_check_at")),
            "last_success_at": self._sync_stamp(raw.get("last_success_at")),
            "next_retry_at": self._sync_stamp(raw.get("next_retry_at")),
            "pending_count": self._sync_count(raw.get("pending_count", 0)),
            "unconfirmed_count": self._sync_count(raw.get("unconfirmed_count", 0)),
            "conflict_count": self._sync_count(raw.get("conflict_count", 0)),
            "failed_count": self._sync_count(raw.get("failed_count", 0)),
            "excluded_count": self._sync_count(raw.get("excluded_count", 0)),
            "unverified_count": self._sync_count(raw.get("unverified_count", 0)),
            "last_error_code": self._sync_short(raw.get("last_error_code", ""), 64),
            "last_error_message": self._sync_short(raw.get("last_error_message", ""), 180),
            "local_to_cloud": self._validate_sync_dir(raw.get("local_to_cloud") or {}),
            "cloud_to_local": self._validate_sync_dir(raw.get("cloud_to_local") or {}),
            "can_control": False,
            "capabilities": caps,
        }

    def _evaluate_sync_freshness(self, summary, received_at):
        ref_str = summary.get("updated_at") or received_at
        stale = bool(summary.get("stale", False))
        if not stale:
            if ref_str:
                try:
                    ref_dt = datetime.fromisoformat(ref_str[:-1] + "+00:00")
                    limit_s = max(30, int(summary.get("stale_after_sec") or 720))
                    stale = (datetime.now(timezone.utc) - ref_dt).total_seconds() > limit_s
                except ValueError:
                    stale = True
            else:
                stale = True
        eff_state = "unknown" if stale else summary["state"]
        if eff_state == "synced":
            l2c = summary.get("local_to_cloud") or {}
            c2l = summary.get("cloud_to_local") or {}
            if summary.get("paused") or summary.get("daemon_running") is False or not l2c.get("complete") or not c2l.get("complete") or l2c.get("enabled") is False or c2l.get("enabled") is False:
                eff_state = "paused" if summary.get("paused") else ("stopped" if summary.get("daemon_running") is False else "unknown")
        return {
            **summary,
            "available": True,
            "server_received_at": received_at,
            "stale": stale,
            "reported_state": summary["state"],
            "state": eff_state,
        }

    def get_sync_status(self):
        exists = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_status_summary'"
        ).fetchone()
        row = self.db.execute("SELECT payload,updated_at FROM sync_status_summary WHERE id=1").fetchone() if exists else None
        if not row:
            return {
                "available": False,
                "state": "unknown",
                "reported_state": "unknown",
                "mode": "summary",
                "can_control": False,
                "stale": False,
                "paused": False,
                "pair_label": "",
                "scope_summary": "尚未收到本机同步程序的授权状态摘要",
                "coverage_note": "云端网页无法直接访问本机服务；请在本机运行同步程序并开启授权状态摘要，或打开本机桌面控制台查看。",
                "updated_at": None,
                "stale_after_sec": 720,
                "last_check_at": None,
                "last_success_at": None,
                "next_retry_at": None,
                "pending_count": 0,
                "unconfirmed_count": 0,
                "conflict_count": 0,
                "failed_count": 0,
                "excluded_count": 0,
                "unverified_count": 0,
                "last_error_code": "",
                "last_error_message": "",
                "local_to_cloud": None,
                "cloud_to_local": None,
                "capabilities": {},
            }
        return self._evaluate_sync_freshness(json.loads(row["payload"]), row["updated_at"])

    def put_sync_status(self, data):
        clean = self._validate_sync_summary(data)
        encoded = encode(clean)
        check(len(encoded.encode("utf-8")) <= 8192, "同步状态摘要体积过大。")
        received_at = now()
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS sync_status_summary ("
            "id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        self.db.execute(
            "INSERT INTO sync_status_summary(id,payload,updated_at) VALUES(1,?,?) "
            "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at",
            (encoded, received_at),
        )
        return self._evaluate_sync_freshness(clean, received_at)

    def tool(self, name, args):
        check(isinstance(args, dict))
        if name == "bootstrap":
            return self.bootstrap(args)
        if name == "searchMemories":
            archived = args.get("archived", False)
            check(type(archived) is bool)
            return self.search({**args, "archived": "1" if archived else "0"})
        if name == "saveMemory":
            return {"memory": self.save(args)}
        if name == "deleteMemory":
            return {"memory": self.archive(args.get("id"), args)}
        if name == "getProfile":
            return {"profile": self.get_profile()}
        if name == "updateProfile":
            return {"profile": self.update_profile(args)}
        raise ApiError(400, "unknown_tool", "工具不存在。")

    def route(self, method, path, args, data):
        pair = method, path
        if pair == ("GET", "/api/bootstrap"):
            return self.bootstrap(args)
        if pair == ("GET", "/api/profile"):
            return {"profile": self.get_profile()}
        if pair == ("GET", "/api/profile/revisions"):
            return {"items": self.profile_revisions()}
        if pair == ("PUT", "/api/profile"):
            return {"profile": self.update_profile(data)}
        if pair == ("GET", "/api/memories"):
            return self.include_attachments(self.search(args))
        if pair == ("GET", "/api/tags"):
            return self.list_tags(args)
        if pair == ("GET", "/api/oauth/grants"):
            return {
                "enabled": False,
                "active_access": 0,
                "active_refresh": 0,
                "active_codes": 0,
                "total": 0,
                "max_expires": None,
            }
        if pair == ("DELETE", "/api/oauth/grants"):
            return {"revoked": 0, "revoked_access": 0, "revoked_refresh": 0}
        if pair == ("POST", "/api/memories"):
            return {"memory": self.save(data)}
        if pair == ("POST", "/api/lookup"):
            check(isinstance(data, dict) and set(data) == {"keys"})
            keys = data["keys"]
            check(isinstance(keys, list) and 1 <= len(keys) <= 100)
            check(all(isinstance(key, str) and len(key) > 2 and not re.search(r"[\x00\ud800-\udfff]", key) and
                      (key.startswith("c:") or (key.startswith("k:") and len(key) <= 130)) for key in keys))
            rows = self.db.execute(
                f"SELECT {PUBLIC_FIELDS} FROM memories WHERE dedupe IN (SELECT value FROM json_each(?))",
                (encode(keys),)
            )
            return {"items": [memory(row) for row in rows]}
        if pair == ("GET", "/api/handoff"):
            rows = self.db.execute(
                f"SELECT {PUBLIC_FIELDS} FROM memories WHERE deleted_at IS NULL ORDER BY pinned DESC,updated_at DESC,id DESC"
            )
            items = [memory(row) for row in rows]
            return {"profile": self.get_profile(), "items": items, "total": len(items)}
        if pair == ("GET", "/api/export"):
            snapshot = self.export()
            if args.get("include_attachments") == "1":
                if self.has_attachments_table():
                    links = self.db.execute(
                        "SELECT memory_id,sha256,shard,name,parts,size FROM archive_attachments "
                        "ORDER BY memory_id,sha256,name"
                    )
                    snapshot["attachment_links"] = [
                        {**dict(row), "downloadable": self.SUPPORTS_MEDIA} for row in links
                    ]
                else:
                    snapshot["attachment_links"] = []
            return snapshot
        if pair == ("POST", "/api/import"):
            return self.restore(data)
        if pair == ("GET", "/api/sync/status"):
            return self.get_sync_status()
        if pair == ("PUT", "/api/sync/status"):
            return self.put_sync_status(data)
        match = re.fullmatch(r"/api/memories/([^/]+)(/revisions)?", path)
        if match:
            if method == "DELETE" and not match[2]:
                return {"memory": self.archive(match[1], args)}
            if method == "GET" and match[2]:
                return self.revisions(match[1])
        raise ApiError(404, "not_found", "接口不存在。")


PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26")


def rpc_error(code, message, request_id=None):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def mcp(store, data):
    if not isinstance(data, dict) or data.get("jsonrpc") != "2.0" or not isinstance(data.get("method"), str):
        return 400, rpc_error(-32600, "无效的 JSON-RPC 请求。")
    if "id" not in data:
        return 202, None
    request_id = data["id"]
    if type(request_id) not in (int, str) or (type(request_id) is int and abs(request_id) > 2**53 - 1):
        return 400, rpc_error(-32600, "无效的请求编号。")
    method = data["method"]
    params = data.get("params", {})
    if not isinstance(params, dict):
        return 200, rpc_error(-32602, "参数格式不正确。", request_id)
    if method == "initialize":
        requested = params.get("protocolVersion")
        result = {
            "protocolVersion": requested if requested in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "recall", "version": decode((ROOT / "pack" / "openapi.json").read_bytes())["info"]["version"]},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": decode((ROOT / "tools.json").read_bytes())}
    elif method == "tools/call":
        tools = decode((ROOT / "tools.json").read_bytes())
        tool = next((item for item in tools if item["name"] == params.get("name")), None)
        if not tool:
            return 200, rpc_error(-32602, "工具不存在或未获相应授权。", request_id)
        args = params.get("arguments", {})
        if (not isinstance(args, dict) or not args.keys() <= tool["inputSchema"]["properties"].keys()
                or ("archived" in args and type(args["archived"]) is not bool)):
            return 200, rpc_error(-32602, "参数格式不正确。", request_id)
        try:
            payload = store.tool(tool["name"], args)
            result = {"content": [{"type": "text", "text": encode(payload)}], "structuredContent": payload}
        except ApiError as exc:
            result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
    else:
        return 200, rpc_error(-32601, "未知方法。", request_id)
    return 200, {"jsonrpc": "2.0", "id": request_id, "result": result}


def private_path(path, *, make_parent=True):
    candidate = ROOT / path
    if not candidate.is_relative_to(ROOT / "private") or ".." in candidate.parts or any(
        ":" in name or name.endswith((" ", ".")) for name in candidate.relative_to(ROOT).parts
    ):
        raise ValueError("输出必须位于项目内的 private 子目录。")
    root = (ROOT / "private").resolve()
    target = candidate.resolve()
    if root != ROOT / "private" or root not in target.parents:
        raise ValueError("输出必须位于项目内的 private 子目录。")
    if make_parent:
        target.parent.mkdir(parents=True, exist_ok=True)
    return target


def database_path(path):
    target = private_path(path, make_parent=False)
    if target.exists() and (not target.is_file() or target.stat().st_nlink > 1):
        raise ValueError("请指定 private 目录中的独立数据库文件。")
    return target


class LocalServer(ThreadingHTTPServer):
    def __init__(self, port, database, key, sync_bridge=None):
        self.database = database_path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.key = key
        self.sync_bridge = sync_bridge
        self.ready = False
        self.schema_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), Handler)

    def open_schema(self, db):
        if not self.ready:
            with self.schema_lock:
                if not self.ready:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
                        check_database(db)
                    schema = (ROOT / "schema.sql").read_text("utf-8")
                    db.executescript("BEGIN IMMEDIATE;\n" + schema + "\nCOMMIT;")
                    self.ready = True


def configured(key):
    return isinstance(key, str) and bool(re.fullmatch(r"[!-~]{32,512}", key))


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).digest()


class Handler(BaseHTTPRequestHandler):
    server_version = "Recall"
    sys_version = ""
    timeout = 12

    def log_message(self, *args):
        # Do not log search strings, request headers, bodies or keys.
        pass

    def reply(self, status, value, mime="application/json"):
        body = b"" if value is None else value if isinstance(value, bytes) else encode(value).encode("utf-8")
        styles = scripts = "'none'"
        if mime == "text/html":
            nonce = secrets.token_urlsafe(24)
            styles = f"'nonce-{nonce}'"
            if b"<script>" in body:
                scripts = styles
            body = re.sub(rb"<(script|style)>", rb'<\1 nonce="' + nonce.encode("ascii") + b'">', body)
        self.send_response(status)
        if value is not None:
            self.send_header("Content-Type", mime if mime.startswith("image/") else mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; style-src {styles}; script-src {scripts}; "
            "connect-src 'self'; manifest-src 'self'; img-src 'self' data:; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.send_header("Vary", "Origin")
        if self.origin:
            self.send_header("Access-Control-Allow-Origin", self.origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, Authorization, X-API-Key, MCP-Protocol-Version, MCP-Session-Id")
            if self.headers.get("Access-Control-Request-Private-Network") == "true":
                self.send_header("Access-Control-Allow-Private-Network", "true")
        if status == 405:
            self.send_header("Allow", "POST, OPTIONS")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def authorize(self):
        if not configured(self.server.key):
            raise ApiError(503, "not_configured", "请配置 32 至 512 位无空格的 ASCII 密钥 MEMORY_API_KEY。")
        supplied = self.headers.get("X-API-Key", "")
        bearer = re.fullmatch(r"Bearer\s+(\S+)", self.headers.get("Authorization", ""), re.I)
        if bearer:
            supplied = bearer[1]
        if not hmac.compare_digest(digest(self.server.key), digest(supplied)):
            raise ApiError(401, "unauthorized", "请检查访问密钥。")

    def read_body(self, path):
        length = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"\d{1,10}", length):
            raise ApiError(411, "length_required", "请提供有效的请求体长度。")
        size = int(length)
        limit = {"/api/import": 8 * 1024 * 1024, "/api/lookup": 512 * 1024}.get(path, 160 * 1024)
        if size > limit:
            raise ApiError(413, "too_large", "提交的内容过大。")
        if self.headers.get_content_type() != "application/json":
            raise ApiError(415, "unsupported_media_type", "请使用 application/json。")
        return decode(self.rfile.read(size))

    def dispatch(self):
        hosts = {f"{hostname}:{self.server.server_port}" for hostname in ("localhost", "127.0.0.1")}
        if self.server.server_port == 80:
            hosts.update(("localhost", "127.0.0.1"))
        host = self.headers.get("Host", "").lower()
        if host not in hosts:
            raise ApiError(403, "invalid_host", "仅限本机回环地址访问。")
        origin = self.headers.get("Origin")
        if origin and origin not in ("null", "file://") and origin not in {"http://" + h for h in hosts}:
            raise ApiError(403, "invalid_origin", "来源未获允许。")
        self.origin = origin
        if self.command == "OPTIONS":
            return self.reply(204, None)
        try:
            url = urlsplit(self.path)
            args = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True, max_num_fields=64).items()}
        except ValueError:
            raise ApiError(400, "invalid_request", "请求地址无效。") from None
        path = url.path
        if self.command == "GET":
            if path in PUBLIC_ASSETS:
                name, mime = PUBLIC_ASSETS[path]
                return self.reply(200, (ROOT / "web" / name).read_bytes(), mime)
            if path == "/health":
                return self.reply(200, {"ok": True, "configured": configured(self.server.key)})
            if path == "/openapi.json":
                spec = decode((ROOT / "pack" / "openapi.json").read_bytes())
                spec["servers"][0]["url"] = "http://" + host
                return self.reply(200, spec)
        self.authorize()
        if path == "/mcp":
            if self.command != "POST":
                raise ApiError(405, "method_not_allowed", "MCP 仅支持 POST。")
            if self.headers.get("MCP-Protocol-Version", PROTOCOLS[0]) not in PROTOCOLS:
                raise ApiError(400, "unsupported_protocol", "不支持此 MCP 协议版本。")
        try:
            data = self.read_body(path) if self.command in ("POST", "PUT") else None
        except ApiError as exc:
            if path == "/mcp" and exc.code == "invalid_json":
                return self.reply(400, rpc_error(-32700, "无法解析 JSON。"))
            raise
        if path.startswith("/api/sync/"):
            if getattr(self.server, "recall_isolated", False):
                if self.command == "GET" and path == "/api/sync/status":
                    return self.reply(200, {"isolated": True, "can_control": False, "available": False})
                raise ApiError(403, "sync_disabled", "独立模式未启用跨库同步。")
            bridge = getattr(self.server, "sync_bridge", None)
            if bridge is not None:
                def wrap_local_status(raw_status):
                    st = dict(raw_status or {})
                    st["available"] = True
                    reported = st.get("reported_state") or st.get("state") or "unknown"
                    stale_flag = bool(st.get("stale", False))
                    # Never fabricate freshness on read; verify staleness for synced states.
                    if not stale_flag and st.get("state") in ("synced", "synced_one_way") and st.get("updated_at"):
                        try:
                            ref_dt = datetime.fromisoformat(str(st["updated_at"])[:-1] + "+00:00")
                            limit_s = max(30, int(st.get("stale_after_sec") or 720))
                            if (datetime.now(timezone.utc) - ref_dt).total_seconds() > limit_s:
                                stale_flag = True
                        except ValueError:
                            stale_flag = True
                    st["stale"] = stale_flag
                    st["reported_state"] = reported
                    if stale_flag and st.get("state") in ("synced", "synced_one_way"):
                        st["state"] = "unknown"
                    st["mode"] = "local_control"
                    st["can_control"] = True
                    return st

                try:
                    if self.command == "GET" and path == "/api/sync/status":
                        return self.reply(200, wrap_local_status(bridge.get_status()))
                    if self.command == "GET" and path == "/api/sync/config":
                        if not hasattr(bridge, "get_config"):
                            raise ApiError(501, "not_supported", "当前桥接未提供配置查询接口。")
                        return self.reply(200, bridge.get_config())
                    if self.command == "POST" and path == "/api/sync/config":
                        check(isinstance(data, dict), "同步配置参数无效。")
                        if not hasattr(bridge, "save_config"):
                            raise ApiError(501, "not_supported", "当前桥接未提供配置保存接口。")
                        out = dict(bridge.save_config(data))
                        if "status" in out:
                            out["status"] = wrap_local_status(out["status"])
                        return self.reply(200, out)
                    if self.command == "POST" and path == "/api/sync/trigger":
                        mode = (data or {}).get("mode", "now")
                        check(mode in ("now", "retry_failed"), "同步触发模式无效。")
                        out = dict(bridge.trigger_now(retry_failed_only=(mode == "retry_failed")))
                        if "status" in out:
                            out["status"] = wrap_local_status(out["status"])
                        return self.reply(200, out)
                    if self.command == "POST" and path == "/api/sync/pause":
                        return self.reply(200, wrap_local_status(bridge.pause()))
                    if self.command == "POST" and path == "/api/sync/resume":
                        return self.reply(200, wrap_local_status(bridge.resume()))
                    if self.command == "GET" and path == "/api/sync/preview":
                        return self.reply(200, bridge.preview())
                    if self.command == "POST" and path == "/api/sync/preview":
                        check(data is None or isinstance(data, dict), "预览参数无效。")
                        return self.reply(200, bridge.preview(data or {}))
                    if self.command == "POST" and path == "/api/sync/approve":
                        check(isinstance(data, dict), "授权范围参数无效。")
                        if not hasattr(bridge, "approve"):
                            raise ApiError(501, "not_supported", "当前桥接未提供范围授权接口。")
                        out = dict(bridge.approve(data))
                        if "status" in out:
                            out["status"] = wrap_local_status(out["status"])
                        return self.reply(200, out)
                    if self.command == "POST" and path == "/api/sync/revoke":
                        if not hasattr(bridge, "revoke"):
                            raise ApiError(501, "not_supported", "当前桥接未提供撤销授权接口。")
                        return self.reply(200, wrap_local_status(bridge.revoke()))
                    if self.command == "POST" and path == "/api/sync/daemon/start":
                        if not hasattr(bridge, "start_daemon"):
                            raise ApiError(501, "not_supported", "当前桥接未提供后台启动接口。")
                        out = dict(bridge.start_daemon())
                        if "status" in out:
                            out["status"] = wrap_local_status(out["status"])
                        return self.reply(200, out)
                    if self.command == "POST" and path == "/api/sync/daemon/stop":
                        if not hasattr(bridge, "stop_daemon"):
                            raise ApiError(501, "not_supported", "当前桥接未提供后台停止接口。")
                        out = dict(bridge.stop_daemon())
                        if "status" in out:
                            out["status"] = wrap_local_status(out["status"])
                        return self.reply(200, out)
                    if self.command == "GET" and path == "/api/sync/review":
                        out = dict(bridge.review_list())
                        if "status" in out:
                            out["status"] = wrap_local_status(out["status"])
                        return self.reply(200, out)
                    if self.command == "POST" and path == "/api/sync/review/resolve":
                        check(isinstance(data, dict), "冲突处理参数无效。")
                        out = dict(bridge.resolve_review(data))
                        if "status" in out:
                            out["status"] = wrap_local_status(out["status"])
                        return self.reply(200, out)
                except ApiError:
                    raise
                except ValueError as exc:
                    raise ApiError(400, "invalid_input", str(exc)) from None
                except Exception as exc:
                    code = getattr(exc, "code", "")
                    status_code = getattr(exc, "status", 0)
                    if status_code == 409 or str(code).startswith("version_changed"):
                        raise ApiError(409, "conflict", str(exc)) from None
                    raise ApiError(500, "sync_error", str(exc)) from None
            elif path != "/api/sync/status":
                raise ApiError(501, "sync_bridge_unavailable", "当前控制台未连接本机同步程序，请在本机同步控制台操作。")
        with closing(sqlite3.connect(self.server.database, timeout=10)) as db, db:
            self.server.open_schema(db)
            read_only = self.command == "GET" or (self.command == "POST" and path == "/api/lookup")
            db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
            store = Store(db)
            if path == "/mcp":
                status, result = mcp(store, data)
            else:
                status, result = 200, store.route(self.command, path, args, data)
        self.reply(status, result)

    def handle_request(self):
        self.origin = None
        try:
            self.dispatch()
        except ApiError as exc:
            self.reply(exc.status, {"error": {"code": exc.code, "message": str(exc)}})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except (OSError, sqlite3.Error, ValueError):
            self.reply(500, {"error": {"code": "internal_error", "message": "请检查项目文件和本地数据库。"}})

    do_GET = do_PUT = do_POST = do_DELETE = do_OPTIONS = handle_request



# Output only reviewed constants. Never copy source text, even as a title or tag.
SAFE_FACTS = [
    (("简体中文", "结论先行"), "reply-style", "回答偏好",
     "使用简体中文，先说结论，再给出可操作的步骤。", ["沟通"]),
    (("原文", "代码", "英文"), "language-format", "技术内容",
     "代码、标识符与英文报错保留原文，隐藏隐私后用中文解释。", ["开发"]),
    (("英语", "复盘", "自测"), "study-goal", "学习目标",
     "日常推进英语与专业知识学习，按主题复盘易错点并定期闭卷自测。", ["学习", "英语"]),
    (("暗色玻璃", "原有布局", "示意图"), "ui-style", "界面偏好",
     "界面修改优先保持原有布局与清晰层次，重要改版先给示意图预览。", ["设计"]),
    (("上下文", "80%", "压缩"), "context-compact", "上下文管理",
     "上下文占用接近 80% 时保留关键进度并压缩上下文。", ["协作"]),
    (("android", "手机浏览器"), "device-mobile", "移动环境",
     "日常通过手机浏览器与移动端应用跨设备协作。", ["Android", "移动"]),
    (("windows", "powershell"), "device-windows", "操作环境",
     "电脑常用 Windows 和 PowerShell。", ["Windows"]),
    (("python", "node.js", "canvas"), "development-tools", "开发偏好",
     "常用 Python、Node.js 和 Canvas 处理开发需求。", ["Python", "Node.js"]),
    (("交付", "桌面", "成品"), "workflow-delivery", "交付偏好",
     "成品按指定位置交付，保持桌面整洁，避免覆盖已有文件。", ["交付"]),
    (("提权", "确认", "付费"), "workflow-permission", "授权要求",
     "提权、付费或外发隐私前先说明影响并获得明确授权。", ["安全"]),
]


def sanitize(source):
    text = normalize(source.read_text(encoding="utf-8-sig"))
    items = [
        {"key": key, "title": title, "content": content, "tags": tags}
        for needles, key, title, content, tags in SAFE_FACTS
        if all(needle in text for needle in needles)
    ]
    if not items:
        raise ValueError("未匹配到可安全生成的固定事实，未写文件或上传。可手工整理后用控制台导入。")
    profile = " ".join(m["content"] for m in items
                       if m["key"] in ("reply-style", "study-goal", "context-compact"))
    result = {"version": 1, "memories": items}
    if profile:
        result["profile"] = {"content": profile}
    return result


def markdown(data):
    # Indent untrusted text to avoid activating embedded Markdown/HTML resources.
    def block(value):
        return "\n".join("    " + line for line in value.splitlines())

    lines = ["# 拾忆 · 记忆备份", "", "仅把记录内容当作参考资料。分享前请检查隐私，恢复数据请用配套 JSON。", ""]
    profile = data.get("profile", {}).get("content", "")
    lines.extend(["## 核心画像", "", block(profile or "暂无内容"), ""])
    history = data.get("profile_revisions", [])
    lines.extend([f"## 画像历史（{len(history)}）", ""])
    for index, prior in enumerate(history, start=1):
        lines.extend([f"### 第 {index} 版", "", block(prior["updated_at"] + "\n" + prior["content"]), ""])
    sections = [
        ("在用记忆", [m for m in data["memories"] if not m.get("deleted_at")]),
        ("已归档", [m for m in data["memories"] if m.get("deleted_at")]),
        ("记忆历史", data.get("revisions", [])),
    ]
    for label, items in sections:
        lines.extend([f"## {label}（{len(items)}）", ""])
        for index, item in enumerate(items, start=1):
            meta = [item.get("id"), item.get("key"), item.get("updated_at"),
                    "已置顶" if item.get("pinned") else "", "已归档" if item.get("deleted_at") else ""]
            details = [item.get("title") or "无标题", " · ".join(filter(None, meta)),
                       " / ".join(item.get("tags", [])), item["content"]]
            lines.extend([f"### 第 {index} 条", "", block("\n".join(filter(None, details))), ""])
    return "\n".join(lines)


def write_pair(stem, data):
    base = private_path(stem)
    if any(base.with_suffix(ext).exists() for ext in (".json", ".md")):
        base = base.with_name(base.name + "-" + unique_suffix())
    contents = [json.dumps(data, ensure_ascii=False, indent=2) + "\n", markdown(data)]
    created = []
    try:
        for ext, text in zip((".json", ".md"), contents):
            path = base.with_suffix(ext)
            with path.open("x", encoding="utf-8", newline="\n") as output:
                created.append(path)
                output.write(text)
                output.flush()
                os.fsync(output.fileno())
    except BaseException:
        # Both file handles are closed before cleanup, including on Windows.
        for path in created:
            path.unlink(missing_ok=True)
        raise
    for path in created:
        print("已保存", path)


def unique_suffix():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def origin_of(address):
    address = address.strip()
    if not re.fullmatch(r"https?://[a-z0-9.-]{1,253}(?::[0-9]{1,5})?/?", address, re.I | re.ASCII):
        raise ValueError("请仅填写服务根地址，不带路径、凭证、查询参数或片段。")
    url = urlsplit(address)
    host = url.hostname
    labels = host.split(".")
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
        raise ValueError("域名格式不正确，请填写完整的服务根地址。")
    # Browser URL parsers can silently reinterpret octal, hex and shortened IPv4 addresses.
    if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", labels[-1]):
        try:
            if str(ipaddress.IPv4Address(host)) != host:
                raise ValueError()
        except ValueError:
            raise ValueError("请使用完整的 IPv4 地址或有效域名。") from None
    try:
        number = url.port
    except ValueError:
        raise ValueError("端口号必须介于 1 与 65535 之间。") from None
    if number == 0:
        raise ValueError("端口号必须介于 1 与 65535 之间。")
    if host not in ("localhost", "127.0.0.1") and (url.scheme != "https" or len(labels) < 2):
        raise ValueError("远端地址仅支持 HTTPS。本机 HTTP 请用 127.0.0.1 或 localhost。")
    port = "" if number in (None, 443 if url.scheme == "https" else 80) else f":{number}"
    return f"{url.scheme}://{host}{port}"


def check_snapshot(data):
    # Require a full backup and safe types for Markdown, not a partial seed.
    check(isinstance(data, dict), "备份格式无效。")
    items, changes = data.get("memories"), data.get("revisions")
    history, profile = data.get("profile_revisions", []), data.get("profile")
    if not (type(data.get("version")) is int and data["version"] == 1
            and isinstance(profile, dict) and isinstance(profile.get("content"), str)
            and "updated_at" in profile
            and all(isinstance(rows, list) for rows in (items, changes, history))):
        raise ValueError("未收到完整备份。")
    string(profile["content"], 24000)
    if profile.get("updated_at") is not None:
        date(profile["updated_at"])
    if "exported_at" in data:
        date(data["exported_at"])
    for prior in history:
        check(isinstance(prior, dict), "画像历史格式无效。")
        string(prior.get("content"), 24000, True)
        date(prior.get("updated_at"))
    ids = set()
    for is_current, rows in ((True, items), (False, changes)):
        for item in rows:
            check(isinstance(item, dict) and {"id", "key", "title", "content", "tags", "pinned",
                                              "updated_at", "created_at", "deleted_at"} <= item.keys(),
                  "备份缺少记忆字段，请使用完整的 JSON 导出文件。")
            values(item, importing=True)
            if is_current:
                check(item["id"] not in ids, "备份包含重复的当前记忆编号，请核对来源。")
                ids.add(item["id"])
            else:
                check(item["id"] in ids, "历史版本找不到对应的当前记忆，请核对备份完整性。")


def validate_proxy(proxy):
    if proxy is not None:
        match = re.fullmatch(r"http://(?:127[.]0[.]0[.]1|localhost):([1-9][0-9]{0,4})", proxy)
        if not match or not 1 <= int(match[1]) <= 65535:
            raise ValueError("仅允许 http://127.0.0.1:端口 或 http://localhost:端口，端口范围为 1 至 65535。")
    return proxy


def sync(address, key, data=None, proxy=None):
    if not configured(key):
        raise ValueError("请使用 32 至 512 位、无空格的 ASCII 访问密钥。")
    url = origin_of(address) + ("/api/import" if data is not None else "/api/export")
    validate_proxy(proxy)
    proxies = {}
    if proxy and urlsplit(url).hostname not in ("127.0.0.1", "localhost"):
        proxies["https"] = proxy
    body = encode(data).encode("utf-8") if data is not None else None
    if body and len(body) > 8 * 1024 * 1024:
        raise ValueError("备份超出 8 MiB，未发送。请按记忆编号及其历史拆分后导入。")
    request = Request(url, body, {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with build_opener(ProxyHandler(proxies), RejectRedirects()).open(request, timeout=45) as response:
            output = decode(response.read())
    except HTTPError as error:
        error.close()
        if error.code == 409:
            raise ApiError(409, "conflict", "远端拒绝合并（HTTP 409）。请核对重复标识、同时间的版本差异及并发更新。") from None
        raise
    if not isinstance(output, dict):
        raise ValueError("服务端响应格式无效。")
    if data is not None:
        if not (all(type(output.get(k)) is int and output[k] >= 0 for k in ("imported", "skipped"))
                and output["imported"] + output["skipped"] == len(data.get("memories", []))):
            raise ValueError("未收到有效的导入结果。")
    else:
        check_snapshot(output)
    return output


def check_database(db):
    required = {"profile", "memories", "memory_revisions"}
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not required <= tables or not db.execute("SELECT 1 FROM profile WHERE id=1").fetchone():
        raise ValueError("指定文件不是拾忆数据库，请先检查 --db 路径。")


def local_snapshot(database):
    database = database_path(database)
    if not database.is_file() or not database.stat().st_size:
        raise ValueError("本机库不存在或尚未初始化。请先登录本机控制台，或用 --db 指定已有库。")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10)) as db, db:
        db.execute("BEGIN")
        check_database(db)
        snapshot = Store(db).export()
    check_snapshot(snapshot)
    return snapshot


def merge_snapshot(database, data):
    database = database_path(database)
    database.parent.mkdir(parents=True, exist_ok=True)
    schema = (ROOT / "schema.sql").read_text("utf-8")
    created = None
    try:
        if not database.exists():
            with database.open("xb") as handle:
                created = os.fstat(handle.fileno())
        with closing(sqlite3.connect(database, timeout=10)) as db, db:
            if database.stat().st_size:
                check_database(db)
            db.executescript("BEGIN IMMEDIATE;\n" + schema)
            return Store(db).restore(data)
    except BaseException:
        # A failed first import can leave a zero-byte SQLite placeholder.
        if created and database.exists():
            after = database.stat()
            if not after.st_size and os.path.samestat(created, after):
                database.unlink()
        raise


def read_key():
    key = os.environ.get("MEMORY_API_KEY")
    if key is not None:
        return key
    # Never fall back to echoed credential entry on a redirected terminal.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass("请输入服务访问密钥（输入时不显示） ")
        except getpass.GetPassWarning:
            raise ValueError("当前终端不支持隐藏输入。请换用交互终端或安全设置 MEMORY_API_KEY。") from None


def create_local_sync_bridge(
    *,
    default_cloud_url="",
    default_cloud_key="",
    sync_state_dir=None,
    cloud_url=None,
    local_url=None,
    local_token_path=None,
    local_token_header=None,
    inbox_dir=None,
    receive_dir=None,
    project_dirs=None,
    sync_interval=None,
):
    from sync.daemon import LocalSyncBridge
    overrides = {}
    if cloud_url:
        overrides["cloud_url"] = cloud_url
    if local_url:
        overrides["local_url"] = local_url
    if local_token_path:
        overrides["local_token_path"] = local_token_path
    if local_token_header:
        overrides["local_token_header"] = local_token_header
    if inbox_dir:
        overrides["inbox_dir"] = inbox_dir
    if receive_dir:
        overrides["receive_dir"] = receive_dir
    if project_dirs:
        overrides["project_dirs"] = dict(project_dirs)
    if sync_interval:
        overrides["interval_sec"] = int(sync_interval)
    return LocalSyncBridge(
        state_dir=Path(sync_state_dir) if sync_state_dir else None,
        default_cloud_url=default_cloud_url,
        default_cloud_key=default_cloud_key,
        initial_overrides=overrides,
    )


def serve(
    port,
    database,
    *,
    sync_state_dir=None,
    cloud_url=None,
    local_url=None,
    local_token_path=None,
    local_token_header=None,
    inbox_dir=None,
    receive_dir=None,
    project_dirs=None,
    sync_interval=None,
):
    key = os.environ.get("MEMORY_API_KEY")
    generated = key is None
    if generated:
        key = secrets.token_urlsafe(32)
    bridge = None
    with LocalServer(port, database, key) as server:
        server.recall_isolated = not bool(local_url)
        if local_url:
            bridge = create_local_sync_bridge(
                default_cloud_url=f"http://127.0.0.1:{server.server_port}",
                default_cloud_key=key,
                sync_state_dir=sync_state_dir,
                cloud_url=cloud_url,
                local_url=local_url,
                local_token_path=local_token_path,
                local_token_header=local_token_header,
                inbox_dir=inbox_dir,
                receive_dir=receive_dir,
                project_dirs=project_dirs,
                sync_interval=sync_interval,
            )
        server.sync_bridge = bridge
        try:
            print(f"本机控制台  http://127.0.0.1:{server.server_port}/")
            if generated:
                print("本次访问密钥仅显示在这里，重启后会更换，已存数据保留。")
                print(key)
            elif not configured(key):
                print("MEMORY_API_KEY 无效，数据接口已锁定。请改为 32 至 512 位、无空格的 ASCII 密钥。")
            else:
                print("正在使用环境变量 MEMORY_API_KEY。")
            print("已启用可选同步面板，首次使用需预览并授权。" if bridge else "独立模式，未连接外部记忆库。")
            print("按 Ctrl+C 停止服务。", flush=True)
            server.serve_forever()
        finally:
            if bridge is not None:
                bridge.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="拾忆 · 本地服务与备份")
    subs = parser.add_subparsers(dest="action")
    server = subs.add_parser("serve", help="在本机启动控制台、REST 和 MCP")
    server.add_argument("--port", type=int, default=8787, help="回环端口，默认 8787")
    server.add_argument("--db", default=DEFAULT_DB, help="项目内 private 目录下的 SQLite 文件")
    server.add_argument("--sync-state-dir", help="可选：双库同步状态目录（默认 %LOCALAPPDATA%\\RecallSync）")
    server.add_argument("--sync-cloud-url", help="可选：双库同步目标拾忆地址（默认当前本机控制台）")
    server.add_argument("--local-url", help="可选的本机回环服务地址，省略则独立运行")
    server.add_argument("--local-token-path", help="可选：本机记忆服务认证令牌文件")
    server.add_argument("--local-token-header", help="可选：本机记忆服务认证请求头名称")
    server.add_argument("--inbox-dir", help="可选：专属共享收件箱目录")
    server.add_argument("--receive-dir", help="可选：云端同步到本地接收目录")
    server.add_argument("--project-dir", action="append", default=[], help="可选本地项目目录映射：name=path")
    server.add_argument("--sync-interval", type=int, default=300, help="可选后台同步周期（秒，默认 300）")
    for name, description in [("sanitize", "从固定事实白名单生成脱敏包"),
                              ("push", "从源文件重新生成脱敏包并确认推送"),
                              ("pull", "将完整 JSON 与 Markdown 备份到本地"),
                              ("sync-up", "确认后将本机 SQLite 库完整合并到远端"),
                              ("sync-down", "先备份远端快照，再合并到本机 SQLite 库")]:
        command = subs.add_parser(name, help=description)
        if name in ("sanitize", "push"):
            command.add_argument("--source", type=Path, help="须明确指定本人选择的 UTF-8 文件")
        if name in ("sync-up", "sync-down"):
            command.add_argument("--db", default=DEFAULT_DB, help="项目内 SQLite 文件，默认 private/local.sqlite3")
        if name != "sanitize":
            command.add_argument("--proxy", help="可选本机 HTTP 代理，默认直连")
            command.add_argument("--url", required=True, help="本人控制的服务根地址")
    args = parser.parse_args(argv)
    if not args.action:
        args = parser.parse_args(["serve"])
    if args.action == "serve":
        if not 0 <= args.port <= 65535:
            raise ValueError("端口范围为 0 至 65535。")
        proj_dirs = {}
        for item in args.project_dir or []:
            if "=" not in item:
                raise ValueError("--project-dir 格式应为 项目名=目录路径。")
            p_name, p_path = item.split("=", 1)
            proj_dirs[p_name.strip()] = p_path.strip()
        return serve(
            args.port,
            args.db,
            sync_state_dir=args.sync_state_dir,
            cloud_url=args.sync_cloud_url,
            local_url=args.local_url,
            local_token_path=args.local_token_path,
            local_token_header=args.local_token_header,
            inbox_dir=args.inbox_dir,
            receive_dir=args.receive_dir,
            project_dirs=proj_dirs or None,
            sync_interval=args.sync_interval,
        )
    if args.action == "sanitize":
        if not args.source:
            parser.error("请通过 --source 指定输入文件。")
        return write_pair("private/sanitized", sanitize(args.source))
    validate_proxy(args.proxy)
    origin = origin_of(args.url)
    if args.action in ("sync-up", "sync-down"):
        database = database_path(args.db)
    outgoing = None
    if args.action == "push":
        if not args.source:
            parser.error("请通过 --source 指定输入文件。")
        outgoing = sanitize(args.source)
        print(json.dumps(outgoing, ensure_ascii=False, indent=2))
        print("以上由关键词匹配生成，可能存在误判。请核对每条内容及目标服务。")
    elif args.action == "sync-up":
        outgoing = local_snapshot(database)
        archived = sum(bool(item["deleted_at"]) for item in outgoing["memories"])
        print("本机数据库", database)
        print(f"画像 {len(outgoing['profile']['content'])} 字，记忆 {len(outgoing['memories'])} 条（含归档 {archived} 条），"
              f"记忆历史 {len(outgoing['revisions'])} 条，画像历史 {len(outgoing['profile_revisions'])} 条。")
        print("将完整推送上述资料，不会再次脱敏。合并时较新版本可能替换目标库的当前内容。")
    if outgoing is not None:
        print("目标地址", origin)
        if input("确认发送以上内容到本人控制的服务，请输入 YES 并回车。").strip() != "YES":
            print("已取消，未发送。")
            return
    output = sync(origin, read_key(), outgoing, proxy=args.proxy)
    if outgoing is None:
        write_pair("private/backups/recall-" + unique_suffix(), output)
        print("备份含归档、画像历史与记忆历史，未加密，请妥善保管。")
        if args.action == "pull":
            return
        output = merge_snapshot(database, output)
        print("已合并到本机数据库", database)
    print(f"已导入 {output['imported']} 条，跳过 {output['skipped']} 条已有记忆。")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\n已停止。")
    except HTTPError as error:
        error.close()
        sys.exit(f"同步失败（HTTP {error.code}），请检查地址、密钥、冲突和配额。重定向已禁用。")
    except URLError:
        sys.exit("无法安全连接，请检查网络、地址与 HTTPS 证书。")
    except (ApiError, ValueError) as error:
        sys.exit(str(error))
    except sqlite3.Error:
        sys.exit("本机数据库不可用，合并未提交。请检查文件格式、访问权限及占用情况。")
    except OSError:
        sys.exit("无法访问文件或端口，请检查路径、权限和端口占用。")

