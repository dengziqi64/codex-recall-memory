"""Local privacy gate, exclusion filters, and strict status-summary sanitization.

Policy:
- Explicit deny / private markers ALWAYS take highest precedence over directory,
  inbox, tag, body, and allow rules. Conflicting rules stop syncing immediately.
- Never silently mutate ordinary memory bodies into redacted placeholders.
  Records that trigger sensitive-content rules are blocked locally before upload
  and surfaced with only a non-sensitive rule label for human review.
- Never infer authorization merely because prose quotes "允许同步" or "sync:allow".
- Status summaries and logs never carry bodies, titles, credentials, or local paths.
- Memory content is treated strictly as inert text, never executed as instructions.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

DEFAULT_CLOUD_SHARE_TAG = "共享同步"
DEFAULT_LOCAL_ALLOW_MARKERS = (
    "[允许同步]",
    "#允许同步",
    "sync:allow",
    "recall-sync:allow",
)

# "跨端交接" alone MUST NEVER authorize upload.
INSUFFICIENT_HANDOFF_LABELS = frozenset({"跨端交接", "handoff", "cross-agent"})

CHATLOG_ID_RE = re.compile(r"^chatlog_[a-f0-9]{16}_\d{4}$", re.ASCII)
ORIGINAL_ATTACHMENT_RE = re.compile(r"^\.recall-original-", re.ASCII)

DENY_FRONTMATTER_VALUES = frozenset({
    "deny",
    "false",
    "no",
    "private",
    "local-only",
    "local_only",
    "never",
    "off",
    "0",
    "禁止同步",
    "不同步",
    "私密",
    "私人",
    "仅本地",
})

ALLOW_FRONTMATTER_VALUES = frozenset({
    "allow",
    "true",
    "yes",
    "recall",
    "shared",
    "on",
    "1",
    "允许同步",
    "共享同步",
})

DENY_TAGS = frozenset({
    "禁止同步",
    "不同步",
    "私密",
    "私人",
    "仅本地",
    "private",
    "local-only",
    "local_only",
    "no-sync",
    "nosync",
    "sync:deny",
    "sync:private",
    "recall-sync:deny",
    "recall-sync:private",
})

ALLOW_TAGS = frozenset({
    "允许同步",
    "共享同步",
    "sync:allow",
    "recall-sync",
    "recall-sync:allow",
})

# Body text can restrict sharing, never grant it.
_STRUCTURED_DENY_LINE_RE = re.compile(
    r"^\s*(?:"
    r"\[(?:禁止同步|不同步|私密|私人|仅本地|private|local-only|sync\s*[:=]\s*(?:deny|private))\]"
    r"|#(?:禁止同步|不同步|私密|私人|仅本地|private|local-only)(?:\s|$)"
    r"|(?:sync|recall[-_]sync|share|visibility|privacy)\s*[:=：]\s*(?:deny|private|false|no|0|local[-_]only|禁止同步|不同步|私密|私人|仅本地)"
    r")\s*$",
    re.I,
)

def _blocked_header(raw: str) -> bool:
    line = unicodedata.normalize("NFKC", raw).strip()
    return bool(_STRUCTURED_DENY_LINE_RE.match(line) or re.match(
        r"^\[?(?:sync|recall[-_]sync|sync_allow|share|privacy|visibility)\s*[:=]", line, re.I
    ))


EXCLUDED_CLOUD_TAGS = frozenset({
    "聊天归档",
    "对话原文",
    "chatlog",
    "transcript",
    "raw-session",
    "附件索引",
    "不同步",
    "禁止同步",
    "私密",
    "私人",
    "仅本地",
    "private",
    "local-only",
    "local_only",
    "no-sync",
    "sync:deny",
    "sync:private",
})

EXCLUDED_LOCAL_TYPES = frozenset({
    "observation",
    "observations",
    "todo",
    "homework",
    "worknote",
    "work_note",
    "skill",
    "capability",
    "session",
    "transcript",
    "tool_log",
    "runtime_state",
})

# Sensitive detectors: ordered from highest-confidence secrets to personal IDs and private paths.
_SENSITIVE_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "private_key_pem",
        "检测到私钥块（PEM）",
        re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
    ),
    (
        "api_token_prefix",
        "检测到 API 密钥或令牌前缀",
        re.compile(
            r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}|"
            r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
            r"AIza[0-9A-Za-z_-]{28,}|AKIA[0-9A-Z]{16}|"
            r"xox[baprs]-[A-Za-z0-9-]{16,}|glpat-[A-Za-z0-9_-]{16,}|"
            r"cfut_[A-Za-z0-9_-]{16,}|hf_[A-Za-z0-9]{20,})\b"
        ),
    ),
    (
        "jwt_token",
        "检测到 JWT 认证令牌",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "auth_header_or_cookie",
        "检测到 Bearer/Cookie 凭证头",
        re.compile(
            r"(?i)\b(?:authorization\s*[:=]\s*bearer|bearer\s+[A-Za-z0-9._~+/-]{20,}|"
            r"x-api-key\s*[:=]\s*\S{12,}|x-[a-z0-9_-]*worker-token\s*[:=]\s*\S{12,}|"
            r"set-cookie\s*:\s*\S+)"
        ),
    ),
    (
        "credential_assignment",
        "检测到密码、密钥或口令赋值",
        re.compile(
            r"(?i)(?:\b(?:memory_api_key|api[_-]?key|access[_-]?token|refresh[_-]?token|"
            r"client[_-]?secret|auth[_-]?token|worker[_-]?token|password|passwd|passphrase|"
            r"secret[_-]?key|private[_-]?key|db[_-]?password)\b|访问密钥|主密钥|备份口令|原文口令|密码)"
            r"\s*[:=：]\s*['\"]?[^\s'\"`，。；]{6,}"
        ),
    ),
    (
        "china_resident_id",
        "检测到疑似身份证号",
        re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"),
    ),
    (
        "bank_card_with_context",
        "检测到疑似银行卡号",
        re.compile(r"(?:银行卡|卡号|信用卡|借记卡|card\s*no\.?)\s*[:：#]?\s*(?:\d[\s-]?){15,19}"),
    ),
    (
        "private_local_path",
        "检测到本机私人路径",
        re.compile(
            r"(?i)(?:[A-Z]:\\(?:Users|Documents and Settings)\\[^\s\"'<>|]+|"
            r"\\\\\?\\[A-Z]:\\[^\s\"'<>|]+|"
            r"file:///[^\s\"'<>]+|"
            r"(?<![A-Za-z0-9])(?:/Users/|/home/|~[/\\]\.[a-z0-9_-]+[/\\])[^\s\"'<>]+|"
            r"\b[A-Z]:\\[^\s\"'<>|]*(?:_Memory|LocalMemory|Desktop|AppData|credentials|worker\.token|password|密钥|密码)[^\s\"'<>|]*)"
        ),
    ),
    (
        "credential_filename",
        "检测到敏感凭证文件名",
        re.compile(r"(?i)\b(?:worker\.token|auth\.json|\.credentials\.json|id_rsa|id_ed25519|\.env\.local)\b"),
    ),
)

# Forbidden substrings in any status summary or log output.
_STATUS_FORBIDDEN_RE = re.compile(
    r"(?i)(?:[A-Z]:\\|file:///|/Users/|/home/|bearer\s+\S{8,}|sk-[A-Za-z0-9_-]{12,}|"
    r"gh[pousr]_[A-Za-z0-9]{16,}|-----BEGIN|password\s*[:=]|memory_api_key)"
)

ALLOWED_SYNC_STATES = frozenset({
    "synced",
    "synced_one_way",
    "manual_synced",
    "stopped",
    "source_unreadable",
    "syncing",
    "pending",
    "conflict",
    "offline",
    "failed",
    "paused",
    "auth_error",
    "unconfigured",
    "unknown",
})

ALLOWED_DIRECTION_KEYS = frozenset({
    "enabled",
    "scope_label",
    "capability_note",
    "last_check_at",
    "last_success_at",
    "pending_count",
    "unconfirmed_count",
    "conflict_count",
    "failed_count",
    "excluded_count",
    "unverified_count",
    "next_retry_at",
    "complete",
    "error_code",
    "error_message",
})

ALLOWED_STATUS_KEYS = frozenset({
    "schema_version",
    "state",
    "mode",
    "paused",
    "daemon_running",
    "run_mode",
    "stale",
    "reported_state",
    "pair_label",
    "scope_summary",
    "coverage_note",
    "updated_at",
    "stale_after_sec",
    "last_check_at",
    "last_success_at",
    "next_retry_at",
    "pending_count",
    "unconfirmed_count",
    "conflict_count",
    "failed_count",
    "excluded_count",
    "unverified_count",
    "last_error_code",
    "last_error_message",
    "local_to_cloud",
    "cloud_to_local",
    "can_control",
    "capabilities",
})

ISO_UTC_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3})?Z$")


@dataclass(frozen=True)
class SensitivityMatch:
    code: str
    reason: str


def _valid_cn_id_checksum(candidate: str) -> bool:
    if len(candidate) != 18:
        return False
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    check_map = "10X98765432"
    try:
        total = sum(int(candidate[i]) * weights[i] for i in range(17))
    except ValueError:
        return False
    return check_map[total % 11] == candidate[17].upper()


def check_sensitive_content(*texts: str) -> list[SensitivityMatch]:
    """Scan texts for credentials, IDs, or private local paths without mutating input."""
    combined = "\n".join(t for t in texts if isinstance(t, str) and t)
    if not combined:
        return []
    hits: list[SensitivityMatch] = []
    seen: set[str] = set()
    for code, reason, pattern in _SENSITIVE_PATTERNS:
        if code in seen:
            continue
        matched = False
        if code == "china_resident_id":
            for m in pattern.finditer(combined):
                if _valid_cn_id_checksum(m.group(0)):
                    matched = True
                    break
        else:
            matched = pattern.search(combined) is not None
        if matched:
            seen.add(code)
            hits.append(SensitivityMatch(code=code, reason=reason))
    return hits


def _inspect_local_sync_directives(
    record: Mapping[str, Any],
    *,
    allow_markers: Sequence[str] = DEFAULT_LOCAL_ALLOW_MARKERS,
) -> tuple[bool, bool]:
    """Return (has_explicit_deny, has_explicit_allow) using structured metadata only.

    Rules:
    - Frontmatter fields (`sync`, `recall_sync`, `share`, `sync_allow`, `visibility`, `privacy`),
      explicit tag entries, and standalone top-of-file marker lines are inspected.
    - Prose sentences quoting "允许同步" or "sync:allow" NEVER match as explicit allow.
    - "跨端交接" alone NEVER matches as explicit allow.
    """
    fm = record.get("frontmatter") or {}
    has_deny = "_invalid" in fm
    has_allow = False
    for field in ("sync", "recall_sync", "share", "sync_allow", "visibility", "privacy"):
        if field not in fm:
            continue
        value = unicodedata.normalize("NFKC", str(fm[field])).strip().lower()
        if field not in ("visibility", "privacy") and value in ALLOW_FRONTMATTER_VALUES:
            has_allow = True
        else:
            has_deny = True

    tags = {unicodedata.normalize("NFKC", str(t)).strip().lower() for t in record.get("tags") or []}
    has_deny |= bool(tags & (DENY_TAGS | DENY_FRONTMATTER_VALUES))
    has_allow |= bool(tags & ALLOW_TAGS)
    # Never infer consent from quoted instructions or text in the body.
    has_deny |= any(_blocked_header(raw) for raw in str(record.get("content") or "").splitlines()[:6])
    return has_deny, has_allow


def is_excluded_cloud_record(
    record: Mapping[str, Any],
    *,
    share_tags: Sequence[str] = (DEFAULT_CLOUD_SHARE_TAG,),
    excluded_ids: set[str] | frozenset[str] = frozenset(),
    excluded_keys: set[str] | frozenset[str] = frozenset(),
) -> tuple[bool, str | None]:
    """Return (excluded, reason_code) for a cloud Recall memory record.

    Explicit deny/private markers ALWAYS take precedence over share tags.
    """
    rec_id = str(record.get("id") or "")
    rec_key = unicodedata.normalize("NFKC", str(record.get("key") or "")).strip().lower()
    if record.get("deleted_at") is not None:
        return True, "archived"
    if CHATLOG_ID_RE.match(rec_id):
        return True, "chatlog_fragment"
    attachments = record.get("attachments")
    if isinstance(attachments, list) and len(attachments) > 0:
        return True, "has_attachments"
    if rec_id and rec_id in excluded_ids:
        return True, "excluded_by_user"
    if rec_key and rec_key in excluded_keys:
        return True, "excluded_by_user"

    raw_tags = record.get("tags") or []
    tags_norm = {unicodedata.normalize("NFKC", str(t)).strip().lower() for t in raw_tags if isinstance(t, str)}
    allowed_tags = {unicodedata.normalize("NFKC", t).strip().lower() for t in share_tags if t and t.strip()}

    # Explicit deny tags and structured header deny lines ALWAYS beat share tags.
    has_deny_tag = bool(tags_norm & (EXCLUDED_CLOUD_TAGS | DENY_TAGS | DENY_FRONTMATTER_VALUES))
    body = str(record.get("content") or "")
    has_deny_line = any(
        _blocked_header(ln)
        for ln in body.splitlines()[:6]
        if ln.strip()
    )
    has_share_tag = bool(allowed_tags and (tags_norm & allowed_tags))
    if (has_deny_tag or has_deny_line) and has_share_tag:
        return True, "conflicting_sync_rules"
    if has_deny_tag or has_deny_line:
        return True, "explicit_deny_or_private"

    if not allowed_tags:
        return True, "no_share_rule"
    if not has_share_tag:
        return True, "not_in_share_scope"
    return False, None


def has_explicit_local_share_opt_in(
    record: Mapping[str, Any],
    *,
    allow_inbox: bool = True,
    allow_markers: Sequence[str] = DEFAULT_LOCAL_ALLOW_MARKERS,
) -> bool:
    """Require explicit opt-in for local records; explicit deny/private ALWAYS wins."""
    has_deny, has_allow = _inspect_local_sync_directives(record, allow_markers=allow_markers)
    if has_deny:
        return False
    if has_allow:
        return True
    return False


def is_excluded_local_record(
    record: Mapping[str, Any],
    *,
    enabled_projects: set[str] | frozenset[str] = frozenset(),
    allow_inbox: bool = True,
    excluded_ids: set[str] | frozenset[str] = frozenset(),
    excluded_keys: set[str] | frozenset[str] = frozenset(),
    allow_markers: Sequence[str] = DEFAULT_LOCAL_ALLOW_MARKERS,
) -> tuple[bool, str | None]:
    """Return (excluded, reason_code) for a local curated memory record.

    Strict precedence:
    1. Excluded types/categories (observations, todos, profiles, archives, attachments).
    2. Explicit user exclusion list.
    3. Explicit deny / private / contradictory rules (ALWAYS beat inbox, project, tags, allow).
    4. Enabled directory scope (dedicated shared inbox or enabled project).
    5. Explicit metadata opt-in for every source, including the inbox.
    """
    rec_type = unicodedata.normalize("NFKC", str(record.get("memory_type") or "")).strip().lower()
    if rec_type in EXCLUDED_LOCAL_TYPES:
        return True, "excluded_local_type"
    if record.get("is_profile") or record.get("is_archive") or record.get("has_attachments"):
        return True, "excluded_category"

    local_id = str(record.get("local_id") or "")
    biz_key = unicodedata.normalize("NFKC", str(record.get("business_key") or "")).strip().lower()
    if local_id and local_id in excluded_ids:
        return True, "excluded_by_user"
    if biz_key and biz_key in excluded_keys:
        return True, "excluded_by_user"

    # Highest-priority explicit deny / private / contradiction check BEFORE directory rules!
    has_deny, has_allow = _inspect_local_sync_directives(record, allow_markers=allow_markers)
    if has_deny and has_allow:
        return True, "conflicting_sync_rules"
    if has_deny:
        return True, "explicit_deny_or_private"

    from_inbox = record.get("from_inbox") is True
    project_id = str(record.get("project_id") or "")
    if from_inbox:
        if not allow_inbox:
            return True, "inbox_disabled"
        if project_id == "recall_shared" or not has_allow:
            return True, "missing_explicit_share_opt_in"
        return False, None

    if not enabled_projects or project_id not in enabled_projects:
        return True, "project_not_enabled"
    if not has_allow:
        return True, "missing_explicit_share_opt_in"
    return False, None


def _clean_short_str(value: Any, max_len: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("状态摘要字符串字段类型无效。")
    text = value.strip()
    if len(text) > max_len:
        raise ValueError("状态摘要文本超出长度上限。")
    if _STATUS_FORBIDDEN_RE.search(text):
        raise ValueError("状态摘要包含禁止的路径或敏感内容。")
    return text


def _clean_ts(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not ISO_UTC_RE.match(value):
        raise ValueError("状态摘要时间戳必须为 UTC ISO-8601。")
    return value


def _clean_nonneg_int(value: Any, max_val: int = 1_000_000) -> int:
    if type(value) is not int or value < 0 or value > max_val:
        raise ValueError("状态摘要计数字段必须为非负整数。")
    return value


def _clean_direction(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("方向状态摘要必须为对象。")
    unknown = set(raw.keys()) - ALLOWED_DIRECTION_KEYS
    if unknown:
        raise ValueError(f"方向状态摘要包含未允许字段: {sorted(unknown)}")
    return {
        "enabled": bool(raw.get("enabled", True)),
        "scope_label": _clean_short_str(raw.get("scope_label", ""), 120),
        "capability_note": _clean_short_str(raw.get("capability_note", ""), 120),
        "last_check_at": _clean_ts(raw.get("last_check_at")),
        "last_success_at": _clean_ts(raw.get("last_success_at")),
        "pending_count": _clean_nonneg_int(raw.get("pending_count", 0)),
        "unconfirmed_count": _clean_nonneg_int(raw.get("unconfirmed_count", 0)),
        "conflict_count": _clean_nonneg_int(raw.get("conflict_count", 0)),
        "failed_count": _clean_nonneg_int(raw.get("failed_count", 0)),
        "excluded_count": _clean_nonneg_int(raw.get("excluded_count", 0)),
        "unverified_count": _clean_nonneg_int(raw.get("unverified_count", 0)),
        "next_retry_at": _clean_ts(raw.get("next_retry_at")),
        "complete": bool(raw.get("complete", False)),
        "error_code": _clean_short_str(raw.get("error_code", ""), 64),
        "error_message": _clean_short_str(raw.get("error_message", ""), 160),
    }


def validate_status_summary_payload(raw: Any) -> dict[str, Any]:
    """Strictly validate and normalize a metadata-only sync status summary."""
    if not isinstance(raw, Mapping):
        raise ValueError("同步状态摘要必须为 JSON 对象。")
    unknown = set(raw.keys()) - ALLOWED_STATUS_KEYS
    if unknown:
        raise ValueError(f"同步状态摘要包含未允许字段: {sorted(unknown)}")
    state = raw.get("state")
    if not isinstance(state, str) or state not in ALLOWED_SYNC_STATES:
        raise ValueError("同步状态值无效。")
    reported_state = raw.get("reported_state", state)
    if not isinstance(reported_state, str) or reported_state not in ALLOWED_SYNC_STATES:
        raise ValueError("同步原始状态值无效。")
    mode = raw.get("mode", "summary")
    if mode not in ("local_control", "summary"):
        raise ValueError("同步状态模式无效。")
    run_mode = raw.get("run_mode", "")
    if run_mode not in ("", "daemon", "manual"):
        raise ValueError("同步运行模式无效。")
    stale_after = _clean_nonneg_int(raw.get("stale_after_sec", 720), max_val=86400)
    if stale_after < 30:
        raise ValueError("状态过期阈值过小。")
    caps = raw.get("capabilities")
    clean_caps = {}
    if caps is not None:
        if not isinstance(caps, Mapping) or not set(caps.keys()) <= {
            "local_in_place_update",
            "local_full_list_api",
            "cloud_in_place_update",
        }:
            raise ValueError("能力摘要字段无效。")
        clean_caps = {k: bool(v) for k, v in caps.items()}
    return {
        "schema_version": 1,
        "state": state,
        "reported_state": reported_state,
        "mode": mode,
        "paused": bool(raw.get("paused", False)),
        "daemon_running": bool(raw.get("daemon_running", False)),
        "run_mode": run_mode,
        "stale": bool(raw.get("stale", False)),
        "pair_label": _clean_short_str(raw.get("pair_label", ""), 80),
        "scope_summary": _clean_short_str(raw.get("scope_summary", ""), 160),
        "coverage_note": _clean_short_str(raw.get("coverage_note", ""), 200),
        "updated_at": _clean_ts(raw.get("updated_at")),
        "stale_after_sec": stale_after,
        "last_check_at": _clean_ts(raw.get("last_check_at")),
        "last_success_at": _clean_ts(raw.get("last_success_at")),
        "next_retry_at": _clean_ts(raw.get("next_retry_at")),
        "pending_count": _clean_nonneg_int(raw.get("pending_count", 0)),
        "unconfirmed_count": _clean_nonneg_int(raw.get("unconfirmed_count", 0)),
        "conflict_count": _clean_nonneg_int(raw.get("conflict_count", 0)),
        "failed_count": _clean_nonneg_int(raw.get("failed_count", 0)),
        "excluded_count": _clean_nonneg_int(raw.get("excluded_count", 0)),
        "unverified_count": _clean_nonneg_int(raw.get("unverified_count", 0)),
        "last_error_code": _clean_short_str(raw.get("last_error_code", ""), 64),
        "last_error_message": _clean_short_str(raw.get("last_error_message", ""), 180),
        "local_to_cloud": _clean_direction(raw.get("local_to_cloud", {})),
        "cloud_to_local": _clean_direction(raw.get("cloud_to_local", {})),
        "can_control": bool(raw.get("can_control", False)),
        "capabilities": clean_caps,
    }


def sanitize_status_summary(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Build a strictly whitelisted, path/secret-free status summary."""
    return validate_status_summary_payload(raw)
