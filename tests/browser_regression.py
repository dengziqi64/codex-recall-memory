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
            page.on("dialog", lambda d: d.accept())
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
