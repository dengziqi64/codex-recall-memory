"""Standalone single-instance background sync daemon and real local console bridge.

Key properties:
- Runs independently of any browser tab (closing the browser does not interrupt sync).
- Default 5-minute (300s) schedule using Event.wait() — zero busy polling, minimal RAM/CPU.
- Single-instance exclusive lock file inside user AppData (%LOCALAPPDATA%\\RecallSync\\daemon.lock).
- Full CLI lifecycle: configure -> preview -> approve -> once / run -> pause / resume -> reviews / resolve -> revoke.
- Never modifies system power settings or enables login autostart by default.
- Exposes LocalSyncBridge so local.py serves real same-origin /api/sync/* controls without mocks.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Mapping, Sequence

from .credentials import CredentialStore, default_state_dir, fingerprint_secret
from .engine import SyncEngine
from .local_memory_adapter import DEFAULT_LOCAL_TOKEN_HEADER, LocalMemoryAdapter
from .privacy import DEFAULT_CLOUD_SHARE_TAG, sanitize_status_summary
from .recall_adapter import RecallAdapter
from .state import SyncStateStore, compute_pair_id, utc_now

if os.name == "nt":
    import msvcrt
else:
    import fcntl

CONFIG_FILENAME = "sync_config.json"


class SingleInstanceLock:
    """Advisory/mandatory OS file lock preventing duplicate sync daemons on the same state dir."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._fp = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = self.lock_path.open("a+", encoding="utf-8")
        try:
            if os.name == "nt":
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fp.seek(0)
            fp.truncate()
            fp.write(f"{os.getpid()}\n")
            fp.flush()
            self._fp = fp
            return True
        except OSError:
            fp.close()
            return False

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            if os.name == "nt":
                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fp.close()
            self._fp = None


def load_sync_config(state_dir: Path) -> dict[str, Any]:
    path = Path(state_dir) / CONFIG_FILENAME
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _binding(local_url, inbox, receive, projects):
    def canonical(path):
        return os.path.normcase(str(Path(path).resolve())) if path else ""
    return json.dumps([local_url.rstrip("/"), canonical(inbox), canonical(receive),
                       {k: canonical(v) for k, v in projects.items()}], sort_keys=True)


def _connection(cfg):
    return (cfg.get("cloud_url"), _binding(cfg.get("local_url") or "", cfg.get("inbox_dir"),
            cfg.get("receive_dir") or cfg.get("inbox_dir"), cfg.get("project_dirs") or {}),
            cfg.get("local_token_path"), cfg.get("local_token_header"), cfg.get("proxy"))


