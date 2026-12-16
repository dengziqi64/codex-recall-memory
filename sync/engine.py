"""Core bidirectional incremental sync, strict deduplication, and conflict-protection engine."""

from __future__ import annotations

import ctypes
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .canonical import (
    build_diff_lines,
    canonical_text,
    canonical_title,
    content_fingerprint,
    normalize_business_key,
    safe_slug,
    similarity_score,
)
from .local_memory_adapter import LocalMemoryAdapter, LocalScanResult, parse_markdown_memory
from .privacy import (
    DEFAULT_CLOUD_SHARE_TAG,
    check_sensitive_content,
    is_excluded_cloud_record,
    is_excluded_local_record,
    sanitize_status_summary,
)
from .recall_adapter import CloudScanResult, RecallAdapter, SyncAdapterError
from .state import SyncStateStore, utc_now

NEAR_DUPLICATE_THRESHOLD = 0.72


def is_pid_alive(pid: int | None) -> bool:
    """Return True iff the given OS process ID is currently running."""
    if not pid or not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _parse_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _future_utc(seconds: int) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=max(1, int(seconds))))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _backoff_seconds(attempts: int) -> int:
    schedule = (30, 60, 120, 300, 600, 1800)
    idx = min(max(0, attempts - 1), len(schedule) - 1)
    return schedule[idx]


def _snapshot_local(rec: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "local_id": rec.get("local_id"),
        "file_name": rec.get("file_name"),
        "project_id": rec.get("project_id"),
        "business_key": rec.get("business_key") or "",
        "title": rec.get("title") or "",
        "content": rec.get("content") or "",
        "content_hash": rec.get("content_hash") or content_fingerprint(str(rec.get("content") or "")),
        "version": rec.get("version") or "",
        "doc_id": rec.get("doc_id") or "",
    }


def _snapshot_cloud(rec: Mapping[str, Any]) -> dict[str, Any]:
    content = canonical_text(str(rec.get("content") or ""))
    return {
        "cloud_id": rec.get("id"),
        "business_key": normalize_business_key(rec.get("key")),
        "title": canonical_title(str(rec.get("title") or "")),
        "content": content,
        "content_hash": content_fingerprint(content),
        "tags": list(rec.get("tags") or []),
        "pinned": bool(rec.get("pinned", False)),
        "updated_at": rec.get("updated_at") or "",
        "deleted_at": rec.get("deleted_at"),
    }


