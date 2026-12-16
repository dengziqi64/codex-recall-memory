"""Run against loopback sockets and temporary, on-disk SQLite files only."""

import io
import json
import os
import secrets
import shutil
import sqlite3
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local


class LocalTests(unittest.TestCase):
    def setUp(self):
        self.project = local.ROOT
        self.root = self.project / (".recall-check-" + secrets.token_hex(10))
        self.root.mkdir()
        self.addCleanup(self.clean_test_folder)
        for name in ("schema.sql", "tools.json", "pack/openapi.json", "web/console.html", "web/privacy.html",
                     "web/manifest.webmanifest", "web/icon.svg", "web/icon-192.png", "web/icon-512.png"):
            if (self.project / name).is_file():
                (self.root / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.project / name, self.root / name)
        override = patch.object(local, "ROOT", self.root)
        override.start()
        self.addCleanup(override.stop)
        self.key = secrets.token_urlsafe(32)
        self.start_server()

    def clean_test_folder(self):
        target = self.root.resolve()
        self.assertEqual(target.parent, self.project)
        self.assertEqual(target, self.root)
        self.assertRegex(target.name, r"^\.recall-check-[a-f0-9]{20}$")
        shutil.rmtree(target)

    def start_server(self, name="test"):
        self.server = local.LocalServer(0, f"private/{name}.sqlite3", self.key)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 4)
        self.addCleanup(self.server.shutdown)

    def request(self, path, data=None, method=None, status=200, auth=True, headers=None, raw=False):
        req = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        outgoing = {"Authorization": "Bearer " + self.key} if auth else {}
        if data is not None:
            outgoing["Content-Type"] = "application/json"
        outgoing.update(headers or {})
        body = None if data is None else data if isinstance(data, bytes) else local.encode(data).encode("utf-8")
        try:
            req.request(method or ("GET" if data is None else "POST"), path, body, outgoing)
            response = req.getresponse()
            content = response.read()
            self.assertEqual(response.status, status, (path, response.status, content[:300]))
            if raw:
                return response.headers, content.decode("utf-8")
            return json.loads(content) if content else None
        finally:
            req.close()

    def save(self, content, **args):
        return self.request("/api/memories", {"content": content, **args})["memory"]

    def test_transcript_filter_targets_only_valid_archived_segments_in_the_group(self):
        prefix = "chatlog_0123456789abcdef"
        stamp = "2026-12-13T06:00:00.000Z"
        route = "/api/memories?archived=1&transcript=" + prefix
        rows = [(prefix + "_9999", "first piece"), (prefix + "_9998", "second piece"),
                (prefix + "_999x", "bad suffix"), (prefix + "_99990", "extra digit"),
                ("chatlog_0123456789abcdee_9999", "unrelated " + prefix)]
        memories = [{"id": ident, "content": body, "updated_at": stamp, "deleted_at": stamp}
                    for ident, body in rows]
        memories.append({"id": prefix + "_9997", "content": "active"})
        self.request("/api/import", {"memories": memories})
        self.request(route, auth=False, status=401)
        self.request("/api/memories?transcript=" + prefix, status=400)
        for bad in ["", prefix + "*", prefix + "_9999", prefix.upper()]:
            self.request("/api/memories?archived=1&transcript=" + bad, status=400)
        self.assertEqual(self.request("/api/memories?archived=1&q=" + prefix)["total"], 1)
        found = self.request(route)
        self.assertEqual(found["total"], 2)
        self.assertEqual([row["content"] for row in found["items"]], ["first piece", "second piece"])
        self.assertEqual(self.request(route + "&limit=1&offset=1")["items"][0]["id"], prefix + "_9998")
        self.assertEqual(self.request(route + "&q=second")["total"], 1)

    def test_read_only_lookup_of_exact_active_and_archived_identities(self):
        path = "/api/lookup"
        self.request(path, {"keys": ["k:old"]}, auth=False, status=401)
        self.request(path, status=404)
        first = self.save("before", key="Ｏｌｄ", title="keep", tags=["tag"], pinned=True)
        other = self.save("Ｆｏｏ\n\tBar")
        archived = self.request("/api/memories/" + other["id"], method="DELETE")["memory"]
        self.save("unrelated")
        long = self.save("\ufdfa" * 12000)
        before = self.request("/api/export")
        result = self.request(path, {"keys": ["k:old", "c:foo bar", "k:old", "c:missing"]})
        self.assertCountEqual(result["items"], [first, archived])
        self.assertEqual(self.request(path, {"keys": [local.identity(long)[1]]}), {"items": [long]})
        self.assertEqual(self.request(path, {"keys": ["c:missing"]}), {"items": []})
        for keys in [None, {}, [], [None], ["x:test"], ["c:"], ["k:" + "x" * 129], ["c:\x00"], ["k:old"] * 101]:
            self.request(path, {"keys": keys}, status=400)
        self.request(path, {"keys": ["k:old"], "extra": 1}, status=400)
        self.request(path, {"keys": ["c:" + "x" * 524288]}, status=413)
        after = self.request("/api/export")
        after.pop("exported_at")
        before.pop("exported_at")
        self.assertEqual(after, before)

    def test_handoff_snapshot_and_attachment_inventory_are_read_only(self):
        self.request("/api/handoff", auth=False, status=401)
        self.request("/api/export?include_attachments=1", auth=False, status=401)
        self.assertEqual(self.request("/api/handoff")["total"], 0)
        stamp = "2026-12-13T09:00:00.000Z"
        raw = "---\nname: recall-account-handoff\ndescription: Sample\n---\n\n# Notes\n  - " + "例" * 2048
        rows = [{"id": f"entry-{i}", "key": f"key-{i}", "content": raw if not i else f"Body {i}",
                 "pinned": not i, "updated_at": stamp, "deleted_at": None if i < 105 else stamp} for i in range(107)]
        self.request("/api/import", {"profile": {"content": "sample", "updated_at": stamp}, "memories": rows})
        before = self.request("/api/export")
        self.assertNotIn("attachment_links", before)
        handoff = self.request("/api/handoff?archived=1&limit=1&q=none&offset=1000")
        self.assertEqual(handoff["profile"], before["profile"])
        self.assertEqual(handoff["total"], 105)
        self.assertEqual(len({row["id"] for row in handoff["items"]}), 105)
        self.assertEqual(handoff["items"][0]["content"], raw)
        self.assertFalse(any(item.get("deleted_at") for item in handoff["items"]))
        snapshot = self.request("/api/export?include_attachments=1")
        self.assertEqual(snapshot.pop("attachment_links"), [])
        snapshot.pop("exported_at")
        before.pop("exported_at")
        self.assertEqual(snapshot, before)

    def assert_database_released(self, path):
        self.assertFalse(any(path.parent.glob(path.name + "-*")))
        with closing(sqlite3.connect(path, timeout=0)) as db, db:
            db.execute("BEGIN EXCLUSIVE")
        # Windows refuses this rename if a connection still holds the database file.
        probe = path.with_suffix(".probe")
        self.assertFalse(probe.exists())
        path.rename(probe)
        probe.rename(path)

    def test_public_assets(self):
        self.assertTrue(self.request("/health", auth=False)["configured"])
        spec = self.request("/openapi.json", auth=False)
        self.assertEqual(spec["openapi"], "3.1.0")
        self.assertEqual(spec["servers"][0]["url"], self.url)
        for path in ("/", "/privacy"):
            head, body = self.request(path, auth=False, raw=True)
            self.assertIn("text/html", head["Content-Type"])
            self.assertIn("</html>", body.lower())
            self.assertNotIn(self.key, body)
            self.assertEqual(head["Permissions-Policy"], "camera=(), microphone=(), geolocation=(), payment=()")
            self.assertIsNone(head.get("Strict-Transport-Security"))
            csp = head["Content-Security-Policy"]
            nonce = csp.split("'nonce-")[1].split("'")[0]
            self.assertIn(f'<style nonce="{nonce}">', body)
            self.assertNotIn("unsafe-inline", csp)
            if path == "/":
                self.assertIn(f'<script nonce="{nonce}">', body)
                self.assertIn("manifest-src 'self'", csp)
                self.assertIn("img-src 'self' data:", csp)
        manifest_head, manifest_body = self.request("/manifest.webmanifest", auth=False, raw=True)
        self.assertIn("application/manifest+json", manifest_head["Content-Type"])
        self.assertEqual(json.loads(manifest_body)["display"], "standalone")
        svg_head, svg_body = self.request("/icon.svg", auth=False, raw=True)
        self.assertIn("image/svg+xml", svg_head["Content-Type"])
        self.assertIn("<svg", svg_body)
        for icon_path in ("/icon-192.png", "/icon-512.png"):
            req = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
            try:
                req.request("GET", icon_path)
                resp = req.getresponse()
                raw_png = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Content-Type"), "image/png")
                self.assertEqual(raw_png[:4], b"\x89PNG")
                self.assertEqual(raw_png, (self.project / "web" / icon_path[1:]).read_bytes())
            finally:
                req.close()
        for path in ("/private/test.sqlite3", "/../local.py"):
            self.request(path, status=404)

    def test_auth_cors_and_lazy_schema(self):
        self.request("/api/export", auth=False, status=401)
        self.request("/api/profile", auth=False, headers={"X-API-Key": "wrong"}, status=401)
        self.request("/mcp", {}, auth=False, status=401)
        self.request("/api/export", headers={"Host": "example.invalid"}, status=403)
        self.request("/api/export", headers={"Origin": "https://example.invalid"}, status=403)
        head, _ = self.request("/api/profile", auth=False, headers={"Origin": "null"},
                               method="OPTIONS", status=204, raw=True)
        self.assertEqual(head["Access-Control-Allow-Origin"], "null")
        head, _ = self.request("/health", auth=False, headers={"Origin": "file://"}, raw=True)
        self.assertEqual(head["Access-Control-Allow-Origin"], "file://")
        self.request("/api/profile", auth=False, headers={"Origin": "file://"}, status=401)
        self.request("/api/profile", headers={"Origin": "file://remote"}, status=403)
        for key in ("", "short", "x" * 513, "abc " * 10, None):
            self.server.key = key
            self.assertFalse(self.request("/health", auth=False)["configured"])
            self.request("/api/profile", status=503)
        self.assertFalse(self.server.database.exists())
        self.server.key = self.key
        profile = self.request("/api/profile", auth=False, headers={"X-API-Key": self.key})
        self.assertIsNone(profile["profile"]["updated_at"])
        self.assertTrue(self.server.database.is_file())

    def test_bootstrap_search_and_pagination(self):
        seed = json.loads((self.project / "pack/seed.json").read_text("utf-8"))
        self.assertEqual(self.request("/api/import", seed)["imported"], len(seed["memories"]))
        for word in ("学", "学习", "英语", "复盘", "计算机", "计算机基础", "PYtHon", "ＰＹＴＨＯＮ", "zzz，英语"):
            self.assertGreater(self.request("/api/memories?" + urlencode({"q": word}))["total"], 0, word)
        for literal in ("%", "_", "q' UNION SELECT", '"'):
            found = self.request("/api/memories?" + urlencode({"q": literal}))
            self.assertLess(found["total"], len(seed["memories"]))
        data = self.request("/api/bootstrap?" + urlencode({"topic": "想聊聊英语学习如何复盘"}))
        self.assertTrue(data["profile"]["content"])
        self.assertTrue(data["related"] and data["recent"] and data["pinned"])
        self.assertEqual(self.request("/api/bootstrap")["related"], [])
        self.assertEqual(self.request("/api/memories?limit=1&offset=1")["items"][0], data["pinned"][1])
        self.assertEqual(self.request("/api/import", seed)["imported"], 0)

    def test_bounded_bootstrap(self):
        content = "长" * 12000
        self.save(content, pinned=True)
        result = self.request("/api/bootstrap?" + urlencode({"topic": "长"}))
        for group in ("pinned", "recent", "related"):
            self.assertIn("节选", result[group][0]["content"])
        self.assertEqual(self.request("/api/memories")["items"][0]["content"], content)

    def test_upsert_archive_restore_history(self):
        a = self.save("甲", title="标题", key="Abc", pinned=True, tags=["学习", "学习", ""])
        b = self.save("乙", key="ａｂＣ")
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(b["tags"], ["学习"])
        self.assertTrue(b["pinned"])
        self.assertEqual(b["title"], "标题")
        self.assertEqual(self.save("Hi\t  World")["id"], self.save("HI world")["id"])
        self.request("/api/memories", {"id": a["id"], "content": "hi world", "key": ""}, status=409)
        path = "/api/memories/" + a["id"]
        archived = self.request(path, method="DELETE")["memory"]
        self.assertTrue(archived["deleted_at"])
        self.assertEqual(self.request("/api/memories?archived=true")["items"], [archived])
        self.assertEqual(self.request("/api/memories?archived=0")["total"], 1)
        restored = self.save("丙", id=a["id"])
        self.assertEqual(restored["key"], "abc")
        self.assertIsNone(restored["deleted_at"])
        self.assertEqual(self.request(path + "/revisions")["items"], [archived, b, a])
        # Profile revisions & optimistic locking
        self.assertEqual(self.request("/api/profile/revisions")["items"], [])
        p1 = self.request("/api/profile", {"content": "画像一"}, method="PUT")["profile"]
        self.request("/api/profile", {"content": "冲突", "expected_updated_at": "2020-01-01T00:00:00.000Z"}, method="PUT", status=409)
        p2 = self.request("/api/profile", {"content": "画像二", "expected_updated_at": p1["updated_at"]}, method="PUT")["profile"]
        self.request("/api/profile", {"content": "画像三", "expected_updated_at": p2["updated_at"]}, method="PUT")
        p_revs = self.request("/api/profile/revisions")["items"]
        self.assertEqual([r["content"] for r in p_revs], ["画像二", "画像一"])

    def test_import_rollback_and_restart(self):
        self.request("/api/profile", {"content": "原画像"}, method="PUT")
        item = self.save("第一版", key="my-key")
        self.save("第二版", id=item["id"])
        self.request("/api/memories/" + item["id"], method="DELETE")
        backup = self.request("/api/export")
        self.request("/api/import", {"memories": [{"content": "回滚"}, {"content": "   "}]}, status=400)
        self.request("/api/import", {"memories": [{"id": "other", "key": "my-key", "content": "冲突"}]}, status=409)
        self.request("/api/import", {"profile": {"content": "不覆盖"}})
        self.server.shutdown()
        self.server.server_close()
        self.start_server()
        self.assertEqual(self.request("/api/export")["memories"], backup["memories"])
        self.assertEqual(self.request("/api/profile")["profile"]["content"], "原画像")
        self.start_server("restored")
        self.assertEqual(self.request("/api/import", backup)["imported"], 1)
        self.assertEqual(self.request("/api/import", backup)["skipped"], 1)
        result = self.request("/api/export")
        for field in ("profile", "memories", "revisions"):
            self.assertEqual(result[field], backup[field])

    def test_parallel_upserts(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda index: self.save(str(index), key="stable-id")["id"], range(12)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self.request("/api/export")["revisions"]), 11)

    def test_capture_identity_archive_and_stale_delete(self):
        item = self.save("初次", key="\ufeffＰlan\ufeff", expected_updated_at=None)
        self.assertEqual(item["key"], "plan")
        self.assertEqual(self.save("Alpha\ufeffbeta")["id"], self.save(" ALPHA   Beta  ")["id"])
        self.request("/api/memories", {"key": "PLAN", "content": "误当新增", "expected_updated_at": None}, status=409)
        updated = self.save("第二版", key="pLan", expected_updated_at=item["updated_at"])
        path = "/api/memories/" + item["id"]
        self.request(path + "?" + urlencode({"expected_updated_at": item["updated_at"]}), method="DELETE", status=409)
        rpc = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
            "name": "deleteMemory", "arguments": {"id": item["id"], "expected_updated_at": item["updated_at"]}}}
        self.assertTrue(self.request("/mcp", rpc)["result"]["isError"])
        self.assertEqual(self.request("/api/memories?archived=1")["total"], 0)
        query = urlencode({"expected_updated_at": updated["updated_at"]})
        archived = self.request(path + "?" + query, method="DELETE")["memory"]
        self.request("/api/memories", {"content": "不应恢复", "key": "plan", "expected_updated_at": None}, status=409)
        self.assertEqual(self.request("/api/memories?archived=1")["items"], [archived])
        restored = self.save("确认恢复", key="ＰＬＡＮ", expected_updated_at=archived["updated_at"])
        self.assertIsNone(restored["deleted_at"])
        self.assertEqual(restored["id"], item["id"])
        self.assertEqual(self.request(path + "/revisions")["items"], [archived, updated, item])
        rpc["params"]["arguments"]["expected_updated_at"] = restored["updated_at"]
        self.assertTrue(self.request("/mcp", rpc)["result"]["structuredContent"]["memory"]["deleted_at"])

    def test_same_version_conflicts_roll_back_all_tables(self):
        profile = self.request("/api/profile", {"content": "画像甲"}, method="PUT")["profile"]
        first = self.save("第一版", key="with-history", tags=["标签"])
        second = self.save("第二版", id=first["id"])
        before = self.request("/api/export")
        partial = {"id": second["id"], "updated_at": second["updated_at"], "content": second["content"]}
        self.assertEqual(self.request("/api/import", {"memories": [partial]})["skipped"], 1)
        for conflict in [
            {"profile": {**profile, "content": "同时修改"}},
            {"memories": [{**second, "content": "同时修改"}]},
            {"memories": [{**first, "title": "改写旧版"}]},
            {"memories": [], "revisions": [{**first, "content": "改写历史"}]},
            {"memories": [], "revisions": [{**second, "tags": ["修订"]}]},
            {"memories": [{**first, "id": "fresh", "key": "fresh"}],
             "revisions": [{**first, "id": "fresh", "key": "fresh", "content": "另一份历史"}]},
        ]:
            data = {"profile": {"content": "应回滚", "updated_at": "2099-01-01T00:00:00.000Z"},
                    "profile_revisions": [profile], **conflict}
            data["memories"] = [{"content": "不应写入"}, *data.get("memories", [])]
            self.request("/api/import", data, status=409)
            current = self.request("/api/export")
            for field in ("profile", "profile_revisions", "memories", "revisions"):
                self.assertEqual(current[field], before[field])

    def test_profile_trigger_after_importing_a_matching_snapshot(self):
        profile = self.request("/api/profile", {"content": "已有快照"}, method="PUT")["profile"]
        self.request("/api/import", {"profile_revisions": [profile]})
        self.request("/api/profile", {"content": "新画像"}, method="PUT")
        self.assertEqual(self.request("/api/profile/revisions")["items"], [profile])
        before = self.request("/api/export")
        self.request("/api/import", {"profile_revisions": [{"content": "", "updated_at": profile["updated_at"]}]},
                     status=400)
        self.request("/api/import", before)
        self.assertEqual(self.request("/api/profile/revisions")["items"], [profile])

    def test_maximum_timestamp_cannot_lock_current_records(self):
        maximum = "9999-12-31T23:59:59.999Z"
        bad = {"content": "超出范围", "updated_at": maximum}
        self.request("/api/import", {"memories": [bad]}, status=400)
        self.request("/api/import", {"profile": bad}, status=400)
        one = self.save("修复旧库")
        two = self.save("归档旧记录")
        with closing(sqlite3.connect(self.server.database)) as db, db:
            db.execute("UPDATE memories SET created_at=?,updated_at=?", (maximum, maximum))
            db.execute("UPDATE profile SET content='旧画像',updated_at=?", (maximum,))
        profile = self.request("/api/profile", {"content": "修复画像"}, method="PUT")["profile"]
        fixed = self.save("已修复", id=one["id"])
        archived = self.request("/api/memories/" + two["id"], method="DELETE")["memory"]
        self.assertLess(profile["updated_at"], maximum)
        for item in (fixed, archived):
            self.assertLess(item["updated_at"], maximum)
            self.assertLessEqual(item["created_at"], item["updated_at"])
        self.request("/api/import", self.request("/api/export"))

    def test_validation(self):
        self.request("/api/memories", b"{", status=400)
        self.request("/api/memories", b"{}", headers={"Content-Type": "text/plain"}, status=415)
        self.request("/api/memories", {"content": "x" * 164000}, status=413)
        profile = self.request("/api/profile", {"content": "研" * 24000}, method="PUT")
        self.assertEqual(len(profile["profile"]["content"]), 24000)
        self.request("/api/memories?limit=999", status=400)
        for invalid in ({"content": ""}, {"content": "ok", "tags": [42]}, {"content": "ok", "pinned": 1},
                        {"content": "ok", "key": "k" * 129}, {"content": "ok", "tags": ["x"] * 17}):
            self.request("/api/memories", invalid, status=400)
        self.request("/api/import", {"memories": [{"content": "x", "updated_at": "yesterday"}]}, status=400)
        self.assertEqual(self.request("/api/memories")["total"], 0)
        existing = self.save("日期类型检查")
        for invalid_stamp in (None, 0, [], {}, True):
            self.request("/api/import", {"memories": [{**existing, "updated_at": invalid_stamp}]}, status=400)
        self.assertEqual(self.request("/api/memories")["items"], [existing])

    def test_mcp(self):
        def call(method, **params):
            return self.request("/mcp", {"jsonrpc": "2.0", "id": 8, "method": method, "params": params})

        def tool(name, **args):
            result = call("tools/call", name=name, arguments=args)["result"]
            self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
            return result["structuredContent"]

        self.request("/mcp", status=405)
        self.assertEqual(self.request("/mcp", b"{", status=400)["error"]["code"], -32700)
        self.assertEqual(call("initialize", protocolVersion="2025-06-18")["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(call("initialize")["result"]["serverInfo"]["version"], self.request("/openapi.json")["info"]["version"])
        self.assertEqual(call("tools/call", name="searchMemories", arguments={"archived": "true"})["error"]["code"], -32602)
        self.request("/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, status=202)
        self.assertEqual(call("ping")["result"], {})
        self.assertEqual(len(call("tools/list")["result"]["tools"]), 6)
        self.assertEqual(call("unknown")["error"]["code"], -32601)
        self.assertEqual(call("tools/call", name="unknown")["error"]["code"], -32602)
        self.assertEqual(call("tools/call", name="bootstrap", arguments={"debug": True})["error"]["code"], -32602)
        self.assertTrue(call("tools/call", name="saveMemory", arguments={})["result"]["isError"])
        self.assertEqual(tool("updateProfile", content="档案"), tool("getProfile"))
        item = tool("saveMemory", content="英语学习")["memory"]
        self.assertEqual(tool("bootstrap", topic="英语学习")["related"], [item])
        self.assertEqual(tool("searchMemories", q="英")["items"], [item])
        self.assertTrue(tool("deleteMemory", id=item["id"])["memory"]["deleted_at"])

    def test_sync_guardrails(self):
        for url in ("http://remote.invalid", "https://my.site/api", "https://a@host", "file:///secret",
                    "https://localhost:88888", "https://127.0.0.1/?a=b", "https://bad\\path", "https://host.invalid:0",
                    "https://host.", "https://.invalid", "https://host..invalid", "https://-host.invalid", "https://host",
                    "https://127.1", "https://0x7f000001", "https://127.000.0.1", "https://host.12", "http://127.0.0.2"):
            with self.assertRaises(ValueError):
                local.origin_of(url)
        self.assertEqual(local.origin_of("HTTPS://Recall.EXAMPLE:443/"), "https://recall.example")
        self.assertEqual(local.origin_of("http://LOCALHOST:8787/"), "http://localhost:8787")
        with self.assertRaises(ValueError):
            local.private_path("leak.sqlite3")
        with self.assertRaises(ValueError):
            local.private_path("private/../../leak.sqlite3")
        with self.assertRaises(ValueError):
            local.private_path("private/test.sqlite3:stream")
        self.assertIsNone(local.RejectRedirects().redirect_request(None, None, 302, "", {}, "https://other.invalid"))

    def test_sync_refuses_redirect_and_echoed_password(self):
        visited = []

        def redirect(handler):
            visited.append(handler.path)
            handler.send_response(302)
            handler.send_header("Location", self.url + "/next")
            handler.end_headers()

        with patch.object(local.Handler, "dispatch", redirect):
            with self.assertRaises(HTTPError) as failed:
                local.sync(self.url, self.key)
            self.assertEqual(failed.exception.code, 302)
            self.assertTrue(failed.exception.closed)
        self.assertEqual(visited, ["/api/export"])
        with patch.dict(os.environ), patch.object(local.getpass, "getpass", side_effect=local.getpass.GetPassWarning):
            os.environ.pop("MEMORY_API_KEY", None)
            with self.assertRaisesRegex(ValueError, "隐藏输入"):
                local.read_key()

    def test_sync_up_readonly_validation_and_legacy_database(self):
        client = self.root / "private/legacy.sqlite3"
        with self.assertRaises(ValueError):
            local.local_snapshot(client)
        self.assertFalse(client.exists())
        local.merge_snapshot(client, {"memories": [{"content": "旧库存档"}]})
        with closing(sqlite3.connect(client)) as db, db:
            db.execute("DROP TRIGGER remember_previous_profile")
            db.execute("DROP TABLE profile_revisions")
        original = client.read_bytes()
        snapshot = local.local_snapshot(client)
        self.assertEqual(snapshot["profile_revisions"], [])
        self.assertEqual(client.read_bytes(), original)
        self.assert_database_released(client)
        with closing(sqlite3.connect(client)) as db, db:
            db.execute("UPDATE profile SET updated_at='invalid'")
        with patch("builtins.input") as confirm, patch.object(local, "sync") as send:
            with self.assertRaises(local.ApiError):
                local.main(["sync-up", "--url", self.url, "--db", str(client)])
            confirm.assert_not_called()
            send.assert_not_called()
        self.assert_database_released(client)

    def test_sync_fails_before_merge_on_backup_error(self):
        self.save("云端记录")
        client = self.root / "private/client.sqlite3"
        local.merge_snapshot(client, {"memories": [{"content": "本地原文"}]})
        original = client.read_bytes()
        backups = self.root / "private/backups"
        backups.mkdir()
        existing = backups / "recall-original.json"
        existing.write_text("preserve", encoding="utf8")
        with patch.dict(os.environ, {"MEMORY_API_KEY": self.key}), redirect_stdout(io.StringIO()):
            with patch.object(local.os, "fsync", side_effect=[None, OSError("disk full")]):
                with self.assertRaises(OSError):
                    local.main(["sync-down", "--url", self.url, "--db", str(client)])
        self.assertEqual(client.read_bytes(), original)
        self.assertEqual(list(backups.iterdir()), [existing])
        self.assertEqual(existing.read_text("utf8"), "preserve")
        self.assert_database_released(client)

    def test_sync_conflicts_preserve_backup_and_release_both_databases(self):
        client = self.root / "private/client.sqlite3"
        original = self.save("远端版本", key="same")
        self.request("/api/profile", {"content": "远端画像"}, method="PUT")
        local.merge_snapshot(client, {"memories": [{**original, "id": "other-id", "content": "本地版本"}]})
        before = local.local_snapshot(client)
        stdout = io.StringIO()
        with patch.dict(os.environ, {"MEMORY_API_KEY": self.key}), redirect_stdout(stdout):
            with patch("builtins.input", return_value="YES"):
                with self.assertRaises(local.ApiError) as failed:
                    local.main(["sync-up", "--url", self.url, "--db", str(client)])
            self.assertEqual(failed.exception.status, 409)
            with self.assertRaises(local.ApiError) as failed:
                local.main(["sync-down", "--url", self.url, "--db", str(client)])
            self.assertEqual(failed.exception.status, 409)
        self.assertNotIn(self.key, stdout.getvalue())
        backup = next((self.root / "private/backups").glob("*.json"))
        self.assertEqual(json.loads(backup.read_text("utf8"))["memories"], [original])
        self.assertIn("远端版本", backup.with_suffix(".md").read_text("utf8"))
        after = local.local_snapshot(client)
        for field in ("profile", "profile_revisions", "memories", "revisions"):
            self.assertEqual(before[field], after[field])
        self.assert_database_released(client)
        self.assert_database_released(self.server.database)

    def test_merge_rollback_cleans_only_new_files(self):
        client = self.root / "private/client.sqlite3"
        bad = {"profile": {"content": "先写入"}, "memories": [{"content": "不能保留"}, {"content": ""}]}
        with self.assertRaises(local.ApiError):
            local.merge_snapshot(client, bad)
        self.assertFalse(client.exists())
        self.assertFalse(list(client.parent.glob(client.name + "-*")))
        client.touch()
        with self.assertRaises(local.ApiError):
            local.merge_snapshot(client, bad)
        self.assertEqual(client.read_bytes(), b"")
        with closing(sqlite3.connect(client)) as db, db:
            db.execute("CREATE TABLE unrelated(value TEXT)")
        original = client.read_bytes()
        with self.assertRaises(ValueError):
            local.merge_snapshot(client, bad)
        self.assertEqual(client.read_bytes(), original)
        self.assert_database_released(client)

    def test_serve_rejects_unrelated_database(self):
        path = self.server.database
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE unrelated(value TEXT)")
        original = path.read_bytes()
        self.request("/api/profile", status=500)
        self.assertEqual(path.read_bytes(), original)
        self.assert_database_released(path)

    def test_sync_rejects_incomplete_or_inconsistent_snapshots(self):
        item = self.save("完整记忆")
        self.request("/api/memories/" + item["id"], method="DELETE")
        snapshot = self.request("/api/export")
        legacy = {key: value for key, value in snapshot.items() if key != "profile_revisions"}
        local.check_snapshot(legacy)
        for field in ("title", "pinned", "tags", "content", "id", "key", "updated_at", "created_at", "deleted_at"):
            with self.assertRaises(local.ApiError):
                local.check_snapshot({**snapshot, "memories": [{k: v for k, v in item.items() if k != field}]})
        for changed in [
            {"memories": [{k: v for k, v in item.items() if k != "deleted_at"}]},
            {"memories": [item, item]},
            {"memories": []},
            {"profile": {"content": "缺少时间戳"}},
            {"profile": {"content": "无效时间", "updated_at": "yesterday"}},
            {"profile_revisions": [None]},
            {"exported_at": 123},
        ]:
            with self.assertRaises((ValueError, local.ApiError)):
                local.check_snapshot({**snapshot, **changed})

    def test_cli_ephemeral_key(self):
        captured = []
        with patch.object(local.LocalServer, "serve_forever", lambda server: captured.append(server.key)):
            for supplied in (None, self.key):
                stdout = io.StringIO()
                with patch.dict(os.environ), redirect_stdout(stdout):
                    if supplied is None:
                        os.environ.pop("MEMORY_API_KEY", None)
                    else:
                        os.environ["MEMORY_API_KEY"] = supplied
                    local.main(["serve", "--port", "0"])
                self.assertTrue(local.configured(captured[-1]))
                self.assertEqual(captured[-1] in stdout.getvalue(), supplied is None)
        self.assertNotEqual(*captured)

    def test_sanitize_push_pull(self):
        source = self.root / "sample.md"
        source.write_text(
            "简体中文，结论先行，Android 手机浏览器。这里是虚构敏感信息。Fake.Name@example.invalid\n"
            + self.key + "\nhttps://secret.invalid/abc\n", encoding="utf-8")
        args = ["--source", str(source)]
        stdout = io.StringIO()
        with patch.dict(os.environ, {"MEMORY_API_KEY": self.key}), redirect_stdout(stdout):
            local.main(["sanitize", *args])
            local.main(["sanitize", *args])
            with patch("builtins.input", return_value="NO"):
                local.main(["push", "--url", self.url, *args])
            self.assertEqual(self.request("/api/memories")["total"], 0)
            with patch("builtins.input", return_value="YES"):
                local.main(["push", "--url", self.url, *args])
            local.main(["pull", "--url", self.url])
        self.assertEqual(self.request("/api/memories")["total"], 2)
        folder = self.root / "private"
        self.assertEqual(len(list(folder.glob("sanitized*.json"))), 2)
        backup = next((folder / "backups").glob("*.json"))
        self.assertEqual(json.loads(backup.read_text("utf-8"))["memories"], self.request("/api/export")["memories"])
        self.assertIn("手机浏览器", backup.with_suffix(".md").read_text("utf-8"))
        output = stdout.getvalue() + "".join(p.read_text("utf-8") for p in folder.rglob("*") if p.suffix in (".json", ".md"))
        for forbidden in ("虚构敏感信息", "example.invalid", self.key, "secret.invalid"):
            self.assertNotIn(forbidden, output)
        source.write_text("No transferable facts", encoding="utf-8")
        with self.assertRaises(ValueError):
            local.sanitize(source)

    def test_sync_up_and_sync_down(self):
        # Populate local client database, sync-up to remote server, then sync-down to another local DB.
        local_db = self.root / "private/client.sqlite3"
        local.merge_snapshot(local_db, {
            "version": 1,
            "profile": {"content": "本地画像一", "updated_at": "2026-12-01T00:00:00.000Z"},
            "profile_revisions": [{"content": "本地旧画像", "updated_at": "2026-11-30T00:00:00.000Z"}],
            "memories": [{"key": "sync-demo", "title": "同步样例", "content": "本地写入的记忆", "tags": ["同步"], "pinned": True}],
        })
        stdout = io.StringIO()
        with patch.dict(os.environ, {"MEMORY_API_KEY": self.key}), redirect_stdout(stdout):
            with patch("builtins.input", return_value="NO"):
                local.main(["sync-up", "--url", self.url, "--db", "private/client.sqlite3"])
            self.assertEqual(self.request("/api/memories")["total"], 0)
            with patch("builtins.input", return_value="YES"):
                local.main(["sync-up", "--url", self.url, "--db", "private/client.sqlite3"])
        self.assertEqual(self.request("/api/memories")["total"], 1)
        self.assertEqual(self.request("/api/profile")["profile"]["content"], "本地画像一")
        self.assertEqual(len(self.request("/api/profile/revisions")["items"]), 1)
        # Add another memory on remote, then sync-down to a fresh local DB.
        self.save("云端新增记忆", key="cloud-note", tags=["云端"])
        with patch.dict(os.environ, {"MEMORY_API_KEY": self.key}), redirect_stdout(stdout):
            local.main(["sync-down", "--url", self.url, "--db", "private/synced.sqlite3"])
        snap = local.local_snapshot(self.root / "private/synced.sqlite3")
        self.assertEqual(snap["profile"]["content"], "本地画像一")
        self.assertEqual({m["key"] for m in snap["memories"]}, {"sync-demo", "cloud-note"})
        self.assertEqual(len(snap["profile_revisions"]), 1)
        self.assertGreaterEqual(len(list((self.root / "private/backups").glob("recall-*.json"))), 1)
        self.assert_database_released(local_db)
        self.assert_database_released(self.root / "private/synced.sqlite3")


    def test_rank_phrase_words_title_and_pages(self):
        rows = [("整句", "算法 101 数据结构"), ("算法笔记", "101 与数据结构"),
                ("正文", "数据结构 算法 以及101"), ("算法", "只有101")]
        for i, (title, content) in enumerate(rows):
            self.save(content, title=title, pinned=i >= 2)
        for q in ("算法 101 数据结构", "算法，101、数据结构"):
            found = []
            for offset in (0, 2):
                page = self.request("/api/memories?" + urlencode(dict(q=q, offset=offset, limit=2)))
                self.assertEqual(page["total"], 4)
                found.extend(item["title"] for item in page["items"])
            expected = ["整句", "算法笔记", "正文", "算法"] if " " in q else ["算法笔记", "正文", "整句", "算法"]
            self.assertEqual(found, expected)
        for q in ("据", "数据", "数据结构"):
            self.assertEqual(self.request("/api/memories?" + urlencode(dict(q=q)))["total"], 3)

    def test_filename_search_legacy_and_hidden_original(self):
        item = self.save("普通内容")
        with closing(sqlite3.connect(self.server.database)) as db, db:
            store = local.Store(db)
            for name in ("文档.pdf", ".recall-original-private"):
                db.execute("INSERT INTO archive_attachments VALUES(?,?,?,?,?,?,?)",
                           (item["id"], "0" * 64, 0, name, name, 1, 1))
            self.assertEqual(store.search({"q": "文档"})["total"], 1)
            self.assertEqual(store.search({"q": "文档"}, match_topic=True)["total"], 0)
            self.assertEqual(store.search({"q": "private"})["total"], 0)
            db.execute("DROP TABLE archive_attachments")
            self.assertEqual(store.search({"q": "普通"})["total"], 1)

    def test_proxy_policy_and_redirect_guard(self):
        remote = "https://sync.invalid"
        for proxy in ("", "https://localhost:7897", "http://x@localhost:80", "http://127.0.0.2:80",
                      "http://localhost:80/", "http://localhost:80?x", "http://localhost:80#x",
                      "http://localhost:0", "http://localhost:65536", "http://remote.invalid:7897"):
            with self.subTest(proxy=proxy), patch.object(local, "build_opener") as opener:
                with self.assertRaises(ValueError):
                    local.sync(remote, self.key, {}, proxy=proxy)
                opener.assert_not_called()
        for proxy in (None, "http://localhost:7897", "http://127.0.0.1:65535"):
            for address in (remote, self.url, "https://localhost:444"):
                with patch.object(local, "build_opener") as opener:
                    response = opener.return_value.open.return_value.__enter__.return_value
                    response.read.return_value = b'{"imported":0,"skipped":0}'
                    local.sync(address, self.key, {}, proxy=proxy)
                    handler, redirects = opener.call_args.args
                    self.assertEqual(handler.proxies, {"https": proxy} if proxy and address == remote else {})
                    self.assertIsInstance(redirects, local.RejectRedirects)

    def test_cli_proxy_checked_before_source_or_credentials(self):
        with patch.object(local, "read_key") as key, patch.object(local, "sanitize") as sanitize:
            for action in ("push", "pull", "sync-up", "sync-down"):
                with self.assertRaisesRegex(ValueError, "127.0.0.1"):
                    local.main([action, "--url", self.url, "--proxy", "http://outside.invalid:80"])
            key.assert_not_called()
            sanitize.assert_not_called()

    def test_slim_facts_are_constants(self):
        source = self.root / "sample.md"
        source.write_text("英语 复盘 自测 暗色玻璃 原有布局 示意图 上下文 80% 压缩 "
                          + self.key, encoding="utf-8")
        result = local.sanitize(source)
        self.assertEqual({m["key"] for m in result["memories"]},
                         {"study-goal", "ui-style", "context-compact"})
        self.assertNotIn(self.key, local.encode(result))
        source.write_text("英语 复盘 自测 仅测试单项匹配", encoding="utf-8")
        self.assertEqual([m["key"] for m in local.sanitize(source)["memories"]], ["study-goal"])

    def test_pinned_server_pagination_and_mcp_contract(self):
        rows = [
            {
                "id": f"pin-{i:04d}",
                "title": "置顶关键词标题" if i == 0 else f"样例 {i}",
                "content": "置顶专属内容" if i == 0 else f"常规正文 {i}",
                "tags": ["置顶组" if i < 37 else "普通组"],
                "pinned": i < 37,
                "updated_at": f"2026-12-10T08:{i // 60:02d}:{i % 60:02d}.000Z",
            }
            for i in range(1001)
        ]
        rows.append({
            "id": "pin-arch",
            "title": "归档置顶",
            "content": "已归档的置顶记录",
            "pinned": True,
            "updated_at": "2026-12-10T09:00:00.000Z",
            "deleted_at": "2026-12-10T09:00:00.000Z",
        })
        self.request("/api/import", {"memories": rows})
        self.request("/api/memories?pinned=invalid", status=400)
        page1 = self.request("/api/memories?pinned=1&limit=30&offset=0")
        page2 = self.request("/api/memories?pinned=1&limit=30&offset=30")
        self.assertEqual(page1["total"], 37)
        self.assertEqual(len(page1["items"]), 30)
        self.assertEqual(page2["total"], 37)
        self.assertEqual(len(page2["items"]), 7)
        self.assertTrue(all(item["pinned"] and item["deleted_at"] is None for item in page1["items"] + page2["items"]))
        self.assertEqual(self.request("/api/memories?pinned=1&" + urlencode({"q": "置顶专属内容"}))["total"], 1)
        self.assertEqual(self.request("/api/memories?pinned=0")["total"], 1001)
        self.assertEqual(self.request("/api/memories?pinned=1&archived=1")["total"], 1)
        mcp_err = self.request("/mcp", {
            "jsonrpc": "2.0", "id": 99, "method": "tools/call",
            "params": {"name": "searchMemories", "arguments": {"pinned": True}},
        })
        self.assertEqual(mcp_err["error"]["code"], -32602)

    def test_console_list_includes_regular_attachments_hides_originals_and_keeps_mcp_contract(self):
        active_item = self.save("普通内容")
        archived_item = self.save("归档普通内容")
        self.request("/api/memories/" + archived_item["id"], method="DELETE")
        with closing(sqlite3.connect(self.server.database)) as db, db:
            for item_id in (active_item["id"], archived_item["id"]):
                for name in ("文档.pdf", ".recall-original-private"):
                    db.execute(
                        "INSERT INTO archive_attachments VALUES(?,?,?,?,?,?,?)",
                        (item_id, "0" * 64, 0, name, name, 1, 1),
                    )
        active_res = self.request("/api/memories?" + urlencode({"q": "文档"}))
        self.assertEqual(active_res["total"], 1)
        self.assertEqual(active_res["items"][0]["id"], active_item["id"])
        self.assertEqual(
            [a["name"] for a in active_res["items"][0].get("attachments", [])],
            ["文档.pdf"],
        )
        self.assertEqual(self.request("/api/memories?" + urlencode({"q": "private"}))["total"], 0)

        arch_res = self.request("/api/memories?" + urlencode({"archived": "1", "q": "文档"}))
        self.assertEqual(arch_res["total"], 1)
        self.assertEqual(arch_res["items"][0]["id"], archived_item["id"])
        self.assertEqual(
            [a["name"] for a in arch_res["items"][0].get("attachments", [])],
            ["文档.pdf"],
        )
        self.assertEqual(self.request("/api/memories?" + urlencode({"archived": "1", "q": "private"}))["total"], 0)

        mcp_res = self.request("/mcp", {
            "jsonrpc": "2.0", "id": 100, "method": "tools/call",
            "params": {"name": "searchMemories", "arguments": {"q": "文档"}},
        })
        structured = mcp_res["result"]["structuredContent"]
        self.assertEqual(structured["total"], 1)
        self.assertNotIn("attachments", structured["items"][0])

        with closing(sqlite3.connect(self.server.database)) as db, db:
            db.execute("DROP TABLE archive_attachments")
        legacy_res = self.request("/api/memories?" + urlencode({"q": "普通"}))
        self.assertEqual(legacy_res["total"], 1)
        self.assertNotIn("attachments", legacy_res["items"][0])

    def test_local_attachments_marked_index_only_without_media_route(self):
        active_item = self.save("本机索引活跃正文")
        archived_item = self.save("本机索引归档正文")
        self.request("/api/memories/" + archived_item["id"], method="DELETE")
        with closing(sqlite3.connect(self.server.database)) as db, db:
            for item_id in (active_item["id"], archived_item["id"]):
                for name in ("文档.pdf", ".recall-original-private"):
                    db.execute(
                        "INSERT INTO archive_attachments VALUES(?,?,?,?,?,?,?)",
                        (item_id, "0" * 64, 0, name, name, 1, 1),
                    )
        for params in ({"q": "文档"}, {"archived": "1", "q": "文档"}):
            res = self.request("/api/memories?" + urlencode(params))
            self.assertEqual(res["total"], 1)
            files = res["items"][0].get("attachments", [])
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0]["name"], "文档.pdf")
            self.assertIs(files[0].get("downloadable"), False)
        self.request("/api/media/0/" + ("0" * 64) + "/0", status=404)

    def test_transcript_counts_group_filter_and_exclude_pinned_contract(self):
        prefix = "chatlog_abcdef0123456789"
        stamp = "2026-12-16T02:00:00.000Z"
        rows = [
            {"id": prefix + "_9999", "content": "首片开头", "updated_at": stamp, "deleted_at": stamp},
            {"id": prefix + "_9998", "content": "末片结论", "updated_at": stamp, "deleted_at": None},
            {"id": "pin-a", "content": "置顶甲", "pinned": True, "updated_at": "2026-12-16T01:00:00.000Z"},
            {"id": "norm-a", "content": "普通甲", "pinned": False, "updated_at": "2026-12-16T01:00:00.000Z"},
            {"id": "norm-b", "content": "普通乙", "pinned": False, "updated_at": "2026-12-16T01:00:00.000Z"},
        ]
        self.request("/api/import", {"memories": rows})
        tr = self.request("/api/memories?archived=1&transcript=" + prefix)
        self.assertEqual(tr["total"], 1)
        self.assertEqual(tr["transcript_counts"], {"active": 1, "archived": 1})
        grp = self.request("/api/memories?archived=0&group=" + prefix)
        self.assertEqual([item["id"] for item in grp["items"]], [prefix + "_9998"])
        self.request("/api/memories?group=bad", status=400)
        self.request("/api/memories?archived=1&transcript=" + prefix + "&group=" + prefix, status=400)
        self.request("/api/memories?pinned=1&exclude_pinned=1", status=400)
        unpinned = self.request("/api/memories?exclude_pinned=1&limit=10")
        self.assertEqual(unpinned["total"], 3)
        self.assertTrue(all(not item["pinned"] for item in unpinned["items"]))
        self.assertEqual([item["id"] for item in unpinned["items"]], [prefix + "_9998", "norm-b", "norm-a"])
        for extra_arg in ({"group": prefix}, {"exclude_pinned": True}):
            err = self.request("/mcp", {
                "jsonrpc": "2.0", "id": 101, "method": "tools/call",
                "params": {"name": "searchMemories", "arguments": extra_arg},
            })
            self.assertEqual(err["error"]["code"], -32602)

    def test_local_export_marks_index_only_attachments_downloadable_false(self):
        item = self.save("本机备份附件正文")
        with closing(sqlite3.connect(self.server.database)) as db, db:
            for name in ("文档.pdf", ".recall-original-v1.rco"):
                db.execute(
                    "INSERT INTO archive_attachments VALUES(?,?,?,?,?,?,?)",
                    (item["id"], "a" * 64, 0, name, name, 1, 16),
                )
        snap = self.request("/api/export?include_attachments=1")
        self.assertEqual(len(snap["attachment_links"]), 2)
        self.assertTrue(all(link.get("downloadable") is False for link in snap["attachment_links"]))

    def test_large_json_exceeds_8mib_and_split_volumes_roundtrip_into_empty_db(self):
        body = "中" * 9990 + "🌱🚀"
        self.request("/api/profile", {"content": "旧版画像"}, method="PUT")
        self.request("/api/profile", {"content": "新版画像 🌱"}, method="PUT")
        rows = []
        for i in range(300):
            ts = f"2026-12-01T00:{i // 60:02d}:{i % 60:02d}.000Z"
            rows.append({
                "id": f"vol-{i:04d}",
                "key": f"vol-k-{i:04d}",
                "title": f"大文本 {i}",
                "content": f"{body}-{i}",
                "tags": ["分卷"],
                "pinned": i < 2,
                "created_at": ts,
                "updated_at": ts,
                "deleted_at": ts if i == 299 else None,
            })
        for i in range(0, len(rows), 80):
            self.request("/api/import", {"memories": rows[i:i + 80]})
        self.request("/api/memories", {"id": "vol-0000", "content": body + "-0-rev2"})
        full = self.request("/api/export")
        raw_bytes = local.encode(full).encode("utf-8")
        self.assertGreater(len(raw_bytes), 8 * 1024 * 1024)
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)) as conn:
            conn.putrequest("POST", "/api/import")
            conn.putheader("Authorization", "Bearer " + self.key)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(raw_bytes)))
            conn.endheaders()
            resp = conn.getresponse()
            self.assertEqual(resp.status, 413)
            resp.read()
        with self.assertRaisesRegex(ValueError, "8 MiB"):
            local.sync(self.url, self.key, full)
        # Split by memory id with revisions into <= 7 MiB volumes and import into fresh isolated DB
        by_owner = {}
        for rev in full["revisions"]:
            by_owner.setdefault(rev["id"], []).append(rev)
        volumes = []
        batch = {"version": 1, "exported_at": full["exported_at"], "profile": full["profile"],
                 "profile_revisions": list(full["profile_revisions"]), "memories": [], "revisions": []}
        for mem in full["memories"]:
            revs = by_owner.get(mem["id"], [])
            probe = {**batch, "memories": [*batch["memories"], mem], "revisions": [*batch["revisions"], *revs]}
            if batch["memories"] and len(local.encode(probe).encode("utf-8")) > 7 * 1024 * 1024:
                volumes.append(batch)
                batch = {"version": 1, "exported_at": full["exported_at"], "profile": full["profile"],
                         "profile_revisions": [], "memories": [], "revisions": []}
            batch["memories"].append(mem)
            batch["revisions"].extend(revs)
        volumes.append(batch)
        self.assertGreaterEqual(len(volumes), 2)
        for vol in volumes:
            self.assertLessEqual(len(local.encode(vol).encode("utf-8")), 8 * 1024 * 1024)
        dest_db = "private/dest_roundtrip.sqlite3"
        for vol in volumes:
            local.merge_snapshot(dest_db, vol)
        # Re-importing volume 1 must be idempotent with 0 duplicates
        dup = local.merge_snapshot(dest_db, volumes[0])
        self.assertEqual(dup["imported"], 0)
        restored = local.local_snapshot(dest_db)
        for key in ("profile", "profile_revisions", "memories", "revisions"):
            self.assertEqual(restored[key], full[key])

    def test_sort_tags_and_oauth_grants_contract(self):
        self.request("/api/import", {
            "version": 1,
            "memories": [
                {"id": "t-old", "key": "t-old", "title": "最早", "content": "旧内容", "tags": ["常用", "学习"],
                 "pinned": False, "created_at": "2026-10-01T00:00:00.000Z", "updated_at": "2026-12-05T00:00:00.000Z"},
                {"id": "t-new", "key": "t-new", "title": "最新", "content": "新内容", "tags": ["常用"],
                 "pinned": False, "created_at": "2026-12-01T00:00:00.000Z", "updated_at": "2026-12-02T00:00:00.000Z"},
                {"id": "t-pin", "key": "t-pin", "title": "置顶", "content": "置顶内容", "tags": ["置顶"],
                 "pinned": True, "created_at": "2026-09-01T00:00:00.000Z", "updated_at": "2026-09-01T00:00:00.000Z"},
                {"id": "t-arc", "key": "t-arc", "title": "归档", "content": "归档内容", "tags": ["历史归档"],
                 "pinned": False, "created_at": "2026-08-01T00:00:00.000Z", "updated_at": "2026-08-02T00:00:00.000Z",
                 "deleted_at": "2026-08-02T00:00:00.000Z"},
            ],
        })
        self.assertEqual([m["id"] for m in self.request("/api/memories")["items"]], ["t-pin", "t-old", "t-new"])
        self.assertEqual([m["id"] for m in self.request("/api/memories?sort=created_desc")["items"]], ["t-pin", "t-new", "t-old"])
        self.assertEqual([m["id"] for m in self.request("/api/memories?sort=created_asc")["items"]], ["t-pin", "t-old", "t-new"])
        self.request("/api/memories?sort=invalid", status=400)
        rpc = self.request("/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "searchMemories", "arguments": {"sort": "created_asc"}}
        })
        self.assertEqual(rpc["error"]["code"], -32602)

        tags = self.request("/api/tags?archived=0")
        self.assertEqual(tags["items"][0], {"tag": "常用", "count": 2})
        self.assertFalse(any(row["tag"] == "历史归档" for row in tags["items"]))
        arch_tags = self.request("/api/tags?archived=1")
        self.assertEqual(arch_tags["items"], [{"tag": "历史归档", "count": 1}])

        grants = self.request("/api/oauth/grants")
        self.assertEqual(grants["enabled"], False)
        self.assertEqual(grants["total"], 0)
        revoked = self.request("/api/oauth/grants", method="DELETE")
        self.assertEqual(revoked["revoked"], 0)

    def test_privacy_page_supports_light_color_scheme(self):
        _, text = self.request("/privacy", auth=False, raw=True)
        self.assertIn("prefers-color-scheme:light", text)
        self.assertNotIn("<script", text.lower())

    def test_sync_status_summary_validation_and_stale_degradation(self):
        self.request("/api/sync/status", auth=False, status=401)
        init = self.request("/api/sync/status")
        self.assertFalse(init["available"])
        self.assertEqual(init["state"], "unknown")

        now_iso = local.now()
        payload = {
            "schema_version": 1,
            "state": "synced",
            "mode": "summary",
            "paused": False,
            "pair_label": "本机测试对",
            "scope_summary": "仅同步指定入口",
            "updated_at": now_iso,
            "stale_after_sec": 300,
            "last_check_at": now_iso,
            "last_success_at": now_iso,
            "pending_count": 0,
            "conflict_count": 0,
            "failed_count": 0,
            "local_to_cloud": {"scope_label": "收件箱", "complete": True, "pending_count": 0},
            "cloud_to_local": {"scope_label": "共享标签", "complete": True, "pending_count": 0},
        }
        saved = self.request("/api/sync/status", payload, method="PUT")
        self.assertTrue(saved["available"])
        self.assertFalse(saved["stale"])
        self.assertEqual(saved["state"], "synced")

        # Reject private path or unknown fields
        self.request("/api/sync/status", {**payload, "title": "forbidden"}, method="PUT", status=400)
        self.request("/api/sync/status", {**payload, "scope_summary": "C:" + "\\Users\\demo\\x"}, method="PUT", status=400)

        # Unmounted sync_bridge returns 501 on control routes
        self.request("/api/sync/trigger", {"mode": "now"}, method="POST", status=501)
        self.request("/api/sync/pause", {}, method="POST", status=501)

    def test_sync_bridge_endpoints_control_and_review(self):
        calls = {"trigger": 0, "paused": False}

        class FakeBridge:
            def get_status(self):
                now_iso = local.now()
                return {
                    "schema_version": 1,
                    "state": "paused" if calls["paused"] else "synced",
                    "paused": calls["paused"],
                    "pair_label": "桥接测试",
                    "scope_summary": "仅同步指定入口",
                    "updated_at": now_iso,
                    "stale_after_sec": 600,
                    "last_check_at": now_iso,
                    "last_success_at": now_iso,
                    "pending_count": 0,
                    "conflict_count": 0,
                    "failed_count": 0,
                    "local_to_cloud": {"scope_label": "收件箱", "complete": True},
                    "cloud_to_local": {"scope_label": "共享同步", "complete": True},
                }

            def trigger_now(self, *, retry_failed_only=False):
                calls["trigger"] += 1
                return {"ok": True, "retry_only": retry_failed_only, "status": self.get_status()}

            def pause(self):
                calls["paused"] = True
                return self.get_status()

            def resume(self):
                calls["paused"] = False
                return self.get_status()

            def preview(self):
                return {"read_only": True, "counts": {}}

            def review_list(self):
                return {"items": [], "status": self.get_status()}

            def resolve_review(self, data):
                return {"ok": True, "choice": data.get("choice"), "status": self.get_status()}

        self.server.sync_bridge = FakeBridge()
        try:
            st = self.request("/api/sync/status")
            self.assertTrue(st["can_control"])
            self.assertEqual(st["mode"], "local_control")
            self.assertEqual(st["state"], "synced")

            paused = self.request("/api/sync/pause", {}, method="POST")
            self.assertEqual(paused["state"], "paused")
            resumed = self.request("/api/sync/resume", {}, method="POST")
            self.assertEqual(resumed["state"], "synced")
            trig = self.request("/api/sync/trigger", {"mode": "now"}, method="POST")
            self.assertTrue(trig["ok"])
            self.assertEqual(calls["trigger"], 1)
            rev = self.request("/api/sync/review")
            self.assertEqual(rev["items"], [])
        finally:
            self.server.sync_bridge = None

    def test_real_local_sync_bridge_default_unconfigured_and_stale_preserved(self):
        state_dir = self.root / "real_sync_state"
        bridge = local.create_local_sync_bridge(
            default_cloud_url=f"http://127.0.0.1:{self.server.server_port}",
            default_cloud_key=self.key,
            sync_state_dir=str(state_dir),
        )
        self.server.sync_bridge = bridge
        try:
            st = self.request("/api/sync/status")
            self.assertTrue(st["available"])
            self.assertTrue(st["can_control"])
            self.assertEqual(st["mode"], "local_control")
            self.assertEqual(st["state"], "unconfigured")
            self.assertFalse(st["daemon_running"])

            cfg = self.request("/api/sync/config")
            self.assertFalse(cfg["configured"])
            self.assertFalse(cfg["approved"])
        finally:
            bridge.close()
            self.server.sync_bridge = None

        # Verify wrap_local_status preserves stale=True and degrades expired synced status to unknown
        class StaleBridge:
            def get_status(self):
                return {
                    "schema_version": 1,
                    "state": "synced",
                    "stale": False,
                    "daemon_running": True,
                    "updated_at": "2020-01-01T00:00:00.000Z",
                    "stale_after_sec": 120,
                    "local_to_cloud": {"enabled": True, "complete": True},
                    "cloud_to_local": {"enabled": True, "complete": True},
                }

        self.server.sync_bridge = StaleBridge()
        try:
            st_stale = self.request("/api/sync/status")
            self.assertTrue(st_stale["stale"])
            self.assertEqual(st_stale["state"], "unknown")
        finally:
            self.server.sync_bridge = None


if __name__ == "__main__":
    unittest.main()