def save_sync_config(state_dir: Path, config: Mapping[str, Any]) -> dict[str, Any]:
    root = Path(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    clean: dict[str, Any] = {
        "cloud_url": str(config.get("cloud_url") or "").strip().rstrip("/"),
        "local_url": str(config.get("local_url") or "").strip().rstrip("/"),
        "local_token_path": str(config.get("local_token_path") or "").strip(),
        "local_token_header": str(config.get("local_token_header") or DEFAULT_LOCAL_TOKEN_HEADER).strip(),
        "inbox_dir": str(config.get("inbox_dir") or "").strip(),
        "receive_dir": str(config.get("receive_dir") or "").strip(),
        "project_dirs": {
            str(k).strip(): str(v).strip()
            for k, v in (config.get("project_dirs") or {}).items()
            if str(k).strip() and str(v).strip()
        },
        "proxy": str(config.get("proxy") or "").strip(),
        "interval_sec": max(1, int(config.get("interval_sec") or 300)),
        "publish_summary": bool(config.get("publish_summary", False)),
    }
    if _connection(load_sync_config(root)) != _connection(clean):
        SyncStateStore(state_dir=root).invalidate_connections()
    path = root / CONFIG_FILENAME
    tmp = root / f"{CONFIG_FILENAME}.tmp"
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return clean


def _parse_project_dir_args(entries: Sequence[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in entries or []:
        if "=" not in entry:
            raise ValueError("--project-dir 格式应为 项目名=本地目录路径")
        name, path_str = entry.split("=", 1)
        if not name.strip() or not path_str.strip():
            raise ValueError("--project-dir 必须同时包含项目名和目录路径")
        out[name.strip()] = path_str.strip()
    return out


def _default_local_token_header() -> str:
    return os.environ.get("RECALL_LOCAL_TOKEN_HEADER", "").strip() or DEFAULT_LOCAL_TOKEN_HEADER


def _read_local_worker_env_token() -> str:
    return os.environ.get("RECALL_LOCAL_WORKER_TOKEN", "").strip()


class SyncDaemon:
    """Background scheduler + live heartbeat tracker for single-instance sync execution."""

    def __init__(
        self,
        engine: SyncEngine,
        *,
        state_dir: Path | None = None,
        interval_sec: int = 300,
        publish_summary: bool = False,
        enforce_single_instance: bool = True,
    ) -> None:
        self.engine = engine
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self.interval_sec = max(1, int(interval_sec))
        self.publish_summary = publish_summary
        self._enforce_lock = enforce_single_instance
        self._lock = SingleInstanceLock(self.state_dir / "daemon.lock")
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False

    def start(self, *, run_initial_check: bool = True) -> bool:
        if self._running:
            return True
        if self._enforce_lock and not self._lock.acquire():
            return False
        self._stop_event.clear()
        self._wake_event.clear()
        self._running = True
        now = utc_now()
        self.engine.state.set_daemon_runtime(
            self.engine.pair_id,
            daemon_pid=os.getpid(),
            daemon_running=True,
            daemon_started_at=now,
            daemon_heartbeat_at=now,
        )
        self._thread = threading.Thread(
            target=self._loop,
            args=(run_initial_check,),
            name="RecallSyncDaemon",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._running = False
        try:
            self.engine.state.set_daemon_runtime(
                self.engine.pair_id,
                daemon_running=False,
                daemon_pid=None,
            )
        except Exception:
            pass
        self._lock.release()

    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def _heartbeat(self) -> None:
        try:
            self.engine.state.set_daemon_runtime(
                self.engine.pair_id,
                daemon_pid=os.getpid(),
                daemon_running=True,
                daemon_heartbeat_at=utc_now(),
            )
        except Exception:
            pass

    def _loop(self, run_initial: bool) -> None:
        if run_initial and not self._stop_event.is_set():
            self._safe_tick()
        while not self._stop_event.is_set():
            cfg = self.engine.config()
            total_wait = max(1, min(self.interval_sec, int(cfg.get("poll_interval_sec") or self.interval_sec)))
            remaining = float(total_wait)
            woken = False
            while remaining > 0 and not self._stop_event.is_set():
                step = min(remaining, 30.0)
                if self._wake_event.wait(timeout=step):
                    self._wake_event.clear()
                    woken = True
                    break
                remaining -= step
                self._heartbeat()
            if self._stop_event.is_set():
                break
            if woken or remaining <= 0:
                self._safe_tick()

    def _safe_tick(self) -> None:
        self._heartbeat()
        try:
            self.engine.sync_once(publish_summary=self.publish_summary, run_mode="daemon")
        except Exception:
            pass
        finally:
            self._heartbeat()

    # --- Direct bridge methods ---

    def get_status(self) -> dict[str, Any]:
        return self.engine.build_status_summary()

    def trigger_now(self, *, retry_failed_only: bool = False) -> dict[str, Any]:
        mode = "daemon" if self.is_running() else "manual"
        if self.is_running():
            self._heartbeat()
        return self.engine.sync_once(
            retry_failed_only=retry_failed_only,
            publish_summary=self.publish_summary,
            ignore_backoff=True,
            run_mode=mode,
        )

    def pause(self) -> dict[str, Any]:
        return self.engine.pause()

    def resume(self) -> dict[str, Any]:
        status = self.engine.resume()
        self._wake_event.set()
        return status

    def preview(self, **kwargs: Any) -> dict[str, Any]:
        return self.engine.preview(**kwargs)

    def approve(self, **kwargs: Any) -> dict[str, Any]:
        cfg = self.engine.approve_scope(**kwargs)
        self._wake_event.set()
        return {"approved": True, "config": cfg, "status": self.engine.build_status_summary()}

    def revoke(self) -> dict[str, Any]:
        return self.engine.revoke_scope()

    def review_list(self) -> dict[str, Any]:
        return {
            "items": self.engine.get_review_items(),
            "status": self.engine.build_status_summary(),
        }

    def resolve_review(self, data: dict[str, Any]) -> dict[str, Any]:
        review_id = str(data.get("review_id") or "")
        choice = str(data.get("choice") or "")
        result = self.engine.resolve_review(
            review_id,
            choice=choice,
            merged_title=data.get("merged_title"),
            merged_content=data.get("merged_content"),
            expected_local_version=data.get("expected_local_version"),
            expected_cloud_updated_at=data.get("expected_cloud_updated_at"),
        )
        result["status"] = self.engine.build_status_summary()
        return result


class LocalSyncBridge:
    """Real same-origin sync control bridge mounted automatically by local.py serve.

    - Starts safe and unconfigured by default (zero automatic writes to formal stores).
    - Reads real AppData sync_config.json + SyncStateStore + real OS daemon PID state.
    - Supports full UI & API lifecycle: config -> preview -> approve -> once / daemon start / stop -> pause / resume -> revoke -> review.
    """

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        default_cloud_url: str = "",
        default_cloud_key: str = "",
        initial_overrides: Mapping[str, Any] | None = None,
    ) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self.default_cloud_url = default_cloud_url.rstrip("/")
        self.default_cloud_key = default_cloud_key
        self._overrides = dict(initial_overrides or {})
        self._lock = threading.Lock()
        self._daemon: SyncDaemon | None = None

    def close(self) -> None:
        with self._lock:
            if self._daemon is not None:
                self._daemon.stop()
                self._daemon = None

    def _effective_config(self) -> dict[str, Any]:
        disk = load_sync_config(self.state_dir)
        merged = dict(disk)
        for k, v in self._overrides.items():
            if v is not None and v != "" and v != {}:
                merged[k] = v
        if not merged.get("cloud_url") and self.default_cloud_url:
            merged["cloud_url"] = self.default_cloud_url
        if not merged.get("local_token_header"):
            merged["local_token_header"] = _default_local_token_header()
        return merged

    def _resolve_credentials(self, cfg: Mapping[str, Any]) -> tuple[str, str]:
        cred_store = CredentialStore(self.state_dir)
        saved = cred_store.load()
        target_url = str(cfg.get("cloud_url") or "").strip().rstrip("/")
        if self.default_cloud_key and target_url == self.default_cloud_url:
            cloud_key = self.default_cloud_key
        else:
            cloud_key = (
                os.environ.get("RECALL_SYNC_API_KEY")
                or os.environ.get("MEMORY_API_KEY")
                or saved.get("cloud_api_key")
                or ""
            ).strip()
        local_token = (
            _read_local_worker_env_token()
            or saved.get("local_worker_token")
            or ""
        ).strip()
        return cloud_key, local_token

    def _try_build_engine(self) -> tuple[SyncEngine | None, str]:
        cfg = self._effective_config()
        cloud_url = str(cfg.get("cloud_url") or "").strip().rstrip("/")
        local_url = str(cfg.get("local_url") or "").strip().rstrip("/")
        inbox_raw = str(cfg.get("inbox_dir") or "").strip()
        proj_map = cfg.get("project_dirs") or {}
        if not cloud_url or not local_url or (not inbox_raw and not proj_map):
            return None, "尚未配置本地记忆服务与共享入口目录，请先在下方填写隔离/共享目录并执行只读预览。"
        cloud_key, local_token = self._resolve_credentials(cfg)
        if not cloud_key:
            return None, "缺少云端访问密钥，请通过本机控制台会话或环境变量 RECALL_SYNC_API_KEY 提供。"

        inbox_dir = Path(inbox_raw) if inbox_raw else None
        receive_raw = str(cfg.get("receive_dir") or "").strip()
        receive_dir = Path(receive_raw) if receive_raw else inbox_dir
        project_dirs = {str(k): Path(str(v)) for k, v in proj_map.items()}
        token_path = Path(cfg["local_token_path"]) if cfg.get("local_token_path") else None

        local_adapter = LocalMemoryAdapter(
            worker_base=local_url,
            worker_token=local_token or None,
            worker_token_path=token_path,
            worker_token_header=str(cfg.get("local_token_header") or _default_local_token_header()),
            inbox_dir=inbox_dir,
            receive_dir=receive_dir,
            project_dirs=project_dirs,
        )
        cloud_adapter = RecallAdapter(cloud_url, cloud_key, proxy=cfg.get("proxy") or None)
        state = SyncStateStore(state_dir=self.state_dir)
        key_fp = fingerprint_secret(cloud_key)
        local_root_id = _binding(local_url, inbox_dir, receive_dir, project_dirs)
        pair_id = compute_pair_id(cloud_url, key_fp, local_root_id)
        engine = SyncEngine(
            pair_id=pair_id,
            state=state,
            local_adapter=local_adapter,
            cloud_adapter=cloud_adapter,
            cloud_origin=cloud_url,
            cloud_key_fp=key_fp,
            local_root_id=local_root_id,
            can_control=True,
        )
        return engine, ""

    def _require_engine(self) -> SyncEngine:
        eng, err = self._try_build_engine()
        if eng is None:
            raise ValueError(err or "尚未完成本机同步连接配置。")
        return eng

    def _unconfigured_status(self, note: str = "") -> dict[str, Any]:
        return sanitize_status_summary({
            "schema_version": 1,
            "state": "unconfigured",
            "reported_state": "unconfigured",
            "mode": "local_control",
            "paused": False,
            "daemon_running": False,
            "run_mode": "",
            "stale": False,
            "pair_label": "本机记忆库 ⇄ 拾忆",
            "scope_summary": "尚未配置或确认共享范围；默认不自动上传日常记录",
            "coverage_note": "拾忆以 GPT/Codex 云端记忆为主；请先选择指定入口并执行只读预览",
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
            "last_error_message": note[:160] if note else "",
            "local_to_cloud": {
                "enabled": False,
                "scope_label": "尚未配置本地入口",
                "capability_note": "仅同步指定入口与结构化允许标记；拒绝/私密标记永远优先",
                "complete": False,
            },
            "cloud_to_local": {
                "enabled": False,
                "scope_label": "尚未配置云端共享标签",
                "capability_note": "新建自动写入并读回索引；已存在更新需人工确认",
                "complete": False,
            },
            "can_control": True,
            "capabilities": {
                "local_in_place_update": False,
                "local_full_list_api": False,
                "cloud_in_place_update": True,
            },
        })

    def get_config(self) -> dict[str, Any]:
        """Return non-secret local sync settings for the desktop console setup panel."""
        cfg = self._effective_config()
        eng, err = self._try_build_engine()
        pair_cfg = eng.config() if eng is not None else {}
        return {
            "configured": eng is not None,
            "config_error": err,
            "cloud_url": cfg.get("cloud_url") or "",
            "local_url": cfg.get("local_url") or "",
            "local_token_header": cfg.get("local_token_header") or _default_local_token_header(),
            "has_inbox_dir": bool(cfg.get("inbox_dir")),
            "inbox_dir": cfg.get("inbox_dir") or "",
            "receive_dir": cfg.get("receive_dir") or "",
            "project_names": sorted((cfg.get("project_dirs") or {}).keys()),
            "project_dirs": dict(cfg.get("project_dirs") or {}),
            "interval_sec": int(cfg.get("interval_sec") or 300),
            "approved": bool(pair_cfg.get("approved", False)),
            "allow_inbox": bool(pair_cfg.get("allow_inbox", False)),
            "enable_local_to_cloud": bool(pair_cfg.get("enable_local_to_cloud", True)),
            "enable_cloud_to_local": bool(pair_cfg.get("enable_cloud_to_local", True)),
            "enabled_projects": list(pair_cfg.get("enabled_projects") or []),
            "cloud_share_tags": list(pair_cfg.get("cloud_share_tags") or [DEFAULT_CLOUD_SHARE_TAG]),
        }

    def save_config(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Save non-secret local sync connection/directory settings without auto-approving sync."""
        cur = self._effective_config()
        merged = dict(cur)
        for k in ("cloud_url", "local_url", "local_token_path", "local_token_header", "inbox_dir", "receive_dir", "proxy"):
            if k in data and data[k] is not None:
                merged[k] = str(data[k]).strip()
        if "project_dirs" in data and isinstance(data["project_dirs"], Mapping):
            merged["project_dirs"] = {str(k).strip(): str(v).strip() for k, v in data["project_dirs"].items() if str(k).strip() and str(v).strip()}
        if "interval_sec" in data and data["interval_sec"] is not None:
            merged["interval_sec"] = max(1, int(data["interval_sec"]))
        if "publish_summary" in data:
            merged["publish_summary"] = bool(data["publish_summary"])
        if _connection(cur) != _connection(merged):
            self.stop_daemon()
        save_sync_config(self.state_dir, merged)
        # Clear in-memory overrides that were explicitly saved.
        for k in ("cloud_url", "local_url", "local_token_path", "local_token_header", "inbox_dir", "receive_dir", "project_dirs", "proxy", "interval_sec"):
            if k in data:
                self._overrides.pop(k, None)
        return {"ok": True, "config": self.get_config(), "status": self.get_status()}

    def get_status(self) -> dict[str, Any]:
        eng, err = self._try_build_engine()
        if eng is None:
            return self._unconfigured_status(err)
        return eng.build_status_summary()

    def preview(self, data: Mapping[str, Any] | None = None) -> dict[str, Any]:
        eng = self._require_engine()
        opts = data or {}
        kwargs: dict[str, Any] = {}
        if "allow_inbox" in opts and opts["allow_inbox"] is not None:
            kwargs["allow_inbox"] = bool(opts["allow_inbox"])
        if "enabled_projects" in opts and opts["enabled_projects"] is not None:
            kwargs["enabled_projects"] = list(opts["enabled_projects"])
        if "cloud_share_tags" in opts and opts["cloud_share_tags"] is not None:
            kwargs["cloud_share_tags"] = list(opts["cloud_share_tags"])
        if "enable_local_to_cloud" in opts and opts["enable_local_to_cloud"] is not None:
            kwargs["enable_local_to_cloud"] = bool(opts["enable_local_to_cloud"])
        if "enable_cloud_to_local" in opts and opts["enable_cloud_to_local"] is not None:
            kwargs["enable_cloud_to_local"] = bool(opts["enable_cloud_to_local"])
        return eng.preview(**kwargs)

    def approve(self, data: Mapping[str, Any]) -> dict[str, Any]:
        eng = self._require_engine()
        cfg = eng.approve_scope(
            allow_inbox=bool(data.get("allow_inbox", False)),
            enabled_projects=list(data.get("enabled_projects") or []),
            cloud_share_tags=list(data.get("cloud_share_tags") if data.get("cloud_share_tags") is not None else [DEFAULT_CLOUD_SHARE_TAG]),
            enable_local_to_cloud=bool(data.get("enable_local_to_cloud", True)),
            enable_cloud_to_local=bool(data.get("enable_cloud_to_local", True)),
            selected_history_local_ids=list(data.get("selected_history_local_ids") or []),
            selected_history_cloud_ids=list(data.get("selected_history_cloud_ids") or []),
            preview_token=str(data.get("preview_token") or ""),
            poll_interval_sec=int(data["poll_interval_sec"]) if data.get("poll_interval_sec") else None,
        )
        return {"ok": True, "approved": True, "config": cfg, "status": eng.build_status_summary()}

    def revoke(self) -> dict[str, Any]:
        with self._lock:
            if self._daemon is not None:
                self._daemon.stop()
                self._daemon = None
        eng = self._require_engine()
        return eng.revoke_scope()

    def trigger_now(self, *, retry_failed_only: bool = False) -> dict[str, Any]:
        eng = self._require_engine()
        cfg_file = self._effective_config()
        st_before = eng.build_status_summary()
        mode = "daemon" if st_before.get("daemon_running") else "manual"
        return eng.sync_once(
            retry_failed_only=retry_failed_only,
            publish_summary=bool(cfg_file.get("publish_summary", False)),
            ignore_backoff=True,
            run_mode=mode,
        )

    def pause(self) -> dict[str, Any]:
        eng = self._require_engine()
        return eng.pause()

    def resume(self) -> dict[str, Any]:
        eng = self._require_engine()
        st = eng.resume()
        with self._lock:
            if self._daemon is not None:
                self._daemon._wake_event.set()
        return st

    def start_daemon(self) -> dict[str, Any]:
        eng = self._require_engine()
        cfg = eng.config()
        if not cfg["approved"]:
            raise ValueError("请先完成只读预览并确认授权共享范围，再启动后台自动同步。")
        cfg_file = self._effective_config()
        with self._lock:
            if self._daemon is not None and self._daemon.is_running():
                return {"ok": True, "already_running": True, "status": eng.build_status_summary()}
            daemon = SyncDaemon(
                eng,
                state_dir=self.state_dir,
                interval_sec=int(cfg_file.get("interval_sec") or cfg.get("poll_interval_sec") or 300),
                publish_summary=bool(cfg_file.get("publish_summary", False)),
                enforce_single_instance=True,
            )
            started = daemon.start(run_initial_check=True)
            if not started:
                return {"ok": True, "external_daemon_running": True, "status": eng.build_status_summary()}
            self._daemon = daemon
        return {"ok": True, "started": True, "status": eng.build_status_summary()}

    def stop_daemon(self) -> dict[str, Any]:
        with self._lock:
            if self._daemon is not None:
                self._daemon.stop()
                self._daemon = None
        return {"ok": True, "status": self.get_status()}

    def review_list(self) -> dict[str, Any]:
        eng, err = self._try_build_engine()
        if eng is None:
            return {"items": [], "status": self._unconfigured_status(err)}
        return {"items": eng.get_review_items(), "status": eng.build_status_summary()}

    def resolve_review(self, data: dict[str, Any]) -> dict[str, Any]:
        eng = self._require_engine()
        review_id = str(data.get("review_id") or "")
        choice = str(data.get("choice") or "")
        result = eng.resolve_review(
            review_id,
            choice=choice,
            merged_title=data.get("merged_title"),
            merged_content=data.get("merged_content"),
            expected_local_version=data.get("expected_local_version"),
            expected_cloud_updated_at=data.get("expected_cloud_updated_at"),
        )
        result["status"] = eng.build_status_summary()
        return result


def build_engine_from_args(args: argparse.Namespace) -> SyncEngine:
    state_dir = Path(args.state_dir) if args.state_dir else default_state_dir()
    saved_cfg = load_sync_config(state_dir)
    cred_store = CredentialStore(state_dir)
    saved_creds = cred_store.load() if (getattr(args, "use_saved_credentials", False) or saved_cfg) else {}

    cloud_url = (args.cloud_url or saved_cfg.get("cloud_url") or saved_creds.get("cloud_url") or "").strip().rstrip("/")
    api_key = (
        os.environ.get("RECALL_SYNC_API_KEY")
        or os.environ.get("MEMORY_API_KEY")
        or saved_creds.get("cloud_api_key")
        or ""
    ).strip()
    if not cloud_url or not api_key:
        raise ValueError("请提供 --cloud-url 与访问密钥（环境变量 RECALL_SYNC_API_KEY 或已保存的本机凭据）。")

    local_url = (
        getattr(args, "local_url", None)
        or saved_cfg.get("local_url")
        or ""
    ).strip().rstrip("/")
    if not local_url:
        raise ValueError("请先用 --local-url 指定本机记忆服务。")
    local_token_header = (
        getattr(args, "local_token_header", None)
        or saved_cfg.get("local_token_header")
        or _default_local_token_header()
    ).strip()

    inbox_raw = args.inbox_dir or saved_cfg.get("inbox_dir") or str(state_dir / "shared_inbox")
    inbox_dir = Path(inbox_raw)
    receive_raw = args.receive_dir or saved_cfg.get("receive_dir") or str(inbox_dir)
    receive_dir = Path(receive_raw)

    project_dirs: dict[str, Path] = {k: Path(v) for k, v in (saved_cfg.get("project_dirs") or {}).items()}
    for name, path_str in _parse_project_dir_args(getattr(args, "project_dir", None)).items():
        project_dirs[name] = Path(path_str)

    local_token = (
        _read_local_worker_env_token()
        or saved_creds.get("local_worker_token")
        or ""
    ).strip()
    token_path_raw = getattr(args, "local_token_path", None) or saved_cfg.get("local_token_path")
    token_path = Path(token_path_raw) if token_path_raw else None

    local_adapter = LocalMemoryAdapter(
        worker_base=local_url,
        worker_token=local_token or None,
        worker_token_path=token_path,
        worker_token_header=local_token_header,
        inbox_dir=inbox_dir,
        receive_dir=receive_dir,
        project_dirs=project_dirs,
    )
    proxy = getattr(args, "proxy", None) or saved_cfg.get("proxy") or None
    cloud_adapter = RecallAdapter(cloud_url, api_key, proxy=proxy)
    state = SyncStateStore(state_dir=state_dir)
    key_fp = fingerprint_secret(api_key)
    local_root_id = _binding(local_url, inbox_dir, receive_dir, project_dirs)
    pair_id = compute_pair_id(cloud_url, key_fp, local_root_id)
    return SyncEngine(
        pair_id=pair_id,
        state=state,
        local_adapter=local_adapter,
        cloud_adapter=cloud_adapter,
        cloud_origin=cloud_url,
        cloud_key_fp=key_fp,
        local_root_id=local_root_id,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="拾忆 ⇄ 本地记忆库独立双向增量同步程序")
    parser.add_argument("--state-dir", help="本机状态库目录（默认 %LOCALAPPDATA%\\RecallSync）")
    parser.add_argument("--cloud-url", help="拾忆服务根地址")
    parser.add_argument("--local-url", help="明确指定的本机回环服务地址")
    parser.add_argument("--local-token-path", help="可选：本机记忆服务认证令牌文件路径")
    parser.add_argument("--local-token-header", help="可选：本机记忆服务认证请求头名称")
    parser.add_argument("--inbox-dir", help="专属共享收件箱目录")
    parser.add_argument("--receive-dir", help="云端同步到本地的接收目录")
    parser.add_argument("--project-dir", action="append", default=[], help="可选本地项目目录映射：name=path")
    parser.add_argument("--proxy", help="可选本机代理 http://127.0.0.1:端口")
    parser.add_argument("--interval", type=int, default=300, help="检查间隔秒数（默认 300 秒）")
    parser.add_argument("--publish-summary", action="store_true", help="将脱敏计数摘要上报至拾忆 /api/sync/status")
    parser.add_argument("--use-saved-credentials", action="store_true", help="从本机加密凭据库读取已授权连接")

    subs = parser.add_subparsers(dest="command")

    p_cfg = subs.add_parser("configure", help="保存连接与目录配置（不自动授权同步）")
    p_cfg.add_argument("--create-dirs", action="store_true", help="若收件箱目录不存在则创建空目录")
    p_cfg.add_argument("--save-credentials", action="store_true", help="将当前环境变量密钥加密保存至本机 DPAPI")

    p_prev = subs.add_parser("preview", help="只读预览拟同步、疑似重复、冲突与排除项（零写入）")
    p_prev.add_argument("--allow-inbox", dest="allow_inbox", action="store_true", default=None, help="预览时包含专属共享收件箱")
    p_prev.add_argument("--no-inbox", dest="allow_inbox", action="store_false", help="预览时不包含专属共享收件箱")
    p_prev.add_argument("--project", action="append", default=None, help="预览时启用的本地项目名（可重复）")
    p_prev.add_argument("--cloud-tag", action="append", default=None, help="预览时启用的云端共享标签（可重复）")
    p_prev.add_argument("--no-local-to-cloud", action="store_true", help="关闭本地→云端方向")
    p_prev.add_argument("--no-cloud-to-local", action="store_true", help="关闭云端→本地方向")

    p_app = subs.add_parser("approve", help="按预览令牌确认授权共享范围（未勾选的历史记录默认不补传）")
    p_app.add_argument("--preview-token", required=True, help="preview 输出的 preview_token")
    p_app.add_argument("--allow-inbox", dest="allow_inbox", action="store_true", default=False, help="授权专属共享收件箱")
    p_app.add_argument("--no-inbox", dest="allow_inbox", action="store_false", help="不授权专属共享收件箱")
    p_app.add_argument("--project", action="append", default=[], help="授权的本地项目名（可重复）")
    p_app.add_argument("--cloud-tag", action="append", default=[], help="授权的云端共享标签（可重复）")
    p_app.add_argument("--no-local-to-cloud", action="store_true", help="关闭本地→云端方向")
    p_app.add_argument("--no-cloud-to-local", action="store_true", help="关闭云端→本地方向")
    p_app.add_argument("--select-local", action="append", default=[], help="显式勾选补传的既有本地记录 local_id（可重复）")
    p_app.add_argument("--select-cloud", action="append", default=[], help="显式勾选补传的既有云端记录 cloud_id（可重复）")

    subs.add_parser("revoke", help="撤销共享授权并取消旧队列（不删除任何记录）")
    subs.add_parser("once", help="执行单轮手动同步（需先完成预览与授权）")
    subs.add_parser("status", help="输出脱敏同步状态摘要")
    subs.add_parser("pause", help="暂停自动同步")
    subs.add_parser("resume", help="恢复自动同步")
    subs.add_parser("retry-failed", help="仅重试失败队列项（执行前逐条重验源与授权）")
    subs.add_parser("run", help="以低占用单实例模式持续运行后台同步")
    subs.add_parser("reviews", help="列出待确认与冲突条目")

    p_res = subs.add_parser("resolve", help="处理待确认或冲突条目")
    p_res.add_argument("--review-id", required=True, help="待确认条目 review_id")
    p_res.add_argument(
        "--choice",
        required=True,
        choices=["keep_local", "keep_cloud", "manual_merge", "create_new_local_version", "link_existing", "exclude", "defer"],
    )
    p_res.add_argument("--merged-title", help="manual_merge 时的合并标题")
    p_res.add_argument("--merged-content", help="manual_merge 时的合并正文")
    p_res.add_argument("--expected-local-version", help="乐观锁本地版本号")
    p_res.add_argument("--expected-cloud-updated-at", help="乐观锁云端更新时间")

    subs.add_parser("clear-credentials", help="清除本机保存的加密凭据")

    args = parser.parse_args(argv)
    state_dir = Path(args.state_dir) if args.state_dir else default_state_dir()

    if args.command == "clear-credentials":
        store = CredentialStore(state_dir)
        removed = store.clear()
        print(json.dumps({"cleared": removed}, ensure_ascii=False))
        return 0

    if not args.command:
        parser.print_help()
        return 0

    if args.command == "configure":
        existing = load_sync_config(state_dir)
        if not (args.local_url or existing.get("local_url")):
            parser.error("请先用 --local-url 指定本机记忆服务。")
        proj_dirs = dict(existing.get("project_dirs") or {})
        proj_dirs.update(_parse_project_dir_args(args.project_dir))
        inbox_raw = args.inbox_dir or existing.get("inbox_dir") or str(state_dir / "shared_inbox")
        receive_raw = args.receive_dir or existing.get("receive_dir") or inbox_raw
        saved = save_sync_config(
            state_dir,
            {
                "cloud_url": args.cloud_url or existing.get("cloud_url") or "",
                "local_url": args.local_url or existing.get("local_url") or "",
                "local_token_path": args.local_token_path or existing.get("local_token_path") or "",
                "local_token_header": args.local_token_header or existing.get("local_token_header") or _default_local_token_header(),
                "inbox_dir": inbox_raw,
                "receive_dir": receive_raw,
                "project_dirs": proj_dirs,
                "proxy": args.proxy or existing.get("proxy") or "",
                "interval_sec": args.interval or existing.get("interval_sec") or 300,
                "publish_summary": bool(args.publish_summary or existing.get("publish_summary", False)),
            },
        )
        if args.create_dirs:
            Path(saved["inbox_dir"]).mkdir(parents=True, exist_ok=True)
            Path(saved["receive_dir"]).mkdir(parents=True, exist_ok=True)
        if args.save_credentials:
            api_key = (os.environ.get("RECALL_SYNC_API_KEY") or os.environ.get("MEMORY_API_KEY") or "").strip()
            local_tok = _read_local_worker_env_token()
            if api_key or local_tok:
                CredentialStore(state_dir).save({
                    "cloud_url": saved["cloud_url"],
                    "cloud_api_key": api_key,
                    "local_worker_token": local_tok,
                })
        print(json.dumps({"ok": True, "configured": True, "approved": False, "state_dir_ready": True}, ensure_ascii=False, indent=2))
        return 0

    engine = build_engine_from_args(args)
    if args.command == "preview":
        kwargs: dict[str, Any] = {}
        if args.allow_inbox is not None:
            kwargs["allow_inbox"] = args.allow_inbox
        if args.project is not None:
            kwargs["enabled_projects"] = args.project
        if args.cloud_tag is not None:
            kwargs["cloud_share_tags"] = args.cloud_tag
        if args.no_local_to_cloud:
            kwargs["enable_local_to_cloud"] = False
        if args.no_cloud_to_local:
            kwargs["enable_cloud_to_local"] = False
        print(json.dumps(engine.preview(**kwargs), ensure_ascii=False, indent=2))
        return 0
    if args.command == "approve":
        cfg = engine.approve_scope(
            allow_inbox=bool(args.allow_inbox),
            enabled_projects=args.project,
            cloud_share_tags=args.cloud_tag,
            enable_local_to_cloud=not args.no_local_to_cloud,
            enable_cloud_to_local=not args.no_cloud_to_local,
            selected_history_local_ids=args.select_local,
            selected_history_cloud_ids=args.select_cloud,
            preview_token=args.preview_token,
            poll_interval_sec=args.interval,
        )
        print(json.dumps({"approved": True, "config": cfg, "status": engine.build_status_summary()}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "revoke":
        print(json.dumps(engine.revoke_scope(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "status":
        print(json.dumps(engine.build_status_summary(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "pause":
        print(json.dumps(engine.pause(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "resume":
        print(json.dumps(engine.resume(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "retry-failed":
        print(json.dumps(engine.sync_once(retry_failed_only=True, publish_summary=args.publish_summary, run_mode="manual"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "once":
        print(json.dumps(engine.sync_once(publish_summary=args.publish_summary, run_mode="manual"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "reviews":
        print(json.dumps({"items": engine.get_review_items(), "status": engine.build_status_summary()}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "resolve":
        out = engine.resolve_review(
            args.review_id,
            choice=args.choice,
            merged_title=args.merged_title,
            merged_content=args.merged_content,
            expected_local_version=args.expected_local_version,
            expected_cloud_updated_at=args.expected_cloud_updated_at,
        )
        out["status"] = engine.build_status_summary()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    if args.command == "run":
        daemon = SyncDaemon(
            engine,
            state_dir=state_dir,
            interval_sec=args.interval,
            publish_summary=args.publish_summary,
        )
        if not daemon.start(run_initial_check=True):
            print("已有另一个同步实例在运行，本次退出以避免重复同步。", file=sys.stderr)
            return 2
        try:
            while daemon.is_running():
                daemon._stop_event.wait(timeout=1.0)
        except KeyboardInterrupt:
            daemon.stop()
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
