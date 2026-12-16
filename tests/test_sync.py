"""Comprehensive isolated acceptance tests for Recall <-> local curated memory bidirectional sync.

Runs strictly against temporary isolated databases, loopback servers, and synthetic data.
Never touches production Recall cloud, production local memory DBs, or Desktop password files.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import local as recall_local
from sync import daemon as sync_daemon
from sync.canonical import content_fingerprint
from sync.credentials import CredentialStore, fingerprint_secret
from sync.daemon import LocalSyncBridge, SyncDaemon
from sync.engine import SyncEngine
from sync.local_memory_adapter import DEFAULT_LOCAL_TOKEN_HEADER, LocalMemoryAdapter
from sync.privacy import validate_status_summary_payload
from sync.recall_adapter import RecallAdapter, SyncAdapterError
from sync.state import SyncStateStore, compute_pair_id


class IsolatedLocalMemoryWorker:
    """Protocol-faithful isolated local memory HTTP worker for deterministic testing.

    Mirrors real append-only local worker behavior:
    - GET  /health
    - POST /remember (writes markdown with frontmatter, APPENDS on existing filename, supports 202/offline/receipt-loss)
    - POST /search/memory (body-indexed search over indexed markdown chunks)
    - POST /get_full (fetch chunk full content by chunk doc_id)
    - Auth via configurable worker token header when token is set.
    """

    def __init__(self, *, token: str = "", token_header: str = DEFAULT_LOCAL_TOKEN_HEADER) -> None:
        self.token = token
        self.token_header = token_header
        self.docs: dict[str, dict[str, Any]] = {}
        self.remember_calls = 0
        self.offline = False
        self.return_202_next = False
        self.drop_receipt_after_write = False
        self.auth_fail = False
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)

    def _index_file(self, path: Path, name: str, description: str, mem_type: str, body: str) -> str:
        stem = path.stem
        chunk_id = f"memory:{stem}:{hashlib.sha256(stem.encode()).hexdigest()[:8]}"
        with self._lock:
            self.docs[chunk_id] = {
                "doc_id": chunk_id,
                "stem": stem,
                "source_path": str(path),
                "title": name or stem,
                "content": body,
                "metadata": {
                    "filename_id": stem,
                    "source_path": str(path),
                    "memory_type": mem_type,
                    "name": name,
                    "description": description,
                },
            }
        return chunk_id

    def _make_handler(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                if parent.auth_fail:
                    self._reply(401, {"error": "worker_auth_failed"})
                    return False
                if parent.token and self.headers.get(parent.token_header) != parent.token:
                    self._reply(401, {"error": "worker_auth_required"})
                    return False
                return True

            def do_GET(self):
                if parent.offline:
                    self.connection.close()
                    return
                if self.path == "/health":
                    self._reply(200, {"healthy": True})
                    return
                self._reply(404, {"error": "not_found"})

            def do_POST(self):
                if parent.offline:
                    self.connection.close()
                    return
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length") or "0")
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

                if self.path == "/remember":
                    with parent._lock:
                        parent.remember_calls += 1
                    target_dir = Path(data["targetDirOverride"])
                    target_dir.mkdir(parents=True, exist_ok=True)
                    mem_type = data["type"]
                    prefix = {"feedback": "feedback", "preference": "feedback", "reference": "reference", "decision": "decision"}.get(
                        mem_type, mem_type
                    )
                    slug = data.get("slug") or "note"
                    name = data.get("name") or slug
                    desc = data.get("description") or name
                    body = data["body"]
                    target = target_dir / f"{prefix}_{slug}.md"
                    existed = target.exists()
                    if existed:
                        # Mirror append-only fallback when filename already exists.
                        old_raw = target.read_text(encoding="utf-8").replace("\r\n", "\n")
                        end = old_raw.find("\n---\n")
                        old_body = old_raw[end + 5 :] if old_raw.startswith("---\n") and end != -1 else old_raw
                        body = f"{old_body.strip()}\n\n{body.strip()}"
                    doc_text = f"---\nname: {name}\ndescription: {desc}\ntype: {mem_type}\n---\n{body}\n"
                    target.write_text(doc_text, encoding="utf-8")
                    parent._index_file(target, name, desc, mem_type, body)
                    if parent.return_202_next:
                        parent.return_202_next = False
                        self._reply(202, {"status": "write_in_flight"})
                        return
                    if parent.drop_receipt_after_write:
                        parent.drop_receipt_after_write = False
                        self.connection.close()
                        return
                    self._reply(200, {
                        "ok": True,
                        "path": str(target),
                        "action": "updated" if existed else "created",
                        "doc_id": f"memory:{target.stem}",
                    })
                    return

                if self.path == "/search/memory":
                    q = str(data.get("query") or "").lower().strip()
                    top_k = int(data.get("top_k") or 10)
                    hits = []
                    with parent._lock:
                        for doc in parent.docs.values():
                            hay = doc["content"].lower()
                            if not q or q in hay or any(tok in hay for tok in q.split() if len(tok) >= 2):
                                hits.append({
                                    "doc_id": doc["doc_id"],
                                    "source_path": doc["source_path"],
                                    "title": doc["title"],
                                    "snippet": doc["content"][:200],
                                    "score": 1.0,
                                    "metadata": doc["metadata"],
                                })
                    self._reply(200, {"results": hits[:top_k]})
                    return

                if self.path == "/get_full":
                    doc_id = str(data.get("doc_id") or "")
                    with parent._lock:
                        doc = parent.docs.get(doc_id)
                    if not doc:
                        self._reply(404, {"error": "not_found"})
                        return
                    self._reply(200, {"content": doc["content"], "metadata": doc["metadata"]})
                    return

                self._reply(404, {"error": "not_found"})

        return Handler


class IsolatedRecallHarness:
    """Starts an isolated local.py Recall server inside a temp directory."""

    def __init__(self, tmp_dir: Path, *, api_key: str | None = None, sync_bridge: Any = None) -> None:
        self.tmp_dir = tmp_dir
        self.key = api_key or secrets.token_hex(24)
        self.db_rel = f"private/test_sync_{secrets.token_hex(4)}.sqlite3"
        self.orig_root = recall_local.ROOT
        self.root = tmp_dir / "recall_srv"
        self.root.mkdir(parents=True, exist_ok=True)
        for rel in (
            "schema.sql",
            "tools.json",
            "pack/openapi.json",
            "web/console.html",
            "web/privacy.html",
            "web/manifest.webmanifest",
            "web/icon.svg",
            "web/icon-192.png",
            "web/icon-512.png",
        ):
            dst = self.root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, dst)
        (self.root / "private").mkdir(exist_ok=True)
        recall_local.ROOT = self.root
        try:
            self.server = recall_local.LocalServer(0, self.db_rel, self.key, sync_bridge=sync_bridge)
        finally:
            recall_local.ROOT = self.orig_root
        self.port = self.server.server_port
        self.origin = f"http://127.0.0.1:{self.port}"
        self.db_path = self.root / self.db_rel
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        with sqlite3.connect(self.db_path) as db:
            db.executescript((self.root / "schema.sql").read_text(encoding="utf-8"))
        self.server.ready = True

    def close(self) -> None:
        if getattr(self.server, "sync_bridge", None) and hasattr(self.server.sync_bridge, "close"):
            self.server.sync_bridge.close()
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3)

    def adapter(self, **kwargs: Any) -> RecallAdapter:
        return RecallAdapter(self.origin, self.key, **kwargs)

    def api_json(self, path: str, method: str = "GET", payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json"}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.origin + path, data=data, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8")
            exc.close()
            return exc.code, json.loads(body) if body else {}


def write_local_md(
    directory: Path,
    filename: str,
    *,
    name: str,
    body: str,
    mem_type: str = "reference",
    key: str = "",
    sync_flag: str = "",
    tags: list[str] | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name}", f"description: {name}", f"type: {mem_type}"]
    if key:
        lines.append(f"key: {key}")
    if sync_flag:
        lines.append(f"sync: {sync_flag}")
    if tags:
        lines.append(f"tags: [{', '.join(tags)}]")
    lines.append("---")
    path = directory / filename
    path.write_text("\n".join(lines) + "\n" + body + "\n", encoding="utf-8")
    return path


class SyncMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="recall_sync_test_"))
        self.state_dir = self.tmp / "state"
        self.inbox_dir = self.tmp / "inbox"
        self.receive_dir = self.tmp / "inbox"
        self.proj_alpha = self.tmp / "proj_alpha"
        self.proj_unshared = self.tmp / "proj_unshared"
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.proj_alpha.mkdir(parents=True, exist_ok=True)
        self.proj_unshared.mkdir(parents=True, exist_ok=True)

        self.local_token = secrets.token_hex(16)
        self.local_worker = IsolatedLocalMemoryWorker(token=self.local_token)
        self.recall_srv = IsolatedRecallHarness(self.tmp)

    def tearDown(self) -> None:
        self.local_worker.close()
        self.recall_srv.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_engine(
        self,
        *,
        recall_adapter: RecallAdapter | None = None,
        local_adapter: LocalMemoryAdapter | None = None,
        cloud_key: str | None = None,
        cloud_origin: str | None = None,
    ) -> SyncEngine:
        origin = cloud_origin or self.recall_srv.origin
        key = cloud_key or self.recall_srv.key
        local_ad = local_adapter or LocalMemoryAdapter(
            worker_base=self.local_worker.base_url,
            worker_token=self.local_token,
            inbox_dir=self.inbox_dir,
            receive_dir=self.receive_dir,
            project_dirs={"alpha": self.proj_alpha, "unshared": self.proj_unshared},
        )
        cloud_ad = recall_adapter or RecallAdapter(origin, key)
        state = SyncStateStore(state_dir=self.state_dir)
        key_fp = fingerprint_secret(key)
        local_root_id = f"{self.local_worker.base_url}::{self.receive_dir.resolve()}"
        pair_id = compute_pair_id(origin, key_fp, local_root_id)
        return SyncEngine(
            pair_id=pair_id,
            state=state,
            local_adapter=local_ad,
            cloud_adapter=cloud_ad,
            cloud_origin=origin,
            cloud_key_fp=key_fp,
            local_root_id=local_root_id,
        )

    def _preview_and_approve(
        self,
        engine: SyncEngine,
        *,
        allow_inbox: bool = True,
        enabled_projects: list[str] | None = None,
        cloud_share_tags: list[str] | None = None,
        enable_local_to_cloud: bool = True,
        enable_cloud_to_local: bool = True,
        select_all_history: bool = False,
        selected_history_local_ids: list[str] | None = None,
        selected_history_cloud_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        projects = enabled_projects if enabled_projects is not None else []
        tags = cloud_share_tags if cloud_share_tags is not None else ["共享同步"]
        prev = engine.preview(
            allow_inbox=allow_inbox,
            enabled_projects=projects,
            cloud_share_tags=tags,
            enable_local_to_cloud=enable_local_to_cloud,
            enable_cloud_to_local=enable_cloud_to_local,
        )
        sel_l = selected_history_local_ids if selected_history_local_ids is not None else (
            [it["local_id"] for it in prev["items"]["local_to_cloud"]] if select_all_history else []
        )
        sel_c = selected_history_cloud_ids if selected_history_cloud_ids is not None else (
            [it["cloud_id"] for it in prev["items"]["cloud_to_local"]] if select_all_history else []
        )
        engine.approve_scope(
            allow_inbox=allow_inbox,
            enabled_projects=projects,
            cloud_share_tags=tags,
            enable_local_to_cloud=enable_local_to_cloud,
            enable_cloud_to_local=enable_cloud_to_local,
            selected_history_local_ids=sel_l,
            selected_history_cloud_ids=sel_c,
            preview_token=prev["preview_token"],
        )
        return prev

    # ── Scenario 1: First connection & history preview (zero writes before approval; exclusions blocked) ──
    def test_01_first_preview_zero_writes_and_exclusions(self) -> None:
        cloud = self.recall_srv.adapter()
        cloud._http("PUT", "/api/profile", {"content": "核心画像绝不同步"})
        cloud.create_memory(business_key="cloud-shared-1", title="云端共享一", content="云端已批准共享内容", tags=["共享同步"])
        cloud.create_memory(business_key="cloud-private-1", title="云端私密笔记", content="未打共享标签的普通记忆", tags=["日常"])
        arch = cloud.create_memory(business_key="cloud-arch-1", title="已归档条目", content="历史归档正文", tags=["共享同步"])
        cloud._http("DELETE", f"/api/memories/{arch['id']}")
        cloud._http("POST", "/api/import", {
            "version": 1,
            "memories": [{
                "id": "chatlog_0123456789abcdef_0001",
                "key": "chatlog-seg-1",
                "title": "聊天记录分片",
                "content": "聊天原文分片不得自动同步",
                "tags": ["共享同步"],
                "pinned": False,
                "created_at": "2026-12-10T01:00:00.000Z",
                "updated_at": "2026-12-10T01:00:00.000Z",
                "deleted_at": None,
            }],
        })

        write_local_md(self.inbox_dir, "reference_local-ok.md", sync_flag="allow", name="本地共享一", key="local-ok-1", body="来自收件箱的可共享事实")
        write_local_md(self.proj_alpha, "reference_handoff-only.md", name="仅跨端交接", key="handoff-only", body="跨端交接摘要但未显式允许同步")
        write_local_md(self.proj_alpha, "reference_proj-allow.md", name="项目显式允许", key="proj-allow", sync_flag="allow", body="项目 alpha 明确允许同步")
        write_local_md(self.proj_unshared, "reference_other.md", name="未开启项目", key="other-proj", sync_flag="allow", body="未勾选项目内容")
        synthetic_secret = "sk" + "-proj-" + ("a1b2c3d4" * 3)
        synthetic_path = "C:" + "\\Users\\demo_user\\Desktop\\sample.txt"
        sens_path = write_local_md(
            self.inbox_dir, "reference_secret.md", sync_flag="allow", name="含敏感样例", key="secret-1",
            body=f"请勿外发：{synthetic_secret} 以及 {synthetic_path}",
        )
        sens_before = sens_path.read_text(encoding="utf-8")

        engine = self._make_engine()
        unapproved = engine.sync_once()
        self.assertTrue(unapproved["unconfigured"])
        self.assertEqual(unapproved["status"]["state"], "unconfigured")
        self.assertEqual(self.local_worker.remember_calls, 0)
        self.assertEqual(cloud.list_all_active().total, 3)

        prev = engine.preview(allow_inbox=True, enabled_projects=["alpha"], cloud_share_tags=["共享同步"])
        self.assertTrue(prev["read_only"])
        self.assertTrue(prev["preview_complete"])
        self.assertTrue(prev["preview_token"])
        self.assertEqual(self.local_worker.remember_calls, 0)
        self.assertEqual(cloud.list_all_active().total, 3)

        self.assertEqual(prev["counts"]["local_to_cloud"]["to_create"], 2)
        self.assertEqual(prev["counts"]["local_to_cloud"]["excluded"], 2)
        self.assertEqual(prev["counts"]["cloud_to_local"]["to_create"], 1)
        self.assertEqual(prev["counts"]["cloud_to_local"]["excluded"], 2)

        # Sensitive file body MUST NOT be mutated into placeholders!
        self.assertEqual(sens_path.read_text(encoding="utf-8"), sens_before)
        ex_reasons = {e["reason_code"] for e in prev["items"]["excluded"]["local_to_cloud"]}
        self.assertIn("missing_explicit_share_opt_in", ex_reasons)
        self.assertIn("sensitive_blocked", ex_reasons)

        chosen_lid = prev["items"]["local_to_cloud"][0]["local_id"]
        engine.approve_scope(
            allow_inbox=True,
            enabled_projects=["alpha"],
            cloud_share_tags=["共享同步"],
            selected_history_local_ids=[chosen_lid],
            selected_history_cloud_ids=[],
            preview_token=prev["preview_token"],
        )
        res = engine.sync_once()
        self.assertEqual(res["metrics"]["created_cloud"], 1)
        self.assertEqual(res["metrics"]["created_local"], 0)

    # ── Scenario 2: Bidirectional new records & headless background daemon (browser closed) ──
    def test_02_bidirectional_create_and_background_daemon_without_browser(self) -> None:
        engine = self._make_engine()
        self._preview_and_approve(engine, allow_inbox=True, enabled_projects=["alpha"], cloud_share_tags=["共享同步"])

        daemon = SyncDaemon(engine, state_dir=self.state_dir, interval_sec=1, enforce_single_instance=True)
        self.assertTrue(daemon.start(run_initial_check=False))
        duplicate_daemon = SyncDaemon(engine, state_dir=self.state_dir, interval_sec=1, enforce_single_instance=True)
        self.assertFalse(duplicate_daemon.start(run_initial_check=False))

        try:
            cloud = self.recall_srv.adapter()
            write_local_md(self.inbox_dir, "reference_from-local.md", sync_flag="allow", name="本地新记忆", key="bi-local-1", body="本地新增并自动同步到云端的内容")
            cloud.create_memory(business_key="bi-cloud-1", title="云端新记忆", content="云端新增并自动同步到本地的内容", tags=["共享同步"])

            deadline = time.time() + 8.0
            while time.time() < deadline:
                st = daemon.get_status()
                if st["state"] == "synced" and st["last_success_at"] and len(engine.state.list_mappings(engine.pair_id)) == 2:
                    break
                time.sleep(0.15)

            st = daemon.get_status()
            self.assertEqual(st["state"], "synced")
            self.assertTrue(st["daemon_running"])
            self.assertIsNotNone(st["last_success_at"])
            cloud_items = cloud.list_all_active().items
            local_on_cloud = [m for m in cloud_items if m["key"] == "bi-local-1"]
            self.assertEqual(len(local_on_cloud), 1)
            self.assertEqual(local_on_cloud[0]["content"], "本地新增并自动同步到云端的内容")
            hits = engine.local.search_memory("云端新增并自动同步到本地")
            self.assertEqual(len(hits), 1)
            full = engine.local.get_full(hits[0]["doc_id"])
            self.assertIsNotNone(full)
            self.assertIn("云端新增并自动同步到本地的内容", full["content"])
        finally:
            daemon.stop()

        # After daemon stops, status MUST immediately leave green 'synced' -> 'stopped'!
        after_stop = engine.build_status_summary()
        self.assertEqual(after_stop["state"], "stopped")
        self.assertFalse(after_stop["daemon_running"])

    # ── Scenario 3: 10 consecutive sync rounds, repeated triggers, and restart -> 0 duplicates / 0 timestamp churn ──
    def test_03_ten_rounds_repeated_triggers_and_restart_idempotence(self) -> None:
        cloud = self.recall_srv.adapter()
        write_local_md(self.inbox_dir, "reference_idem-l.md", sync_flag="allow", name="幂等本地", key="idem-local", body="幂等验证本地正文")
        cloud.create_memory(business_key="idem-cloud", title="幂等云端", content="幂等验证云端正文", tags=["共享同步"])

        engine = self._make_engine()
        self._preview_and_approve(engine, allow_inbox=True, enabled_projects=[], cloud_share_tags=["共享同步"], select_all_history=True)
        first = engine.sync_once()
        self.assertEqual(first["metrics"]["created_cloud"], 1)
        self.assertEqual(first["metrics"]["created_local"], 1)

        snap_timestamps = {m["id"]: m["updated_at"] for m in cloud.list_all_active().items}
        snap_local_files = sorted(p.name for p in self.inbox_dir.glob("*.md"))
        remember_after_first = self.local_worker.remember_calls

        for idx in range(10):
            if idx == 5:
                engine = self._make_engine()
            res = engine.sync_once()
            self.assertEqual(res["metrics"]["created_cloud"], 0, f"round {idx}")
            self.assertEqual(res["metrics"]["updated_cloud"], 0, f"round {idx}")
            self.assertEqual(res["metrics"]["created_local"], 0, f"round {idx}")
            self.assertEqual(res["metrics"]["updated_local"], 0, f"round {idx}")
            # Manual sync_once without background daemon MUST report manual_synced (never false active daemon synced).
            self.assertEqual(res["status"]["state"], "manual_synced")

        self.assertEqual({m["id"]: m["updated_at"] for m in cloud.list_all_active().items}, snap_timestamps)
        self.assertEqual(sorted(p.name for p in self.inbox_dir.glob("*.md")), snap_local_files)
        self.assertEqual(self.local_worker.remember_calls, remember_after_first)

    # ── Scenario 4: >200 records with pinned, identical-second timestamps, and mid-pagination drift ──
    def test_04_over_200_records_pinned_same_second_and_cross_page_mutation(self) -> None:
        cloud = self.recall_srv.adapter()
        batch_rows = []
        same_ts = "2026-12-15T08:30:00.000Z"
        for i in range(235):
            ts = same_ts if i < 120 else f"2026-12-15T09:{(i // 60) % 60:02d}:{i % 60:02d}.000Z"
            batch_rows.append({
                "id": f"bulk-{i:04d}",
                "key": f"bulk-key-{i:04d}",
                "title": f"分页对账条目 #{i:04d}",
                "content": f"用于分页与置顶稳定对账的正文 #{i:04d}",
                "tags": ["共享同步"] if i % 10 == 0 else ["普通"],
                "pinned": i < 45,
                "created_at": ts,
                "updated_at": ts,
                "deleted_at": None,
            })
        cloud._http("POST", "/api/import", {"version": 1, "memories": batch_rows})

        scan = cloud.list_all_active(page_size=100)
        self.assertTrue(scan.complete)
        self.assertEqual(scan.total, 235)
        self.assertEqual({item["id"] for item in scan.items}, {f"bulk-{i:04d}" for i in range(235)})

        real_adapter = self.recall_srv.adapter()
        injected = {"done": False}
        orig_http = real_adapter._http

        def flaky_http(method, path, body=None, *, auth=True):
            res = orig_http(method, path, body, auth=auth)
            if method == "GET" and path.startswith("/api/memories?") and "offset=0" in path and not injected["done"]:
                injected["done"] = True
                orig_http("POST", "/api/memories", {
                    "key": "bulk-mid-insert",
                    "title": "翻页期间新插入",
                    "content": "翻页期间并发新增",
                    "tags": ["共享同步"],
                    "pinned": True,
                    "expected_updated_at": None,
                })
            return res

        real_adapter._http = flaky_http  # type: ignore[method-assign]
        rescan = real_adapter.list_all_active(page_size=100, max_attempts=3)
        self.assertTrue(rescan.complete)
        self.assertEqual(rescan.total, 236)
        self.assertEqual(len(rescan.items), 236)
        self.assertIn("bulk-mid-insert", {item["key"] for item in rescan.items})

        def always_drifting(method, path, body=None, *, auth=True):
            res = orig_http(method, path, body, auth=auth)
            if method == "GET" and path.startswith("/api/memories?") and "offset=0" not in path:
                res = dict(res, total=res["total"] + 1)
            return res

        drift_ad = self.recall_srv.adapter()
        drift_ad._http = always_drifting  # type: ignore[method-assign]
        incomplete = drift_ad.list_all_active(page_size=100, max_attempts=2)
        self.assertFalse(incomplete.complete)
        self.assertIn("总数变化", incomplete.reason)

    # ── Scenario 5: Same-title diff-body, diff-key same-body, dual edit, 409, readback failure, append-only update ──
    def test_05_dedup_conflicts_409_readback_failure_and_append_only_review(self) -> None:
        cloud = self.recall_srv.adapter()
        cloud.create_memory(business_key="k-title-c", title="项目复盘", content="云端复盘正文 A", tags=["共享同步"])
        write_local_md(self.inbox_dir, "reference_title-l.md", sync_flag="allow", name="项目复盘", key="k-title-l", body="本地复盘正文 B")
        cloud.create_memory(business_key="k-body-c", title="条目甲", content="完全一致的正文内容 XYZ", tags=["共享同步"])
        write_local_md(self.inbox_dir, "reference_body-l.md", sync_flag="allow", name="条目乙", key="k-body-l", body="完全一致的正文内容 XYZ")
        cloud.create_memory(business_key="k-exact-1", title="精确映射", content="初始一致内容", tags=["共享同步", "保留原标签"], pinned=True)
        write_local_md(self.inbox_dir, "reference_exact.md", sync_flag="allow", name="精确映射", key="k-exact-1", body="初始一致内容")

        engine = self._make_engine()
        self._preview_and_approve(engine, allow_inbox=True, enabled_projects=[], cloud_share_tags=["共享同步"], select_all_history=True)
        r1 = engine.sync_once()
        self.assertEqual(r1["metrics"]["auto_linked"], 1)
        self.assertEqual(r1["metrics"]["created_cloud"], 0)
        self.assertEqual(r1["metrics"]["created_local"], 0)
        reviews = engine.get_review_items()
        reasons = {r["reason_code"] for r in reviews}
        self.assertIn("same_title_different_content", reasons)
        self.assertIn("different_key_same_content", reasons)

        write_local_md(self.inbox_dir, "reference_exact.md", sync_flag="allow", name="精确映射", key="k-exact-1", body="本地更新后内容 v2")
        r2 = engine.sync_once()
        self.assertEqual(r2["metrics"]["updated_cloud"], 1)
        c_now = cloud.find_by_id_or_key(business_key="k-exact-1")
        self.assertEqual(c_now["content"], "本地更新后内容 v2")
        self.assertTrue(c_now["pinned"])
        self.assertIn("保留原标签", c_now["tags"])

        remember_before = self.local_worker.remember_calls
        cloud.update_memory(
            cloud_id=c_now["id"],
            expected_updated_at=c_now["updated_at"],
            existing_tags=c_now["tags"],
            existing_pinned=c_now["pinned"],
            business_key="k-exact-1",
            title=c_now["title"],
            content="云端更新内容 v3",
        )
        engine.sync_once()
        self.assertEqual(self.local_worker.remember_calls, remember_before)
        append_reviews = [r for r in engine.get_review_items() if r["kind"] == "append_only_update"]
        self.assertEqual(len(append_reviews), 1)
        res_append = engine.resolve_review(append_reviews[0]["review_id"], choice="create_new_local_version")
        self.assertTrue(res_append["ok"])

        m_exact = next(m for m in engine.state.list_mappings(engine.pair_id) if m["business_key"] == "k-exact-1")
        c_v3 = cloud.find_by_id_or_key(cloud_id=m_exact["cloud_id"])
        cloud.update_memory(
            cloud_id=c_v3["id"],
            expected_updated_at=c_v3["updated_at"],
            existing_tags=c_v3["tags"],
            existing_pinned=c_v3["pinned"],
            business_key="k-exact-1",
            title=c_v3["title"],
            content="云端分叉版 v4C",
        )
        local_file = self.inbox_dir / m_exact["local_rel_path"]
        write_local_md(self.inbox_dir, local_file.name, sync_flag="allow", name="精确映射", key="k-exact-1", body="本地分叉版 v4L")
        engine.sync_once()
        both_conflicts = [r for r in engine.get_review_items() if r["reason_code"] == "both_sides_modified"]
        self.assertEqual(len(both_conflicts), 1)
        c_item = both_conflicts[0]
        self.assertEqual(c_item["base"]["content"], "云端更新内容 v3")
        self.assertEqual(c_item["local"]["content"], "本地分叉版 v4L")
        self.assertEqual(c_item["cloud"]["content"], "云端分叉版 v4C")
        self.assertTrue(len(c_item["diff_local_vs_cloud"]) > 0)

        with self.assertRaises(SyncAdapterError) as ctx:
            engine.resolve_review(c_item["review_id"], choice="keep_local", expected_cloud_updated_at="2020-01-01T00:00:00.000Z")
        self.assertEqual(ctx.exception.status, 409)

        # HTTP 409 during write + readback failure MUST NOT forge stale preview as latest!
        ad_409 = self.recall_srv.adapter()
        ad_409.update_memory = lambda **kw: (_ for _ in ()).throw(SyncAdapterError("conflict_409", "冲突", status=409))  # type: ignore[method-assign]
        ad_409.find_by_id_or_key = lambda **kw: (_ for _ in ()).throw(SyncAdapterError("network_offline", "离线"))  # type: ignore[method-assign]
        eng_409 = self._make_engine(recall_adapter=ad_409)
        fake_op = eng_409.state.enqueue_operation(
            eng_409.pair_id,
            direction="local_to_cloud",
            action="update",
            mapping_id=m_exact["mapping_id"],
            business_key="k-exact-1",
            source_id=m_exact["local_id"],
            target_id=m_exact["cloud_id"],
            expected_version=c_v3["updated_at"],
            payload={"local_id": m_exact["local_id"], "title": "精确映射", "content": "本地分叉版 v4L", "existing_tags": [], "existing_pinned": True, "ensure_tags": ["共享同步"]},
            payload_hash=content_fingerprint("本地分叉版 v4L"),
        )
        outcome = eng_409._execute_operation(fake_op)
        self.assertEqual(outcome, "conflict_readback_failed")
        rb_rev = next(r for r in eng_409.get_review_items() if r["reason_code"] == "conflict_readback_failed")
        self.assertIsNone(rb_rev["cloud"])

    # ── Scenario 6: Offline, 429 rate-limit, 401 auth fail, write-receipt-loss, 202 write_in_flight & queue recovery ──
    def test_06_offline_429_401_receipt_loss_and_queue_recovery(self) -> None:
        cloud = self.recall_srv.adapter()
        write_local_md(self.inbox_dir, "reference_net-1.md", sync_flag="allow", name="网络恢复测试", key="net-rec-1", body="写入成功但回执丢失的测试正文")

        flaky_cloud = self.recall_srv.adapter()
        orig_create = flaky_cloud.create_memory
        lost_once = {"flag": False}

        def drop_receipt_create(**kw):
            orig_create(**kw)
            if not lost_once["flag"]:
                lost_once["flag"] = True
                raise SyncAdapterError("timeout", "写入后等待回执超时", ambiguous_write=True)
            return orig_create(**kw)

        flaky_cloud.create_memory = drop_receipt_create  # type: ignore[method-assign]
        engine = self._make_engine(recall_adapter=flaky_cloud)
        self._preview_and_approve(engine, allow_inbox=True, enabled_projects=[], cloud_share_tags=["共享同步"], select_all_history=True)
        engine.sync_once()

        ver_ops = engine.state.list_operations(engine.pair_id, statuses=("verifying",))
        self.assertEqual(len(ver_ops), 1)

        engine_healthy = self._make_engine()
        engine_healthy.sync_once(ignore_backoff=True)
        self.assertEqual(len(engine_healthy.state.list_operations(engine_healthy.pair_id, statuses=("verifying", "failed", "queued"))), 0)
        matches = [m for m in cloud.list_all_active().items if m["key"] == "net-rec-1"]
        self.assertEqual(len(matches), 1)
        self.assertEqual(engine_healthy.build_status_summary()["state"], "manual_synced")

        self.local_worker.return_202_next = True
        cloud.create_memory(business_key="c2l-202", title="本地202测试", content="测试 202 write_in_flight 核查", tags=["共享同步"])
        engine_healthy.sync_once()
        self.assertEqual(len(engine_healthy.state.list_operations(engine_healthy.pair_id, statuses=("verifying",))), 1)
        calls_before = self.local_worker.remember_calls
        engine_healthy.sync_once(ignore_backoff=True)
        self.assertEqual(self.local_worker.remember_calls, calls_before)
        self.assertEqual(engine_healthy.build_status_summary()["state"], "manual_synced")

        rl_cloud = self.recall_srv.adapter()
        rl_cloud._http = lambda *a, **kw: (_ for _ in ()).throw(SyncAdapterError("rate_limited", "限流", status=429, retry_after=120))  # type: ignore[method-assign]
        eng_rl = self._make_engine(recall_adapter=rl_cloud)
        res_rl = eng_rl.sync_once()
        self.assertFalse(res_rl["ok"])
        self.assertIsNotNone(res_rl["status"]["next_retry_at"])
        self.assertEqual(res_rl["status"]["last_success_at"], engine_healthy.build_status_summary()["last_success_at"])

        auth_cloud = self.recall_srv.adapter()
        auth_cloud._http = lambda *a, **kw: (_ for _ in ()).throw(SyncAdapterError("auth_failed", "密钥失效", status=401))  # type: ignore[method-assign]
        eng_auth = self._make_engine(recall_adapter=auth_cloud)
        res_auth = eng_auth.sync_once()
        self.assertEqual(res_auth["status"]["state"], "auth_error")

        self.local_worker.offline = True
        cloud.create_memory(business_key="c2l-offline-1", title="离线排队测试", content="本机离线时排队的内容", tags=["共享同步"])
        res_off = engine_healthy.sync_once()
        self.assertEqual(res_off["status"]["state"], "offline")
        self.assertGreaterEqual(res_off["status"]["failed_count"], 1)
        self.local_worker.offline = False
        res_rec = engine_healthy.sync_once(ignore_backoff=True)
        self.assertEqual(res_rec["status"]["state"], "manual_synced")
        self.assertEqual(len(engine_healthy.local.search_memory("本机离线时排队的内容")), 1)

    # ── Scenario 7: Archive, unshare, account switch isolation, sensitive interception & status privacy ──
    def test_07_archive_unshare_account_isolation_and_privacy(self) -> None:
        cloud = self.recall_srv.adapter()
        c_arch = cloud.create_memory(business_key="arch-keep-1", title="归档保留测试", content="归档后本地必须保留此原文", tags=["共享同步"])
        c_unshare = cloud.create_memory(business_key="unshare-keep-1", title="取消共享测试", content="取消共享后保留双端原文", tags=["共享同步", "保留标签"])

        engine = self._make_engine()
        self._preview_and_approve(engine, allow_inbox=True, enabled_projects=[], cloud_share_tags=["共享同步"], select_all_history=True)
        engine.sync_once()
        self.assertEqual(engine.build_status_summary()["state"], "manual_synced")
        files_before = sorted(p.name for p in self.inbox_dir.glob("*.md"))
        self.assertEqual(len(files_before), 2)

        cloud._http("DELETE", f"/api/memories/{c_arch['id']}")
        cloud.update_memory(
            cloud_id=c_unshare["id"],
            expected_updated_at=c_unshare["updated_at"],
            existing_tags=["保留标签"],
            existing_pinned=False,
            business_key="unshare-keep-1",
            title=c_unshare["title"],
            content=c_unshare["content"],
        )
        engine.sync_once()

        self.assertEqual(sorted(p.name for p in self.inbox_dir.glob("*.md")), files_before)
        arch_check = cloud.find_by_id_or_key(business_key="arch-keep-1")
        self.assertIsNotNone(arch_check["deleted_at"])
        states = {m["business_key"]: m["state"] for m in engine.state.list_mappings(engine.pair_id)}
        self.assertEqual(states["arch-keep-1"], "stopped_archived_cloud")
        self.assertEqual(states["unshare-keep-1"], "stopped_unshared")

        engine.state.enqueue_operation(
            engine.pair_id,
            direction="local_to_cloud",
            action="create",
            mapping_id=None,
            business_key="old-account-only",
            source_id="src-old",
            target_id=None,
            expected_version=None,
            payload={"title": "旧账号待发", "content": "绝不发给新账号", "tags": ["共享同步"]},
            payload_hash=content_fingerprint("绝不发给新账号"),
        )
        new_recall = IsolatedRecallHarness(self.tmp / "account_b")
        try:
            eng_b = self._make_engine(
                recall_adapter=new_recall.adapter(),
                cloud_key=new_recall.key,
                cloud_origin=new_recall.origin,
            )
            self.assertNotEqual(eng_b.pair_id, engine.pair_id)
            self.assertEqual(len(eng_b.state.list_operations(eng_b.pair_id)), 0)
            self.assertEqual(len(eng_b.state.list_mappings(eng_b.pair_id)), 0)
            self._preview_and_approve(eng_b, allow_inbox=False, enabled_projects=[], cloud_share_tags=["共享同步"])
            eng_b.sync_once()
            self.assertEqual(new_recall.adapter().list_all_active().total, 0)
        finally:
            new_recall.close()

        summary = engine.build_status_summary()
        serialized = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn("归档后本地必须保留此原文", serialized)
        self.assertNotIn("归档保留测试", serialized)
        self.assertNotIn(self.recall_srv.key, serialized)
        self.assertNotIn(str(self.tmp), serialized)
        validate_status_summary_payload(summary)

        with self.assertRaises(SyncAdapterError):
            cloud._http("PUT", "/api/sync/status", {**summary, "body": "leaked"})
        with self.assertRaises(SyncAdapterError):
            cloud._http("PUT", "/api/sync/status", {**summary, "scope_summary": "C:" + "\\Users\\alice\\secret"})

    # ── Scenario 8: Daemon exit, stale status, no false green, Windows DPAPI credential roundtrip ──
    def test_08_stale_status_no_false_green_and_dpapi_credentials(self) -> None:
        cloud = self.recall_srv.adapter()
        engine = self._make_engine()
        self._preview_and_approve(engine, allow_inbox=True, enabled_projects=[], cloud_share_tags=["共享同步"])
        daemon = SyncDaemon(engine, state_dir=self.state_dir, interval_sec=60, publish_summary=True)
        self.assertTrue(daemon.start(run_initial_check=True))
        try:
            deadline = time.time() + 5.0
            while time.time() < deadline:
                fresh = cloud._http("GET", "/api/sync/status")
                if fresh.get("available") and fresh.get("state") == "synced":
                    break
                time.sleep(0.1)
            fresh = cloud._http("GET", "/api/sync/status")
            self.assertTrue(fresh["available"])
            self.assertFalse(fresh["stale"])
            self.assertEqual(fresh["state"], "synced")

            expired_ts = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            stale_payload = dict(engine.build_status_summary())
            stale_payload["updated_at"] = expired_ts
            stale_payload["stale_after_sec"] = 120
            stale_payload["mode"] = "summary"
            stale_payload["can_control"] = False
            cloud._http("PUT", "/api/sync/status", stale_payload)
        finally:
            daemon.stop()

        after_stale = cloud._http("GET", "/api/sync/status")
        self.assertTrue(after_stale["stale"])
        self.assertEqual(after_stale["state"], "unknown")
        self.assertEqual(after_stale["reported_state"], "synced")

        if sys.platform == "win32":
            cred = CredentialStore(self.tmp / "cred_test")
            secret_val = "demo-isolated-key-" + secrets.token_hex(12)
            cred.save({"cloud_url": "https://example.invalid", "cloud_api_key": secret_val})
            raw_bytes = cred.path.read_bytes()
            self.assertNotIn(secret_val.encode("utf-8"), raw_bytes)
            loaded = cred.load()
            self.assertEqual(loaded["cloud_api_key"], secret_val)
            self.assertTrue(cred.clear())
            self.assertEqual(cred.load(), {})

    # ── Scenario 9 (Rework #1): Deny/private > inbox, contradiction, prose quote, unselected history default-off ──
    def test_09_deny_and_private_beat_inbox_prose_quote_and_unselected_history(self) -> None:
        cloud = self.recall_srv.adapter()
        write_local_md(self.inbox_dir, "reference_r1_allow.md", name="显式允许", key="r1-allow", sync_flag="allow", body="允许同步的收件箱记录")
        write_local_md(self.inbox_dir, "reference_r1_deny.md", name="显式拒绝", key="r1-deny", sync_flag="deny", body="明确拒绝同步的收件箱记录")
        write_local_md(self.inbox_dir, "reference_r1_private.md", name="私人标记", key="r1-private", sync_flag="private", body="私人标记不得上传")
        write_local_md(self.inbox_dir, "reference_r1_unmarked.md", name="无标记历史", key="r1-unmarked", body="收件箱里的无标记历史记录")
        write_local_md(
            self.inbox_dir,
            "reference_r1_contradict.md",
            name="矛盾规则",
            key="r1-contradict",
            sync_flag="allow",
            tags=["禁止同步"],
            body="同时写了允许与禁止，必须停止同步",
        )
        write_local_md(
            self.proj_alpha,
            "reference_r1_handoff_only.md",
            name="普通交接",
            key="r1-handoff",
            body="跨端交接：日常记录不应自动上传",
        )
        write_local_md(
            self.proj_alpha,
            "reference_r1_prose_quote.md",
            name="正文引用允许同步",
            key="r1-prose",
            body="规范说明：不要仅因正文里出现 [允许同步] 或 sync:allow 就认定用户授权。",
        )

        engine = self._make_engine()
        prev = engine.preview(allow_inbox=True, enabled_projects=["alpha"], cloud_share_tags=["共享同步"])
        self.assertTrue(prev["read_only"])
        self.assertTrue(prev["preview_complete"])
        self.assertTrue(prev.get("preview_token"))
        self.assertEqual(cloud.list_all_active().total, 0)

        l2c_keys = {item["business_key"] for item in prev["items"]["local_to_cloud"]}
        self.assertNotIn("r1-deny", l2c_keys)
        self.assertNotIn("r1-private", l2c_keys)
        self.assertNotIn("r1-contradict", l2c_keys)
        self.assertNotIn("r1-handoff", l2c_keys)
        self.assertNotIn("r1-prose", l2c_keys)
        self.assertNotIn("r1-unmarked", l2c_keys)
        self.assertIn("r1-allow", l2c_keys)

        # Approving WITHOUT selecting historical IDs MUST NOT backfill pre-existing records!
        engine.approve_scope(
            allow_inbox=True,
            enabled_projects=["alpha"],
            cloud_share_tags=["共享同步"],
            preview_token=prev["preview_token"],
        )
        first = engine.sync_once()
        self.assertEqual(first["metrics"]["created_cloud"], 0)
        self.assertEqual(cloud.list_all_active().total, 0)

        # Brand-new allowed record after approval IS synced; brand-new denied/private record is NOT.
        write_local_md(self.inbox_dir, "reference_r1_new_ok.md", name="授权后新增", key="r1-new-ok", sync_flag="allow", body="授权后新写入的共享记忆")
        write_local_md(self.inbox_dir, "reference_r1_new_deny.md", name="授权后拒绝", key="r1-new-deny", sync_flag="deny", body="授权后新写入但明确拒绝")
        write_local_md(self.inbox_dir, "reference_r1_new_priv.md", name="授权后私人", key="r1-new-priv", sync_flag="private", body="授权后新写入但标为私人")
        second = engine.sync_once()
        self.assertEqual(second["metrics"]["created_cloud"], 1)
        keys_on_cloud = {m["key"] for m in cloud.list_all_active().items}
        self.assertEqual(keys_on_cloud, {"r1-new-ok"})

        # Scope mismatch or incomplete preview MUST be rejected by approve_scope!
        with self.assertRaises(ValueError):
            engine.approve_scope(allow_inbox=True, enabled_projects=[], cloud_share_tags=["共享同步"], preview_token=prev["preview_token"])
        missing_dir_ad = LocalMemoryAdapter(
            worker_base=self.local_worker.base_url,
            worker_token=self.local_token,
            inbox_dir=self.tmp / "does_not_exist_inbox",
            receive_dir=self.receive_dir,
        )
        eng_inc = self._make_engine(local_adapter=missing_dir_ad)
        inc_prev = eng_inc.preview(allow_inbox=True, enabled_projects=[], cloud_share_tags=["共享同步"])
        self.assertFalse(inc_prev["preview_complete"])
        with self.assertRaises(ValueError):
            eng_inc.approve_scope(allow_inbox=True, enabled_projects=[], cloud_share_tags=["共享同步"], preview_token=inc_prev["preview_token"])

    # ── Scenario 10 (Rework #2): Revoked / edited / missing queued op NEVER writes stale content on retry ──
    def test_10_revoked_or_mutated_queued_op_never_writes_on_retry(self) -> None:
        cloud = self.recall_srv.adapter()
        src_path = write_local_md(
            self.proj_alpha,
            "reference_r2_revoke.md",
            name="待撤销记录",
            key="r2-revoke",
            sync_flag="allow",
            body="最初允许同步的正文",
        )
        edit_path = write_local_md(
            self.proj_alpha,
            "reference_r2_edit.md",
            name="重试前修改",
            key="r2-edit",
            sync_flag="allow",
            body="旧版缓存正文绝对不能被发送",
        )

        write_attempts = {"post_memories": 0}
        flaky = self.recall_srv.adapter()

        def fail_429(**kw):
            write_attempts["post_memories"] += 1
            raise SyncAdapterError("rate_limited", "限流 429", status=429, retry_after=30)

        flaky.create_memory = fail_429  # type: ignore[method-assign]
        eng1 = self._make_engine(recall_adapter=flaky)
        self._preview_and_approve(eng1, allow_inbox=False, enabled_projects=["alpha"], cloud_share_tags=["共享同步"], select_all_history=True)
        eng1.sync_once()
        self.assertEqual(write_attempts["post_memories"], 2)
        self.assertEqual(cloud.list_all_active().total, 0)

        # 1) Revoke first record (sync: deny)
        write_local_md(self.proj_alpha, src_path.name, name="待撤销记录", key="r2-revoke", sync_flag="deny", body="最初允许同步的正文")
        # 2) Edit second record before retry -> old body MUST NEVER be sent!
        write_local_md(self.proj_alpha, edit_path.name, name="重试前修改", key="r2-edit", sync_flag="allow", body="修改后的新版正文")

        sent_bodies: list[str] = []
        spy_cloud = self.recall_srv.adapter()
        real_create = spy_cloud.create_memory

        def spy_create(**kw):
            sent_bodies.append(str(kw.get("content") or ""))
            return real_create(**kw)

        spy_cloud.create_memory = spy_create  # type: ignore[method-assign]
        eng2 = self._make_engine(recall_adapter=spy_cloud)
        prev2 = eng2.preview()
        self.assertEqual(prev2["counts"]["local_to_cloud"]["to_create"], 1)
        self.assertGreaterEqual(prev2["counts"]["local_to_cloud"]["excluded"], 1)

        # Retry: revoked item performs 0 writes; edited item cancels stale op and sends ONLY new body once!
        eng2.sync_once(retry_failed_only=True, ignore_backoff=True)
        self.assertEqual(sent_bodies, [])
        self.assertEqual(cloud.list_all_active().total, 0)

        eng2.sync_once(ignore_backoff=True)
        self.assertEqual(sent_bodies, ["修改后的新版正文"])
        self.assertNotIn("旧版缓存正文绝对不能被发送", sent_bodies)
        self.assertEqual({m["key"] for m in cloud.list_all_active().items}, {"r2-edit"})

        # 3) Reverse direction (cloud -> local): queue on offline, then mark cloud 禁止同步 -> 0 remember calls on retry!
        c_rev = cloud.create_memory(business_key="r2-c2l-revoke", title="云端待撤销", content="云端最初共享", tags=["共享同步"])
        self.local_worker.offline = True
        eng3 = self._make_engine()
        eng3.sync_once()
        self.local_worker.offline = False
        remember_before = self.local_worker.remember_calls
        cloud.update_memory(
            cloud_id=c_rev["id"],
            expected_updated_at=c_rev["updated_at"],
            existing_tags=["禁止同步"],
            existing_pinned=False,
            business_key="r2-c2l-revoke",
            title=c_rev["title"],
            content=c_rev["content"],
        )
        eng3.sync_once(ignore_backoff=True)
        self.assertEqual(self.local_worker.remember_calls, remember_before)

    # ── Scenario 11 (Rework #4): No false green for one-way, stopped daemon, stale check, or missing dir ──
    def test_11_no_false_green_one_way_stopped_stale_or_missing_dir(self) -> None:
        # 1) One-way scope (cloud_share_tags empty) -> NEVER green 'synced' (even with running daemon!)
        eng = self._make_engine()
        self._preview_and_approve(eng, allow_inbox=True, enabled_projects=[], cloud_share_tags=[])
        res_one_way_manual = eng.sync_once()
        self.assertEqual(res_one_way_manual["status"]["state"], "manual_synced")
        d1 = SyncDaemon(eng, state_dir=self.state_dir, interval_sec=60)
        self.assertTrue(d1.start(run_initial_check=True))
        try:
            deadline = time.time() + 12.0
            last_st = None
            while time.time() < deadline:
                last_st = d1.get_status()
                if last_st["state"] == "synced_one_way":
                    break
                time.sleep(0.1)
            self.assertEqual((last_st or d1.get_status())["state"], "synced_one_way")
        finally:
            d1.stop()

        # 2) Bidirectional approved + manual sync_once without daemon -> 'manual_synced', NOT green 'synced'
        self._preview_and_approve(eng, allow_inbox=True, enabled_projects=["alpha"], cloud_share_tags=["共享同步"])
        res_manual = eng.sync_once()
        self.assertEqual(res_manual["status"]["state"], "manual_synced")

        # 3) Reading status MUST NOT refresh updated_at; aged status degrades to stale/unknown!
        old_iso = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        for d in ("local_to_cloud", "cloud_to_local"):
            eng.state.update_cursor(eng.pair_id, d, last_check_at=old_iso, last_success_at=old_iso, last_complete=True)
        st1 = eng.build_status_summary()
        time.sleep(0.05)
        st2 = eng.build_status_summary()
        self.assertEqual(st1["updated_at"], st2["updated_at"])
        self.assertEqual(st2["state"], "unknown")
        self.assertTrue(st2["stale"])

        # 4) Empty directory scenario (0 mappings): removing approved project dir MUST report source_unreadable!
        shutil.rmtree(self.proj_alpha)
        res_missing = eng.sync_once()
        self.assertEqual(res_missing["status"]["state"], "source_unreadable")
        self.assertFalse(res_missing["status"]["local_to_cloud"]["complete"])

    # ── Scenario 12 (Rework #3): Real CLI + real LocalSyncBridge from blank state (zero mocks) ──
    def test_strict_inbox_flags(self):
        engine = self._make_engine()
        self._preview_and_approve(engine)
        for n, flag in enumerate(('"deny"', "'private'", 'deny # private', '',
                                  'allow\nsync: deny', 'allow\ntags:\n  - private',
                                  'allow\nprivacy: unknown', 'deny\nsync: allow')):
            key = f"blocked-{n}"
            write_local_md(self.inbox_dir, key + ".md", name=key, key=key,
                           body="fixture " + key, sync_flag=flag)
        engine.sync_once()
        self.assertEqual(self.recall_srv.adapter().list_all_active().total, 0)
        self.recall_srv.adapter().create_memory(business_key="deny-cloud", title="deny-cloud",
            content='sync: "deny" # private\nfixture', tags=["共享同步"])
        engine.sync_once()
        self.assertEqual(self.local_worker.remember_calls, 0)

    def test_stale_preview_and_consumption(self):
        engine = self._make_engine()
        def preview():
            return engine.preview(allow_inbox=True)["preview_token"]
        def approve(token):
            engine.approve_scope(allow_inbox=True, preview_token=token)
        old = preview()
        write_local_md(self.inbox_dir, "gap.md", name="gap", key="gap-local",
                       sync_flag="allow", body="late local fixture")
        with self.assertRaises(ValueError):
            approve(old)
        old = preview()
        self.recall_srv.adapter().create_memory(business_key="gap-remote", title="remote",
            content="late cloud fixture", tags=["共享同步"])
        with self.assertRaises(ValueError):
            approve(old)
        new = preview()
        approve(new)
        with self.assertRaises(ValueError):
            approve(new)
        engine.sync_once()
        self.assertEqual(self.local_worker.remember_calls, 0)
        self.assertEqual(self.recall_srv.adapter().list_all_active().total, 1)
        unused = preview()
        engine.revoke_scope()
        with self.assertRaises(ValueError):
            approve(unused)

    def test_directory_rebinding_requires_new_approval(self):
        bridge = LocalSyncBridge(state_dir=self.state_dir, default_cloud_url=self.recall_srv.origin,
                                 default_cloud_key=self.recall_srv.key)
        try:
            bridge.save_config(dict(local_url=self.local_worker.base_url,
                local_token_header=self.local_worker.token_header, inbox_dir=str(self.inbox_dir),
                receive_dir=str(self.receive_dir), project_dirs={"alpha": str(self.proj_alpha)}))
            scope = dict(allow_inbox=True, enabled_projects=["alpha"])
            tok = bridge.preview(scope)["preview_token"]
            bridge.approve(dict(**scope, preview_token=tok))
            write_local_md(self.proj_unshared, "other.md", name="other", key="other",
                           sync_flag="allow", body="not selected")
            bridge.save_config(dict(project_dirs={"alpha": str(self.proj_unshared)}))
            self.assertFalse(bridge.get_config()["approved"])
            bridge.trigger_now()
            self.assertEqual(self.recall_srv.adapter().list_all_active().total, 0)
            bridge.save_config(dict(project_dirs={"alpha": str(self.proj_alpha)}))
            self.assertFalse(bridge.get_config()["approved"])
        finally:
            bridge.close()

    def test_12_real_cli_and_local_console_entrypoint_from_blank_state(self) -> None:
        blank_state = self.tmp / "blank_cli_state"
        base_argv = [
            "--state-dir", str(blank_state),
            "--cloud-url", self.recall_srv.origin,
            "--local-url", self.local_worker.base_url,
            "--local-token-header", self.local_worker.token_header,
            "--inbox-dir", str(self.inbox_dir),
            "--project-dir", f"alpha={self.proj_alpha}",
        ]
        old_key = os.environ.get("RECALL_SYNC_API_KEY")
        old_tok = os.environ.get("RECALL_LOCAL_WORKER_TOKEN")
        os.environ["RECALL_SYNC_API_KEY"] = self.recall_srv.key
        os.environ["RECALL_LOCAL_WORKER_TOKEN"] = self.local_token
        try:
            def run_cli(extra: list[str]) -> tuple[int, dict[str, Any]]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = sync_daemon.main(base_argv + extra)
                return rc, json.loads(buf.getvalue())

            rc, cfg_out = run_cli(["configure"])
            self.assertEqual(rc, 0)
            self.assertFalse(cfg_out["approved"])

            rc, st0 = run_cli(["status"])
            self.assertEqual(rc, 0)
            self.assertEqual(st0["state"], "unconfigured")

            rc, prev_out = run_cli(["preview", "--allow-inbox", "--cloud-tag", "共享同步"])
            self.assertEqual(rc, 0)
            self.assertTrue(prev_out["preview_complete"])
            self.assertTrue(prev_out["preview_token"])

            rc, app_out = run_cli([
                "approve",
                "--preview-token", prev_out["preview_token"],
                "--allow-inbox",
                "--cloud-tag", "共享同步",
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(app_out["approved"])

            rc, once_out = run_cli(["once"])
            self.assertEqual(rc, 0)
            self.assertEqual(once_out["status"]["state"], "manual_synced")

            rc, rev_out = run_cli(["revoke"])
            self.assertEqual(rc, 0)
            self.assertEqual(rev_out["state"], "unconfigured")

            # Now verify REAL LocalSyncBridge mounted on LocalServer from completely blank state!
            ui_state = self.tmp / "blank_ui_state"
            bridge = LocalSyncBridge(
                state_dir=ui_state,
                default_cloud_url=self.recall_srv.origin,
                default_cloud_key=self.recall_srv.key,
            )
            self.recall_srv.server.sync_bridge = bridge
            try:
                code, st_init = self.recall_srv.api_json("/api/sync/status")
                self.assertEqual(code, 200)
                self.assertEqual(st_init["state"], "unconfigured")
                self.assertTrue(st_init["can_control"])

                code, _ = self.recall_srv.api_json("/api/sync/config", "POST", {
                    "local_url": self.local_worker.base_url,
                    "local_token_header": self.local_worker.token_header,
                    "inbox_dir": str(self.inbox_dir),
                    "interval_sec": 1,
                })
                self.assertEqual(code, 200)

                code, ui_prev = self.recall_srv.api_json("/api/sync/preview", "POST", {
                    "allow_inbox": True,
                    "enabled_projects": [],
                    "cloud_share_tags": ["共享同步"],
                    "enable_local_to_cloud": True,
                    "enable_cloud_to_local": True,
                })
                self.assertEqual(code, 200)
                self.assertTrue(ui_prev["preview_token"])

                code, ui_app = self.recall_srv.api_json("/api/sync/approve", "POST", {
                    "preview_token": ui_prev["preview_token"],
                    "allow_inbox": True,
                    "enabled_projects": [],
                    "cloud_share_tags": ["共享同步"],
                    "enable_local_to_cloud": True,
                    "enable_cloud_to_local": True,
                    "selected_history_local_ids": [],
                    "selected_history_cloud_ids": [],
                    "poll_interval_sec": 1,
                })
                self.assertEqual(code, 200)
                self.assertTrue(ui_app["approved"])

                code, _ = self.recall_srv.api_json("/api/sync/daemon/start", "POST", {})
                self.assertEqual(code, 200)

                # Write one new item on each side -> real background daemon syncs both!
                write_local_md(self.inbox_dir, "reference_ui_live.md", sync_flag="allow", name="真实入口本地", key="ui-live-local", body="通过真实控制台授权后同步")
                self.recall_srv.adapter().create_memory(business_key="ui-live-cloud", title="真实入口云端", content="云端通过真实后台同步到本地", tags=["共享同步"])

                deadline = time.time() + 8.0
                synced_ok = False
                while time.time() < deadline:
                    _, cur_st = self.recall_srv.api_json("/api/sync/status")
                    if cur_st.get("state") == "synced" and cur_st.get("daemon_running"):
                        c_keys = {m["key"] for m in self.recall_srv.adapter().list_all_active().items}
                        l_hits = self.local_worker.docs
                        if "ui-live-local" in c_keys and any("云端通过真实后台同步到本地" in d["content"] for d in l_hits.values()):
                            synced_ok = True
                            break
                    time.sleep(0.15)
                self.assertTrue(synced_ok)

                # Stopping daemon immediately degrades from green 'synced' to 'stopped'!
                code, stopped_out = self.recall_srv.api_json("/api/sync/daemon/stop", "POST", {})
                self.assertEqual(code, 200)
                self.assertEqual(stopped_out["status"]["state"], "stopped")
                self.assertFalse(stopped_out["status"]["daemon_running"])
            finally:
                bridge.close()
                self.recall_srv.server.sync_bridge = None
        finally:
            if old_key is None:
                os.environ.pop("RECALL_SYNC_API_KEY", None)
            else:
                os.environ["RECALL_SYNC_API_KEY"] = old_key
            if old_tok is None:
                os.environ.pop("RECALL_LOCAL_WORKER_TOKEN", None)
            else:
                os.environ["RECALL_LOCAL_WORKER_TOKEN"] = old_tok


if __name__ == "__main__":
    unittest.main()