class SyncEngine:
    """Orchestrates preview, approved bidirectional sync, deduplication, conflict resolution, and status reporting."""

    def __init__(
        self,
        *,
        pair_id: str,
        state: SyncStateStore,
        local_adapter: LocalMemoryAdapter,
        cloud_adapter: RecallAdapter,
        cloud_origin: str,
        cloud_key_fp: str,
        local_root_id: str,
        pair_label: str = "本机记忆库 ⇄ 拾忆",
        can_control: bool = True,
    ) -> None:
        self.pair_id = pair_id
        self.state = state
        self.local = local_adapter
        self.cloud = cloud_adapter
        self.can_control = can_control
        self._lock = threading.Lock()
        self._running = False
        self.state.ensure_pair(
            pair_id,
            cloud_origin=cloud_origin,
            cloud_key_fp=cloud_key_fp,
            local_root_id=local_root_id,
            pair_label=pair_label,
        )

    def config(self) -> dict[str, Any]:
        return self.state.get_pair_config(self.pair_id)

    def _l2c_enabled(self, cfg: Mapping[str, Any]) -> bool:
        return bool(cfg.get("enable_local_to_cloud", True)) and (
            bool(cfg.get("allow_inbox")) or bool(cfg.get("enabled_projects"))
        )

    def _c2l_enabled(self, cfg: Mapping[str, Any]) -> bool:
        return bool(cfg.get("enable_cloud_to_local", True)) and bool(
            [t for t in cfg.get("cloud_share_tags") or [] if str(t).strip()]
        )

    def _scope_empty(self, cfg: Mapping[str, Any]) -> bool:
        return not (self._l2c_enabled(cfg) or self._c2l_enabled(cfg))

    def _normalized_scope(
        self,
        *,
        allow_inbox: bool,
        enabled_projects: Sequence[str],
        cloud_share_tags: Sequence[str],
        enable_local_to_cloud: bool,
        enable_cloud_to_local: bool,
    ) -> dict[str, Any]:
        return {
            "allow_inbox": bool(allow_inbox),
            "enabled_projects": sorted({str(p).strip() for p in enabled_projects if str(p).strip()}),
            "cloud_share_tags": list(dict.fromkeys(str(t).strip() for t in cloud_share_tags if str(t).strip())),
            "enable_local_to_cloud": bool(enable_local_to_cloud),
            "enable_cloud_to_local": bool(enable_cloud_to_local),
        }

    def pause(self) -> dict[str, Any]:
        self.state.update_pair_config(self.pair_id, paused=True)
        self.state.append_audit(self.pair_id, event="paused")
        return self.build_status_summary()

    def resume(self) -> dict[str, Any]:
        self.state.update_pair_config(self.pair_id, paused=False)
        self.state.append_audit(self.pair_id, event="resumed")
        return self.build_status_summary()

    def revoke_scope(self) -> dict[str, Any]:
        """Revoke share approval and cancel all queued/failed ops without deleting any user records."""
        cancelled = self.state.cancel_pending_operations(
            self.pair_id,
            reason_code="scope_revoked",
            reason_msg="用户已撤销共享授权，旧队列任务已取消且不会补传",
        )
        self.state.update_pair_config(
            self.pair_id,
            approved=False,
            paused=False,
            approved_at=None,
            approved_preview_token=None,
        )
        self.state.append_audit(self.pair_id, event="scope_revoked", count=cancelled)
        return self.build_status_summary()

    def approve_scope(
        self,
        *,
        allow_inbox: bool = False,
        enabled_projects: Sequence[str] = (),
        cloud_share_tags: Sequence[str] = (DEFAULT_CLOUD_SHARE_TAG,),
        enable_local_to_cloud: bool = True,
        enable_cloud_to_local: bool = True,
        local_allow_markers: Sequence[str] | None = None,
        exclude_local_ids: Sequence[str] = (),
        exclude_cloud_ids: Sequence[str] = (),
        exclude_keys: Sequence[str] = (),
        selected_history_local_ids: Sequence[str] | None = (),
        selected_history_cloud_ids: Sequence[str] | None = (),
        preview_token: str | None = None,
        poll_interval_sec: int | None = None,
    ) -> dict[str, Any]:
        """Confirm long-term share rules bound strictly to a complete read-only preview snapshot.

        Safety guarantees:
        - Requires a valid, complete `preview_token` matching the requested scope.
        - Pre-existing historical records are NOT uploaded unless explicitly listed in
          `selected_history_local_ids` / `selected_history_cloud_ids` (default empty!).
        - Selected historical records are re-verified against their previewed versions before
          approval so modified items cannot slip in unnoticed.
        - New compliant records created AFTER approval sync automatically.
        """
        if not preview_token:
            raise ValueError("首次授权或变更范围前必须先执行只读预览并传入 preview_token。")
        snap = self.state.get_preview_snapshot(self.pair_id, preview_token)
        if not snap:
            raise ValueError("预览令牌不存在或已失效，请重新执行只读预览。")
        if not snap["complete"]:
            raise ValueError("预览结果不完整（存在目录不可访问或扫描失败），禁止推断授权，请修复后重新预览。")

        requested_scope = self._normalized_scope(
            allow_inbox=allow_inbox,
            enabled_projects=enabled_projects,
            cloud_share_tags=cloud_share_tags,
            enable_local_to_cloud=enable_local_to_cloud,
            enable_cloud_to_local=enable_cloud_to_local,
        )
        if requested_scope != snap["scope"]:
            raise ValueError("待确认的共享范围与预览快照不一致，请重新预览后再确认。")
        if self._scope_empty(requested_scope):
            raise ValueError("至少需启用一个有效的共享入口或云端共享标签。")

        chosen_local = {str(x) for x in (selected_history_local_ids or ()) if str(x)}
        chosen_cloud = {str(x) for x in (selected_history_cloud_ids or ()) if str(x)}
        snap_l2c: dict[str, dict[str, Any]] = snap["items"].get("local_to_cloud") or {}
        snap_c2l: dict[str, dict[str, Any]] = snap["items"].get("cloud_to_local") or {}

        unknown_local = chosen_local - set(snap_l2c.keys())
        if unknown_local:
            raise ValueError("所选本地历史记录不在当前预览快照中，请重新预览。")
        unknown_cloud = chosen_cloud - set(snap_c2l.keys())
        if unknown_cloud:
            raise ValueError("所选云端历史记录不在当前预览快照中，请重新预览。")

        # Rebuild the plan, including unselected records on both endpoints.
        live = self.preview(**requested_scope, _verify_only=True)
        if not live["complete"] or live["items"] != snap["items"]:
            raise ValueError("预览后记忆已变化或扫描不完整，请重新预览后再确认。")

        # Unselected pre-existing items MUST be excluded so they are never auto-backfilled.
        unselected_local = [lid for lid in snap_l2c.keys() if lid not in chosen_local]
        unselected_cloud = [cid for cid in snap_c2l.keys() if cid not in chosen_cloud]

        cfg = self.config()
        ex_local = (set(cfg["excluded_local_ids"]) | set(exclude_local_ids) | set(unselected_local)) - chosen_local
        ex_cloud = (set(cfg["excluded_cloud_ids"]) | set(exclude_cloud_ids) | set(unselected_cloud)) - chosen_cloud
        changes: dict[str, Any] = {
            "approved": True,
            "paused": False,
            "allow_inbox": requested_scope["allow_inbox"],
            "enable_local_to_cloud": requested_scope["enable_local_to_cloud"],
            "enable_cloud_to_local": requested_scope["enable_cloud_to_local"],
            "enabled_projects": requested_scope["enabled_projects"],
            "cloud_share_tags": requested_scope["cloud_share_tags"],
            "excluded_local_ids": sorted(ex_local),
            "excluded_cloud_ids": sorted(ex_cloud),
            "excluded_keys": sorted(set(cfg["excluded_keys"]) | {normalize_business_key(k) for k in exclude_keys if k}),
            "approved_at": utc_now(),
            "approved_preview_token": preview_token,
        }
        if local_allow_markers is not None:
            changes["local_allow_markers"] = list(local_allow_markers)
        if poll_interval_sec is not None:
            changes["poll_interval_sec"] = max(1, int(poll_interval_sec))

        updated = self.state.update_pair_config(self.pair_id, **changes)
        self.state.append_audit(
            self.pair_id,
            event="scope_approved",
            count=len(chosen_local) + len(chosen_cloud),
        )
        return updated

    def _classify_pair(
        self,
        *,
        cfg: Mapping[str, Any],
        local_scan: LocalScanResult,
        cloud_scan: CloudScanResult,
        lookup_missing_cloud: bool = True,
    ) -> dict[str, Any]:
        """Pure side-effect-free reconciliation planner used by both preview() and sync_once()."""
        mappings = self.state.list_mappings(self.pair_id)
        map_by_local: dict[str, dict[str, Any]] = {}
        map_by_cloud: dict[str, dict[str, Any]] = {}
        for m in mappings:
            if m.get("local_id"):
                map_by_local[m["local_id"]] = m
            if m.get("cloud_id"):
                map_by_cloud[m["cloud_id"]] = m

        enabled_projects = set(cfg.get("enabled_projects") or [])
        allow_inbox = bool(cfg.get("allow_inbox", True))
        cloud_share_tags = list(cfg.get("cloud_share_tags") or [])
        local_allow_markers = list(cfg.get("local_allow_markers") or [])
        ex_local = set(cfg.get("excluded_local_ids") or [])
        ex_cloud = set(cfg.get("excluded_cloud_ids") or [])
        ex_keys = set(cfg.get("excluded_keys") or [])

        local_all = {r["local_id"]: r for r in local_scan.items}
        cloud_all = {str(r["id"]): r for r in cloud_scan.items}

        local_eligible: dict[str, dict[str, Any]] = {}
        cloud_eligible: dict[str, dict[str, Any]] = {}
        excluded_local: list[dict[str, Any]] = []
        excluded_cloud: list[dict[str, Any]] = []

        for lid, rec in local_all.items():
            is_ex, reason = is_excluded_local_record(
                rec,
                enabled_projects=enabled_projects,
                allow_inbox=allow_inbox,
                excluded_ids=ex_local,
                excluded_keys=ex_keys,
                allow_markers=local_allow_markers,
            )
            if is_ex:
                excluded_local.append({"local_id": lid, "reason_code": reason})
                continue
            sensitive = check_sensitive_content(rec.get("title", ""), rec.get("content", ""))
            if sensitive:
                excluded_local.append({
                    "local_id": lid,
                    "reason_code": "sensitive_blocked",
                    "rules": [s.code for s in sensitive],
                    "reason_text": "、".join(s.reason for s in sensitive),
                })
                continue
            local_eligible[lid] = rec

        for cid, rec in cloud_all.items():
            is_ex, reason = is_excluded_cloud_record(
                rec,
                share_tags=cloud_share_tags,
                excluded_ids=ex_cloud,
                excluded_keys=ex_keys,
            )
            if is_ex:
                excluded_cloud.append({"cloud_id": cid, "reason_code": reason})
                continue
            sensitive = check_sensitive_content(str(rec.get("title") or ""), str(rec.get("content") or ""))
            if sensitive:
                excluded_cloud.append({
                    "cloud_id": cid,
                    "reason_code": "sensitive_blocked",
                    "rules": [s.code for s in sensitive],
                    "reason_text": "、".join(s.reason for s in sensitive),
                })
                continue
            cloud_eligible[cid] = rec

        plan: dict[str, Any] = {
            "l2c_create": [],
            "l2c_update": [],
            "c2l_create": [],
            "c2l_update": [],
            "auto_link": [],
            "identical": [],
            "reviews": [],
            "mapping_transitions": [],
            "excluded_local": excluded_local,
            "excluded_cloud": excluded_cloud,
            "unverified": [],
        }

        handled_local: set[str] = set()
        handled_cloud: set[str] = set()

        # Lookup archived/missing cloud records for active mappings whose cloud_id isn't in active list.
        missing_cloud_lookup: dict[str, dict[str, Any]] = {}
        if lookup_missing_cloud and cloud_scan.complete:
            probe_keys: list[str] = []
            for m in mappings:
                if m["state"] != "active" or not m.get("cloud_id"):
                    continue
                if m["cloud_id"] not in cloud_all and m.get("cloud_dedupe"):
                    probe_keys.append(m["cloud_dedupe"])
            if probe_keys:
                try:
                    for hit in self.cloud.lookup_dedupes(probe_keys):
                        missing_cloud_lookup[str(hit["id"])] = hit
                except SyncAdapterError:
                    pass

        # Phase 1: Reconcile existing mappings first (mapping identity beats title/body).
        for m in mappings:
            mid = m["mapping_id"]
            lid = m.get("local_id")
            cid = m.get("cloud_id")

            # Stopped mappings never auto-resurrect, auto-delete, or re-sync.
            if m["state"] in ("stopped_archived_cloud", "stopped_unshared", "stopped_deleted_local"):
                if lid:
                    handled_local.add(lid)
                if cid:
                    handled_cloud.add(cid)
                continue

            l_raw = local_all.get(lid) if lid else None
            c_raw = cloud_all.get(cid) if cid else None
            l_rec = local_eligible.get(lid) if lid else None
            c_rec = cloud_eligible.get(cid) if cid else None

            if lid:
                handled_local.add(lid)
            if cid:
                handled_cloud.add(cid)

            # Check stopped/unverified states without ever deleting or resurrecting the other side.
            if cid and c_raw is None:
                if not cloud_scan.complete:
                    plan["unverified"].append({
                        "mapping_id": mid,
                        "direction": "cloud_to_local",
                        "reason_code": "cloud_scan_incomplete",
                        "reason_text": cloud_scan.reason or "云端扫描不完整，暂不判定记录状态",
                    })
                    continue
                archived_hit = missing_cloud_lookup.get(cid)
                if archived_hit and archived_hit.get("deleted_at"):
                    plan["mapping_transitions"].append({
                        "mapping_id": mid,
                        "state": "stopped_archived_cloud",
                        "reason": "云端记录已归档，已停止后续同步并保留本地原文",
                    })
                else:
                    plan["mapping_transitions"].append({
                        "mapping_id": mid,
                        "state": "unverified",
                        "reason": "云端记录消失或暂无法核实，已标记待核实且未删除本地原文",
                    })
                    plan["unverified"].append({
                        "mapping_id": mid,
                        "direction": "cloud_to_local",
                        "local_id": lid,
                        "cloud_id": cid,
                        "reason_code": "cloud_record_missing",
                        "reason_text": "云端原记录未在活跃列表或归档中出现，已标记待核实，不会删除本地原文。",
                        "local": _snapshot_local(l_raw) if l_raw else None,
                    })
                continue

            if cid and c_raw is not None and c_rec is None:
                # Cloud record still exists actively, but share tag removed / excluded / sensitive.
                is_ex, ex_reason = is_excluded_cloud_record(
                    c_raw, share_tags=cloud_share_tags, excluded_ids=ex_cloud, excluded_keys=ex_keys
                )
                if ex_reason in ("not_in_share_scope", "excluded_tag", "excluded_by_user", "archived"):
                    plan["mapping_transitions"].append({
                        "mapping_id": mid,
                        "state": "stopped_unshared",
                        "reason": "云端已取消共享或列入排除，已停止后续同步并保留本地原文",
                    })
                else:
                    plan["unverified"].append({
                        "mapping_id": mid,
                        "direction": "cloud_to_local",
                        "local_id": lid,
                        "cloud_id": cid,
                        "reason_code": ex_reason or "sensitive_blocked",
                        "reason_text": "云端记录命中隐私或排除规则，已暂停该条同步并保留双端原文。",
                    })
                continue

            if lid and l_raw is None:
                if not local_scan.complete:
                    plan["unverified"].append({
                        "mapping_id": mid,
                        "direction": "local_to_cloud",
                        "reason_code": "local_scan_incomplete",
                        "reason_text": local_scan.reason or "本地目录扫描不完整，暂不判定记录状态",
                    })
                    continue
                plan["mapping_transitions"].append({
                    "mapping_id": mid,
                    "state": "unverified",
                    "reason": "本地记录文件不可见或已移出，已标记待核实，绝不删除云端记录",
                })
                plan["unverified"].append({
                    "mapping_id": mid,
                    "direction": "local_to_cloud",
                    "local_id": lid,
                    "cloud_id": cid,
                    "reason_code": "local_record_missing",
                    "reason_text": "本地原文件消失或无访问权限，已标记待核实，云端原文完好保留。",
                    "cloud": _snapshot_cloud(c_raw) if c_raw else None,
                })
                continue

            if lid and l_raw is not None and l_rec is None:
                is_ex, ex_reason = is_excluded_local_record(
                    l_raw,
                    enabled_projects=enabled_projects,
                    allow_inbox=allow_inbox,
                    excluded_ids=ex_local,
                    excluded_keys=ex_keys,
                    allow_markers=local_allow_markers,
                )
                if ex_reason in ("missing_explicit_share_opt_in", "excluded_by_user", "project_not_enabled", "inbox_disabled"):
                    plan["mapping_transitions"].append({
                        "mapping_id": mid,
                        "state": "stopped_unshared",
                        "reason": "本地已取消共享标记或移出共享范围，已停止后续同步并保留云端原文",
                    })
                else:
                    plan["unverified"].append({
                        "mapping_id": mid,
                        "direction": "local_to_cloud",
                        "local_id": lid,
                        "cloud_id": cid,
                        "reason_code": ex_reason or "sensitive_blocked",
                        "reason_text": "本地记录命中敏感拦截规则，已阻止外发并保留双端原文。",
                    })
                continue

            if not l_rec or not c_rec:
                continue

            # Both sides present & eligible: compare against confirmed base fingerprint.
            l_hash = l_rec["content_hash"]
            c_content = canonical_text(str(c_rec.get("content") or ""))
            c_hash = content_fingerprint(c_content)
            l_title = canonical_title(str(l_rec.get("title") or ""))
            c_title = canonical_title(str(c_rec.get("title") or ""))
            base_hash = m["base_content_hash"]
            base_title = canonical_title(m.get("base_title") or "")

            l_changed = (l_hash != base_hash) or (bool(base_title) and l_title != base_title and l_title != c_title)
            c_changed = (c_hash != base_hash) or (bool(base_title) and c_title != base_title and c_title != l_title)

            if not l_changed and not c_changed:
                plan["identical"].append({"mapping_id": mid, "local_id": lid, "cloud_id": cid})
                continue

            if l_changed and c_changed:
                if l_hash == c_hash and l_title == c_title:
                    # Converged identically on both sides -> refresh baseline only, zero writes.
                    plan["identical"].append({
                        "mapping_id": mid,
                        "local_id": lid,
                        "cloud_id": cid,
                        "refresh_baseline": True,
                        "local": l_rec,
                        "cloud": c_rec,
                    })
                else:
                    plan["reviews"].append({
                        "kind": "conflict",
                        "direction": "bidirectional",
                        "mapping_id": mid,
                        "business_key": m.get("business_key") or l_rec.get("business_key") or normalize_business_key(c_rec.get("key")),
                        "local_id": lid,
                        "cloud_id": cid,
                        "reason_code": "both_sides_modified",
                        "reason_text": "同一条记忆在本地与云端均已修改且内容不同，请对比上次同步版与两端现版后选择。",
                        "base": {
                            "title": m.get("base_title") or "",
                            "content": m.get("base_content") or "",
                            "content_hash": base_hash,
                            "local_version": m.get("base_local_version"),
                            "cloud_updated_at": m.get("base_cloud_updated_at"),
                        },
                        "local": _snapshot_local(l_rec),
                        "cloud": _snapshot_cloud(c_rec),
                    })
                continue

            if l_changed and not c_changed:
                # Verify cloud version really didn't drift underneath.
                if m.get("base_cloud_updated_at") and c_rec.get("updated_at") != m.get("base_cloud_updated_at") and c_hash != base_hash:
                    plan["reviews"].append({
                        "kind": "conflict",
                        "direction": "bidirectional",
                        "mapping_id": mid,
                        "business_key": m.get("business_key") or "",
                        "local_id": lid,
                        "cloud_id": cid,
                        "reason_code": "cloud_version_changed",
                        "reason_text": "云端版本时间已变化，请确认后再更新。",
                        "base": {"title": m.get("base_title") or "", "content": m.get("base_content") or "", "content_hash": base_hash},
                        "local": _snapshot_local(l_rec),
                        "cloud": _snapshot_cloud(c_rec),
                    })
                else:
                    plan["l2c_update"].append({
                        "mapping": m,
                        "local": l_rec,
                        "cloud": c_rec,
                    })
                continue

            if c_changed and not l_changed:
                if self.local.supports_in_place_update:
                    plan["c2l_update"].append({
                        "mapping": m,
                        "local": l_rec,
                        "cloud": c_rec,
                    })
                else:
                    # Local worker /remember appends on existing slug rather than replacing cleanly.
                    # Never fake an update by appending; surface for explicit human review.
                    plan["reviews"].append({
                        "kind": "append_only_update",
                        "direction": "cloud_to_local",
                        "mapping_id": mid,
                        "business_key": m.get("business_key") or normalize_business_key(c_rec.get("key")),
                        "local_id": lid,
                        "cloud_id": cid,
                        "reason_code": "local_append_only",
                        "reason_text": "云端记录已更新，但本机记忆服务 /remember 仅支持追加而不支持原位覆盖，请确认是否生成新版独立条目或暂缓。",
                        "base": {
                            "title": m.get("base_title") or "",
                            "content": m.get("base_content") or "",
                            "content_hash": base_hash,
                            "cloud_updated_at": m.get("base_cloud_updated_at"),
                        },
                        "local": _snapshot_local(l_rec),
                        "cloud": _snapshot_cloud(c_rec),
                    })

        # Phase 2: Reconcile unmapped eligible records on both sides (strict dedup rules).
        unmapped_local = [r for lid, r in local_eligible.items() if lid not in handled_local]
        unmapped_cloud = [r for cid, r in cloud_eligible.items() if cid not in handled_cloud]

        # Build lookup indices across ALL active cloud records (including already-mapped) for conflict/dup detection.
        cloud_by_key: dict[str, list[dict[str, Any]]] = {}
        cloud_by_hash: dict[str, list[dict[str, Any]]] = {}
        cloud_by_title: dict[str, list[dict[str, Any]]] = {}
        for c in unmapped_cloud:
            ck = normalize_business_key(c.get("key"))
            ch = content_fingerprint(str(c.get("content") or ""))
            ct = canonical_title(str(c.get("title") or "")).lower()
            if ck:
                cloud_by_key.setdefault(ck, []).append(c)
            cloud_by_hash.setdefault(ch, []).append(c)
            if ct:
                cloud_by_title.setdefault(ct, []).append(c)

        matched_cloud_ids: set[str] = set()
        matched_local_ids: set[str] = set()

        # Also check collisions against existing cloud_all (even outside share scope) so we don't accidentally hit 409 or duplicate.
        all_cloud_by_key: dict[str, list[dict[str, Any]]] = {}
        all_cloud_by_hash: dict[str, list[dict[str, Any]]] = {}
        all_cloud_by_title: dict[str, list[dict[str, Any]]] = {}
        for c in cloud_all.values():
            if c.get("deleted_at"):
                continue
            ck = normalize_business_key(c.get("key"))
            ch = content_fingerprint(str(c.get("content") or ""))
            ct = canonical_title(str(c.get("title") or "")).lower()
            if ck:
                all_cloud_by_key.setdefault(ck, []).append(c)
            all_cloud_by_hash.setdefault(ch, []).append(c)
            if ct:
                all_cloud_by_title.setdefault(ct, []).append(c)

        for l_rec in unmapped_local:
            lid = l_rec["local_id"]
            lk = normalize_business_key(l_rec.get("business_key"))
            lh = l_rec["content_hash"]
            lt = canonical_title(str(l_rec.get("title") or "")).lower()

            # 2a. Strict auto-link ONLY when same scope, non-empty key identical AND canonical content hash identical, and unique.
            if lk:
                scoped_key_hits = [c for c in cloud_by_key.get(lk, []) if str(c["id"]) not in matched_cloud_ids]
                if len(scoped_key_hits) == 1:
                    cand = scoped_key_hits[0]
                    if content_fingerprint(str(cand.get("content") or "")) == lh:
                        matched_local_ids.add(lid)
                        matched_cloud_ids.add(str(cand["id"]))
                        plan["auto_link"].append({"local": l_rec, "cloud": cand})
                        continue
                    # Same key, different content -> human review!
                    matched_local_ids.add(lid)
                    matched_cloud_ids.add(str(cand["id"]))
                    plan["reviews"].append({
                        "kind": "conflict",
                        "direction": "bidirectional",
                        "business_key": lk,
                        "local_id": lid,
                        "cloud_id": str(cand["id"]),
                        "reason_code": "same_key_different_content",
                        "reason_text": "双端存在相同业务标识（key）但正文不同，禁止自动覆盖，请对比确认。",
                        "local": _snapshot_local(l_rec),
                        "cloud": _snapshot_cloud(cand),
                    })
                    continue
                elif len(scoped_key_hits) > 1:
                    matched_local_ids.add(lid)
                    plan["reviews"].append({
                        "kind": "suspected_duplicate",
                        "direction": "local_to_cloud",
                        "business_key": lk,
                        "local_id": lid,
                        "reason_code": "multiple_candidates",
                        "reason_text": "同一业务标识匹配到多条云端候选记录，需人工确认关联。",
                        "local": _snapshot_local(l_rec),
                        "candidates": [_snapshot_cloud(c) for c in scoped_key_hits],
                    })
                    continue

                # Key collides with an existing cloud record outside share scope -> review, never overwrite silently.
                out_hits = [c for c in all_cloud_by_key.get(lk, []) if str(c["id"]) not in matched_cloud_ids]
                if out_hits:
                    matched_local_ids.add(lid)
                    plan["reviews"].append({
                        "kind": "suspected_duplicate",
                        "direction": "local_to_cloud",
                        "business_key": lk,
                        "local_id": lid,
                        "cloud_id": str(out_hits[0]["id"]),
                        "reason_code": "key_exists_outside_scope",
                        "reason_text": "云端已存在同 key 记录（未在共享范围内），为防覆盖或冲突已转待确认。",
                        "local": _snapshot_local(l_rec),
                        "cloud": _snapshot_cloud(out_hits[0]),
                    })
                    continue

            # 2b. Different key (or unkeyed) with identical canonical body -> suspected duplicate, never auto-merge!
            same_body_hits = [c for c in all_cloud_by_hash.get(lh, []) if str(c["id"]) not in matched_cloud_ids]
            if same_body_hits:
                cand = same_body_hits[0]
                matched_local_ids.add(lid)
                if str(cand["id"]) in cloud_eligible:
                    matched_cloud_ids.add(str(cand["id"]))
                plan["reviews"].append({
                    "kind": "suspected_duplicate",
                    "direction": "local_to_cloud",
                    "business_key": lk or normalize_business_key(cand.get("key")),
                    "local_id": lid,
                    "cloud_id": str(cand["id"]),
                    "reason_code": "different_key_same_content",
                    "reason_text": "正文内容相同但业务标识不同（或无 key），疑似重复，请确认是否关联而不新增副本。",
                    "local": _snapshot_local(l_rec),
                    "cloud": _snapshot_cloud(cand),
                    "candidates": [_snapshot_cloud(c) for c in same_body_hits[:5]],
                })
                continue

            # 2c. Same title, different content -> review (same title NEVER implies same record).
            same_title_hits = [
                c for c in all_cloud_by_title.get(lt, [])
                if lt and str(c["id"]) not in matched_cloud_ids
            ]
            if same_title_hits:
                cand = same_title_hits[0]
                matched_local_ids.add(lid)
                if str(cand["id"]) in cloud_eligible:
                    matched_cloud_ids.add(str(cand["id"]))
                plan["reviews"].append({
                    "kind": "suspected_duplicate",
                    "direction": "local_to_cloud",
                    "business_key": lk,
                    "local_id": lid,
                    "cloud_id": str(cand["id"]),
                    "reason_code": "same_title_different_content",
                    "reason_text": "存在同名标题但正文不同的记录，相同标题不代表同一条，请人工确认。",
                    "local": _snapshot_local(l_rec),
                    "cloud": _snapshot_cloud(cand),
                    "candidates": [_snapshot_cloud(c) for c in same_title_hits[:5]],
                })
                continue

            # 2d. Near-duplicate text similarity check against eligible unmapped cloud items.
            near_hits: list[tuple[float, dict[str, Any]]] = []
            for cand in unmapped_cloud:
                if str(cand["id"]) in matched_cloud_ids:
                    continue
                score = similarity_score(l_rec["content"], str(cand.get("content") or ""))
                if score >= NEAR_DUPLICATE_THRESHOLD:
                    near_hits.append((score, cand))
            if near_hits:
                near_hits.sort(key=lambda pair: pair[0], reverse=True)
                best_score, cand = near_hits[0]
                matched_local_ids.add(lid)
                matched_cloud_ids.add(str(cand["id"]))
                plan["reviews"].append({
                    "kind": "suspected_duplicate",
                    "direction": "local_to_cloud",
                    "business_key": lk,
                    "local_id": lid,
                    "cloud_id": str(cand["id"]),
                    "reason_code": "near_duplicate_text",
                    "reason_text": f"发现近似文本（相似度 {best_score:.0%}），不做模糊自动合并，请对比确认。",
                    "local": _snapshot_local(l_rec),
                    "cloud": _snapshot_cloud(cand),
                    "candidates": [_snapshot_cloud(c) for _, c in near_hits[:5]],
                })
                continue

            # Clean new local record -> create on cloud.
            matched_local_ids.add(lid)
            plan["l2c_create"].append({"local": l_rec})

        # Remaining unmatched unmapped cloud records -> check against ALL local records before creating locally.
        all_local_by_key: dict[str, list[dict[str, Any]]] = {}
        all_local_by_hash: dict[str, list[dict[str, Any]]] = {}
        all_local_by_title: dict[str, list[dict[str, Any]]] = {}
        for l_item in local_all.values():
            lk = normalize_business_key(l_item.get("business_key"))
            lh = l_item["content_hash"]
            lt = canonical_title(str(l_item.get("title") or "")).lower()
            if lk:
                all_local_by_key.setdefault(lk, []).append(l_item)
            all_local_by_hash.setdefault(lh, []).append(l_item)
            if lt:
                all_local_by_title.setdefault(lt, []).append(l_item)

        for c_rec in unmapped_cloud:
            cid = str(c_rec["id"])
            if cid in matched_cloud_ids:
                continue
            ck = normalize_business_key(c_rec.get("key"))
            ch = content_fingerprint(str(c_rec.get("content") or ""))
            ct = canonical_title(str(c_rec.get("title") or "")).lower()

            if ck and all_local_by_key.get(ck):
                cand = all_local_by_key[ck][0]
                plan["reviews"].append({
                    "kind": "suspected_duplicate",
                    "direction": "cloud_to_local",
                    "business_key": ck,
                    "local_id": cand["local_id"],
                    "cloud_id": cid,
                    "reason_code": "key_exists_locally",
                    "reason_text": "本地已存在相同业务标识的记录，已转人工确认避免覆盖或重复。",
                    "local": _snapshot_local(cand),
                    "cloud": _snapshot_cloud(c_rec),
                })
                continue

            if all_local_by_hash.get(ch):
                cand = all_local_by_hash[ch][0]
                plan["reviews"].append({
                    "kind": "suspected_duplicate",
                    "direction": "cloud_to_local",
                    "business_key": ck,
                    "local_id": cand["local_id"],
                    "cloud_id": cid,
                    "reason_code": "different_key_same_content",
                    "reason_text": "本地已存在正文一致但未建立映射的记录，疑似重复，请确认是否关联。",
                    "local": _snapshot_local(cand),
                    "cloud": _snapshot_cloud(c_rec),
                })
                continue

            if ct and all_local_by_title.get(ct):
                cand = all_local_by_title[ct][0]
                plan["reviews"].append({
                    "kind": "suspected_duplicate",
                    "direction": "cloud_to_local",
                    "business_key": ck,
                    "local_id": cand["local_id"],
                    "cloud_id": cid,
                    "reason_code": "same_title_different_content",
                    "reason_text": "本地存在同名标题但正文不同的记录，请人工确认。",
                    "local": _snapshot_local(cand),
                    "cloud": _snapshot_cloud(c_rec),
                })
                continue

            plan["c2l_create"].append({"cloud": c_rec})

        return plan

    def preview(
        self,
        *,
        allow_inbox: bool | None = None,
        enabled_projects: Sequence[str] | None = None,
        cloud_share_tags: Sequence[str] | None = None,
        enable_local_to_cloud: bool | None = None,
        enable_cloud_to_local: bool | None = None,
        _verify_only: bool = False,
    ) -> dict[str, Any]:
        """Strictly read-only preview before enabling automatic sync. Zero writes on either side."""
        cfg = dict(self.config())
        if allow_inbox is not None:
            cfg["allow_inbox"] = bool(allow_inbox)
        if enabled_projects is not None:
            cfg["enabled_projects"] = list(enabled_projects)
        if cloud_share_tags is not None:
            cfg["cloud_share_tags"] = list(cloud_share_tags)
        if enable_local_to_cloud is not None:
            cfg["enable_local_to_cloud"] = bool(enable_local_to_cloud)
        if enable_cloud_to_local is not None:
            cfg["enable_cloud_to_local"] = bool(enable_cloud_to_local)

        scope = self._normalized_scope(
            allow_inbox=bool(cfg["allow_inbox"]),
            enabled_projects=cfg["enabled_projects"],
            cloud_share_tags=cfg["cloud_share_tags"],
            enable_local_to_cloud=bool(cfg.get("enable_local_to_cloud", True)),
            enable_cloud_to_local=bool(cfg.get("enable_cloud_to_local", True)),
        )
        cfg.update(scope)
        l2c_on = self._l2c_enabled(cfg)
        c2l_on = self._c2l_enabled(cfg)

        local_scan = self.local.scan_local_memories(
            allow_inbox=bool(cfg["allow_inbox"]) if l2c_on else False,
            enabled_projects=cfg["enabled_projects"] if l2c_on else (),
            include_receive_dir=c2l_on,
        )
        cloud_error_msg = ""
        try:
            cloud_scan = self.cloud.list_all_active()
        except SyncAdapterError as exc:
            cloud_error_msg = str(exc)
            cloud_scan = CloudScanResult([], 0, False, cloud_error_msg, 0)

        plan = self._classify_pair(cfg=cfg, local_scan=local_scan, cloud_scan=cloud_scan)

        l2c_create = plan["l2c_create"] if l2c_on else []
        l2c_update = plan["l2c_update"] if l2c_on else []
        c2l_create = plan["c2l_create"] if c2l_on else []
        c2l_update = plan["c2l_update"] if c2l_on else []

        def _counts(direction: str) -> dict[str, int]:
            if direction == "local_to_cloud":
                creates = len(l2c_create)
                updates = len(l2c_update)
                excluded = len(plan["excluded_local"])
            else:
                creates = len(c2l_create)
                updates = len(c2l_update)
                excluded = len(plan["excluded_cloud"])
            suspected = sum(
                1 for r in plan["reviews"]
                if r["kind"] == "suspected_duplicate" and r["direction"] in (direction, "bidirectional")
            )
            conflicts = sum(
                1 for r in plan["reviews"]
                if r["kind"] in ("conflict", "append_only_update") and r["direction"] in (direction, "bidirectional")
            )
            unverified = sum(1 for u in plan["unverified"] if u.get("direction") == direction)
            return {
                "to_create": creates,
                "to_update": updates,
                "identical": len(plan["identical"]) + len(plan["auto_link"]),
                "suspected_duplicate": suspected,
                "conflict": conflicts,
                "excluded": excluded,
                "unverified": unverified,
            }

        l2c_items = [
            {
                "action": "create",
                "local_id": entry["local"]["local_id"],
                "business_key": entry["local"]["business_key"],
                "title": entry["local"]["title"],
                "excerpt": entry["local"]["content"][:160],
                "project_id": entry["local"]["project_id"],
                "version": entry["local"]["version"],
                "content_hash": entry["local"]["content_hash"],
            }
            for entry in l2c_create
        ] + [
            {
                "action": "update",
                "mapping_id": entry["mapping"]["mapping_id"],
                "local_id": entry["local"]["local_id"],
                "cloud_id": entry["cloud"]["id"],
                "business_key": entry["local"]["business_key"],
                "title": entry["local"]["title"],
                "version": entry["local"]["version"],
                "content_hash": entry["local"]["content_hash"],
                "diff": build_diff_lines(entry["cloud"]["content"], entry["local"]["content"], max_lines=40),
            }
            for entry in l2c_update
        ]

        c2l_items = [
            {
                "action": "create",
                "cloud_id": str(entry["cloud"]["id"]),
                "business_key": normalize_business_key(entry["cloud"].get("key")),
                "title": entry["cloud"].get("title") or "",
                "excerpt": str(entry["cloud"].get("content") or "")[:160],
                "updated_at": str(entry["cloud"].get("updated_at") or ""),
                "content_hash": content_fingerprint(str(entry["cloud"].get("content") or "")),
            }
            for entry in c2l_create
        ] + [
            {
                "action": "update",
                "mapping_id": entry["mapping"]["mapping_id"],
                "cloud_id": str(entry["cloud"]["id"]),
                "local_id": entry["local"]["local_id"],
                "business_key": normalize_business_key(entry["cloud"].get("key")),
                "title": entry["cloud"].get("title") or "",
                "updated_at": str(entry["cloud"].get("updated_at") or ""),
                "content_hash": content_fingerprint(str(entry["cloud"].get("content") or "")),
                "diff": build_diff_lines(entry["local"]["content"], entry["cloud"]["content"], max_lines=40),
            }
            for entry in c2l_update
        ]

        preview_complete = bool(local_scan.complete and cloud_scan.complete and not local_scan.inaccessible_sources)
        snap_items = {
            "local_versions": {r["local_id"]: r["version"] for r in local_scan.items},
            "cloud_versions": {str(r["id"]): str(r["updated_at"]) for r in cloud_scan.items},
            "local_to_cloud": {
                it["local_id"]: {
                    "content_hash": it["content_hash"],
                    "version": it["version"],
                    "title": it["title"],
                }
                for it in l2c_items
                if it.get("local_id")
            },
            "cloud_to_local": {
                it["cloud_id"]: {
                    "content_hash": it["content_hash"],
                    "updated_at": it["updated_at"],
                    "title": it["title"],
                }
                for it in c2l_items
                if it.get("cloud_id")
            },
        }
        if _verify_only:
            return {"complete": preview_complete, "items": snap_items}
        preview_token = self.state.save_preview_snapshot(
            self.pair_id,
            scope=scope,
            items=snap_items,
            complete=preview_complete,
        )

        return {
            "read_only": True,
            "preview_token": preview_token,
            "preview_complete": preview_complete,
            "local_complete": local_scan.complete,
            "cloud_complete": cloud_scan.complete,
            "local_error": local_scan.reason,
            "cloud_error": cloud_error_msg or cloud_scan.reason,
            "inaccessible_sources": list(local_scan.inaccessible_sources),
            "scope": scope,
            "available_projects": self.local.available_project_ids(),
            "counts": {
                "local_to_cloud": _counts("local_to_cloud"),
                "cloud_to_local": _counts("cloud_to_local"),
            },
            "items": {
                "local_to_cloud": l2c_items,
                "cloud_to_local": c2l_items,
                "reviews": plan["reviews"],
                "excluded": {
                    "local_to_cloud": plan["excluded_local"],
                    "cloud_to_local": plan["excluded_cloud"],
                },
                "unverified": plan["unverified"],
            },
            "capabilities": {
                "local_in_place_update": self.local.supports_in_place_update,
                "local_full_list_api": self.local.supports_full_list_api,
                "cloud_in_place_update": self.cloud.supports_in_place_update,
            },
        }

    # --- Operation execution & recovery (WAL-first, zero blind retries, live pre-write revalidation) ---

    def _revalidate_operation_before_write(
        self,
        op: dict[str, Any],
        *,
        allow_when_paused: bool = False,
    ) -> tuple[bool, str]:
        """Re-check pair binding, authorization, live source existence/version/markers, and privacy BEFORE any write.

        Never blindly send cached payload_json after revoke, edit, deletion, or directory loss.
        Returns (allowed_to_write, status_code_if_blocked).
        """
        cfg = self.config()
        if op.get("pair_id") != self.pair_id:
            self.state.update_operation(
                op["op_id"],
                status="cancelled_revoked",
                next_retry_at=None,
                last_error_code="pair_mismatch",
                last_error_msg="任务与当前同步配对不一致，已取消发送",
            )
            return False, "cancelled"

        if not cfg["approved"] or self._scope_empty(cfg):
            self.state.update_operation(
                op["op_id"],
                status="cancelled_revoked",
                next_retry_at=None,
                last_error_code="scope_revoked",
                last_error_msg="共享范围未授权或已撤销，已取消旧队列发送",
            )
            return False, "cancelled"

        if cfg["paused"] and not allow_when_paused:
            return False, "paused"

        direction = op["direction"]
        payload = op["payload"]

        if direction == "local_to_cloud":
            if not self._l2c_enabled(cfg):
                self.state.update_operation(
                    op["op_id"],
                    status="cancelled_revoked",
                    next_retry_at=None,
                    last_error_code="direction_disabled",
                    last_error_msg="本地到云端同步方向已关闭，已取消发送",
                )
                return False, "cancelled"

            live_scan = self.local.scan_local_memories(
                allow_inbox=bool(cfg["allow_inbox"]),
                enabled_projects=cfg["enabled_projects"],
                include_receive_dir=self._c2l_enabled(cfg),
            )
            if not live_scan.complete:
                self.state.update_operation(
                    op["op_id"],
                    status="needs_verify",
                    next_retry_at=None,
                    last_error_code="local_source_inaccessible",
                    last_error_msg=live_scan.reason or "本地源目录不可访问，已暂停发送待核实",
                )
                return False, "needs_verify"

            live_rec = next((r for r in live_scan.items if r["local_id"] == op["source_id"]), None)
            if live_rec is None:
                # Check if file vanished or moved out of approved scope.
                raw_path = payload.get("abs_path")
                if raw_path and Path(raw_path).is_file():
                    self.state.update_operation(
                        op["op_id"],
                        status="cancelled_revoked",
                        next_retry_at=None,
                        last_error_code="moved_out_of_scope",
                        last_error_msg="源记录已移出已授权共享目录，已取消发送",
                    )
                    return False, "cancelled"
                if op.get("mapping_id"):
                    self.state.update_operation(
                        op["op_id"],
                        status="needs_verify",
                        next_retry_at=None,
                        last_error_code="source_missing",
                        last_error_msg="重试前未能读取到源本地文件，已暂停待核实",
                    )
                    return False, "needs_verify"
                self.state.update_operation(
                    op["op_id"],
                    status="cancelled_source_missing",
                    next_retry_at=None,
                    last_error_code="source_missing",
                    last_error_msg="源本地记录已不存在，已取消队列发送",
                )
                return False, "cancelled"

            is_ex, ex_reason = is_excluded_local_record(
                live_rec,
                enabled_projects=set(cfg.get("enabled_projects") or []),
                allow_inbox=bool(cfg.get("allow_inbox")),
                excluded_ids=set(cfg.get("excluded_local_ids") or []),
                excluded_keys=set(cfg.get("excluded_keys") or []),
                allow_markers=list(cfg.get("local_allow_markers") or []),
            )
            if is_ex:
                self.state.update_operation(
                    op["op_id"],
                    status="cancelled_revoked",
                    next_retry_at=None,
                    last_error_code=ex_reason or "revoked",
                    last_error_msg="发送前复查未通过：源记录已拒绝或撤销共享，已取消发送",
                )
                self.state.append_audit(self.pair_id, event="op_cancelled_revoked", direction=direction, code=ex_reason or "revoked")
                return False, "cancelled"

            if check_sensitive_content(live_rec.get("title", ""), live_rec.get("content", "")):
                self.state.update_operation(
                    op["op_id"],
                    status="cancelled_sensitive",
                    next_retry_at=None,
                    last_error_code="sensitive_blocked",
                    last_error_msg="发送前复查命中敏感内容规则，已阻止并取消发送",
                )
                self.state.append_audit(self.pair_id, event="op_cancelled_sensitive", direction=direction, code="sensitive_blocked")
                return False, "cancelled"

            want_title = canonical_title(str(payload.get("title") or ""))
            want_ver = payload.get("local_version")
            if (
                live_rec["content_hash"] != op["payload_hash"]
                or canonical_title(live_rec.get("title") or "") != want_title
                or (want_ver and live_rec.get("version") != want_ver)
            ):
                self.state.update_operation(
                    op["op_id"],
                    status="cancelled_superseded",
                    next_retry_at=None,
                    last_error_code="source_modified",
                    last_error_msg="源记录内容或版本已变化，已取消旧队列任务并将按新版重新评估",
                )
                return False, "superseded"

            return True, "ok"

        # direction == "cloud_to_local"
        if not self._c2l_enabled(cfg):
            self.state.update_operation(
                op["op_id"],
                status="cancelled_revoked",
                next_retry_at=None,
                last_error_code="direction_disabled",
                last_error_msg="云端到本地同步方向已关闭，已取消写入",
            )
            return False, "cancelled"

        try:
            live_cloud = self.cloud.find_by_id_or_key(
                cloud_id=op["source_id"],
                business_key=op.get("business_key") or "",
            )
        except SyncAdapterError as exc:
            self._record_op_error(op, exc)
            return False, exc.code

        if live_cloud is None:
            self.state.update_operation(
                op["op_id"],
                status="needs_verify",
                next_retry_at=None,
                last_error_code="source_missing",
                last_error_msg="写入前未能读回云端源记录，已暂停待核实",
            )
            return False, "needs_verify"

        is_ex, ex_reason = is_excluded_cloud_record(
            live_cloud,
            share_tags=list(cfg.get("cloud_share_tags") or []),
            excluded_ids=set(cfg.get("excluded_cloud_ids") or []),
            excluded_keys=set(cfg.get("excluded_keys") or []),
        )
        if is_ex:
            self.state.update_operation(
                op["op_id"],
                status="cancelled_revoked",
                next_retry_at=None,
                last_error_code=ex_reason or "revoked",
                last_error_msg="写入前复查未通过：云端记录已归档、拒绝或取消共享，已取消写入",
            )
            self.state.append_audit(self.pair_id, event="op_cancelled_revoked", direction=direction, code=ex_reason or "revoked")
            return False, "cancelled"

        if check_sensitive_content(str(live_cloud.get("title") or ""), str(live_cloud.get("content") or "")):
            self.state.update_operation(
                op["op_id"],
                status="cancelled_sensitive",
                next_retry_at=None,
                last_error_code="sensitive_blocked",
                last_error_msg="写入前复查命中敏感内容规则，已阻止写入",
            )
            return False, "cancelled"

        live_body = canonical_text(str(live_cloud.get("content") or ""))
        live_hash = content_fingerprint(live_body)
        want_title = canonical_title(str(payload.get("title") or ""))
        want_updated = payload.get("cloud_updated_at")
        if (
            live_hash != op["payload_hash"]
            or canonical_title(str(live_cloud.get("title") or "")) != want_title
            or (want_updated and str(live_cloud.get("updated_at") or "") != want_updated)
        ):
            self.state.update_operation(
                op["op_id"],
                status="cancelled_superseded",
                next_retry_at=None,
                last_error_code="source_modified",
                last_error_msg="云端源记录已变化，已取消旧队列任务并将按新版重新评估",
            )
            return False, "superseded"

        return True, "ok"

    def _reconcile_verifying_op(self, op: dict[str, Any], *, allow_when_paused: bool = False) -> str:
        """Read-only check whether an interrupted/unconfirmed write already landed on the target.

        Never blindly re-queues a revoked, deleted, or modified record.
        """
        direction = op["direction"]
        payload = op["payload"]
        want_hash = op["payload_hash"]

        if direction == "local_to_cloud":
            try:
                found = self.cloud.find_by_id_or_key(
                    cloud_id=op.get("target_id"),
                    business_key=op.get("business_key") or "",
                    content=str(payload.get("content") or ""),
                )
            except SyncAdapterError as exc:
                self._record_op_error(op, exc)
                return "deferred"

            if found and content_fingerprint(str(found.get("content") or "")) == want_hash:
                self._finalize_l2c_success(op, found)
                return "done"
            if (op["action"] == "create" and found is None) or (
                op["action"] == "update" and found and found.get("updated_at") == op.get("expected_version")
            ):
                # Before requeuing, re-verify live source is still authorized & unchanged!
                allowed, block_code = self._revalidate_operation_before_write(op, allow_when_paused=allow_when_paused)
                if not allowed:
                    return block_code
                self.state.update_operation(op["op_id"], status="queued", next_retry_at=None)
                return "requeued"
            self.state.update_operation(
                op["op_id"],
                status="needs_verify",
                last_error_code="write_unconfirmed",
                last_error_msg="写入回执丢失且目标状态无法唯一判定，已暂停该条待核实。",
            )
            return "needs_verify"

        # cloud_to_local (append-only target: NEVER blind retry!)
        try:
            verified = self.local.verify_written(
                slug=str(payload.get("slug") or ""),
                title=str(payload.get("title") or ""),
                content=str(payload.get("content") or ""),
                mem_type=str(payload.get("mem_type") or "reference"),
            )
        except SyncAdapterError as exc:
            self._record_op_error(op, exc)
            return "deferred"

        if verified is not None:
            self._finalize_c2l_success(op, verified)
            return "done"
        if int(op.get("attempts") or 0) >= 2:
            self.state.update_operation(
                op["op_id"],
                status="needs_verify",
                last_error_code="local_write_unconfirmed",
                last_error_msg="无法确认本机写入是否完成，已暂停该条禁止盲目追加。",
            )
            return "needs_verify"
        self.state.update_operation(
            op["op_id"],
            status="verifying",
            attempts=int(op.get("attempts") or 0) + 1,
            next_retry_at=_future_utc(15),
        )
        return "deferred"

    def _finalize_l2c_success(self, op: dict[str, Any], saved_cloud: Mapping[str, Any]) -> None:
        payload = op["payload"]
        mid = op.get("mapping_id") or str(uuid.uuid4())
        b_key = normalize_business_key(saved_cloud.get("key") or op.get("business_key"))
        c_content = canonical_text(str(saved_cloud.get("content") or ""))
        c_hash = content_fingerprint(c_content)
        dedupe = f"k:{b_key}" if b_key else f"c:{' '.join(c_content.lower().split())}"
        self.state.upsert_mapping(
            self.pair_id,
            {
                "mapping_id": mid,
                "business_key": b_key,
                "local_id": payload.get("local_id"),
                "local_rel_path": payload.get("file_name"),
                "local_doc_id": payload.get("local_doc_id"),
                "cloud_id": saved_cloud["id"],
                "cloud_dedupe": dedupe,
                "origin_source": payload.get("origin_source") or "local",
                "base_title": canonical_title(str(saved_cloud.get("title") or "")),
                "base_content": c_content,
                "base_content_hash": c_hash,
                "base_local_version": payload.get("local_version"),
                "base_cloud_updated_at": saved_cloud["updated_at"],
                "last_local_hash": c_hash,
                "last_cloud_hash": c_hash,
                "state": "active",
                "state_reason": "",
            },
        )
        self.state.update_operation(
            op["op_id"],
            status="done",
            mapping_id=mid,
            result_target_id=str(saved_cloud["id"]),
            result_version=str(saved_cloud["updated_at"]),
            last_error_code="",
            last_error_msg="",
            next_retry_at=None,
        )

    def _finalize_c2l_success(self, op: dict[str, Any], saved_local: Mapping[str, Any]) -> None:
        payload = op["payload"]
        mid = op.get("mapping_id") or str(uuid.uuid4())
        b_key = normalize_business_key(op.get("business_key") or saved_local.get("business_key"))
        l_content = canonical_text(str(saved_local.get("content") or ""))
        l_hash = content_fingerprint(l_content)
        dedupe = f"k:{b_key}" if b_key else f"c:{' '.join(l_content.lower().split())}"
        self.state.upsert_mapping(
            self.pair_id,
            {
                "mapping_id": mid,
                "business_key": b_key,
                "local_id": saved_local["local_id"],
                "local_rel_path": saved_local.get("file_name"),
                "local_doc_id": saved_local.get("doc_id"),
                "cloud_id": payload.get("cloud_id"),
                "cloud_dedupe": dedupe,
                "origin_source": payload.get("origin_source") or "cloud",
                "base_title": canonical_title(str(saved_local.get("title") or payload.get("title") or "")),
                "base_content": l_content,
                "base_content_hash": l_hash,
                "base_local_version": saved_local.get("version"),
                "base_cloud_updated_at": payload.get("cloud_updated_at"),
                "last_local_hash": l_hash,
                "last_cloud_hash": l_hash,
                "state": "active",
                "state_reason": "",
            },
        )
        self.state.update_operation(
            op["op_id"],
            status="done",
            mapping_id=mid,
            result_target_id=str(saved_local["local_id"]),
            result_version=str(saved_local.get("version") or ""),
            last_error_code="",
            last_error_msg="",
            next_retry_at=None,
        )

    def _record_op_error(self, op: dict[str, Any], exc: SyncAdapterError) -> None:
        attempts = int(op.get("attempts") or 0) + 1
        if exc.code in ("auth_failed", "local_auth_failed"):
            self.state.update_operation(
                op["op_id"],
                status="paused_auth",
                attempts=attempts,
                last_error_code=exc.code,
                last_error_msg=str(exc),
                next_retry_at=None,
            )
            return
        if exc.ambiguous_write:
            self.state.update_operation(
                op["op_id"],
                status="verifying",
                attempts=attempts,
                last_error_code=exc.code,
                last_error_msg=str(exc),
                next_retry_at=_future_utc(15),
            )
            return
        delay = exc.retry_after if exc.code == "rate_limited" and exc.retry_after else _backoff_seconds(attempts)
        self.state.update_operation(
            op["op_id"],
            status="failed",
            attempts=attempts,
            last_error_code=exc.code,
            last_error_msg=str(exc),
            next_retry_at=_future_utc(delay),
        )

    def _execute_operation(
        self,
        op: dict[str, Any],
        *,
        skip_revalidation: bool = False,
        allow_when_paused: bool = False,
    ) -> str:
        """Execute a single queued WAL operation after live source/auth/privacy revalidation."""
        if not skip_revalidation:
            allowed, block_code = self._revalidate_operation_before_write(op, allow_when_paused=allow_when_paused)
            if not allowed:
                return block_code
        self.state.update_operation(op["op_id"], status="in_flight", attempts=int(op.get("attempts") or 0) + 1)
        payload = op["payload"]

        if op["direction"] == "local_to_cloud":
            try:
                if op["action"] == "create":
                    saved = self.cloud.create_memory(
                        business_key=op.get("business_key") or "",
                        title=str(payload.get("title") or ""),
                        content=str(payload.get("content") or ""),
                        tags=list(payload.get("tags") or []),
                        pinned=bool(payload.get("pinned", False)),
                    )
                else:
                    saved = self.cloud.update_memory(
                        cloud_id=str(op["target_id"]),
                        expected_updated_at=str(op["expected_version"]),
                        existing_tags=list(payload.get("existing_tags") or []),
                        existing_pinned=bool(payload.get("existing_pinned", False)),
                        business_key=op.get("business_key") or "",
                        title=str(payload.get("title") or ""),
                        content=str(payload.get("content") or ""),
                        ensure_tags=list(payload.get("ensure_tags") or []),
                    )
                self._finalize_l2c_success(op, saved)
                return "done"
            except SyncAdapterError as exc:
                if exc.code == "conflict_409":
                    return self._handle_cloud_409(op)
                self._record_op_error(op, exc)
                return exc.code

        # cloud_to_local create (or explicit new-version create)
        try:
            saved_local = self.local.create_memory(
                business_key=op.get("business_key") or "",
                title=str(payload.get("title") or ""),
                content=str(payload.get("content") or ""),
                mem_type=str(payload.get("mem_type") or "reference"),
                slug_override=payload.get("slug") or None,
            )
            self._finalize_c2l_success(op, saved_local)
            return "done"
        except SyncAdapterError as exc:
            if exc.code == "target_exists_append_only":
                self.state.update_operation(
                    op["op_id"],
                    status="needs_verify",
                    last_error_code=exc.code,
                    last_error_msg=str(exc),
                )
                self.state.upsert_review_item(
                    self.pair_id,
                    kind="append_only_update",
                    direction="cloud_to_local",
                    mapping_id=op.get("mapping_id"),
                    business_key=op.get("business_key") or "",
                    cloud_id=payload.get("cloud_id"),
                    reason_code="target_exists_append_only",
                    reason_text=str(exc),
                    cloud_snapshot={
                        "cloud_id": payload.get("cloud_id"),
                        "business_key": op.get("business_key") or "",
                        "title": payload.get("title") or "",
                        "content": payload.get("content") or "",
                        "content_hash": op["payload_hash"],
                        "updated_at": payload.get("cloud_updated_at") or "",
                    },
                )
                return "conflict"
            self._record_op_error(op, exc)
            return exc.code

    def _handle_cloud_409(self, op: dict[str, Any]) -> str:
        """On HTTP 409, re-read cloud without ever force-overwriting or forging a latest value."""
        payload = op["payload"]
        try:
            latest = self.cloud.find_by_id_or_key(
                cloud_id=op.get("target_id"),
                business_key=op.get("business_key") or "",
                content=str(payload.get("content") or ""),
            )
        except SyncAdapterError as read_err:
            # Read-back failed -> NEVER display stale preview as latest; mark needs_verify.
            self.state.update_operation(
                op["op_id"],
                status="needs_verify",
                last_error_code="conflict_readback_failed",
                last_error_msg="发生 HTTP 409 冲突且读回云端最新版本失败，未展示旧值，请稍后重试核对。",
            )
            self.state.upsert_review_item(
                self.pair_id,
                kind="conflict",
                direction="local_to_cloud",
                mapping_id=op.get("mapping_id"),
                business_key=op.get("business_key") or "",
                local_id=payload.get("local_id"),
                cloud_id=op.get("target_id"),
                reason_code="conflict_readback_failed",
                reason_text=f"HTTP 409 后读回云端失败（{read_err.code}），无法确认云端现版，已暂停写入。",
                local_snapshot={
                    "local_id": payload.get("local_id"),
                    "title": payload.get("title") or "",
                    "content": payload.get("content") or "",
                    "content_hash": op["payload_hash"],
                    "version": payload.get("local_version") or "",
                },
                cloud_snapshot=None,
            )
            return "conflict_readback_failed"

        if latest is None:
            self.state.update_operation(
                op["op_id"],
                status="needs_verify",
                last_error_code="conflict_target_missing",
                last_error_msg="HTTP 409 后未读到对应云端记录，已暂停待核实。",
            )
            return "conflict_target_missing"

        if content_fingerprint(str(latest.get("content") or "")) == op["payload_hash"]:
            self._finalize_l2c_success(op, latest)
            return "done"

        mapping = self.state.get_mapping(self.pair_id, op["mapping_id"]) if op.get("mapping_id") else None
        base_snap = (
            {
                "title": mapping.get("base_title") or "",
                "content": mapping.get("base_content") or "",
                "content_hash": mapping.get("base_content_hash") or "",
                "cloud_updated_at": mapping.get("base_cloud_updated_at"),
            }
            if mapping
            else None
        )
        self.state.upsert_review_item(
            self.pair_id,
            kind="conflict",
            direction="bidirectional",
            mapping_id=op.get("mapping_id"),
            business_key=op.get("business_key") or normalize_business_key(latest.get("key")),
            local_id=payload.get("local_id"),
            cloud_id=str(latest["id"]),
            reason_code="http_409_conflict",
            reason_text="写入云端时版本已变化（HTTP 409），已重新读取云端最新版本，请对比后选择。",
            base_snapshot=base_snap,
            local_snapshot={
                "local_id": payload.get("local_id"),
                "title": payload.get("title") or "",
                "content": payload.get("content") or "",
                "content_hash": op["payload_hash"],
                "version": payload.get("local_version") or "",
            },
            cloud_snapshot=_snapshot_cloud(latest),
        )
        self.state.update_operation(
            op["op_id"],
            status="done",
            last_error_code="conflict_409",
            last_error_msg="已转为人工冲突处理，未覆盖云端版本",
        )
        return "conflict"

    # --- Full sync round ---

    def sync_once(
        self,
        *,
        retry_failed_only: bool = False,
        publish_summary: bool = False,
        ignore_backoff: bool = False,
        run_mode: str = "manual",
    ) -> dict[str, Any]:
        """Run one single-flight sync round with strict live pre-write revalidation."""
        if not self._lock.acquire(blocking=False):
            return {"skipped": True, "reason": "already_running", "status": self.build_status_summary()}
        self._running = True
        now = utc_now()
        metrics = {
            "created_cloud": 0,
            "updated_cloud": 0,
            "created_local": 0,
            "updated_local": 0,
            "auto_linked": 0,
            "reviews_opened": 0,
            "cancelled_ops": 0,
            "errors": [],
        }
        try:
            cfg = self.config()
            if not cfg["approved"] or self._scope_empty(cfg):
                for d in ("local_to_cloud", "cloud_to_local"):
                    self.state.update_cursor(self.pair_id, d, last_check_at=now, last_complete=False)
                self._running = False
                status = self.build_status_summary()
                if publish_summary:
                    self._best_effort_publish(status)
                return {"ok": True, "unconfigured": True, "metrics": metrics, "status": status}

            if cfg["paused"] and not retry_failed_only:
                self._running = False
                return {"ok": True, "paused": True, "metrics": metrics, "status": self.build_status_summary()}

            self.state.set_daemon_runtime(self.pair_id, last_run_mode=run_mode)

            if retry_failed_only:
                self.state.reset_failed_operations(self.pair_id)

            # Step 1: Recover/retry prior WAL ops — EVERY op re-validates live source & auth before writing!
            now_dt = datetime.now(timezone.utc)
            prior_ops = self.state.list_operations(
                self.pair_id,
                statuses=("in_flight", "verifying", "queued", "failed"),
            )
            for op in prior_ops:
                due_at = _parse_utc(op.get("next_retry_at"))
                if due_at and due_at > now_dt and not ignore_backoff and not retry_failed_only:
                    continue
                if op["status"] in ("in_flight", "verifying"):
                    res = self._reconcile_verifying_op(op, allow_when_paused=retry_failed_only)
                    if res == "done":
                        if op["direction"] == "local_to_cloud":
                            metrics["created_cloud" if op["action"] == "create" else "updated_cloud"] += 1
                        else:
                            metrics["created_local" if op["action"] == "create" else "updated_local"] += 1
                    elif res in ("cancelled", "superseded"):
                        metrics["cancelled_ops"] += 1
                elif op["status"] in ("queued", "failed"):
                    res = self._execute_operation(op, allow_when_paused=retry_failed_only)
                    if res == "done":
                        if op["direction"] == "local_to_cloud":
                            metrics["created_cloud" if op["action"] == "create" else "updated_cloud"] += 1
                        else:
                            metrics["created_local" if op["action"] == "create" else "updated_local"] += 1
                    elif res in ("cancelled", "superseded"):
                        metrics["cancelled_ops"] += 1

            # Execute anything freshly requeued by reconciliation (still re-validated before write!).
            for op in self.state.list_operations(self.pair_id, statuses=("queued",)):
                res = self._execute_operation(op, allow_when_paused=retry_failed_only)
                if res == "done":
                    if op["direction"] == "local_to_cloud":
                        metrics["created_cloud" if op["action"] == "create" else "updated_cloud"] += 1
                    else:
                        metrics["created_local" if op["action"] == "create" else "updated_local"] += 1
                elif res in ("cancelled", "superseded"):
                    metrics["cancelled_ops"] += 1

            if retry_failed_only:
                self._running = False
                status = self.build_status_summary()
                if publish_summary:
                    self._best_effort_publish(status)
                return {"ok": True, "retry_only": True, "metrics": metrics, "status": status}

            # Step 2: Scan both endpoints cleanly.
            l2c_enabled = self._l2c_enabled(cfg)
            c2l_enabled = self._c2l_enabled(cfg)
            local_scan = self.local.scan_local_memories(
                allow_inbox=bool(cfg["allow_inbox"]) if l2c_enabled else False,
                enabled_projects=cfg["enabled_projects"] if l2c_enabled else (),
                include_receive_dir=c2l_enabled,
            )
            cloud_error: SyncAdapterError | None = None
            try:
                cloud_scan = self.cloud.list_all_active()
            except SyncAdapterError as exc:
                cloud_error = exc
                cloud_scan = CloudScanResult([], 0, False, str(exc), 0)

            local_healthy = self.local.health()
            if cloud_error is not None:
                retry_at = None
                if cloud_error.code == "rate_limited" and cloud_error.retry_after:
                    retry_at = _future_utc(cloud_error.retry_after)
                elif cloud_error.code != "auth_failed":
                    retry_at = _future_utc(60)
                for d in ("local_to_cloud", "cloud_to_local"):
                    self.state.update_cursor(
                        self.pair_id,
                        d,
                        last_check_at=now,
                        last_complete=False,
                        last_error_code=cloud_error.code,
                        last_error_msg=str(cloud_error),
                        next_retry_at=retry_at,
                    )
                self.state.append_audit(self.pair_id, event="cloud_scan_failed", code=cloud_error.code)
                self._running = False
                status = self.build_status_summary()
                return {"ok": False, "metrics": metrics, "status": status}

            # Step 3: Plan reconciliation.
            plan = self._classify_pair(cfg=cfg, local_scan=local_scan, cloud_scan=cloud_scan)

            # Apply mapping transitions (archive/unshare/unverified) without deleting anything.
            for tr in plan["mapping_transitions"]:
                existing = self.state.get_mapping(self.pair_id, tr["mapping_id"])
                if existing and (existing["state"] != tr["state"] or existing["state_reason"] != tr["reason"]):
                    updated_m = dict(existing)
                    updated_m["state"] = tr["state"]
                    updated_m["state_reason"] = tr["reason"]
                    self.state.upsert_mapping(self.pair_id, updated_m)

            # Apply strict exact auto-links.
            for pair in plan["auto_link"]:
                l_rec, c_rec = pair["local"], pair["cloud"]
                b_key = normalize_business_key(c_rec.get("key") or l_rec.get("business_key"))
                c_content = canonical_text(str(c_rec.get("content") or ""))
                c_hash = content_fingerprint(c_content)
                self.state.upsert_mapping(
                    self.pair_id,
                    {
                        "business_key": b_key,
                        "local_id": l_rec["local_id"],
                        "local_rel_path": l_rec.get("file_name"),
                        "local_doc_id": l_rec.get("doc_id"),
                        "cloud_id": c_rec["id"],
                        "cloud_dedupe": f"k:{b_key}",
                        "origin_source": "linked",
                        "base_title": canonical_title(str(c_rec.get("title") or l_rec.get("title") or "")),
                        "base_content": c_content,
                        "base_content_hash": c_hash,
                        "base_local_version": l_rec.get("version"),
                        "base_cloud_updated_at": c_rec.get("updated_at"),
                        "last_local_hash": c_hash,
                        "last_cloud_hash": c_hash,
                        "state": "active",
                    },
                )
                metrics["auto_linked"] += 1

            # Converge identical both-sides modifications by refreshing baseline only (0 writes).
            for ident in plan["identical"]:
                if ident.get("refresh_baseline"):
                    existing = self.state.get_mapping(self.pair_id, ident["mapping_id"])
                    if existing:
                        l_rec, c_rec = ident["local"], ident["cloud"]
                        existing["base_content"] = l_rec["content"]
                        existing["base_content_hash"] = l_rec["content_hash"]
                        existing["base_title"] = l_rec["title"]
                        existing["base_local_version"] = l_rec["version"]
                        existing["base_cloud_updated_at"] = c_rec["updated_at"]
                        existing["last_local_hash"] = l_rec["content_hash"]
                        existing["last_cloud_hash"] = l_rec["content_hash"]
                        self.state.upsert_mapping(self.pair_id, existing)

            # Persist review/conflict items.
            for rev in plan["reviews"]:
                self.state.upsert_review_item(
                    self.pair_id,
                    kind=rev["kind"],
                    direction=rev["direction"],
                    mapping_id=rev.get("mapping_id"),
                    business_key=rev.get("business_key") or "",
                    local_id=rev.get("local_id"),
                    cloud_id=rev.get("cloud_id"),
                    reason_code=rev["reason_code"],
                    reason_text=rev["reason_text"],
                    base_snapshot=rev.get("base"),
                    local_snapshot=rev.get("local"),
                    cloud_snapshot=rev.get("cloud"),
                    candidates=rev.get("candidates"),
                )
                metrics["reviews_opened"] += 1

            # Enqueue & execute Local -> Cloud writes (only if direction enabled).
            share_tag = (cfg.get("cloud_share_tags") or [DEFAULT_CLOUD_SHARE_TAG])[0]
            if l2c_enabled and local_scan.complete:
                for entry in plan["l2c_create"]:
                    l_rec = entry["local"]
                    tags = list(dict.fromkeys([share_tag, *(l_rec.get("tags") or [])]))[:16]
                    b_key = l_rec.get("business_key") or safe_slug(l_rec.get("file_stem") or l_rec["local_id"], l_rec["content"])
                    op = self.state.enqueue_operation(
                        self.pair_id,
                        direction="local_to_cloud",
                        action="create",
                        mapping_id=None,
                        business_key=b_key,
                        source_id=l_rec["local_id"],
                        target_id=None,
                        expected_version=None,
                        payload={
                            "local_id": l_rec["local_id"],
                            "abs_path": l_rec.get("abs_path") or "",
                            "file_name": l_rec.get("file_name"),
                            "local_doc_id": l_rec.get("doc_id"),
                            "local_version": l_rec.get("version"),
                            "title": l_rec.get("title") or "",
                            "content": l_rec["content"],
                            "tags": tags,
                            "pinned": False,
                            "origin_source": "local",
                        },
                        payload_hash=l_rec["content_hash"],
                    )
                    if self._execute_operation(op) == "done":
                        metrics["created_cloud"] += 1

                for entry in plan["l2c_update"]:
                    m, l_rec, c_rec = entry["mapping"], entry["local"], entry["cloud"]
                    op = self.state.enqueue_operation(
                        self.pair_id,
                        direction="local_to_cloud",
                        action="update",
                        mapping_id=m["mapping_id"],
                        business_key=m.get("business_key") or normalize_business_key(c_rec.get("key")),
                        source_id=l_rec["local_id"],
                        target_id=str(c_rec["id"]),
                        expected_version=str(c_rec["updated_at"]),
                        payload={
                            "local_id": l_rec["local_id"],
                            "abs_path": l_rec.get("abs_path") or "",
                            "file_name": l_rec.get("file_name"),
                            "local_doc_id": l_rec.get("doc_id"),
                            "local_version": l_rec.get("version"),
                            "title": l_rec.get("title") or c_rec.get("title") or "",
                            "content": l_rec["content"],
                            "existing_tags": list(c_rec.get("tags") or []),
                            "existing_pinned": bool(c_rec.get("pinned", False)),
                            "ensure_tags": [share_tag],
                            "origin_source": m.get("origin_source") or "local",
                        },
                        payload_hash=l_rec["content_hash"],
                    )
                    if self._execute_operation(op) == "done":
                        metrics["updated_cloud"] += 1

            # Enqueue & execute Cloud -> Local writes (only if direction enabled).
            if c2l_enabled:
                for entry in plan["c2l_create"]:
                    c_rec = entry["cloud"]
                    c_content = canonical_text(str(c_rec.get("content") or ""))
                    c_hash = content_fingerprint(c_content)
                    b_key = normalize_business_key(c_rec.get("key"))
                    slug = safe_slug(b_key or str(c_rec.get("id")), fallback_hash_input=str(c_rec["id"]))
                    op = self.state.enqueue_operation(
                        self.pair_id,
                        direction="cloud_to_local",
                        action="create",
                        mapping_id=None,
                        business_key=b_key,
                        source_id=str(c_rec["id"]),
                        target_id=None,
                        expected_version=None,
                        payload={
                            "cloud_id": str(c_rec["id"]),
                            "cloud_updated_at": str(c_rec["updated_at"]),
                            "title": canonical_title(str(c_rec.get("title") or "")),
                            "content": c_content,
                            "mem_type": "reference",
                            "slug": slug,
                            "origin_source": "cloud",
                        },
                        payload_hash=c_hash,
                    )
                    if not local_healthy:
                        self._record_op_error(op, SyncAdapterError("local_offline", f"{self.local.service_label}服务未响应"))
                    elif self._execute_operation(op) == "done":
                        metrics["created_local"] += 1

            # Step 4: Recompute direction cursors & strictly gated last_success_at.
            all_ops = self.state.list_operations(self.pair_id)
            open_reviews = self.state.list_review_items(self.pair_id, status="open")
            for direction in ("local_to_cloud", "cloud_to_local"):
                dir_enabled = l2c_enabled if direction == "local_to_cloud" else c2l_enabled
                dir_ops = [o for o in all_ops if o["direction"] == direction]
                pending_n = sum(1 for o in dir_ops if o["status"] in ("queued", "in_flight"))
                verifying_n = sum(1 for o in dir_ops if o["status"] in ("verifying", "needs_verify"))
                failed_ops = [o for o in dir_ops if o["status"] in ("failed", "paused_auth")]
                failed_n = len(failed_ops)
                conflict_n = sum(
                    1 for r in open_reviews
                    if r["kind"] in ("conflict", "append_only_update") and r["direction"] in (direction, "bidirectional")
                )
                unconf_n = verifying_n + sum(
                    1 for r in open_reviews
                    if r["kind"] == "suspected_duplicate" and r["direction"] in (direction, "bidirectional")
                )
                unver_n = sum(1 for u in plan["unverified"] if u.get("direction") == direction)
                excl_n = len(plan["excluded_local"] if direction == "local_to_cloud" else plan["excluded_cloud"])

                if not dir_enabled:
                    self.state.update_cursor(
                        self.pair_id,
                        direction,
                        last_check_at=now,
                        last_complete=False,
                        last_error_code="",
                        last_error_msg="",
                        next_retry_at=None,
                        pending_count=0,
                        unconfirmed_count=0,
                        conflict_count=conflict_n,
                        failed_count=0,
                        excluded_count=excl_n,
                        unverified_count=unver_n,
                    )
                    continue

                scan_ok = bool(local_scan.complete and cloud_scan.complete)
                if direction == "cloud_to_local" and not local_healthy:
                    scan_ok = False
                dir_complete = scan_ok and failed_n == 0 and pending_n == 0 and verifying_n == 0

                err_code = ""
                err_msg = ""
                next_retry = None
                if direction == "cloud_to_local" and not local_healthy:
                    err_code = "local_offline"
                    err_msg = f"{self.local.service_label}服务离线，已排队等待恢复"
                    next_retry = _future_utc(60)
                elif local_scan.inaccessible_sources:
                    err_code = "local_source_inaccessible"
                    err_msg = local_scan.reason
                elif not local_scan.complete:
                    err_code = "local_scan_incomplete"
                    err_msg = local_scan.reason
                elif not cloud_scan.complete:
                    err_code = "cloud_scan_incomplete"
                    err_msg = cloud_scan.reason
                elif failed_ops:
                    err_code = failed_ops[0].get("last_error_code") or "sync_failed"
                    err_msg = failed_ops[0].get("last_error_msg") or "部分条目同步失败"
                    retries = [o["next_retry_at"] for o in failed_ops if o.get("next_retry_at")]
                    next_retry = min(retries) if retries else None

                updates: dict[str, Any] = {
                    "last_check_at": now,
                    "last_complete": dir_complete,
                    "last_error_code": err_code,
                    "last_error_msg": err_msg,
                    "next_retry_at": next_retry,
                    "pending_count": pending_n,
                    "unconfirmed_count": unconf_n,
                    "conflict_count": conflict_n,
                    "failed_count": failed_n,
                    "excluded_count": excl_n,
                    "unverified_count": unver_n,
                }
                # NEVER overwrite last_success_at with a failed or incomplete attempt!
                if dir_complete and conflict_n == 0 and unconf_n == 0 and unver_n == 0:
                    updates["last_success_at"] = now
                self.state.update_cursor(self.pair_id, direction, **updates)

            self.state.append_audit(
                self.pair_id,
                event="sync_round",
                count=metrics["created_cloud"] + metrics["updated_cloud"] + metrics["created_local"] + metrics["updated_local"],
            )
            self._running = False
            status = self.build_status_summary()
            if publish_summary:
                self._best_effort_publish(status)
            return {"ok": True, "metrics": metrics, "status": status}
        finally:
            self._running = False
            self._lock.release()

    def _best_effort_publish(self, summary: Mapping[str, Any]) -> None:
        try:
            remote_summary = dict(summary)
            remote_summary["mode"] = "summary"
            remote_summary["can_control"] = False
            self.cloud.publish_status_summary(remote_summary)
        except (SyncAdapterError, ValueError):
            pass

    # --- Review / Conflict resolution with pre-commit version re-verification ---

    def get_review_items(self) -> list[dict[str, Any]]:
        items = self.state.list_review_items(self.pair_id, status="open")
        out: list[dict[str, Any]] = []
        for item in items:
            enriched = dict(item)
            local_body = (item.get("local") or {}).get("content") or ""
            cloud_body = (item.get("cloud") or {}).get("content") or ""
            base_body = (item.get("base") or {}).get("content") or ""
            enriched["diff_local_vs_cloud"] = build_diff_lines(local_body, cloud_body) if (local_body or cloud_body) else []
            enriched["diff_base_vs_local"] = build_diff_lines(base_body, local_body) if base_body else []
            enriched["diff_base_vs_cloud"] = build_diff_lines(base_body, cloud_body) if base_body else []
            out.append(enriched)
        return out

    def resolve_review(
        self,
        review_id: str,
        *,
        choice: str,
        merged_title: str | None = None,
        merged_content: str | None = None,
        expected_local_version: str | None = None,
        expected_cloud_updated_at: str | None = None,
    ) -> dict[str, Any]:
        """Resolve an open conflict or review item after re-verifying current versions on both sides."""
        item = self.state.get_review_item(self.pair_id, review_id)
        if not item or item["status"] != "open":
            raise ValueError("待确认条目不存在或已处理。")
        if choice not in (
            "keep_local",
            "keep_cloud",
            "manual_merge",
            "create_new_local_version",
            "link_existing",
            "exclude",
            "defer",
        ):
            raise ValueError("不支持的冲突处理动作。")
        if choice == "defer":
            return {"ok": True, "deferred": True, "review_id": review_id}

        cfg = self.config()
        if choice == "exclude":
            if item.get("local_id"):
                self.state.update_pair_config(
                    self.pair_id,
                    excluded_local_ids=list(set(cfg["excluded_local_ids"]) | {item["local_id"]}),
                )
            if item.get("cloud_id"):
                self.state.update_pair_config(
                    self.pair_id,
                    excluded_cloud_ids=list(set(cfg["excluded_cloud_ids"]) | {item["cloud_id"]}),
                )
            self.state.close_review_item(self.pair_id, review_id, "exclude")
            return {"ok": True, "resolved": "exclude"}

        # Re-verify current versions before applying any write!
        local_snap = item.get("local") or {}
        cloud_snap = item.get("cloud") or {}
        want_local_ver = expected_local_version if expected_local_version is not None else local_snap.get("version")
        want_cloud_ver = expected_cloud_updated_at if expected_cloud_updated_at is not None else cloud_snap.get("updated_at")

        local_scan = self.local.scan_local_memories(
            allow_inbox=bool(cfg["allow_inbox"]),
            enabled_projects=cfg["enabled_projects"],
        )
        cur_local = next((r for r in local_scan.items if r["local_id"] == item.get("local_id")), None) if item.get("local_id") else None
        cur_cloud = (
            self.cloud.find_by_id_or_key(
                cloud_id=item.get("cloud_id"),
                business_key=item.get("business_key") or "",
            )
            if item.get("cloud_id")
            else None
        )
        if want_local_ver and cur_local and cur_local["version"] != want_local_ver:
            raise SyncAdapterError("version_changed_local", "确认期间本地文件已再次修改，请重新核对差异后再提交。", status=409)
        if want_cloud_ver and cur_cloud and cur_cloud.get("updated_at") != want_cloud_ver:
            raise SyncAdapterError("version_changed_cloud", "确认期间云端记忆已再次更新，请重新核对差异后再提交。", status=409)

        share_tag = (cfg.get("cloud_share_tags") or [DEFAULT_CLOUD_SHARE_TAG])[0]

        if choice == "link_existing":
            if not cur_local or not cur_cloud:
                raise ValueError("缺少双端现存记录，无法建立关联。")
            c_content = canonical_text(str(cur_cloud.get("content") or ""))
            c_hash = content_fingerprint(c_content)
            b_key = normalize_business_key(cur_cloud.get("key") or cur_local.get("business_key"))
            self.state.upsert_mapping(
                self.pair_id,
                {
                    "mapping_id": item.get("mapping_id") or str(uuid.uuid4()),
                    "business_key": b_key,
                    "local_id": cur_local["local_id"],
                    "local_rel_path": cur_local.get("file_name"),
                    "local_doc_id": cur_local.get("doc_id"),
                    "cloud_id": cur_cloud["id"],
                    "cloud_dedupe": f"k:{b_key}" if b_key else f"c:{' '.join(c_content.lower().split())}",
                    "origin_source": "manual_link",
                    "base_title": canonical_title(str(cur_cloud.get("title") or "")),
                    "base_content": c_content,
                    "base_content_hash": c_hash,
                    "base_local_version": cur_local["version"],
                    "base_cloud_updated_at": cur_cloud["updated_at"],
                    "last_local_hash": cur_local["content_hash"],
                    "last_cloud_hash": c_hash,
                    "state": "active",
                },
            )
            self.state.close_review_item(self.pair_id, review_id, "link_existing")
            return {"ok": True, "resolved": "link_existing"}

        if choice == "keep_local":
            if not cur_local or not cur_cloud:
                raise ValueError("缺少双端记录，无法以本地版本更新云端。")
            hits = check_sensitive_content(cur_local["title"], cur_local["content"])
            if hits:
                raise ValueError("本地内容触发敏感信息拦截，禁止上传。")
            saved = self.cloud.update_memory(
                cloud_id=str(cur_cloud["id"]),
                expected_updated_at=str(cur_cloud["updated_at"]),
                existing_tags=list(cur_cloud.get("tags") or []),
                existing_pinned=bool(cur_cloud.get("pinned", False)),
                business_key=normalize_business_key(cur_cloud.get("key") or cur_local.get("business_key")),
                title=cur_local["title"],
                content=cur_local["content"],
                ensure_tags=[share_tag],
            )
            b_key = normalize_business_key(saved.get("key"))
            c_hash = content_fingerprint(saved["content"])
            self.state.upsert_mapping(
                self.pair_id,
                {
                    "mapping_id": item.get("mapping_id") or str(uuid.uuid4()),
                    "business_key": b_key,
                    "local_id": cur_local["local_id"],
                    "local_rel_path": cur_local.get("file_name"),
                    "local_doc_id": cur_local.get("doc_id"),
                    "cloud_id": saved["id"],
                    "cloud_dedupe": f"k:{b_key}" if b_key else f"c:{' '.join(saved['content'].lower().split())}",
                    "origin_source": "conflict_keep_local",
                    "base_title": canonical_title(saved["title"]),
                    "base_content": canonical_text(saved["content"]),
                    "base_content_hash": c_hash,
                    "base_local_version": cur_local["version"],
                    "base_cloud_updated_at": saved["updated_at"],
                    "last_local_hash": c_hash,
                    "last_cloud_hash": c_hash,
                    "state": "active",
                },
            )
            self.state.close_review_item(self.pair_id, review_id, "keep_local")
            return {"ok": True, "resolved": "keep_local", "cloud_updated_at": saved["updated_at"]}

        if choice in ("keep_cloud", "create_new_local_version"):
            if not cur_cloud:
                raise ValueError("缺少云端记录。")
            c_content = canonical_text(str(cur_cloud.get("content") or ""))
            c_title = canonical_title(str(cur_cloud.get("title") or ""))
            c_hash = content_fingerprint(c_content)
            b_key = normalize_business_key(cur_cloud.get("key") or item.get("business_key"))
            ver_slug = safe_slug(f"{b_key or cur_cloud['id']}-v-{c_hash[:6]}", fallback_hash_input=c_hash)
            saved_local = self.local.create_memory(
                business_key=b_key,
                title=c_title,
                content=c_content,
                mem_type="reference",
                slug_override=ver_slug,
            )
            old_local_id = item.get("local_id")
            if old_local_id and old_local_id != saved_local["local_id"]:
                self.state.update_pair_config(
                    self.pair_id,
                    excluded_local_ids=list(set(cfg["excluded_local_ids"]) | {old_local_id}),
                )
            self.state.upsert_mapping(
                self.pair_id,
                {
                    "mapping_id": item.get("mapping_id") or str(uuid.uuid4()),
                    "business_key": b_key,
                    "local_id": saved_local["local_id"],
                    "local_rel_path": saved_local.get("file_name"),
                    "local_doc_id": saved_local.get("doc_id"),
                    "cloud_id": cur_cloud["id"],
                    "cloud_dedupe": f"k:{b_key}" if b_key else f"c:{' '.join(c_content.lower().split())}",
                    "origin_source": "conflict_keep_cloud",
                    "base_title": c_title,
                    "base_content": c_content,
                    "base_content_hash": c_hash,
                    "base_local_version": saved_local.get("version"),
                    "base_cloud_updated_at": cur_cloud["updated_at"],
                    "last_local_hash": c_hash,
                    "last_cloud_hash": c_hash,
                    "state": "active",
                },
            )
            self.state.close_review_item(self.pair_id, review_id, choice)
            return {"ok": True, "resolved": choice, "local_id": saved_local["local_id"]}

        # manual_merge
        final_body = canonical_text(merged_content or "")
        if not final_body:
            raise ValueError("手动合并正文不能为空。")
        final_title = canonical_title(merged_title or (cur_cloud or cur_local or {}).get("title") or "")
        hits = check_sensitive_content(final_title, final_body)
        if hits:
            raise ValueError("合并后的正文包含敏感信息，已拦截。")
        if not cur_cloud:
            raise ValueError("缺少云端记录。")
        saved_cloud = self.cloud.update_memory(
            cloud_id=str(cur_cloud["id"]),
            expected_updated_at=str(cur_cloud["updated_at"]),
            existing_tags=list(cur_cloud.get("tags") or []),
            existing_pinned=bool(cur_cloud.get("pinned", False)),
            business_key=normalize_business_key(cur_cloud.get("key") or item.get("business_key")),
            title=final_title,
            content=final_body,
            ensure_tags=[share_tag],
        )
        m_hash = content_fingerprint(final_body)
        b_key = normalize_business_key(saved_cloud.get("key") or item.get("business_key"))
        ver_slug = safe_slug(f"{b_key or saved_cloud['id']}-m-{m_hash[:6]}", fallback_hash_input=m_hash)
        saved_local = self.local.create_memory(
            business_key=b_key,
            title=final_title,
            content=final_body,
            mem_type="reference",
            slug_override=ver_slug,
        )
        old_local_id = item.get("local_id")
        if old_local_id and old_local_id != saved_local["local_id"]:
            self.state.update_pair_config(
                self.pair_id,
                excluded_local_ids=list(set(cfg["excluded_local_ids"]) | {old_local_id}),
            )
        self.state.upsert_mapping(
            self.pair_id,
            {
                "mapping_id": item.get("mapping_id") or str(uuid.uuid4()),
                "business_key": b_key,
                "local_id": saved_local["local_id"],
                "local_rel_path": saved_local.get("file_name"),
                "local_doc_id": saved_local.get("doc_id"),
                "cloud_id": saved_cloud["id"],
                "cloud_dedupe": f"k:{b_key}" if b_key else f"c:{' '.join(final_body.lower().split())}",
                "origin_source": "manual_merge",
                "base_title": final_title,
                "base_content": final_body,
                "base_content_hash": m_hash,
                "base_local_version": saved_local.get("version"),
                "base_cloud_updated_at": saved_cloud["updated_at"],
                "last_local_hash": m_hash,
                "last_cloud_hash": m_hash,
                "state": "active",
            },
        )
        self.state.close_review_item(self.pair_id, review_id, "manual_merge")
        return {"ok": True, "resolved": "manual_merge", "cloud_updated_at": saved_cloud["updated_at"], "local_id": saved_local["local_id"]}

    # --- Strictly sanitized status summary (never false green, never refreshes heartbeat on read) ---

    def build_status_summary(self, *, now_dt: datetime | None = None) -> dict[str, Any]:
        cfg = self.config()
        cursors = self.state.get_cursors(self.pair_id)
        l2c = cursors.get("local_to_cloud", {})
        c2l = cursors.get("cloud_to_local", {})
        all_ops = self.state.list_operations(self.pair_id)
        open_reviews = self.state.list_review_items(self.pair_id, status="open")
        rt = self.state.get_daemon_runtime(self.pair_id)

        l2c_enabled = self._l2c_enabled(cfg)
        c2l_enabled = self._c2l_enabled(cfg)
        stale_after = max(120, int(cfg.get("poll_interval_sec") or 300) * 2 + 120)
        ref_now = now_dt or datetime.now(timezone.utc)

        hb_dt = _parse_utc(rt.get("daemon_heartbeat_at"))
        hb_fresh = bool(hb_dt and (ref_now - hb_dt).total_seconds() <= stale_after)
        daemon_alive = bool(rt.get("daemon_running") and is_pid_alive(rt.get("daemon_pid")) and hb_fresh)

        def _dir_block(direction: str, cur: Mapping[str, Any], enabled: bool) -> dict[str, Any]:
            dir_ops = [o for o in all_ops if o["direction"] == direction]
            pending_n = sum(1 for o in dir_ops if o["status"] in ("queued", "in_flight"))
            verifying_n = sum(1 for o in dir_ops if o["status"] in ("verifying", "needs_verify"))
            failed_ops = [o for o in dir_ops if o["status"] in ("failed", "paused_auth")]
            failed_n = len(failed_ops)
            conflict_n = sum(
                1 for r in open_reviews
                if r["kind"] in ("conflict", "append_only_update") and r["direction"] in (direction, "bidirectional")
            )
            unconf_n = verifying_n + sum(
                1 for r in open_reviews
                if r["kind"] == "suspected_duplicate" and r["direction"] in (direction, "bidirectional")
            )
            retries = [o["next_retry_at"] for o in failed_ops if o.get("next_retry_at")]
            if cur.get("next_retry_at"):
                retries.append(cur["next_retry_at"])
            next_retry = min(retries) if retries else None
            if direction == "local_to_cloud":
                if not enabled:
                    scope_label = "未开启本地到云端方向"
                else:
                    parts = []
                    if cfg["allow_inbox"]:
                        parts.append("专属共享收件箱")
                    if cfg["enabled_projects"]:
                        parts.append(f"已选 {len(cfg['enabled_projects'])} 个本地项目")
                    scope_label = " + ".join(parts) if parts else "尚未开启本地入口"
                cap_note = "仅指定入口与结构化允许标记；拒绝/私密标记优先于目录规则"
            else:
                tags = [t for t in cfg["cloud_share_tags"] if str(t).strip()]
                scope_label = f"云端活跃记忆（含标签：{' / '.join(tags)}）" if (enabled and tags) else "未开启云端到本地方向"
                cap_note = "新建自动写入并读回索引；已存在更新需人工确认（本机服务仅追加）"

            err_code = str(cur.get("last_error_code") or (failed_ops[0].get("last_error_code") if failed_ops else "") or "")
            err_msg = str(cur.get("last_error_msg") or (failed_ops[0].get("last_error_msg") if failed_ops else "") or "")
            return {
                "enabled": enabled,
                "scope_label": scope_label,
                "capability_note": cap_note,
                "last_check_at": cur.get("last_check_at"),
                "last_success_at": cur.get("last_success_at"),
                "pending_count": pending_n,
                "unconfirmed_count": unconf_n,
                "conflict_count": conflict_n,
                "failed_count": failed_n,
                "excluded_count": int(cur.get("excluded_count") or 0),
                "unverified_count": int(cur.get("unverified_count") or 0),
                "next_retry_at": next_retry,
                "complete": bool(enabled and cur.get("last_complete", False) and failed_n == 0 and pending_n == 0 and verifying_n == 0),
                "error_code": err_code,
                "error_message": err_msg,
            }

        l2c_b = _dir_block("local_to_cloud", l2c, l2c_enabled)
        c2l_b = _dir_block("cloud_to_local", c2l, c2l_enabled)

        enabled_blocks = [b for b in (l2c_b, c2l_b) if b["enabled"]]
        total_pending = l2c_b["pending_count"] + c2l_b["pending_count"]
        total_conflict = sum(1 for r in open_reviews if r["kind"] in ("conflict", "append_only_update"))
        total_unconf = (
            sum(1 for o in all_ops if o["status"] in ("verifying", "needs_verify"))
            + sum(1 for r in open_reviews if r["kind"] == "suspected_duplicate")
        )
        total_failed = l2c_b["failed_count"] + c2l_b["failed_count"]
        total_excluded = l2c_b["excluded_count"] + c2l_b["excluded_count"]
        total_unverified = l2c_b["unverified_count"] + c2l_b["unverified_count"]

        auth_failed = any(
            code in ("auth_failed", "local_auth_failed")
            for code in (l2c_b["error_code"], c2l_b["error_code"])
        ) or any(o["status"] == "paused_auth" for o in all_ops)

        source_unreadable = any(
            code == "local_source_inaccessible"
            for code in (l2c_b["error_code"], c2l_b["error_code"])
        )

        offline = any(
            code in ("network_offline", "network_error", "timeout", "local_offline", "local_timeout")
            for code in (l2c_b["error_code"], c2l_b["error_code"])
        )

        enabled_checks = [b["last_check_at"] for b in enabled_blocks if b.get("last_check_at")]
        oldest_enabled_check = min(enabled_checks) if (enabled_blocks and len(enabled_checks) == len(enabled_blocks)) else None
        oldest_check_dt = _parse_utc(oldest_enabled_check)
        check_stale = bool(oldest_check_dt and (ref_now - oldest_check_dt).total_seconds() > stale_after)

        enabled_successes = [b["last_success_at"] for b in enabled_blocks if b.get("last_success_at")]
        overall_success = min(enabled_successes) if (enabled_blocks and len(enabled_successes) == len(enabled_blocks)) else None

        stale = False
        last_err_code = l2c_b["error_code"] or c2l_b["error_code"]
        last_err_msg = l2c_b["error_message"] or c2l_b["error_message"]

        # Strict honest state precedence — green 'synced' ONLY when bidirectional + live daemon + fresh + zero issues.
        if not cfg["approved"] or self._scope_empty(cfg):
            state = "unconfigured"
        elif self._running:
            state = "syncing"
        elif cfg["paused"]:
            state = "paused"
        elif auth_failed:
            state = "auth_error"
        elif source_unreadable:
            state = "source_unreadable"
        elif total_conflict > 0:
            state = "conflict"
        elif offline:
            state = "offline"
        elif total_failed > 0 or any(not b["complete"] for b in enabled_blocks):
            if not enabled_checks:
                if total_pending > 0:
                    state = "pending"
                elif not daemon_alive:
                    state = "stopped"
                else:
                    state = "unknown"
            else:
                state = "failed"
        elif total_pending > 0 or total_unconf > 0 or total_unverified > 0:
            state = "pending"
        elif check_stale:
            state = "unknown"
            stale = True
            if not last_err_code:
                last_err_code = "status_stale"
                last_err_msg = "上次同步检查已超过有效期，当前不可判定为已同步，请重新检查或确认后台运行状态。"
        elif not daemon_alive:
            if rt.get("last_run_mode") == "manual" and overall_success is not None:
                state = "manual_synced"
            else:
                state = "stopped"
        elif not (l2c_enabled and c2l_enabled):
            state = "synced_one_way"
        else:
            state = "synced"

        # NEVER fabricate updated_at=utc_now() on read! Use the real latest check/heartbeat timestamp.
        real_ts_candidates = [
            t for t in (
                l2c_b["last_check_at"],
                c2l_b["last_check_at"],
                rt.get("daemon_heartbeat_at") if daemon_alive else None,
            )
            if t
        ]
        effective_updated_at = max(real_ts_candidates) if real_ts_candidates else cfg.get("updated_at")
        checks = [t for t in (l2c_b["last_check_at"], c2l_b["last_check_at"]) if t]
        retries = [t for t in (l2c_b["next_retry_at"], c2l_b["next_retry_at"]) if t]

        return sanitize_status_summary({
            "schema_version": 1,
            "state": state,
            "reported_state": state,
            "mode": "local_control" if self.can_control else "summary",
            "paused": bool(cfg["paused"]),
            "daemon_running": daemon_alive,
            "run_mode": rt.get("last_run_mode") or "",
            "stale": stale,
            "pair_label": cfg["pair_label"],
            "scope_summary": "仅同步指定入口与已授权共享标签（不宣称按客户端识别）；默认排除画像、聊天归档与附件",
            "coverage_note": "拾忆以 GPT/Codex 云端记忆为主；仅同步已授权入口中允许共享的记录，拒绝与私密标记永远优先",
            "updated_at": effective_updated_at,
            "stale_after_sec": stale_after,
            "last_check_at": max(checks) if checks else None,
            "last_success_at": overall_success,
            "next_retry_at": min(retries) if retries else None,
            "pending_count": total_pending,
            "unconfirmed_count": total_unconf,
            "conflict_count": total_conflict,
            "failed_count": total_failed,
            "excluded_count": total_excluded,
            "unverified_count": total_unverified,
            "last_error_code": last_err_code,
            "last_error_message": last_err_msg,
            "local_to_cloud": l2c_b,
            "cloud_to_local": c2l_b,
            "can_control": self.can_control,
            "capabilities": {
                "local_in_place_update": self.local.supports_in_place_update,
                "local_full_list_api": self.local.supports_full_list_api,
                "cloud_in_place_update": self.cloud.supports_in_place_update,
            },
        })
