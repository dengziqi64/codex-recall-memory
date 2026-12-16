"""Isolated Chrome regression suite for Recall console.

Runs exclusively against a temporary loopback server with synthetic data.
Never touches production data, remote networks, or the system clipboard.
"""

import argparse
import json
import os
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import local


def find_chrome(explicit=None):
    candidates = [explicit, os.environ.get("RECALL_CHROME"), shutil.which("chrome"), shutil.which("chromium")]
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates.extend([
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe") if local_app else None,
        ])
    for item in candidates:
        if item and Path(item).is_file():
            return str(Path(item))
    raise SystemExit("Chrome executable not found; pass --chrome or set RECALL_CHROME.")


def synthetic_dataset():
    long_lines = "\n".join(
        [f"第 {i:02d} 行：这是一段用于测试长文摘要与定位的示例说明文本。" for i in range(1, 31)]
        + ["第 31 行：这里是关键命中片段「深层定位锚点-Alpha42」用于验证上下文截取。"]
        + [f"第 {i:02d} 行：后续补充内容用于确认截断与展开定位表现。" for i in range(32, 37)]
    )
    skill_md = (
        "---\nname: recall-account-handoff\ndescription: Synthetic handoff skill\n---\n\n"
        "# Synthetic Handoff\n用于隔离测试的换号技能原文。\n"
    )
    tag_pool = ["阅读", "旅行", "项目", "学习", "笔记", "效率", "工具", "书单", "清单", "复盘"]
    memories = []
    for i in range(1001):
        sec = i % 60
        mins = (i // 60) % 60
        hrs = 8 + (i // 3600)
        ts = f"2026-12-10T{hrs:02d}:{mins:02d}:{sec:02d}.{i % 1000:03d}Z"
        pinned = i < 37
        if i == 0:
            memories.append({
                "id": "mem-0000",
                "key": "recall-account-handoff-v1",
                "title": "跨账号换号工作流与恢复清单说明（示例长标题验证换行与对齐）",
                "content": skill_md,
                "tags": ["工作流", "换号指南", "阅读笔记", "旅行计划", "项目管理", "一个特别长的示例标签名称用于测试省略与全名查看", "示例七"],
                "pinned": True,
                "created_at": ts,
                "updated_at": ts,
                "deleted_at": None,
            })
        elif i == 1:
            memories.append({
                "id": "mem-0001",
                "key": "long-body-hit",
                "title": "长文第 31 行命中样例",
                "content": long_lines,
                "tags": ["阅读", "长文测试", "项目"],
                "pinned": True,
                "created_at": ts,
                "updated_at": ts,
                "deleted_at": None,
            })
        elif i == 2:
            memories.append({
                "id": "mem-0002",
                "key": "handoff-mutate-target",
                "title": "一致性对比样例",
                "content": "版本 A 原始内容，用于验证预览后再改动是否被静默带走。",
                "tags": ["项目", "测试"],
                "pinned": True,
                "created_at": ts,
                "updated_at": ts,
                "deleted_at": None,
            })
        elif i == 3:
            memories.append({
                "id": "mem-0003",
                "key": "tag-only-hit",
                "title": "普通卡片标题",
                "content": "正文不含该特定关键词，仅由标签命中。",
                "tags": ["独有标签标记-Beta99", "阅读"],
                "pinned": True,
                "created_at": ts,
                "updated_at": ts,
                "deleted_at": None,
            })
        elif i == 4:
            memories.append({
                "id": "mem-0004",
                "key": "narrow-wrap-hit",
                "title": "窄屏折行长文样例",
                "content": "林" * 80 + "白塔" + "一" * 90,
                "tags": ["阅读", "长文测试"],
                "pinned": True,
                "created_at": ts,
                "updated_at": ts,
                "deleted_at": None,
            })
        elif i == 5:
            memories.append({
                "id": "mem-0005",
                "key": "attachment-hit-active",
                "title": "活跃附件检索样例",
                "content": "普通内容",
                "tags": [],
                "pinned": True,
                "created_at": ts,
                "updated_at": ts,
                "deleted_at": None,
            })
        else:
            t1 = tag_pool[i % len(tag_pool)]
            t2 = tag_pool[(i + 3) % len(tag_pool)]
            memories.append({
                "id": f"mem-{i:04d}",
                "key": f"syn-{i:04d}",
                "title": f"合成示例记忆 #{i:04d}" + (" · 置顶" if pinned else ""),
                "content": f"这是第 {i:04d} 条合成记忆正文，用于隔离回归测试分页、置顶筛选与窄屏布局。",
                "tags": [t1, t2],
                "pinned": pinned,
                "created_at": ts,
                "updated_at": ts,
                "deleted_at": None,
            })
    memories.append({
        "id": "mem-arch-doc",
        "key": "attachment-hit-archived",
        "title": "归档附件检索样例",
        "content": "归档普通内容",
        "tags": [],
        "pinned": False,
        "created_at": "2026-12-10T07:00:00.000Z",
        "updated_at": "2026-12-10T07:30:00.000Z",
        "deleted_at": "2026-12-10T07:30:00.000Z",
    })
    return {
        "version": 1,
        "profile": {
            "content": "这是隔离测试用的合成核心画像：使用简体中文，偏好清晰排版与可核验步骤。",
            "updated_at": "2026-12-10T10:00:00.000Z",
        },
        "memories": memories,
        "revisions": [],
        "profile_revisions": [],
    }


def wait_until(page, predicate, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return
        page.wait_for_timeout(40)
    raise AssertionError("Timed out waiting for browser condition")


def start_isolated_server():
    tmp = Path(tempfile.mkdtemp(prefix="recall_browser_"))
    for name in (
        "schema.sql", "tools.json", "pack/openapi.json", "web/console.html",
        "web/privacy.html", "web/manifest.webmanifest", "web/icon.svg",
        "web/icon-192.png", "web/icon-512.png",
    ):
        src = ROOT / name
        if src.is_file():
            dst = tmp / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
    local.ROOT = tmp
    key = "testkey_" + secrets.token_hex(20)
    db_path = tmp / "private" / "local.sqlite3"
    local.merge_snapshot(db_path, synthetic_dataset())
    with sqlite3.connect(db_path) as conn:
        for item_id in ("mem-0005", "mem-arch-doc"):
            for name in ("文档.pdf", ".recall-original-private"):
                conn.execute(
                    "INSERT INTO archive_attachments VALUES(?,?,?,?,?,?,?)",
                    (item_id, "0" * 64, 0, name, name, 1, 1),
                )
    srv = local.LocalServer(0, "private/local.sqlite3", key)
    thread = threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    return tmp, srv, thread, key, f"http://127.0.0.1:{srv.server_port}"


def run_suite(chrome_path, screenshots_dir=None):
    from playwright.sync_api import sync_playwright

    tmp, srv, thread, key, url = start_isolated_server()
    shot_root = Path(screenshots_dir) if screenshots_dir else None
    if shot_root:
        shot_root.mkdir(parents=True, exist_ok=True)
    report = {"viewports": {}, "checks": {}}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome_path, headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800})

            def loopback_only(route):
                host = urlsplit(route.request.url).hostname
                if host in ("127.0.0.1", "localhost", "::1") or route.request.url.startswith(("blob:", "data:")):
                    route.continue_()
                else:
                    route.abort("blockedbyclient")

            context.route("**/*", loopback_only)
            page = context.new_page()
            # Never touch real OS clipboard
            page.add_init_script("""
                (() => {
                    window.__copied = [];
                    Object.defineProperty(navigator, 'clipboard', {
                        value: {
                            writeText: async (text) => { window.__copied.push(String(text)); },
                            readText: async () => ''
                        },
                        configurable: true
                    });
                    let offsetMs = 0;
                    const OrigDate = Date;
                    class FakeDate extends OrigDate {
                        constructor(...args) {
                            if (!args.length) super(OrigDate.now() + offsetMs);
                            else super(...args);
                        }
                        static now() { return OrigDate.now() + offsetMs; }
                    }
                    window.Date = FakeDate;
                    window.__advanceMs = (ms) => { offsetMs += ms; };
                    window.__hidden = false;
                    Object.defineProperty(document, 'hidden', {
                        get: () => window.__hidden,
                        configurable: true
                    });
                    window.__deriveGate = null;
                    const origDeriveKey = crypto.subtle.deriveKey.bind(crypto.subtle);
                    crypto.subtle.deriveKey = async function(algo, baseKey, derived, extractable, usages) {
                        const key = await origDeriveKey(algo, baseKey, derived, extractable, usages);
                        if (window.__deriveGate && algo && algo.iterations === 100000) {
                            const gate = window.__deriveGate;
                            window.__deriveGate = null;
                            gate.hit();
                            await gate.promise;
                        }
                        return key;
                    };
                    window.__armDeriveGate = () => {
                        let release, hit;
                        const hitPromise = new Promise(r => { hit = r; });
                        const releasePromise = new Promise(r => { release = r; });
                        window.__deriveGate = { hit, promise: releasePromise };
                        window.__releaseDeriveGate = release;
                        window.__deriveHitPromise = hitPromise;
                    };
                })();
            """)
            mem_requests = []
            media_requests = []
            def track_request(req):
                if "/api/memories" in req.url:
                    mem_requests.append(req.url)
                if "/api/media/" in req.url:
                    media_requests.append(req.url)
            page.on("request", track_request)

            page.goto(url, wait_until="networkidle")
            page.fill("#token", key)
            page.click("#enter")
            page.wait_for_selector("#records article.entry")
            wait_until(page, lambda: page.locator("#total").text_content() == "1001 条")

            # 1) Multi-viewport + dual-theme checks (320, 360, 390, 412, 768, 1280)
            for width, height in [(1280, 800), (768, 900), (412, 892), (390, 844), (360, 740), (320, 680)]:
                page.set_viewport_size({"width": width, "height": height})
                for theme in ("dark", "light"):
                    is_light = page.evaluate("() => document.documentElement.dataset.theme === 'light'")
                    if (theme == "light") != is_light:
                        page.click("#theme")
                    page.wait_for_timeout(160)
                    metrics = page.evaluate("""() => {
                        const firstCard = document.querySelector('#records article.entry');
                        const rect = firstCard.getBoundingClientRect();
                        const overflow = document.documentElement.scrollWidth - window.innerWidth;
                        const minTouch = (sel) => {
                            const el = document.querySelector(sel);
                            if (!el || el.hidden || getComputedStyle(el).display === 'none') return null;
                            const r = el.getBoundingClientRect();
                            return { w: Math.round(r.width), h: Math.round(r.height) };
                        };
                        return {
                            firstCardTop: Math.round(rect.top),
                            overflow,
                            moreBtn: minTouch('#syncMoreToggle'),
                            quickTransfer: minTouch('#quickTransfer'),
                            createBtn: minTouch('#create'),
                            lockBtn: minTouch('#lockScreen'),
                            pinsBtn: minTouch('#pinsOnly'),
                        };
                    }""")
                    assert metrics["overflow"] <= 1, f"{width}px {theme} horizontal overflow: {metrics}"
                    if width <= 412:
                        for btn_name in ("moreBtn", "quickTransfer", "createBtn", "lockBtn", "pinsBtn"):
                            box = metrics[btn_name]
                            assert box and box["w"] >= 44 and box["h"] >= 44, f"{width}px {theme} {btn_name} < 44x44: {box}"
                    if width == 320:
                        assert metrics["firstCardTop"] <= 330, f"320px {theme} firstCardTop {metrics['firstCardTop']} > 330"
                    report["viewports"][f"{width}_{theme}"] = metrics
                    if shot_root and (width, theme) in ((1280, "dark"), (1280, "light"), (390, "light"), (320, "dark")):
                        page.screenshot(path=str(shot_root / f"after_{width}_{theme}.png"), full_page=False)

            # Check narrow-screen 「更多」 menu open & Escape close at 320px dark
            page.set_viewport_size({"width": 320, "height": 680})
            if page.evaluate("() => document.documentElement.dataset.theme === 'light'"):
                page.click("#theme")
            page.click("#syncMoreToggle")
            wait_until(page, lambda: page.locator("#syncMenu").is_visible())
            assert page.locator("#importBtn").is_visible() and page.locator("#exportBtn").is_visible()
            page.keyboard.press("Escape")
            wait_until(page, lambda: not page.locator("#syncMenu").is_visible())
            report["checks"]["narrow_more_menu_escape"] = True

            # Switch back to desktop 1280 dark for functional tests
            page.set_viewport_size({"width": 1280, "height": 800})
            page.wait_for_timeout(120)

            # 2) P1-03: 1,001 records, 37 pinned -> 1 request per page
            mem_requests.clear()
            page.click("#pinsOnly")
            wait_until(page, lambda: page.locator("#total").text_content() == "37 条")
            p1_reqs = len(mem_requests)
            p1_cards = page.locator("#records article.entry").count()
            assert p1_reqs == 1 and p1_cards == 30, f"P1-03 page 1 failed: {p1_reqs}, {p1_cards}"

            mem_requests.clear()
            page.click("#next")
            wait_until(page, lambda: "第 2 / 2 页" in (page.locator("#pageInfo").text_content() or ""))
            p2_reqs = len(mem_requests)
            p2_cards = page.locator("#records article.entry").count()
            assert p2_reqs == 1 and p2_cards == 7, f"P1-03 page 2 failed: {p2_reqs}, {p2_cards}"
            report["checks"]["p1_03_pinned_requests"] = {"page1": p1_reqs, "page1_cards": p1_cards, "page2": p2_reqs, "page2_cards": p2_cards}

            # Check card tags +N collapse & expand on mem-0000 (on page 2 of pinned)
            more_tag_btn = page.locator("#records article.entry button.tagMore").first
            if more_tag_btn.count() > 0:
                more_tag_btn.click()
                wait_until(page, lambda: more_tag_btn.text_content() == "收起")
                report["checks"]["card_tags_expand"] = True

            # Reset pinsOnly
            page.click("#pinsOnly")
            wait_until(page, lambda: page.locator("#total").text_content() == "1001 条")

            # 3) P1-04: Line 31 snippet visible + expand + copy full + tag-only source + keyboard '/' + view state memory
            page.locator("#viewTitle").click()
            page.keyboard.press("/")
            assert page.evaluate("() => document.activeElement?.id === 'query'")
            page.fill("#query", "深层定位锚点-Alpha42")
            page.press("#query", "Enter")
            wait_until(page, lambda: page.locator("#total").text_content() == "1 条")
            snippet_info = page.eval_on_selector(
                "#records article.entry pre.bodyCopy",
                """el => {
                    const m = el.querySelector('mark.hl');
                    if (!m) return { hasMark: false };
                    const er = el.getBoundingClientRect();
                    const mr = m.getBoundingClientRect();
                    return {
                        hasMark: true,
                        startsEllipsis: el.textContent.startsWith('…'),
                        markVisible: mr.top >= er.top - 2 && mr.bottom <= er.bottom + 2,
                    };
                }"""
            )
            assert snippet_info["hasMark"] and snippet_info["startsEllipsis"] and snippet_info["markVisible"], snippet_info
            # Copy keeps full original from line 1
            page.evaluate("() => { window.__copied = []; }")
            page.locator("#records article.entry button[title='复制']").click()
            wait_until(page, lambda: page.evaluate("() => window.__copied.length > 0"))
            assert page.evaluate("() => window.__copied[0].startsWith('第 01 行')")
            # Expand locates hit
            page.locator("#records article.entry button.expand").click()
            assert page.eval_on_selector("#records article.entry pre.bodyCopy", "el => el.textContent.startsWith('第 01 行')")
            report["checks"]["p1_04_line31_snippet_and_expand"] = True

            # Tag-only hit shows match source
            page.fill("#query", "独有标签标记-Beta99")
            page.press("#query", "Enter")
            wait_until(page, lambda: page.locator("#total").text_content() == "1 条")
            assert "命中标签：独有标签标记-Beta99" in (page.locator("#records").text_content() or "")
            report["checks"]["p1_04_tag_source"] = True

            # View state preserved across profile switch
            page.click('button[data-view="profile"]')
            page.wait_for_selector("#profileForm:not([hidden])")
            page.click('button[data-view="active"]')
            wait_until(page, lambda: page.locator("#total").text_content() == "1 条")
            assert page.locator("#query").input_value() == "独有标签标记-Beta99"
            report["checks"]["p1_04_view_state_memory"] = True

            # Fix 5: 320px narrow-screen wrapped long body hit must be visible inside clamped bounds; copy gets full text
            page.set_viewport_size({"width": 320, "height": 680})
            page.fill("#query", "白塔")
            page.press("#query", "Enter")
            wait_until(page, lambda: page.locator("#total").text_content() == "1 条")
            narrow_hit = page.eval_on_selector(
                "#records article.entry pre.bodyCopy",
                """el => {
                    const m = el.querySelector('mark.hl');
                    if (!m) return { hasMark: false };
                    const er = el.getBoundingClientRect();
                    const mr = m.getBoundingClientRect();
                    return {
                        hasMark: true,
                        erTop: Math.round(er.top),
                        erBottom: Math.round(er.bottom),
                        mrTop: Math.round(mr.top),
                        mrBottom: Math.round(mr.bottom),
                        visible: mr.height > 0 && mr.top >= er.top - 1 && mr.bottom <= er.bottom + 1,
                    };
                }"""
            )
            assert narrow_hit["hasMark"] and narrow_hit["visible"], f"Fix 5 failed: {narrow_hit}"
            page.evaluate("() => { window.__copied = []; }")
            page.locator("#records article.entry button[title='复制']").click()
            wait_until(page, lambda: page.evaluate("() => window.__copied.length > 0"))
            assert page.evaluate("() => window.__copied[0]") == ("林" * 80 + "白塔" + "一" * 90)
            report["checks"]["fix5_narrow_320_snippet_visible"] = narrow_hit

            # Restore desktop viewport
            page.set_viewport_size({"width": 1280, "height": 800})
            page.wait_for_timeout(120)

            # Fix 6 + Reverify 3: Local Python path shows attachment hit source + index-only row (no broken download button, 0 media requests)
            media_requests.clear()
            for view_name in ("active", "archived"):
                if view_name == "archived":
                    page.click('button[data-view="archived"]')
                page.fill("#query", "文档")
                page.press("#query", "Enter")
                wait_until(page, lambda: page.locator("#total").text_content() == "1 条")
                records_text = page.locator("#records").text_content() or ""
                assert "命中附件：文档.pdf" in records_text, records_text
                assert "本机仅有附件索引" in records_text, records_text
                assert ".recall-original-private" not in records_text
                att_info = page.eval_on_selector(
                    "#records article.entry .attachments",
                    """el => ({
                        buttons: el.querySelectorAll('button').length,
                        links: el.querySelectorAll('a').length,
                        marks: Array.from(el.querySelectorAll('mark.hl')).map(m => m.textContent),
                        text: el.textContent,
                    })"""
                )
                assert att_info["buttons"] == 0 and att_info["links"] == 0, f"Index-only {view_name} should not offer download button: {att_info}"
                assert "文档" in att_info["marks"], f"Index-only {view_name} missing highlight: {att_info}"
                assert "本机仅有附件索引" in att_info["text"], att_info
                page.locator("#records article.entry .attachments .attachmentIndex").first.click()
                page.wait_for_timeout(120)
                assert len(media_requests) == 0, f"Unexpected media requests in {view_name}: {media_requests}"
                if view_name == "archived":
                    assert page.locator("#records article.entry button:has-text('查看完整原文')").count() == 0
            page.fill("#query", "private")
            page.press("#query", "Enter")
            wait_until(page, lambda: page.locator("#total").text_content() == "0 条")
            page.click('button[data-view="active"]')
            page.fill("#query", "")
            page.press("#query", "Enter")
            wait_until(page, lambda: page.locator("#total").text_content() == "1001 条")
            report["checks"]["fix6_local_python_attachment_source"] = True
            report["checks"]["reverify3_local_index_only_attachments"] = True

            # Fix 4: Lock on page 2 -> re-login starts at page 1 (offset=0); same-session profile switch keeps page 2 + scroll
            page.click("#next")
            wait_until(page, lambda: "第 2 / 34 页" in (page.locator("#pageInfo").text_content() or ""))
            page.evaluate("() => window.scrollTo(0, 220)")
            page.click('button[data-view="profile"]')
            page.wait_for_selector("#profileForm:not([hidden])")
            page.click('button[data-view="active"]')
            wait_until(page, lambda: "第 2 / 34 页" in (page.locator("#pageInfo").text_content() or ""))
            page.click("#lockScreen")
            page.wait_for_selector("#gate:not([hidden])")
            mem_requests.clear()
            page.fill("#token", key)
            page.click("#enter")
            page.wait_for_selector("#records article.entry")
            wait_until(page, lambda: "第 1 / 34 页" in (page.locator("#pageInfo").text_content() or ""))
            assert mem_requests and "offset=0" in mem_requests[0], f"Fix 4 first request: {mem_requests}"
            report["checks"]["fix4_lock_resets_page_offset"] = True

            # 4) P0-01: quickTransfer confirm + digest check stops unreviewed B + second click copies B + gotoRelay preserves draft
            page.click('button[data-view="relay"]')
            wait_until(page, lambda: len(page.locator("#openingPack").input_value()) > 10)
            if not page.locator("#openingPack").is_visible():
                page.click("#openingDetails summary")
            page.fill("#openingPack", "手动保留的接力草稿文本")
            page.click('button[data-view="active"]')
            wait_until(page, lambda: not page.locator("#quickTransfer").is_hidden())
            page.click("#quickTransfer")
            page.wait_for_selector("#transferConfirmDialog[open]")
            page.click("#previewFromConfirm")
            wait_until(page, lambda: not page.locator("#packPreview").is_hidden())
            assert "版本 A 原始内容" in page.locator("#packText").input_value()
            if shot_root:
                page.screenshot(path=str(shot_root / "after_transfer_1280_dark.png"), full_page=False)

            # Mutate mem-0002 to B (same active count) -> Fix 1 + Reverify 1:
            # checkService must NOT silently replace previewed A, and resubmitting old receipt A must stay invalidated
            pack_a = page.locator("#packText").input_value()
            digest_a = pack_a.split("<!-- recall-pack-v1 ")[1].split(" -->")[0]
            pack_complete = (page.locator("#packSummary").text_content() or "").strip() == "资料已齐"
            def make_receipt(dg):
                return json.dumps({
                    "pack": dg, "active": 1001, "profile": "ok", "skill": "ok",
                    "recall": "ok", "github": "ok", "localSkills": "ok", "sites": []
                })
            page.click("#targetCheck summary")
            page.fill("#auditInput", make_receipt(digest_a))
            page.click("#auditSubmit")
            if pack_complete:
                assert page.evaluate("() => document.getElementById('auditResult').className") == "vaultDone"
            old_pack_path = tmp / "old_pack_a.md"
            old_pack_path.write_text(pack_a, encoding="utf-8")
            page.click("#hidePack")
            with sqlite3.connect(tmp / "private" / "local.sqlite3") as conn:
                conn.execute(
                    "UPDATE memories SET content=?, updated_at=? WHERE id='mem-0002'",
                    ("版本 B 已被另一端更新", "2026-12-15T02:00:00.000Z"),
                )
            page.click("#checkService")
            wait_until(page, lambda: not page.locator("#serviceStatus").is_hidden() and "正在读取" not in (page.locator("#serviceStatus").text_content() or ""))
            svc_text = page.locator("#serviceStatus").text_content() or ""
            assert "重新检查" in svc_text and "重新核对" not in svc_text, svc_text
            assert page.locator("#packText").input_value() == pack_a, "Fix 1: checkService silently replaced previewed pack A"
            assert "已失效" in (page.locator("#auditResult").text_content() or "")
            # Reverify 1: Resubmitting / repasting old receipt A without refresh must NOT turn green or drop invalidation
            page.click("#auditSubmit")
            assert page.evaluate("() => document.getElementById('auditResult').className") == "review"
            assert "已失效" in (page.locator("#auditResult").text_content() or "")
            assert "新账号回执与当前换号清单一致" not in (page.locator("#auditResult").text_content() or "")
            page.fill("#auditInput", make_receipt(digest_a))
            page.click("#auditSubmit")
            assert page.evaluate("() => document.getElementById('auditResult').className") == "review"
            assert "已失效" in (page.locator("#auditResult").text_content() or "")

            page.evaluate("() => { window.__copied = []; }")
            dialog_state = {"accept": True}
            page.on("dialog", lambda d: d.accept() if dialog_state["accept"] else d.dismiss())
            page.click("#copyPack")
            wait_until(page, lambda: "预览后记忆有更新" in (page.locator("#transferError").text_content() or ""))
            assert page.evaluate("() => window.__copied.length === 0")
            assert "版本 B 已被另一端更新" in page.locator("#packText").input_value()
            # Second click succeeds and copies exact preview B
            page.click("#copyPack")
            wait_until(page, lambda: page.evaluate("() => window.__copied.length === 1"))
            assert page.evaluate("() => window.__copied[0] === document.getElementById('packText').value")

            # After reviewing B: old receipt A fails, new receipt B passes (on complete pack)
            pack_b = page.locator("#packText").input_value()
            digest_b = pack_b.split("<!-- recall-pack-v1 ")[1].split(" -->")[0]
            page.fill("#auditInput", make_receipt(digest_a))
            page.click("#auditSubmit")
            assert page.evaluate("() => document.getElementById('auditResult').className") == "review"
            if pack_complete:
                page.fill("#auditInput", make_receipt(digest_b))
                page.click("#auditSubmit")
                assert page.evaluate("() => document.getElementById('auditResult').className") == "vaultDone"

            # Fix 1 + Reverify 1 (verifyFile path): mutate B->C, verify old file A, packText remains B & receipt B stays invalidated
            page.click("#hidePack")
            with sqlite3.connect(tmp / "private" / "local.sqlite3") as conn:
                conn.execute(
                    "UPDATE memories SET content=?, updated_at=? WHERE id='mem-0002'",
                    ("版本 C 已被另一端更新", "2026-12-15T03:00:00.000Z"),
                )
            page.set_input_files("#verifyFile", str(old_pack_path))
            wait_until(page, lambda: "正在本地校验" not in (page.locator("#verifyStatus").text_content() or "") and len(page.locator("#verifyStatus").text_content() or "") > 0)
            assert page.locator("#packText").input_value() == pack_b, "Fix 1: verifyFile silently replaced previewed pack B"
            assert "已失效" in (page.locator("#auditResult").text_content() or "")
            page.click("#auditSubmit")
            assert page.evaluate("() => document.getElementById('auditResult').className") == "review"
            assert "已失效" in (page.locator("#auditResult").text_content() or "")
            page.evaluate("() => { window.__copied = []; }")
            page.click("#copyPack")
            wait_until(page, lambda: "预览后记忆有更新" in (page.locator("#transferError").text_content() or ""))
            assert page.evaluate("() => window.__copied.length === 0")
            assert "版本 C 已被另一端更新" in page.locator("#packText").input_value()
            page.click("#copyPack")
            wait_until(page, lambda: page.evaluate("() => window.__copied.length === 1"))
            assert page.evaluate("() => window.__copied[0] === document.getElementById('packText').value")
            pack_c = page.locator("#packText").input_value()
            digest_c = pack_c.split("<!-- recall-pack-v1 ")[1].split(" -->")[0]
            page.fill("#auditInput", make_receipt(digest_b))
            page.click("#auditSubmit")
            assert page.evaluate("() => document.getElementById('auditResult').className") == "review"
            if pack_complete:
                page.fill("#auditInput", make_receipt(digest_c))
                page.click("#auditSubmit")
                assert page.evaluate("() => document.getElementById('auditResult').className") == "vaultDone"
            report["checks"]["fix1_check_and_verify_no_silent_replace"] = True
            report["checks"]["reverify1_stale_audit_blocked"] = True

            # gotoRelay preserves manual draft
            page.click("#gotoRelay")
            page.wait_for_selector("#relay:not([hidden])")
            assert page.locator("#openingPack").input_value() == "手动保留的接力草稿文本"
            report["checks"]["p0_01_digest_guard_and_relay_draft"] = True

            # 5) P0-02: Offline recovery auto-lock (15m idle, 60s dialog warning, 5m hidden) + prefers-reduced-motion
            ctx_rm = browser.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
            ctx_rm.route("**/*", loopback_only)
            page2 = ctx_rm.new_page()
            page2.add_init_script("""
                (() => {
                    let offsetMs = 0;
                    const OrigDate = Date;
                    class FakeDate extends OrigDate {
                        constructor(...args) {
                            if (!args.length) super(OrigDate.now() + offsetMs);
                            else super(...args);
                        }
                        static now() { return OrigDate.now() + offsetMs; }
                    }
                    window.Date = FakeDate;
                    window.__advanceMs = (ms) => { offsetMs += ms; };
                    window.__hidden = false;
                    Object.defineProperty(document, 'hidden', {
                        get: () => window.__hidden,
                        configurable: true
                    });
                    window.__deriveGate = null;
                    const origDeriveKey = crypto.subtle.deriveKey.bind(crypto.subtle);
                    crypto.subtle.deriveKey = async function(algo, baseKey, derived, extractable, usages) {
                        const key = await origDeriveKey(algo, baseKey, derived, extractable, usages);
                        if (window.__deriveGate && algo && algo.iterations === 100000) {
                            const gate = window.__deriveGate;
                            window.__deriveGate = null;
                            gate.hit();
                            await gate.promise;
                        }
                        return key;
                    };
                    window.__armDeriveGate = () => {
                        let release, hit;
                        const hitPromise = new Promise(r => { hit = r; });
                        const releasePromise = new Promise(r => { release = r; });
                        window.__deriveGate = { hit, promise: releasePromise };
                        window.__releaseDeriveGate = release;
                        window.__deriveHitPromise = hitPromise;
                    };
                })();
            """)
            page2.goto(url, wait_until="networkidle")
            dur = page2.evaluate("() => getComputedStyle(document.documentElement).transitionDuration")
            assert dur == "0s", f"reduced-motion not respected: {dur}"
            report["checks"]["reduced_motion_respected"] = True

            # Generate synthetic RCLBAK01 bytes in page2
            rclbak = page2.evaluate("""async () => {
                const enc = new TextEncoder();
                const snapshot = {
                    version: 1,
                    exported_at: '2026-12-15T00:00:00.000Z',
                    profile: { content: '离线测试合成画像', updated_at: '2026-12-15T00:00:00.000Z' },
                    profile_revisions: [],
                    memories: [{ id: 'off-1', key: 'k1', title: '离线样例', content: '离线可见明文内容', tags: ['测试'], pinned: false, created_at: '2026-12-15T00:00:00.000Z', updated_at: '2026-12-15T00:00:00.000Z', deleted_at: null }],
                    revisions: [],
                    attachment_links: []
                };
                const meta = enc.encode(JSON.stringify(snapshot));
                const header = new Uint8Array(40);
                header.set(enc.encode('RCLBAK01'));
                const dv = new DataView(header.buffer);
                dv.setUint32(8, 600000);
                crypto.getRandomValues(header.subarray(12, 36));
                dv.setUint32(36, meta.length);
                const baseKey = await crypto.subtle.importKey('raw', enc.encode('synthetic-vault-pass-123'), 'PBKDF2', false, ['deriveKey']);
                const key = await crypto.subtle.deriveKey({ name: 'PBKDF2', salt: header.slice(12, 28), hash: 'SHA-256', iterations: 600000 }, baseKey, { name: 'AES-GCM', length: 256 }, false, ['encrypt']);
                const iv = new Uint8Array(12);
                iv.set(header.subarray(28, 36));
                new DataView(iv.buffer).setUint32(8, 0);
                const sealed = new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-GCM', iv, additionalData: header, tagLength: 128 }, key, meta));
                const out = new Uint8Array(40 + sealed.length);
                out.set(header, 0);
                out.set(sealed, 40);
                return Array.from(out);
            }""")
            bak_path = tmp / "synthetic.rclbak"
            bak_path.write_bytes(bytes(rclbak))

            # Fix 2: Logged-in pending vault read closes & clears after 6m hidden (<5m stays open)
            page.click('button[data-view="transfer"]')
            page.wait_for_selector("#inspectVault:not([hidden])")
            page.click("#inspectVault")
            page.wait_for_selector("#vaultDialog[open]")
            page.set_input_files("#backupInput", str(bak_path))
            page.fill("#vaultPass", "synthetic-vault-pass-123")
            page.evaluate("""() => {
                window.__hidden = true;
                document.dispatchEvent(new Event('visibilitychange'));
                window.__advanceMs(4 * 60 * 1000);
                window.__hidden = false;
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            assert page.evaluate("() => document.getElementById('vaultDialog').open") is True
            assert page.locator("#vaultPass").input_value() == "synthetic-vault-pass-123"
            assert page.evaluate("() => document.getElementById('backupInput').files.length") == 1
            page.evaluate("""() => {
                window.__hidden = true;
                document.dispatchEvent(new Event('visibilitychange'));
                window.__advanceMs(6 * 60 * 1000);
                window.__hidden = false;
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            wait_until(page, lambda: not page.evaluate("() => document.getElementById('vaultDialog').open"))
            assert page.locator("#vaultPass").input_value() == ""
            assert page.evaluate("() => document.getElementById('backupInput').files.length") == 0
            report["checks"]["fix2_logged_in_pending_vault_hidden_clears"] = True

            # Fix 3: Login token filled + revealed before offlineVault -> cleared & masked immediately and after 16m idle / 6m hidden
            page2.fill("#token", "fake-demo-token-visible")
            page2.click("#reveal")
            assert page2.evaluate("() => document.getElementById('token').type") == "text"
            page2.click("#offlineVault")
            page2.wait_for_selector("#vaultDialog[open]")
            assert page2.locator("#token").input_value() == ""
            assert page2.evaluate("() => document.getElementById('token').type") == "password"

            page2.set_input_files("#backupInput", str(bak_path))
            page2.fill("#vaultPass", "synthetic-vault-pass-123")
            page2.click("#vaultSubmit")
            page2.wait_for_selector("#restoreReport:not([hidden])")
            page2.click("#restoreBrowse summary")
            wait_until(page2, lambda: "离线测试合成画像" in (page2.locator("#restoreText").text_content() or ""))

            # Advance 14m30s & trigger visibility check -> 60s warning visible INSIDE vaultDialog
            page2.evaluate("""() => {
                window.__advanceMs(14 * 60 * 1000 + 30 * 1000);
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            wait_until(page2, lambda: not page2.locator("#idleWarning").is_hidden())
            warn_in_dialog = page2.evaluate("""() => {
                const w = document.getElementById('idleWarning');
                const d = document.getElementById('vaultDialog');
                const r = w.getBoundingClientRect();
                return d.contains(w) && r.width > 0 && r.height > 0;
            }""")
            assert warn_in_dialog, "Idle 60s warning not visible inside open modal dialog"
            page2.click("#extendSession")
            wait_until(page2, lambda: page2.locator("#idleWarning").is_hidden())

            # Advance 16m -> auto-closes offline vault & clears plaintext
            page2.evaluate("""() => {
                window.__advanceMs(16 * 60 * 1000);
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            wait_until(page2, lambda: not page2.evaluate("() => document.getElementById('vaultDialog').open"))
            assert page2.locator("#restoreText").text_content() == ""
            assert page2.locator("#token").input_value() == ""
            assert page2.evaluate("() => document.getElementById('token').type") == "password"
            assert "15 分钟" in (page2.locator("#loginError").text_content() or "")
            report["checks"]["fix3_offline_clears_and_masks_login_token"] = True
            report["checks"]["p0_02_offline_idle_and_dialog_warning"] = True

            # Reverify 2: Offline original decrypt paused in deriveKey -> hidden 5m, manual close, idle 15m, reopen must never popup key/original dialog
            def build_vault_with_original(plain_text, orig_pass):
                data = page2.evaluate("""async ([plainText, origPass]) => {
                    const enc = new TextEncoder();
                    const origSalt = crypto.getRandomValues(new Uint8Array(16));
                    const origIv = crypto.getRandomValues(new Uint8Array(12));
                    const origHdr = new Uint8Array(40);
                    origHdr.set(enc.encode('RCLORG01'), 0);
                    new DataView(origHdr.buffer).setUint32(8, 100000, false);
                    origHdr.set(origSalt, 12);
                    origHdr.set(origIv, 28);
                    const obk = await crypto.subtle.importKey('raw', enc.encode(origPass), 'PBKDF2', false, ['deriveKey']);
                    const oak = await crypto.subtle.deriveKey({ name: 'PBKDF2', salt: origSalt, iterations: 100000, hash: 'SHA-256' }, obk, { name: 'AES-GCM', length: 256 }, false, ['encrypt']);
                    const oCipher = new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-GCM', iv: origIv, additionalData: origHdr }, oak, enc.encode(plainText)));
                    const origFile = new Uint8Array(40 + oCipher.length);
                    origFile.set(origHdr, 0);
                    origFile.set(oCipher, 40);
                    const shaBuf = new Uint8Array(await crypto.subtle.digest('SHA-256', origFile));
                    const shaHex = Array.from(shaBuf, b => b.toString(16).padStart(2, '0')).join('');
                    const snapshot = {
                        version: 1,
                        exported_at: '2026-12-15T00:00:00.000Z',
                        profile: { content: '含加密原文合成画像', updated_at: '2026-12-15T00:00:00.000Z' },
                        profile_revisions: [],
                        memories: [{ id: 'chatlog_0123456789abcdef_9999', key: 'chatlog_0123456789abcdef_9999', title: '加密原文样例', content: '脱敏摘要', tags: ['测试'], pinned: false, created_at: '2026-12-15T00:00:00.000Z', updated_at: '2026-12-15T00:00:00.000Z', deleted_at: '2026-12-15T00:00:00.000Z' }],
                        revisions: [],
                        attachment_links: [{ memory_id: 'chatlog_0123456789abcdef_9999', sha256: shaHex, shard: 0, name: '.recall-original-v1.rco', parts: 1, size: origFile.length }]
                    };
                    const meta = enc.encode(JSON.stringify(snapshot));
                    const header = new Uint8Array(40);
                    header.set(enc.encode('RCLBAK01'));
                    const dv = new DataView(header.buffer);
                    dv.setUint32(8, 600000);
                    crypto.getRandomValues(header.subarray(12, 36));
                    dv.setUint32(36, meta.length);
                    const vbk = await crypto.subtle.importKey('raw', enc.encode('synthetic-vault-pass-123'), 'PBKDF2', false, ['deriveKey']);
                    const vk = await crypto.subtle.deriveKey({ name: 'PBKDF2', salt: header.slice(12, 28), hash: 'SHA-256', iterations: 600000 }, vbk, { name: 'AES-GCM', length: 256 }, false, ['encrypt']);
                    const frame = async (idx, plain) => {
                        const iv = new Uint8Array(12);
                        iv.set(header.subarray(28, 36));
                        new DataView(iv.buffer).setUint32(8, idx);
                        return new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-GCM', iv, additionalData: header, tagLength: 128 }, vk, plain));
                    };
                    const sMeta = await frame(0, meta);
                    const sOrig = await frame(1, origFile);
                    const out = new Uint8Array(40 + sMeta.length + sOrig.length);
                    out.set(header, 0);
                    out.set(sMeta, 40);
                    out.set(sOrig, 40 + sMeta.length);
                    return Array.from(out);
                }""", [plain_text, orig_pass])
                return bytes(data)

            bak_orig1 = tmp / "synthetic_orig1.rclbak"
            bak_orig2 = tmp / "synthetic_orig2.rclbak"
            bak_orig1.write_bytes(build_vault_with_original("离线加密完整原文一", "orig-secret-one-123"))
            bak_orig2.write_bytes(build_vault_with_original("离线加密完整原文二", "orig-secret-two-456"))

            def unlock_offline_original(path):
                page2.click("#offlineVault")
                page2.wait_for_selector("#vaultDialog[open]")
                page2.set_input_files("#backupInput", str(path))
                page2.fill("#vaultPass", "synthetic-vault-pass-123")
                page2.click("#vaultSubmit")
                page2.wait_for_selector("#restoreReport:not([hidden])")
                if not page2.evaluate("() => document.getElementById('restoreDetails').open"):
                    page2.click("#restoreDetails summary")

            # Normal retry still works
            unlock_offline_original(bak_orig1)
            page2.click("#recoverReadable")
            page2.wait_for_selector("#originalKeyDialog[open]")
            page2.fill("#originalPassphrase", "wrong-pass-once")
            page2.click('#unlockOriginal button[type="submit"]')
            wait_until(page2, lambda: page2.evaluate("() => document.getElementById('originalKeyDialog').open && document.getElementById('originalKeyHint').textContent.includes('原文口令不正确')"))
            page2.fill("#originalPassphrase", "orig-secret-one-123")
            page2.click('#unlockOriginal button[type="submit"]')
            page2.wait_for_selector("#originalDialog[open]")
            assert page2.locator("#originalBody").text_content() == "离线加密完整原文一"
            page2.click("#closeOriginal")

            # Exact 5m hidden during paused wrong-passphrase deriveKey -> no late key dialog popup
            page2.evaluate("() => window.__armDeriveGate()")
            page2.click("#recoverReadable")
            page2.wait_for_selector("#originalKeyDialog[open]")
            page2.fill("#originalPassphrase", "wrong-pass-hidden-5m")
            page2.click('#unlockOriginal button[type="submit"]')
            page2.evaluate("() => window.__deriveHitPromise")
            page2.evaluate("""() => {
                window.__hidden = true;
                document.dispatchEvent(new Event('visibilitychange'));
                window.__advanceMs(5 * 60 * 1000);
                window.__hidden = false;
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            wait_until(page2, lambda: not page2.evaluate("() => document.getElementById('vaultDialog').open"))
            page2.evaluate("() => window.__releaseDeriveGate()")
            page2.wait_for_timeout(200)
            assert not page2.evaluate("() => document.getElementById('originalKeyDialog').open"), "Reverify 2: late wrong-pass derive reopened originalKeyDialog after 5m hidden"
            assert not page2.evaluate("() => document.getElementById('originalDialog').open")
            assert page2.locator("#originalBody").text_content() == ""

            # Manual close + reopen another backup during paused right-passphrase deriveKey -> no late plaintext leak into new window
            unlock_offline_original(bak_orig1)
            page2.evaluate("() => window.__armDeriveGate()")
            page2.click("#recoverReadable")
            page2.wait_for_selector("#originalKeyDialog[open]")
            page2.fill("#originalPassphrase", "orig-secret-one-123")
            page2.click('#unlockOriginal button[type="submit"]')
            page2.evaluate("() => window.__deriveHitPromise")
            page2.click("#closeVault")
            wait_until(page2, lambda: not page2.evaluate("() => document.getElementById('vaultDialog').open"))
            unlock_offline_original(bak_orig2)
            page2.evaluate("() => window.__releaseDeriveGate()")
            page2.wait_for_timeout(200)
            assert page2.evaluate("() => document.getElementById('vaultDialog').open")
            assert not page2.evaluate("() => document.getElementById('originalDialog').open"), "Reverify 2: late right-pass derive leaked original into reopened backup"
            assert not page2.evaluate("() => document.getElementById('originalKeyDialog').open")
            assert page2.locator("#originalBody").text_content() == ""
            page2.click("#closeVault")
            report["checks"]["reverify2_offline_original_cancel_safe"] = True

            # ===== Round 5 Chrome E2E Checks =====
            # R5-6 + R5-1: On-demand relay requests (default <=2, pinned == 1) + scope mismatch warning + draft copy vs refresh
            page.set_viewport_size({"width": 1280, "height": 800})
            if page.evaluate("() => document.documentElement.dataset.theme === 'light'"):
                page.click("#theme")
            page.click("#lockScreen")
            page.wait_for_selector("#gate:not([hidden])")
            page.fill("#token", key)
            page.click("#enter")
            page.wait_for_selector("#records article.entry")
            wait_until(page, lambda: page.locator("#total").text_content() == "1001 条")

            mem_requests.clear()
            page.click('button[data-view="relay"]')
            wait_until(page, lambda: "47 条记忆" in (page.locator("#openingStatus").text_content() or ""))
            r5_default_reqs = len(mem_requests)
            assert r5_default_reqs == 2, f"R5-6 default relay expected 2 list requests, got {r5_default_reqs}: {mem_requests}"
            assert "47 条记忆" in (page.locator("#openingMeta").text_content() or "")
            assert "核心画像 + 置顶 + 最近 10 条" in (page.locator("#openingMeta").text_content() or "")

            # Switch scope to pinned without refreshing -> stale warning, copyOpeningEdited blocked, draft copy preserves manual edit
            page.select_option("#relayScope", "pinned")
            wait_until(page, lambda: not page.locator("#openingStaleBar").is_hidden())
            assert "预览仍是上次的 47 条" in (page.locator("#openingStaleText").text_content() or "")
            assert "47 条记忆" in (page.locator("#openingMeta").text_content() or "")
            assert "37 条" not in (page.locator("#openingMeta").text_content() or "")
            page.evaluate("() => { window.__copied = []; }")
            page.click("#copyOpeningEdited")
            page.wait_for_timeout(120)
            assert page.evaluate("() => window.__copied.length === 0"), "R5-1: copyOpeningEdited copied stale text silently"
            manual_draft = page.locator("#openingPack").input_value() + "\n【手动微调测试】"
            page.fill("#openingPack", manual_draft)
            page.click("#copyOpeningDraft")
            wait_until(page, lambda: page.evaluate("() => window.__copied.length === 1"))
            assert page.evaluate("() => window.__copied[0]") == manual_draft

            # Apply new scope -> 1 list request, 37 pinned items only, zero non-pinned body
            dialog_state["accept"] = True
            mem_requests.clear()
            page.click("#applyOpeningScope")
            wait_until(page, lambda: "37 条记忆" in (page.locator("#openingStatus").text_content() or ""))
            r5_pinned_reqs = len(mem_requests)
            assert r5_pinned_reqs == 1, f"R5-6 pinned relay expected 1 list request, got {r5_pinned_reqs}: {mem_requests}"
            assert page.locator("#openingStaleBar").is_hidden()
            pinned_text = page.locator("#openingPack").input_value()
            assert "合成示例记忆 #0036" in pinned_text and "合成示例记忆 #0037" not in pinned_text
            report["checks"]["r5_1_relay_scope_alignment"] = True
            report["checks"]["r5_6_relay_request_counts"] = {"default_47": r5_default_reqs, "pinned_37": r5_pinned_reqs}

            # R5-3: Quick Capture preserves manual edit and unchecked state across recheck, whitespace edits, raw edits and 409 conflict
            sample_json = json.dumps([{"key": "demo-batch-a", "content": "原始草稿甲"}], ensure_ascii=False)
            page.fill("#captureInput", sample_json)
            page.click("#parseCapture")
            wait_until(page, lambda: page.locator("#captureList article.captureCard").count() == 1)
            page.locator("#captureList article.captureCard button[title='调整']").click()
            page.locator("#captureList article.captureCard .draft textarea").fill("已校对乙")
            page.locator("#captureList article.captureCard .draft button.primary").click()
            wait_until(page, lambda: "已校对乙" in (page.locator("#captureList").text_content() or ""))
            page.locator("#captureList article.captureCard input[type='checkbox']").uncheck()
            assert not page.locator("#captureList article.captureCard input[type='checkbox']").is_checked()

            # Recheck keeps edited body and unchecked state
            page.click("#recheckCapture")
            wait_until(page, lambda: "完成重新查重" in (page.locator("#captureResult").text_content() or ""))
            assert "已校对乙" in (page.locator("#captureList").text_content() or "")
            assert not page.locator("#captureList article.captureCard input[type='checkbox']").is_checked()

            # Whitespace-only edit in raw input must NOT reset
            page.fill("#captureInput", "  \n" + sample_json + "  \n")
            page.wait_for_timeout(520)
            assert "已校对乙" in (page.locator("#captureList").text_content() or "")
            assert not page.locator("#captureList article.captureCard input[type='checkbox']").is_checked()

            # Substantive raw edit keeps edited card with notice; cancelling reparse keeps edits
            page.fill("#captureInput", json.dumps([{"key": "demo-batch-a", "content": "改动后原文"}], ensure_ascii=False))
            wait_until(page, lambda: not page.locator("#captureSourceNotice").is_hidden())
            dialog_state["accept"] = False
            page.click("#parseCapture")
            assert "已校对乙" in (page.locator("#captureList").text_content() or "")
            assert not page.locator("#captureList article.captureCard input[type='checkbox']").is_checked()

            # 409 conflict keeps local edit and renders comparison pane
            dialog_state["accept"] = True
            page.fill("#captureInput", json.dumps([{"key": "syn-0006", "content": "本地待写冲突版"}], ensure_ascii=False))
            page.click("#parseCapture")
            wait_until(page, lambda: "本地待写冲突版" in (page.locator("#captureList").text_content() or ""))
            with sqlite3.connect(tmp / "private" / "local.sqlite3") as conn:
                conn.execute(
                    "UPDATE memories SET content=?, updated_at=? WHERE id='mem-0006'",
                    ("远端并发更新正文", "2026-12-16T04:00:00.000Z"),
                )
            page.click("#commitCapture")
            wait_until(page, lambda: "写入冲突（409）" in (page.locator("#captureList").text_content() or ""))
            cap_text = page.locator("#captureList").text_content() or ""
            assert "本地待写冲突版" in cap_text and "远端并发更新正文" in cap_text
            page.click("#clearCapture")
            report["checks"]["r5_3_capture_preserve_and_409"] = True

            # R5-7: Mobile 320, 360 (360x780), 390, 412 dark & light: inline copy feedback never covers capture buttons & clears on switch
            mobile_matrix = {}
            for vw, vh in [(360, 780), (320, 680), (390, 844), (412, 892)]:
                page.set_viewport_size({"width": vw, "height": vh})
                for theme in ("dark", "light"):
                    is_light = page.evaluate("() => document.documentElement.dataset.theme === 'light'")
                    if (theme == "light") != is_light:
                        page.click("#theme")
                    page.wait_for_timeout(120)
                    page.locator("#copyExtractPrompt").scroll_into_view_if_needed()
                    page.click("#copyExtractPrompt")
                    wait_until(page, lambda: not page.locator("#extractCopyFeedback").is_hidden())
                    geo = page.evaluate("""() => {
                        const fb = document.getElementById('extractCopyFeedback');
                        const toast = document.getElementById('toast');
                        const btn = document.getElementById('copyExtractPrompt');
                        const parseBtn = document.getElementById('parseCapture');
                        const rFb = fb.getBoundingClientRect();
                        const rBtn = btn.getBoundingClientRect();
                        const rParse = parseBtn.getBoundingClientRect();
                        const overlaps = (a, b) => !(a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom);
                        return {
                            overflow: document.documentElement.scrollWidth - window.innerWidth,
                            toastHidden: toast.hidden,
                            fbVisible: rFb.width > 0 && rFb.height > 0,
                            fbNearBtn: Math.abs(rFb.top - rBtn.bottom) <= 24 || Math.abs(rFb.top - rBtn.top) <= 24,
                            overlapsParse: overlaps(rFb, rParse),
                        };
                    }""")
                    assert geo["overflow"] <= 1 and geo["toastHidden"] and geo["fbVisible"] and geo["fbNearBtn"] and not geo["overlapsParse"], f"R5-7 {vw} {theme}: {geo}"
                    if shot_root and (vw, theme) in ((360, "dark"), (360, "light"), (320, "dark"), (390, "light"), (412, "dark")):
                        page.screenshot(path=str(shot_root / f"r5_mobile_relay_{vw}_{theme}.png"), full_page=False)
                    mobile_matrix[f"{vw}_{theme}"] = geo
            # Verify error toast at 360x780 sits at top safe area without covering bottom capture button/text, and clears on view switch
            page.set_viewport_size({"width": 360, "height": 780})
            if page.evaluate("() => document.documentElement.dataset.theme === 'light'"):
                page.click("#theme")
            page.select_option("#relayScope", "all")
            page.click("#copyOpeningEdited")
            wait_until(page, lambda: not page.locator("#toast").is_hidden())
            page.locator("#parseCapture").scroll_into_view_if_needed()
            warn_geo = page.evaluate("""() => {
                const toast = document.getElementById('toast');
                const parseBtn = document.getElementById('parseCapture');
                const rt = toast.getBoundingClientRect();
                const rp = parseBtn.getBoundingClientRect();
                const overlaps = !(rt.right <= rp.left || rt.left >= rp.right || rt.bottom <= rp.top || rt.top >= rp.bottom);
                return { isWarn: toast.classList.contains('warn'), toastTop: Math.round(rt.top), toastBottom: Math.round(rt.bottom), parseTop: Math.round(rp.top), overlaps };
            }""")
            assert warn_geo["isWarn"] and not warn_geo["overlaps"] and warn_geo["toastBottom"] < warn_geo["parseTop"], f"R5-7 warn toast covered capture button: {warn_geo}"
            page.select_option("#relayScope", "pinned")
            # Verify switching views clears both inline feedback and toast immediately
            page.click('button[data-view="active"]')
            wait_until(page, lambda: not page.locator("#library").is_hidden())
            assert page.locator("#extractCopyFeedback").is_hidden()
            assert page.locator("#toast").is_hidden()
            report["checks"]["r5_7_mobile_feedback_no_overlap"] = {"viewports": mobile_matrix, "warn_toast_top_safe": warn_geo}

            # R5-2: Archived transcript copy detects restored tail, pauses, lets user view active or copy archive-only
            page.set_viewport_size({"width": 1280, "height": 800})
            if page.evaluate("() => document.documentElement.dataset.theme === 'light'"):
                page.click("#theme")
            tr_prefix = "chatlog_5555555555555555"
            with sqlite3.connect(tmp / "private" / "local.sqlite3") as conn:
                for suffix, body in (("9999", "首片开头"), ("9998", "末片结论")):
                    rid = f"{tr_prefix}_{suffix}"
                    conn.execute(
                        "INSERT INTO memories(id,dedupe,title,content,tags,pinned,created_at,updated_at,deleted_at,normalized) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (rid, "k:" + rid, "对话验证", body, "[]", 0,
                         "2026-12-16T01:00:00.000Z", "2026-12-16T01:00:00.000Z", "2026-12-16T01:00:00.000Z",
                         f"对话验证 {body}"),
                    )
            page.click('button[data-view="archived"]')
            page.fill("#query", "首片开头")
            page.press("#query", "Enter")
            wait_until(page, lambda: page.locator("#total").text_content() == "1 条")
            page.evaluate("() => { window.__copied = []; }")
            page.locator("#records article.entry button[title='复制整段对话']").click()
            wait_until(page, lambda: page.evaluate("() => window.__copied.length === 1"))
            assert page.evaluate("() => window.__copied[0]").endswith("首片开头\n末片结论")

            # Restore tail piece to active memory -> copy pauses and prompts
            with sqlite3.connect(tmp / "private" / "local.sqlite3") as conn:
                conn.execute("UPDATE memories SET deleted_at=NULL WHERE id=?", (f"{tr_prefix}_9998",))
            page.evaluate("() => { window.__copied = []; }")
            page.locator("#records article.entry button[title='复制整段对话']").click()
            page.wait_for_selector("#transcriptDialog[open]")
            assert page.locator("#transcriptDialogSummary").text_content() == "这段对话有 1 片在记忆库，归档中只有 1 片。"
            assert page.evaluate("() => window.__copied.length === 0")
            page.click("#copyArchiveOnly")
            wait_until(page, lambda: page.evaluate("() => window.__copied.length === 1"))
            copied_arch = page.evaluate("() => window.__copied[0]")
            assert copied_arch.endswith("首片开头") and "末片结论" not in copied_arch
            page.locator("#records article.entry button[title='复制整段对话']").click()
            page.wait_for_selector("#transcriptDialog[open]")
            page.click("#viewActiveTranscript")
            wait_until(page, lambda: not page.locator("#groupFilterBar").is_hidden() and page.locator("#total").text_content() == "1 条")
            assert "末片结论" in (page.locator("#records").text_content() or "")

            # R5-Rework #5: Group filter distinguishes empty pin/keyword filter from truly empty group
            page.click("#pinsOnly")
            wait_until(page, lambda: page.locator("#total").text_content() == "0 条")
            empty_pin_text = page.locator("#records").text_content() or ""
            assert "本组没有置顶片段" in empty_pin_text and "该对话在记忆库中已没有相关记录" not in empty_pin_text, empty_pin_text
            page.locator("#records button[title='取消仅看置顶']").click()
            wait_until(page, lambda: page.locator("#total").text_content() == "1 条")
            assert "末片结论" in (page.locator("#records").text_content() or "")
            page.fill("#query", "不存在的组内关键词xyz")
            page.press("#query", "Enter")
            wait_until(page, lambda: page.locator("#total").text_content() == "0 条")
            assert not page.locator("#groupFilterBar").is_hidden()
            empty_kw_text = page.locator("#records").text_content() or ""
            assert "本组没有匹配的片段" in empty_kw_text and "该对话在记忆库中已没有相关记录" not in empty_kw_text, empty_kw_text
            page.locator("#records button[title='清空关键词']").click()
            wait_until(page, lambda: page.locator("#total").text_content() == "1 条")
            assert "末片结论" in (page.locator("#records").text_content() or "")
            report["checks"]["r5_rw5_group_filter_empty_states"] = True

            page.click("#clearGroupFilter")
            wait_until(page, lambda: page.locator("#groupFilterBar").is_hidden())
            report["checks"]["r5_2_transcript_restored_tail"] = True

            # R5-4: Local index-only vault check -> 0 /api/media/ requests, pauses before writing, explicit text-only encrypted backup
            page.click('button[data-view="transfer"]')
            page.wait_for_selector("#createVault:not([hidden])")
            media_requests.clear()
            page.evaluate("""() => {
                window.__savePickerCalls = 0;
                window.__origSavePicker = window.showSaveFilePicker;
                window.showSaveFilePicker = async () => { window.__savePickerCalls++; throw new Error('unexpected picker before scope check'); };
            }""")
            page.click("#createVault")
            page.wait_for_selector("#vaultDialog[open]")
            page.fill("#vaultPass", "r5-text-only-pass-123")
            page.fill("#vaultPassAgain", "r5-text-only-pass-123")
            page.click("#vaultSubmit")
            wait_until(page, lambda: not page.locator("#vaultScopeConfirm").is_hidden())
            assert len(media_requests) == 0, f"R5-4 made unexpected media requests: {media_requests}"
            assert page.evaluate("() => window.__savePickerCalls === 0"), "R5-4 opened file picker before capability check"
            assert "仅保存了附件索引" in (page.locator("#vaultScopeHeading").text_content() or "")
            assert "1 个独立文件" in (page.locator("#vaultScopeBody").text_content() or "")
            page.evaluate("() => { window.showSaveFilePicker = undefined; }")
            with page.expect_download() as dl_info:
                page.click("#confirmTextOnlyVault")
            dl_vault = dl_info.value
            saved_text_vault = tmp / "r5_text_only.rclbak"
            dl_vault.save_as(str(saved_text_vault))
            page.evaluate("() => { window.showSaveFilePicker = window.__origSavePicker; }")
            assert len(media_requests) == 0
            done_msg = page.locator("#vaultDone").text_content() or ""
            assert "不含附件和加密原文" in done_msg and "完整备份" not in done_msg, done_msg
            page.click("#closeVault")
            # Read back the text-only .rclbak cleanly
            page.click("#inspectVault")
            page.wait_for_selector("#vaultDialog[open]")
            page.set_input_files("#backupInput", str(saved_text_vault))
            page.fill("#vaultPass", "r5-text-only-pass-123")
            page.click("#vaultSubmit")
            wait_until(page, lambda: not page.locator("#restoreReport").is_hidden())
            assert "仅文字与历史备份" in (page.locator("#vaultDone").text_content() or "")
            page.click("#closeVault")
            report["checks"]["r5_4_index_only_vault_0_media"] = {"media_requests": len(media_requests), "vault_bytes": saved_text_vault.stat().st_size}

            # R5-5: Oversized 9.5 MB Chinese+Emoji+history JSON local split & roundtrip import into an isolated empty server
            big_body = "中" * 9990 + "🌱🚀🐾测试"
            big_memories = []
            for i in range(300):
                ts = f"2026-12-02T00:{i // 60:02d}:{i % 60:02d}.000Z"
                big_memories.append({
                    "id": f"r5big-{i:04d}", "key": f"r5big-k-{i:04d}", "title": f"大卷标题-{i}",
                    "content": f"{big_body}-{i}", "tags": ["大文件分卷"], "pinned": i < 2,
                    "created_at": "2026-12-01T23:59:00.000Z" if i == 0 else ts,
                    "updated_at": ts, "deleted_at": ts if i == 299 else None,
                })
            big_snapshot = {
                "version": 1,
                "exported_at": "2026-12-16T00:00:00.000Z",
                "profile": {"content": "大文件导回核心画像 🚀", "updated_at": "2026-12-16T00:00:00.000Z"},
                "profile_revisions": [{"content": "大文件导回旧画像 🌱", "updated_at": "2026-12-15T00:00:00.000Z"}],
                "memories": big_memories,
                "revisions": [{
                    "id": "r5big-0000", "key": "r5big-k-0000", "title": "大卷标题-0-旧",
                    "content": big_body + "-0-old", "tags": ["大文件分卷"], "pinned": True,
                    "created_at": "2026-12-01T23:59:00.000Z", "updated_at": "2026-12-01T23:59:00.000Z", "deleted_at": None,
                }],
            }
            big_json_path = tmp / "legacy_over_8mib.json"
            big_json_bytes = json.dumps(big_snapshot, ensure_ascii=False, indent=2).encode("utf-8")
            assert len(big_json_bytes) > 8 * 1024 * 1024
            big_json_path.write_bytes(big_json_bytes)

            empty_srv = local.LocalServer(0, "private/r5_empty_dest.sqlite3", key)
            empty_thread = threading.Thread(target=empty_srv.serve_forever, args=(0.02,), daemon=True)
            empty_thread.start()
            try:
                empty_url = f"http://127.0.0.1:{empty_srv.server_port}"
                page3 = context.new_page()
                import_posts = []
                page3.on("request", lambda r: import_posts.append((r.url, len(r.post_data_buffer or b""))) if "/api/import" in r.url else None)
                page3.on("dialog", lambda d: d.accept())
                page3.goto(empty_url, wait_until="networkidle")
                page3.fill("#token", key)
                page3.click("#enter")
                wait_until(page3, lambda: page3.locator("#total").text_content() == "0 条")
                page3.set_input_files("#upload", str(big_json_path))
                page3.wait_for_selector("#jsonVolumeDialog[open]")
                assert len(import_posts) == 0, "R5-5 uploaded original oversized JSON!"
                assert "未上传" in (page3.locator("#jsonVolumeLead").text_content() or "")
                assert page3.locator("#jsonVolumeList .volumeRow").count() == 2
                page3.click("#importAllVolumes")
                wait_until(page3, lambda: not page3.evaluate("() => document.getElementById('jsonVolumeDialog').open"), timeout=25.0)
                assert len(import_posts) == 2 and all(sz <= 8 * 1024 * 1024 for _, sz in import_posts), import_posts
                restored_big = local.local_snapshot("private/r5_empty_dest.sqlite3")
                assert restored_big["profile"] == big_snapshot["profile"]
                assert restored_big["profile_revisions"] == big_snapshot["profile_revisions"]
                assert len(restored_big["memories"]) == 300
                assert sum(1 for m in restored_big["memories"] if m["deleted_at"]) == 1
                assert len(restored_big["revisions"]) == 1
                assert restored_big["memories"] == sorted(big_snapshot["memories"], key=lambda m: m["id"])
                assert restored_big["revisions"] == big_snapshot["revisions"]
                report["checks"]["r5_5_large_json_split_roundtrip"] = {
                    "original_bytes": len(big_json_bytes),
                    "volumes": len(import_posts),
                    "volume_bytes": [sz for _, sz in import_posts],
                    "restored_active": sum(1 for m in restored_big["memories"] if not m["deleted_at"]),
                    "restored_archived": sum(1 for m in restored_big["memories"] if m["deleted_at"]),
                    "restored_revisions": len(restored_big["revisions"]),
                    "restored_profile_revisions": len(restored_big["profile_revisions"]),
                }

                # R5-Rework #4: Legacy missing middle / unknown total + unified verifiable renamed volumes & mixed-batch rejection
                def make_rw4_vol(tag, volume_meta=None):
                    obj = {
                        "version": 1,
                        "exported_at": "2026-12-16T03:00:00.000Z",
                        "profile": {"content": "分卷校验画像", "updated_at": "2026-12-16T03:00:00.000Z"},
                        "profile_revisions": [],
                        "memories": [{
                            "id": f"rw4c-{tag}", "key": f"rw4c-k-{tag}", "title": f"分卷-{tag}",
                            "content": f"正文-{tag}", "tags": ["测试"], "pinned": False,
                            "created_at": "2026-12-16T03:00:00.000Z", "updated_at": "2026-12-16T03:00:00.000Z", "deleted_at": None,
                        }],
                        "revisions": [],
                    }
                    if volume_meta is not None:
                        obj["volume"] = volume_meta
                    return json.dumps(obj, ensure_ascii=False).encode("utf-8")

                leg1 = tmp / "recall-text-001.json"
                leg2 = tmp / "recall-text-002.json"
                leg3 = tmp / "recall-text-003.json"
                leg1.write_bytes(make_rw4_vol("l1"))
                leg2.write_bytes(make_rw4_vol("l2"))
                leg3.write_bytes(make_rw4_vol("l3"))

                # Legacy 001 + 003 (missing middle 002)
                page3.set_input_files("#upload", [str(leg1), str(leg3)])
                page3.wait_for_selector("#jsonVolumeDialog[open]")
                assert "缺少第 2 卷" in (page3.locator("#jsonVolumeStatus").text_content() or "")
                page3.click("#importAllVolumes")
                wait_until(page3, lambda: "导入未完成" in (page3.locator("#jsonVolumeStatus").text_content() or ""))
                assert page3.evaluate("() => document.getElementById('jsonVolumeDialog').open") is True
                assert "全部分卷导回完成" not in (page3.locator("#toast").text_content() or "")
                page3.click("#closeJsonVolumes")

                # Legacy 001 + 002 (contiguous but unknown total)
                page3.set_input_files("#upload", [str(leg1), str(leg2)])
                page3.wait_for_selector("#jsonVolumeDialog[open]")
                page3.click("#importAllVolumes")
                wait_until(page3, lambda: "已导入所选文件，整套是否完整未知" in (page3.locator("#jsonVolumeStatus").text_content() or ""))
                assert page3.evaluate("() => document.getElementById('jsonVolumeDialog').open") is True
                assert "全部分卷导回完成" not in (page3.locator("#toast").text_content() or "")
                page3.click("#closeJsonVolumes")

                # Unified 3-part renamed out-of-order + mixed batch rejection
                u1 = tmp / "renamed_gamma.json"
                u2 = tmp / "renamed_alpha.json"
                u3 = tmp / "renamed_beta.json"
                u_bad = tmp / "renamed_other.json"
                u1.write_bytes(make_rw4_vol("u1", {"set_id": "vset-chrome-001", "part": 1, "total": 3}))
                u2.write_bytes(make_rw4_vol("u2", {"set_id": "vset-chrome-001", "part": 2, "total": 3}))
                u3.write_bytes(make_rw4_vol("u3", {"set_id": "vset-chrome-001", "part": 3, "total": 3}))
                u_bad.write_bytes(make_rw4_vol("ub", {"set_id": "vset-chrome-999", "part": 2, "total": 3}))

                page3.set_input_files("#upload", [str(u1), str(u_bad)])
                wait_until(page3, lambda: "不属于同一批次" in (page3.locator("#toast").text_content() or ""))
                assert not page3.evaluate("() => document.getElementById('jsonVolumeDialog').open")

                page3.set_input_files("#upload", [str(u3), str(u1), str(u2)])
                page3.wait_for_selector("#jsonVolumeDialog[open]")
                assert page3.locator("#jsonVolumeStatus").is_hidden()
                page3.click("#importAllVolumes")
                wait_until(page3, lambda: not page3.evaluate("() => document.getElementById('jsonVolumeDialog').open"))
                assert "全部分卷导回完成（共 3 卷" in (page3.locator("#toast").text_content() or "")
                report["checks"]["r5_rw4_volume_integrity_and_legacy"] = True

                # R5-Rework #1: Delayed split file.text() + lock AND delayed showDirectoryPicker() + close/lock
                split_sample = tmp / "late_lock_a.json"
                split_sample.write_bytes(make_rw4_vol("rw1a"))
                split_sample_b = tmp / "fresh_split_b.json"
                split_sample_b.write_bytes(make_rw4_vol("rw1b"))
                page3.evaluate("""() => {
                    window.__origFileText = File.prototype.text;
                    window.__splitHit = null;
                    window.__releaseSplit = null;
                    File.prototype.text = function() {
                        if (this.name === 'late_lock_a.json') {
                            const orig = window.__origFileText.call(this);
                            let rel;
                            const gate = new Promise(r => { rel = r; });
                            window.__releaseSplit = rel;
                            window.__splitHit = true;
                            return gate.then(() => orig);
                        }
                        return window.__origFileText.call(this);
                    };
                }""")
                page3.set_input_files("#splitUpload", str(split_sample))
                wait_until(page3, lambda: page3.evaluate("() => !!window.__splitHit"))
                page3.click("#lockScreen")
                page3.wait_for_selector("#gate:not([hidden])")
                assert not page3.evaluate("() => document.getElementById('jsonVolumeDialog').open")
                page3.evaluate("() => window.__releaseSplit && window.__releaseSplit()")
                page3.wait_for_timeout(200)
                assert not page3.evaluate("() => document.getElementById('jsonVolumeDialog').open"), "R5-RW1 Path A reopened dialog after lock!"
                assert page3.locator("#jsonVolumeList .volumeRow").count() == 0

                # Relogin -> Path B delayed directory picker + close & lock -> 0 writer ops
                page3.evaluate("() => { if (window.__origFileText) File.prototype.text = window.__origFileText; }")
                page3.fill("#token", key)
                page3.click("#enter")
                wait_until(page3, lambda: not page3.locator("#desk").is_hidden())
                page3.evaluate("""() => {
                    window.__folderOps = [];
                    window.__pickerHit = false;
                    window.__releasePicker = null;
                    window.showDirectoryPicker = () => new Promise(resolve => {
                        window.__pickerHit = true;
                        window.__releasePicker = () => resolve({
                            async getDirectoryHandle(name) {
                                window.__folderOps.push('dir:' + name);
                                return {
                                    async getFileHandle(fname) {
                                        window.__folderOps.push('file:' + fname);
                                        return {
                                            async getFile() { return { size: 0 }; },
                                            async createWritable() {
                                                window.__folderOps.push('createWritable:' + fname);
                                                return {
                                                    async write() { window.__folderOps.push('write:' + fname); },
                                                    async close() { window.__folderOps.push('close:' + fname); },
                                                    async abort() { window.__folderOps.push('abort:' + fname); }
                                                };
                                            }
                                        };
                                    }
                                };
                            }
                        });
                    });
                }""")
                page3.set_input_files("#splitUpload", str(split_sample_b))
                page3.wait_for_selector("#jsonVolumeDialog[open]")
                page3.click("#saveAllVolumesFolder")
                wait_until(page3, lambda: page3.evaluate("() => !!window.__pickerHit"))
                page3.click("#closeJsonVolumes")
                page3.click("#lockScreen")
                page3.wait_for_selector("#gate:not([hidden])")
                page3.evaluate("() => window.__releasePicker && window.__releasePicker()")
                page3.wait_for_timeout(200)
                assert page3.evaluate("() => window.__folderOps.length === 0"), f"R5-RW1 Path B wrote after close/lock: {page3.evaluate('() => window.__folderOps')}"
                report["checks"]["r5_rw1_volume_lock_and_folder_abort"] = True

                # Hold the first status response through navigation to catch a late view reset.
                held_status = []
                def hold_status(route):
                    held_status.append(route)
                page3.route("**/api/sync/status*", hold_status)
                # R5-Rework #2 & #3 on clean page3 after relogin
                page3.fill("#token", key)
                page3.click("#enter")
                wait_until(page3, lambda: not page3.locator("#desk").is_hidden())
                page3.click('button[data-view="relay"]')
                wait_until(page3, lambda: len(page3.locator("#openingPack").input_value()) > 0)

                wait_until(page3, lambda: bool(held_status))
                with page3.expect_response(lambda r: "/api/sync/status" in r.url):
                    held_status[0].continue_()
                page3.unroute("**/api/sync/status*", hold_status)
                page3.wait_for_load_state("networkidle")
                assert page3.locator("#captureInput").is_visible()
                report["checks"]["slow_status_keeps_relay"] = True

                # R5-Rework #2: Commit batch A preserves unparsed batch B in #captureInput
                batch_a = json.dumps([{"key": "demo-batch-a", "content": "原始草稿甲"}], ensure_ascii=False)
                batch_b = json.dumps([{"key": "demo-batch-b", "content": "下一批丙"}], ensure_ascii=False)
                page3.fill("#captureInput", batch_a)
                page3.click("#parseCapture")
                wait_until(page3, lambda: page3.locator("#captureList article.captureCard").count() == 1)
                page3.locator("#captureList article.captureCard button[title='调整']").click()
                page3.locator("#captureList article.captureCard .draft textarea").fill("已校对乙")
                page3.locator("#captureList article.captureCard .draft button.primary").click()
                wait_until(page3, lambda: "已校对乙" in (page3.locator("#captureList").text_content() or ""))
                page3.fill("#captureInput", batch_b)
                wait_until(page3, lambda: not page3.locator("#captureSourceNotice").is_hidden())
                assert "仅提交下方" in (page3.locator("#captureSourceNotice").text_content() or "")
                page3.click("#commitCapture")
                wait_until(page3, lambda: page3.locator("#captureList article.captureCard").count() == 0)
                assert page3.locator("#captureInput").input_value() == batch_b, "R5-RW2 cleared next unparsed batch!"
                snap_rw2 = local.local_snapshot("private/r5_empty_dest.sqlite3")
                keys_rw2 = {m["key"]: m["content"] for m in snap_rw2["memories"] if m["key"] in ("demo-batch-a", "demo-batch-b")}
                assert keys_rw2 == {"demo-batch-a": "已校对乙"}, f"R5-RW2 unexpected DB state: {keys_rw2}"
                report["checks"]["r5_rw2_capture_preserve_next_batch"] = True

                # R5-Rework #3: Conflict lookup failure never labels stale A as latest, retry fetches real B
                page3.fill("#captureInput", json.dumps([{"key": "demo-batch-a", "content": "本地冲突版 C"}], ensure_ascii=False))
                page3.click("#parseCapture")
                wait_until(page3, lambda: "本地冲突版 C" in (page3.locator("#captureList").text_content() or ""))
                req_b = urllib.request.Request(
                    f"{empty_url}/api/memories",
                    data=json.dumps({"key": "demo-batch-a", "content": "远端更新版 B"}, ensure_ascii=False).encode("utf-8"),
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Origin": empty_url},
                    method="POST",
                )
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req_b, timeout=10) as resp_b:
                    assert resp_b.status == 200
                fail_lookup_once = {"fail": True}
                def intercept_lookup(route):
                    if fail_lookup_once["fail"]:
                        fail_lookup_once["fail"] = False
                        route.fulfill(status=503, body="unavailable")
                    else:
                        route.continue_()
                page3.route("**/api/lookup", intercept_lookup)
                page3.click("#commitCapture")
                wait_until(page3, lambda: "暂时无法取得最新内容" in (page3.locator("#captureList").text_content() or ""))
                c_text = page3.locator("#captureList").text_content() or ""
                assert "本地冲突版 C" in c_text and "记忆库当前最新内容" not in c_text and "已校对乙" not in c_text, c_text
                page3.locator("#captureList button[title='重试获取最新内容']").click()
                wait_until(page3, lambda: "远端更新版 B" in (page3.locator("#captureList").text_content() or ""))
                assert "记忆库当前最新内容" in (page3.locator("#captureList").text_content() or "")
                page3.unroute("**/api/lookup", intercept_lookup)
                page3.click("#recheckCapture")
                wait_until(page3, lambda: not page3.locator("#captureList input[type='checkbox']").is_disabled())
                page3.locator("#captureList input[type='checkbox']").check()
                page3.click("#commitCapture")
                wait_until(page3, lambda: page3.locator("#captureList article.captureCard").count() == 0)
                snap_rw3 = local.local_snapshot("private/r5_empty_dest.sqlite3")
                assert next(m["content"] for m in snap_rw3["memories"] if m["key"] == "demo-batch-a") == "本地冲突版 C"
                report["checks"]["r5_rw3_conflict_lookup_fail_retry"] = True

                page3.close()
            finally:
                empty_srv.shutdown()
                empty_srv.server_close()
                empty_thread.join(3)

            # 22) Round 6 #1: System light color scheme auto-detect + theme-color meta sync + privacy light theme
            ctx_light = browser.new_context(viewport={"width": 1280, "height": 800}, color_scheme="light")
            try:
                pl = ctx_light.new_page()
                pl.goto(url, wait_until="networkidle")
                init_theme = pl.evaluate("""() => ({
                    theme: document.documentElement.dataset.theme,
                    themeColor: document.getElementById('themeColorMeta')?.getAttribute('content'),
                    colorScheme: document.getElementById('colorSchemeMeta')?.getAttribute('content')
                })""")
                assert init_theme == {"theme": "light", "themeColor": "#f1f8f6", "colorScheme": "light"}, init_theme
                pl.click("#theme")
                toggled_theme = pl.evaluate("""() => ({
                    theme: document.documentElement.dataset.theme,
                    themeColor: document.getElementById('themeColorMeta')?.getAttribute('content'),
                    colorScheme: document.getElementById('colorSchemeMeta')?.getAttribute('content')
                })""")
                assert toggled_theme == {"theme": "dark", "themeColor": "#0c1216", "colorScheme": "dark"}, toggled_theme
                pl.goto(f"{url}/privacy", wait_until="networkidle")
                priv_bg = pl.evaluate("() => getComputedStyle(document.documentElement).backgroundColor")
                assert priv_bg == "rgb(241, 248, 246)", f"privacy light bg mismatch: {priv_bg}"
                report["checks"]["r6_1_system_light_theme_and_meta"] = True
            finally:
                ctx_light.close()

            # 23) Round 6 #2-#5: Mobile sleek tag pill + pinned bar + sort/jump + history diff + markdown + batch + OAuth panel
            page4 = context.new_page()
            try:
                page4.goto(url, wait_until="networkidle")
                page4.fill("#token", key)
                page4.click("#enter")
                page4.wait_for_selector("#records article.entry")
                wait_until(page4, lambda: (page4.locator("#total").text_content() or "").endswith(" 条"))
                base_total = int((page4.locator("#total").text_content() or "0 条").split()[0])
                expected_pages = (base_total + 29) // 30

                # Verify mobile tag >=44px tap box with compact ::before pill + pinned ::before vertical bar
                page4.set_viewport_size({"width": 390, "height": 844})
                page4.wait_for_timeout(140)
                mobile_polish = page4.evaluate("""() => {
                    const card = document.querySelector('#records article.entry.pinned');
                    const tag = card?.querySelector('button.tag');
                    const tr = tag ? tag.getBoundingClientRect() : null;
                    const beforeTag = tag ? getComputedStyle(tag, '::before') : null;
                    const beforePin = card ? getComputedStyle(card, '::before') : null;
                    const asideRect = document.querySelector('.desk > aside')?.getBoundingClientRect();
                    const headRect = document.querySelector('.viewHeader')?.getBoundingClientRect();
                    const filters = document.getElementById('filters');
                    return {
                        tagH: tr ? Math.round(tr.height) : 0,
                        tagW: tr ? Math.round(tr.width) : 0,
                        tagBorderWidth: tag ? getComputedStyle(tag).borderTopWidth : '',
                        pillTop: beforeTag ? beforeTag.top : '',
                        pillBottom: beforeTag ? beforeTag.bottom : '',
                        pinWidth: beforePin ? beforePin.width : '',
                        pinTop: beforePin ? beforePin.top : '',
                        asideNoOverlap: !!(asideRect && headRect && asideRect.bottom <= headRect.top + 1),
                        filterFade: filters?.classList.contains('fadeRight') || false,
                        overflow: document.documentElement.scrollWidth - window.innerWidth
                    };
                }""")
                assert mobile_polish["tagH"] >= 44 and mobile_polish["tagW"] >= 44, mobile_polish
                assert mobile_polish["tagBorderWidth"] == "0px", mobile_polish
                assert mobile_polish["asideNoOverlap"], mobile_polish
                assert mobile_polish["pillTop"] == "8px" and mobile_polish["pillBottom"] == "8px", mobile_polish
                assert mobile_polish["pinWidth"] == "3px" and mobile_polish["pinTop"] == "14px", mobile_polish
                assert mobile_polish["overflow"] <= 1, mobile_polish
                report["checks"]["r6_2_mobile_tag_touch_and_pinned_bar"] = mobile_polish

                # Desktop 1280 dark: sort, page jump, editor tag suggestions, shortcut '?'
                page4.set_viewport_size({"width": 1280, "height": 800})
                page4.wait_for_timeout(120)
                first_default = page4.locator("#records article.entry h3").first.text_content() or ""
                page4.select_option("#sortOrder", "created_asc")
                wait_until(page4, lambda: (page4.locator("#records article.entry h3").first.text_content() or "") != first_default)
                page4.select_option("#sortOrder", "updated_desc")
                wait_until(page4, lambda: (page4.locator("#records article.entry h3").first.text_content() or "") == first_default)

                assert page4.locator("#pageJumpForm").is_visible()
                page4.fill("#pageJumpInput", "15")
                page4.click("#pageJumpBtn")
                wait_until(page4, lambda: f"第 15 / {expected_pages} 页" in (page4.locator("#pageInfo").text_content() or ""))
                page4.fill("#pageJumpInput", "1")
                page4.click("#pageJumpBtn")
                wait_until(page4, lambda: f"第 1 / {expected_pages} 页" in (page4.locator("#pageInfo").text_content() or ""))

                # Keyboard '?' opens and closes shortcut dialog
                page4.locator("#viewTitle").click()
                page4.keyboard.press("?")
                wait_until(page4, lambda: page4.evaluate("() => document.getElementById('shortcutDialog').open"))
                page4.click("#doneShortcuts")
                wait_until(page4, lambda: not page4.evaluate("() => document.getElementById('shortcutDialog').open"))

                # Editor tag suggestions + create Markdown note + update to create revision for diff
                page4.click("#create")
                wait_until(page4, lambda: page4.locator("#tagSuggestions button.tagSug").count() >= 3)
                page4.locator("#tagSuggestions button.tagSug").first.click()
                assert (page4.locator("#tags").input_value() or "").strip() != ""
                page4.fill("#title", "R6 排版与差异样例")
                page4.fill("#body", "# 复习要点\n- 第一版 **核心重点** 与 `code-v1`\n> 原始引用说明")
                page4.click("#save")
                wait_until(page4, lambda: page4.locator("#total").text_content() == f"{base_total + 1} 条")

                # Find newly created card (it is unpinned, so search for it) and edit to create a history revision
                page4.fill("#query", "R6 排版与差异样例")
                page4.locator("#search").dispatch_event("submit")
                wait_until(page4, lambda: page4.locator("#records article.entry", has_text="R6 排版与差异样例").count() >= 1)
                r6_card = page4.locator("#records article.entry", has_text="R6 排版与差异样例").first
                r6_card.locator("button", has_text="编辑").click()
                wait_until(page4, lambda: page4.evaluate("() => document.getElementById('editor').open"))
                page4.fill("#body", "# 复习要点\n- 第二版 **核心重点** 与 `code-v2`\n> 更新后引用说明\n```js\nconsole.log('recall');\n```")
                page4.click("#save")
                wait_until(page4, lambda: "code-v2" in (page4.locator("#records article.entry", has_text="R6 排版与差异样例").first.text_content() or ""))

                # Open history -> verify diff box with <del>/<ins> and screenshot
                r6_card = page4.locator("#records article.entry", has_text="R6 排版与差异样例").first
                r6_card.locator("button", has_text="历史").click()
                wait_until(page4, lambda: page4.locator("#versions .diffBox").count() >= 1)
                assert page4.locator("#versions .diffBox del").count() >= 1 and page4.locator("#versions .diffBox ins").count() >= 1
                if shot_root:
                    page4.screenshot(path=str(shot_root / "r6_history_diff.png"), full_page=False)
                page4.click("#closeHistory")

                # Toggle Markdown reading mode + search highlight inside Markdown
                page4.fill("#query", "核心重点")
                page4.locator("#search").dispatch_event("submit")
                wait_until(page4, lambda: page4.locator("#records article.entry", has_text="R6 排版与差异样例").count() >= 1)
                page4.click("#markdownToggle")
                wait_until(page4, lambda: page4.locator("#records .mdBody").count() >= 1)
                md_card = page4.locator("#records article.entry", has_text="R6 排版与差异样例").first
                if md_card.locator("button.expand").is_visible():
                    md_card.locator("button.expand").click()
                assert md_card.locator(".mdH1").count() >= 1
                assert md_card.locator("strong mark.hl").count() >= 1
                assert md_card.locator(".mdCode").count() >= 1
                if shot_root:
                    page4.screenshot(path=str(shot_root / "r6_markdown_dark.png"), full_page=False)
                page4.click("#markdownToggle")
                report["checks"]["r6_3_history_diff_and_markdown_view"] = True

                # Batch multi-select: select newly created card (while filtered to it) -> add tag -> archive
                page4.click("#batchToggle")
                wait_until(page4, lambda: page4.locator("#batchBar").is_visible())
                target_box = page4.locator("#records article.entry", has_text="R6 排版与差异样例").first.locator("input[type='checkbox']")
                target_box.check()
                wait_until(page4, lambda: page4.locator("#batchCount").text_content() == "已选 1 条")
                page4.click("#batchTag")
                wait_until(page4, lambda: page4.evaluate("() => document.getElementById('batchTagDialog').open"))
                page4.fill("#batchTagInput", "批量验签")
                page4.click("#confirmBatchTag")
                wait_until(page4, lambda: "批量验签" in (page4.locator("#records article.entry", has_text="R6 排版与差异样例").first.text_content() or ""))
                page4.once("dialog", lambda d: d.accept())
                page4.locator("#records article.entry", has_text="R6 排版与差异样例").first.locator("input[type='checkbox']").check()
                page4.click("#batchArchive")
                wait_until(page4, lambda: page4.locator("#records article.entry", has_text="R6 排版与差异样例").count() == 0)
                page4.click("#batchExit")
                page4.click("#clear")
                wait_until(page4, lambda: page4.locator("#total").text_content() == f"{base_total} 条")
                report["checks"]["r6_4_sort_jump_tags_batch_and_shortcuts"] = True

                # Transfer view OAuth panel status (local offline mode)
                page4.click("nav.rail button[data-view='transfer']")
                wait_until(page4, lambda: "本机离线服务" in (page4.locator("#oauthStatus").text_content() or ""))
                wait_until(page4, lambda: "正在核对" not in (page4.locator("#packSummary").text_content() or ""))
                assert page4.locator("#revokeOAuth").is_disabled()
                assert page4.evaluate("() => document.documentElement.scrollWidth - window.innerWidth") <= 1
                if shot_root:
                    page4.locator("#oauthPanel").scroll_into_view_if_needed()
                    page4.wait_for_timeout(120)
                    page4.screenshot(path=str(shot_root / "r6_transfer_oauth.png"), full_page=False)
                report["checks"]["r6_5_oauth_panel_local_status"] = True
            finally:
                page4.close()

            # Round 7 desktop sync UI: REAL LocalSyncBridge + REAL isolated local memory worker (zero mock bridge!)
            from sync.daemon import LocalSyncBridge
            from tests.test_sync import IsolatedLocalMemoryWorker, write_local_md

            r7_tmp = Path(tmp) / "r7_real_sync"
            r7_state = r7_tmp / "state"
            r7_inbox = r7_tmp / "inbox"
            r7_inbox.mkdir(parents=True, exist_ok=True)
            r7_local_worker = IsolatedLocalMemoryWorker()
            write_local_md(
                r7_inbox,
                "reference_r7_seed_hist.md",
                name="既有历史条目",
                key="r7-hist-unselected",
                sync_flag="allow",
                body="默认未勾选的历史记录不应被自动补传。",
            )
            write_local_md(
                r7_inbox,
                "reference_r7_seed_deny.md",
                name="明确拒绝同步",
                key="r7-deny-seed",
                sync_flag="deny",
                body="禁止上传的私密条目。",
            )
            r7_bridge = LocalSyncBridge(
                state_dir=r7_state,
                default_cloud_url=url,
                default_cloud_key=key,
                initial_overrides={
                    "local_url": r7_local_worker.base_url,
                    "inbox_dir": str(r7_inbox),
                    "receive_dir": str(r7_inbox),
                    "interval_sec": 1,
                },
            )
            srv.sync_bridge = r7_bridge
            ctx_r7 = browser.new_context(viewport={"width": 1280, "height": 800}, color_scheme="dark")
            ctx_r7.route("**/*", loopback_only)
            page7 = ctx_r7.new_page()
            try:
                page7.set_viewport_size({"width": 1280, "height": 800})
                page7.goto(url + "/", wait_until="domcontentloaded")
                page7.fill("#token", key)
                page7.click("#enter")
                # Starts unconfigured from blank state (never false green)
                wait_until(page7, lambda: page7.locator("#syncPill").is_visible() and "尚未选择共享内容" in (page7.locator("#syncPillText").text_content() or ""))
                wait_until(page7, lambda: page7.locator("#records article.entry").count() >= 1)
                assert not page7.evaluate("() => document.getElementById('syncPill').classList.contains('st-synced')")

                # Open sync dialog -> scope section auto-opens -> run real read-only preview -> approve -> start real daemon
                page7.click("#syncPill")
                wait_until(page7, lambda: page7.evaluate("() => document.getElementById('syncDialog').open"))
                wait_until(page7, lambda: page7.locator("#syncScopeSection").is_visible() and "就绪" in (page7.locator("#syncCfgStatus").text_content() or ""))
                page7.check("#syncOptInbox")
                page7.click("#syncPreviewBtn")
                wait_until(page7, lambda: page7.locator("#syncPreviewBox").is_visible() and "只读预览完成" in (page7.locator("#syncPreviewSummary").text_content() or ""))
                # Historical item is shown unchecked by default; denied item is excluded
                assert "既有历史条目" in (page7.locator("#syncPreviewLocalList").text_content() or "")
                assert "明确拒绝同步" not in (page7.locator("#syncPreviewLocalList").text_content() or "")
                page7.click("#syncApproveBtn")
                wait_until(page7, lambda: not page7.locator("#syncScopeSection").is_visible())
                # Start real background daemon -> syncs cleanly and turns green '已同步 · HH:MM'
                page7.click("#syncDaemonBtn")
                wait_until(page7, lambda: "已同步" in (page7.locator("#syncPillText").text_content() or ""), timeout=12.0)
                assert page7.evaluate("() => document.getElementById('syncPill').classList.contains('st-synced')")
                assert "本地 → 云端" in (page7.locator("#syncDialog").text_content() or "")
                assert "云端 → 本地" in (page7.locator("#syncDialog").text_content() or "")
                assert not page7.locator("#syncNowBtn").is_disabled()
                if shot_root:
                    page7.screenshot(path=str(shot_root / "r7_sync_synced_dark.png"), full_page=False)
                page7.click("#closeSyncDialog")
                assert page7.evaluate("() => document.documentElement.scrollWidth - window.innerWidth") <= 1
                if shot_root:
                    page7.screenshot(path=str(shot_root / "r7_sync_topbar_dark.png"), full_page=False)

                page7.click("#theme")
                wait_until(page7, lambda: page7.evaluate("() => document.documentElement.dataset.theme === 'light'"))
                if shot_root:
                    page7.screenshot(path=str(shot_root / "r7_sync_topbar_light.png"), full_page=False)
                page7.click("#syncPill")
                wait_until(page7, lambda: page7.evaluate("() => document.getElementById('syncDialog').open"))
                if shot_root:
                    page7.screenshot(path=str(shot_root / "r7_sync_synced_light.png"), full_page=False)
                page7.click("#closeSyncDialog")
                report["checks"]["r7_1_sync_status_synced_dark_light"] = True

                # Create a real synced record after approval, then create a real dual-side edit conflict!
                r7_cloud_ad = r7_bridge._require_engine().cloud
                conf_file = write_local_md(
                    r7_inbox,
                    "reference_r7_conflict.md",
                    name="阶段复盘计划",
                    key="shared-study-note",
                    sync_flag="allow",
                    body="第 1 周完成基础章节整理。\n每日复盘 30 分钟。",
                )
                wait_until(
                    page7,
                    lambda: r7_cloud_ad.find_by_id_or_key(business_key="shared-study-note") is not None,
                    timeout=12.0,
                )
                # Stop daemon briefly while mutating both sides so both edits land cleanly before next check
                r7_bridge.stop_daemon()
                c_base = r7_cloud_ad.find_by_id_or_key(business_key="shared-study-note")
                r7_cloud_ad.update_memory(
                    cloud_id=c_base["id"],
                    expected_updated_at=c_base["updated_at"],
                    existing_tags=list(c_base.get("tags") or []),
                    existing_pinned=bool(c_base.get("pinned", False)),
                    business_key="shared-study-note",
                    title="阶段复盘计划",
                    content="第 1 周完成基础章节整理。\n每日复盘 30 分钟，周末做模拟自测。",
                )
                write_local_md(
                    r7_inbox,
                    conf_file.name,
                    name="阶段复盘计划",
                    key="shared-study-note",
                    sync_flag="allow",
                    body="第 1 周完成基础章节整理。\n每日复盘 45 分钟，并补充错题卡片。",
                )

                page7.click("#syncPill")
                wait_until(page7, lambda: page7.evaluate("() => document.getElementById('syncDialog').open"))
                page7.click("#syncNowBtn")
                wait_until(page7, lambda: "有 1 条冲突" in (page7.locator("#syncPillText").text_content() or ""), timeout=12.0)
                page7.click("#syncReviewBtn")
                wait_until(page7, lambda: page7.locator("#syncReviewSection .syncReviewCard").count() == 1)
                assert "上次同步确认版" in (page7.locator("#syncReviewList").text_content() or "")
                assert page7.locator("#syncReviewList .diffBox").count() >= 1
                assert "有 1 条冲突" in (page7.locator("#syncStateLabel").text_content() or "")
                page7.locator("#syncReviewSection").scroll_into_view_if_needed()
                page7.wait_for_timeout(120)
                if shot_root:
                    page7.screenshot(path=str(shot_root / "r7_sync_conflict_light.png"), full_page=False)
                page7.click("#closeSyncDialog")
                page7.click("#theme")
                wait_until(page7, lambda: page7.evaluate("() => document.documentElement.dataset.theme === 'dark'"))
                page7.click("#syncPill")
                wait_until(page7, lambda: page7.evaluate("() => document.getElementById('syncDialog').open"))
                page7.locator("#syncReviewSection").scroll_into_view_if_needed()
                page7.wait_for_timeout(120)
                if shot_root:
                    page7.screenshot(path=str(shot_root / "r7_sync_conflict_dark.png"), full_page=False)
                page7.click("#closeSyncDialog")

                # Pause / Resume toggle on real LocalSyncBridge
                page7.click("#syncPill")
                page7.click("#syncPauseBtn")
                wait_until(page7, lambda: "同步已暂停" in (page7.locator("#syncPillText").text_content() or ""))
                page7.click("#syncPauseBtn")
                wait_until(page7, lambda: "有 1 条冲突" in (page7.locator("#syncPillText").text_content() or ""))
                report["checks"]["r7_2_sync_conflict_diff_and_controls"] = True

                # Lock screen MUST immediately hide sync pill, close sync dialog and clear review details
                page7.click("#closeSyncDialog")
                page7.click("#lockScreen")
                wait_until(page7, lambda: page7.locator("#gate").is_visible())
                assert not page7.locator("#syncPill").is_visible()
                assert not page7.evaluate("() => document.getElementById('syncDialog').open")
                assert page7.locator("#syncReviewList").text_content() == ""
                if shot_root:
                    page7.screenshot(path=str(shot_root / "r7_sync_locked_dark.png"), full_page=False)

                # Unmount sync bridge + stale summary -> MUST show stale/unknown, NEVER false green
                r7_bridge.close()
                srv.sync_bridge = None
                stale_ts = "2026-12-01T00:00:00.000Z"
                req_put = urllib.request.Request(
                    url + "/api/sync/status",
                    data=json.dumps({
                        "schema_version": 1,
                        "state": "synced",
                        "mode": "summary",
                        "paused": False,
                        "pair_label": "过期摘要测试",
                        "scope_summary": "仅同步指定入口",
                        "updated_at": stale_ts,
                        "stale_after_sec": 120,
                        "last_check_at": stale_ts,
                        "last_success_at": stale_ts,
                        "local_to_cloud": {"scope_label": "收件箱", "complete": True},
                        "cloud_to_local": {"scope_label": "共享同步", "complete": True},
                    }).encode("utf-8"),
                    headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                    method="PUT",
                )
                with urllib.request.urlopen(req_put, timeout=5) as resp:
                    assert resp.status == 200
                page7.fill("#token", key)
                page7.click("#enter")
                wait_until(page7, lambda: page7.locator("#syncPill").is_visible())
                assert page7.locator("#syncPillText").text_content() in ("状态已过期", "本机状态未知")
                assert not page7.evaluate("() => document.getElementById('syncPill').classList.contains('st-synced')")
                report["checks"]["r7_3_sync_lock_wipe_and_stale_guard"] = True
            finally:
                r7_bridge.close()
                r7_local_worker.close()
                srv.sync_bridge = None
                page7.close()
                ctx_r7.close()

            ctx_rm.close()
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(3)
        shutil.rmtree(tmp, ignore_errors=True)
    return report


def main():
    parser = argparse.ArgumentParser(description="Run isolated Chrome regression tests for Recall.")
    parser.add_argument("--chrome", default=None, help="Path to Chrome/Chromium executable")
    parser.add_argument("--screenshots", default=None, help="Optional output directory for screenshots")
    args = parser.parse_args()
    chrome = find_chrome(args.chrome)
    result = run_suite(chrome, args.screenshots)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
