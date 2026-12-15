"""Validate the shipped source files without importing or running application code."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
import zlib
from html import unescape
from html.parser import HTMLParser

if sys.version_info >= (3, 11):
    import tomllib

ROOT = Path(__file__).resolve().parents[1]
GUIDE = "开始使用.html"

# Only inspect the public release files. Never traverse a cache or a user's backups.
SOURCES = (
    "worker.js", "lib/common.js", "lib/oauth.js", "lib/storage.js", "lib/media.js", "tests/worker.test.mjs",
    "local.py", "tests/test_local.py", "tests/validate.py",
    GUIDE, "web/console.html", "web/privacy.html", "web/manifest.webmanifest", "web/icon.svg",
    "package.json", "wrangler.toml", "tools.json", "pack/openapi.json", "pack/seed.json", "schema.sql",
    "pack/gpt-instructions.txt", "pack/custom-instructions.txt",
    "pack/handoff.md", "pack/MEMORY_FOR_GPT.md",
)
BINARY_ASSETS = ("web/icon-192.png", "web/icon-512.png")
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
OPERATIONS = {
    "bootstrap": ("get", "/api/bootstrap"),
    "searchMemories": ("get", "/api/memories"),
    "saveMemory": ("post", "/api/memories"),
    "deleteMemory": ("delete", "/api/memories/{id}"),
    "getProfile": ("get", "/api/profile"),
    "updateProfile": ("put", "/api/profile"),
    "listProfileRevisions": ("get", "/api/profile/revisions"),
    "listRevisions": ("get", "/api/memories/{id}/revisions"),
    "importMemories": ("post", "/api/import"),
    "exportMemories": ("get", "/api/export"),
}
MCP_TOOLS = set(OPERATIONS) - {"listRevisions", "listProfileRevisions", "importMemories", "exportMemories"}


def check(condition, message):
    if not condition:
        raise ValueError(message)


def read(name):
    source = ROOT / name
    check(source.resolve() == source and source.is_file(), f"{name} 缺失或路径异常")
    text = source.read_text(encoding="utf-8")
    check(text.strip(), f"{name} 是空文件")
    return text


def parse_json(source):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            check(key not in obj, f"JSON 键重复 {key}")
            obj[key] = value
        return obj

    def invalid(value):
        raise ValueError(f"JSON 包含非法数值 {value}")

    return json.loads(source, object_pairs_hook=unique, parse_constant=invalid)


def check_js(node, name, source, mode="module"):
    env = dict(os.environ, NODE_DISABLE_COMPILE_CACHE="1")
    env.pop("NODE_COMPILE_CACHE", None)
    env.pop("NODE_OPTIONS", None)
    result = subprocess.run(
        [node, "--check", "--input-type=" + mode], cwd=ROOT, env=env, timeout=30,
        input=source, capture_output=True, encoding="utf-8", errors="replace",
    )
    check(result.returncode == 0, f"{name} 未通过 JavaScript 语法检查\n{result.stderr}")
    check(not result.stderr.strip(), f"{name} 语法检查产生警告\n{result.stderr}")


class Markup(HTMLParser):
    def __init__(self, name):
        super().__init__()
        self.name = name
        self.stack = []
        self.ids = set()
        self.references = set()
        self.scripts = []
        self.roots = []
        self.meta = {}
        self.links = {}
        self.policies = []

    def require(self, result, message):
        check(result, f"{self.name} 第 {self.getpos()[0]} 行，{message}")

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        self.require(len(values) == len(attrs), f"<{tag}> 属性重复")
        self.require(not any(key.startswith("on") for key in values), f"<{tag}> 包含内联事件")
        self.require(tag not in {"base", "iframe", "embed", "object"}, f"不允许嵌入 <{tag}>")
        self.require("style" not in values, "内联样式属性会被 CSP 拦截")
        if tag == "meta":
            if values.get("name"):
                self.meta[values["name"]] = values.get("content", "")
            if (values.get("http-equiv") or "").lower() == "content-security-policy":
                self.policies.append(values["content"])
        if tag == "link":
            self.links[values.get("rel")] = values.get("href")
        if values.get("target") == "_blank":
            self.require({"noopener", "noreferrer"}.intersection((values.get("rel") or "").split()),
                         "新窗口链接缺少隔离保护")
        for key in ("href", "xlink:href", "src", "action", "formaction"):
            url = re.sub(r"[\x00-\x20]+", "", values.get(key) or "")
            self.require(not re.match(r"(?:javascript|data|vbscript):", url, re.I), "链接包含不安全协议")
        if not self.stack:
            self.roots.append(tag)
        if "id" in values:
            identifier = values["id"]
            self.require(identifier and not re.search(r"\s", identifier), "无效 id")
            self.require(identifier not in self.ids, f"id 重复 {identifier}")
            self.ids.add(identifier)
        for attr in ("for", "aria-labelledby", "aria-describedby", "aria-controls", "data-copy", "data-open"):
            if values.get(attr):
                self.references.update(values[attr].split())
        href = values.get("href") or ""
        if href.startswith("#") and len(href) > 1:
            self.references.add(href[1:])
        if tag == "script":
            self.require("src" not in values, "发现外部脚本")
            mode = "module" if values.get("type") == "module" else "commonjs"
            self.scripts.append((mode, []))
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.require(tag in VOID or "svg" in self.stack or tag == "svg", f"<{tag}> 不允许自闭合")
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        self.require(self.stack and self.stack[-1] == tag, f"</{tag}> 与前面的标签不匹配")
        self.stack.pop()

    def handle_data(self, data):
        if self.stack and self.stack[-1] == "script":
            self.scripts[-1][1].append(data)

    def validate(self, node, source):
        self.feed(source)
        self.close()
        self.require(not self.stack, f"未闭合的标签 {self.stack}")
        self.require(self.roots == ["html"], "应有一个 html 根元素")
        self.require("width=device-width" in self.meta.get("viewport", ""), "缺少移动端视口设置")
        if self.name == GUIDE:
            self.require({"relayGuide", "capturePrompt", "syncUp", "syncDown", "testDomain", "testKey",
                          "fallback", "manual"} <= self.ids, "指南缺少接力、同步、连接或手动复制控件")
            self.validate_policy(source)
        elif self.name == "web/console.html":
            self.require({"relay", "relayScope", "relayFilter", "openingPack", "copyExtractPrompt", "captureInput",
                          "parseCapture", "captureList", "captureSummary", "commitCapture", "profileHistoryBtn",
                          "manualDialog", "manualText"} <= self.ids, "控制台接力、画像历史或复制功能缺失")
            self.require(self.links.get("manifest") == "/manifest.webmanifest"
                         and self.links.get("icon") == "/icon.svg"
                         and self.meta.get("apple-mobile-web-app-capable") == "yes"
                         and self.meta.get("theme-color") == "#0c1216", "控制台 PWA 标签不完整")
            self.require(len(self.scripts) == source.count("<script>") == 1, "控制台脚本须匹配服务端 nonce 注入规则")
        else:
            self.require(not self.scripts, "隐私政策应为静态页面")
        for index, (mode, parts) in enumerate(self.scripts, 1):
            code = "".join(parts)
            self.require(code.strip(), "内联脚本为空")
            self.require(not re.search(r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|eval|document\.write(?:ln)?"
                                       r"|localStorage|sessionStorage|indexedDB)\b", code),
                         "请核查脚本中的动态 HTML、动态执行或本机持久化")
            check_js(node, f"{self.name} script {index}", code, mode)
            self.references.update(re.findall(r"""(?:\$|getElementById)\(["']([\w-]+)["']\)""", code))
        self.require(self.references <= self.ids, f"找不到引用的 id {self.references - self.ids}")

    def validate_policy(self, source):
        self.require(len(self.policies) == 1, "指南应包含一条 CSP")
        self.require(source.index(self.policies[0]) < source.index("<style>") < source.index("<script>"),
                     "CSP 必须先于样式和脚本")
        policy = {}
        for entry in self.policies[0].split(";"):
            if entry.strip():
                name, *values = entry.split()
                self.require(name not in policy, f"CSP 指令重复 {name}")
                policy[name] = values
        for name in ("default-src", "base-uri", "form-action", "object-src"):
            self.require(policy.get(name) == ["'none'"], f"指南 CSP 缺少 {name} 限制")
        self.require(set(policy.get("connect-src", [])) == {"https:", "http://localhost:*", "http://127.0.0.1:*"},
                     "指南只允许访问 HTTPS 和本机回环地址")
        for tag in ("style", "script"):
            blocks = re.findall(fr"<{tag}>(.*?)</{tag}>", source, re.S)
            self.require(len(blocks) == 1, f"指南应只有一段 {tag}")
            digest = hashlib.sha256(blocks[0].encode("utf-8")).digest()
            expected = "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"
            self.require(policy.get(tag + "-src") == [expected], f"指南 {tag} 的 CSP 哈希应为 {expected}")
        self.require(not any(k.endswith(("-attr", "-elem")) for k in policy), "指南不得覆盖脚本和样式限制")


def validate_png(name, size):
    path = ROOT / name
    check(path.resolve() == path and path.is_file(), f"{name} 缺失或路径异常")
    data = path.read_bytes()
    check(data.startswith(b"\x89PNG\r\n\x1a\n"), f"{name} 的 PNG 签名无效")
    index = 8
    chunks = []
    while index + 12 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, index)
        end = index + 8 + length
        check(end + 4 <= len(data), f"{name} 的 PNG 数据块不完整")
        check(zlib.crc32(data[index + 4:end]) == struct.unpack_from(">I", data, end)[0],
              f"{name} 的 PNG 校验和错误")
        if kind == b"IHDR":
            check(length == 13 and struct.unpack_from(">II", data, index + 8) == (size, size),
                  f"{name} 尺寸不符")
        chunks.append(kind)
        index = end + 4
    check(index == len(data) and chunks and chunks[0] == b"IHDR" and b"IDAT" in chunks
          and chunks[-1] == b"IEND", f"{name} 的 PNG 结构不完整")


def validate_pwa(files, manifest):
    check(all(manifest.get(k) == "/" for k in ("id", "start_url", "scope"))
          and manifest.get("display") == "standalone" and manifest.get("short_name")
          and manifest.get("theme_color") == manifest.get("background_color") == "#0c1216",
          "PWA manifest 地址、独立窗口或主题设置不符")
    icons = {item["src"]: item for item in manifest["icons"]}
    check(len(icons) == len(manifest["icons"]) == 3, "PWA 图标清单有遗漏或重复")
    for name, size in zip(BINARY_ASSETS, (192, 512)):
        item = icons[name[3:]]
        check(item["type"] == "image/png" and item["sizes"] == f"{size}x{size}"
              and "any" in item["purpose"].split(), f"{name} 的 manifest 声明有误")
        validate_png(name, size)
    check(icons["/icon.svg"]["type"] == "image/svg+xml" and icons["/icon.svg"]["sizes"] == "any",
          "SVG 的 manifest 声明有误")
    svg = ET.fromstring(files["web/icon.svg"])
    check(svg.tag == "{http://www.w3.org/2000/svg}svg" and svg.get("viewBox") == "0 0 512 512", "SVG 画布不符")
    for node in svg.iter():
        check(node.tag.split("}")[-1] in {"svg", "title", "defs", "linearGradient", "stop", "rect", "g", "path"}
              and not any(key.lower().startswith("on") or key.endswith("href") for key in node.attrib),
              "PWA 图标包含非预期元素或嵌入内容")
    for name in ("worker.js", "local.py"):
        check("'unsafe-inline'" not in files[name] and "'unsafe-eval'" not in files[name], f"{name} 的 CSP 过宽")
        for policy in ("default-src 'none'", "connect-src 'self'", "manifest-src 'self'",
                       "img-src 'self' data:", "frame-ancestors 'none'"):
            check(policy in files[name], f"{name} 的 CSP 缺少 {policy}")


def validate_release(files, pkg):
    check(pkg.get("private") is True and pkg.get("type") == "module" and not pkg.get("dependencies"),
          "package.json 必须为私有 ES 模块，运行时不依赖外部包")
    scripts = {"validate": "python -B tests/validate.py", "test:worker": "node tests/worker.test.mjs",
               "test:local": "python -B -m unittest discover -s tests -p test_local.py -v",
               "deploy": "npx wrangler deploy", "db:create": "npx wrangler d1 create",
               "secret:put": "npx wrangler secret put MEMORY_API_KEY"}
    for name, command in scripts.items():
        check(pkg["scripts"].get(name, "").startswith(command), f"package.json 缺少或误配脚本 {name}")
    config = files["wrangler.toml"]
    if sys.version_info >= (3, 11):
        tomllib.loads(config)
    check(re.search(r'(?m)^main\s*=\s*"worker\.js"\s*$', config)
          and re.search(r'(?m)^\[\[d1_databases\]\]\s+binding\s*=\s*"DB"', config),
          "Wrangler 入口或 D1 绑定不符")
    check(not re.search(r"(?m)^\s*MEMORY_API_KEY\s*=", config), "不得在部署配置中写入密钥")
    rules = {}
    for section in config.split("[[rules]]")[1:]:
        kind = re.search(r'(?m)^type\s*=\s*"(\w+)"', section)
        globs = re.search(r"(?m)^globs\s*=\s*(\[.*\])", section)
        check(kind and globs and re.search(r"(?m)^fallthrough\s*=\s*true\s*$", section),
              "Wrangler 资源规则不完整")
        for pattern in parse_json(globs[1]):
            check(pattern not in rules, "Wrangler 资源规则重复")
            rules[pattern] = kind[1]
    assets = {"web/console.html", "web/privacy.html", "web/icon.svg", "web/manifest.webmanifest",
              "schema.sql", *BINARY_ASSETS}
    imports = set()
    for name in ("worker.js", "lib/storage.js", "lib/common.js", "lib/oauth.js", "lib/media.js"):
        for ref in re.findall(r"""(?m)^import\s+.*?from\s+['"]([^'"]+)['"]""", files[name]):
            path = (ROOT / name).parent.joinpath(ref).resolve().relative_to(ROOT).as_posix()
            check(path in assets or path in {"lib/storage.js", "lib/common.js", "lib/oauth.js", "lib/media.js",
                                            "tools.json", "pack/openapi.json"}, f"Worker 非预期导入 {path}")
            imports.add(path)
    check(assets <= imports, f"Worker 缺少资源 {assets - imports}")
    for name in assets:
        want = "Data" if name in BINARY_ASSETS else "Text"
        check(rules.get("**/*" + Path(name).suffix) == want, f"Wrangler 应将 {name} 打包为 {want}")


def resolve(spec, ref):
    check(isinstance(ref, str) and ref.startswith("#/"), f"不支持外部引用 {ref}")
    item = spec
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        item = item[int(part) if isinstance(item, list) else part]
    check(isinstance(item, dict), f"无效的结构引用 {ref}")
    return item


def references(value):
    if isinstance(value, list):
        for item in value:
            yield from references(item)
    elif isinstance(value, dict):
        for key, child in value.items():
            if key == "$ref":
                yield child
            yield from references(child)


def validate_api(spec, tools):
    check(spec["openapi"] == "3.1.0", "OpenAPI 版本不符")
    check(spec["servers"][0]["url"].startswith("https://"), "服务地址须为 HTTPS")
    check({"bearerAuth": []} in spec["security"], "缺少全局 Bearer 鉴权")
    scheme = spec["components"]["securitySchemes"]["bearerAuth"]
    check(scheme["type"] == "http" and scheme["scheme"] == "bearer", "Bearer 配置不符")
    refs = list(references(spec))
    for ref in refs:
        resolve(spec, ref)
    operations = {}
    for path, routes in spec["paths"].items():
        for method, operation in routes.items():
            name = operation["operationId"]
            check(name not in operations and OPERATIONS.get(name) == (method, path), f"操作映射错误 {name}")
            confirm = method != "get" or name == "exportMemories"
            check(operation.get("x-openai-isConsequential") is confirm, f"确认策略错误 {name}")
            check("200" in operation["responses"], f"缺少成功响应 {name}")
            operations[name] = operation
    check(set(operations) == set(OPERATIONS), "缺少 REST 操作")
    schemas = spec["components"]["schemas"]
    backup = schemas["Backup"]
    check(backup["properties"]["profile_revisions"]["items"] == {"$ref": "#/components/schemas/ProfileRevision"}
          and "profile_revisions" not in backup["required"], "旧版备份必须允许省略画像历史")
    for name in ("SaveInput", "ProfileInput"):
        guard = schemas[name]["properties"]["expected_updated_at"]
        check(set(guard["type"]) == {"null", "string"} and guard["format"] == "date-time",
              f"{name} 应允许使用时间戳或 null 防止并发覆盖")
    check(any(p["name"] == "expected_updated_at" and p["in"] == "query" and not p.get("required")
              and p["schema"].get("format") == "date-time" for p in operations["deleteMemory"]["parameters"]),
          "归档操作缺少可选的并发版本校验")
    check(len(tools) == len(MCP_TOOLS) and {tool["name"] for tool in tools} == MCP_TOOLS, "MCP 工具清单不符")
    for tool in tools:
        name = tool["name"]
        op = operations[name]
        readonly = OPERATIONS[name][0] == "get"
        check(tool["annotations"]["readOnlyHint"] is readonly, f"MCP 读写标记错误 {name}")
        if "requestBody" in op:
            ref = op["requestBody"]["content"]["application/json"]["schema"]["$ref"]
            expected = resolve(spec, ref)
        else:
            params = op.get("parameters", [])
            expected = {"type": "object", "additionalProperties": False,
                        "properties": {p["name"]: p["schema"] for p in params}}
            required = [p["name"] for p in params if p.get("required")]
            if required:
                expected["required"] = required
        check(tool["inputSchema"] == expected, f"MCP 与 REST 入参不一致 {name}")
    return len(refs)


def validate_pack(files, spec, seed):
    guide = files[GUIDE]
    for name, expected in (("SCHEMA", spec), ("INSTRUCTIONS", files["pack/gpt-instructions.txt"])):
        match = re.search(r"^const " + name + r"\s*=\s*(.+);$", guide, re.M)
        check(match and parse_json(match[1]) == expected, f"指南中的 {name} 与源文件不一致")
    match = re.search(r"^\s*const EXTRACT_PROMPT\s*=\s*(.+);$", files["web/console.html"], re.M)
    prompt = parse_json(match[1]) if match else ""
    preview = re.search(r'<pre\b[^>]*\bid="capturePrompt"[^>]*>(.*?)</pre>', guide, re.S)
    check(prompt and preview and unescape(preview[1]) == prompt and "> " + prompt in files["pack/handoff.md"],
          "控制台、指南和换号接力包的增量提取口令不一致")
    portrait = files["pack/custom-instructions.txt"].strip()
    check(len(portrait) < 1500 and portrait in guide, "自定义指令过长或与指南不一致")
    check(seed["version"] == 1 and seed["profile"]["content"].strip(), "种子包缺少画像或版本不符")
    records = seed["memories"]
    check(records and len({row["key"] for row in records}) == len(records), "种子记忆为空或标识重复")
    for row in records:
        check(row["content"].strip() and type(row["pinned"]) is bool and isinstance(row["tags"], list),
              "种子记忆字段缺失或类型错误")
    return len(portrait)


def validate_sql(source):
    db = sqlite3.connect(":memory:")
    try:
        parts = re.split(r"\n\s*\n", source.strip())
        for _ in range(2):
            for statement in parts:
                db.execute(statement)
        check(db.execute("SELECT COUNT(*) FROM profile").fetchone()[0] == 1, "画像表初始化不符合预期")
        db.execute("UPDATE profile SET content='v1', updated_at='2026-01-01T00:00:00.000Z' WHERE id=1")
        db.execute("UPDATE profile SET content='v1' WHERE id=1")
        check(not db.execute("SELECT 1 FROM profile_revisions").fetchone(), "空白或未变化的画像不应生成历史")
        db.execute("UPDATE profile SET content='v2', updated_at='2026-01-02T00:00:00.000Z' WHERE id=1")
        prev_profile = db.execute("SELECT content,updated_at FROM profile_revisions").fetchall()
        check(prev_profile == [("v1", "2026-01-01T00:00:00.000Z")], "更新画像时未保留旧版及原始时间")
        db.execute("SAVEPOINT profile_test")
        db.execute("UPDATE profile SET content='' WHERE id=1")
        check(db.execute("SELECT COUNT(*) FROM profile_revisions").fetchone()[0] == 2, "清空画像时未生成历史")
        db.execute("ROLLBACK TO profile_test")
        db.execute("RELEASE profile_test")
        check(db.execute("SELECT content FROM profile WHERE id=1").fetchone() == ("v2",)
              and db.execute("SELECT content,updated_at FROM profile_revisions").fetchall() == prev_profile,
              "事务回滚后画像与历史不一致")
        db.execute("INSERT INTO memories (id,dedupe,title,content,tags,pinned,created_at,updated_at)"
                   " VALUES('sample','sample','sample','before','[]',0,'1','1')")
        db.execute("UPDATE memories SET content='after', updated_at='2' WHERE id='sample'")
        previous = db.execute("SELECT content FROM memory_revisions WHERE id='sample'").fetchone()
        check(previous == ("before",), "更新记忆时未生成历史版本")
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description="只读检查拾忆交付文件")
    parser.add_argument("--node", default=shutil.which("node"), help="指定 Node.js 可执行文件")
    node = parser.parse_args().node
    check(node, "未找到 Node.js，请使用 --node 指定路径")
    files = {name: read(name) for name in SOURCES}
    parsed = {}
    counts = {"JavaScript": 0, "Python": 0, "HTML": 0, "JSON": 0, "内联脚本": 0}
    for name, source in files.items():
        try:
            if name.endswith((".js", ".mjs")):
                check_js(node, name, source)
                counts["JavaScript"] += 1
            elif name.endswith(".py"):
                compile(source, name, "exec")
                counts["Python"] += 1
            elif name.endswith(".html"):
                doc = Markup(name)
                doc.validate(node, source)
                counts["HTML"] += 1
                counts["内联脚本"] += len(doc.scripts)
            elif name.endswith((".json", ".webmanifest")):
                parsed[name] = parse_json(source)
                counts["JSON"] += 1
        except (SyntaxError, ValueError) as exc:
            raise ValueError(f"{name} 检查失败\n{exc}") from exc
    validate_release(files, parsed["package.json"])
    validate_pwa(files, parsed["web/manifest.webmanifest"])
    spec = parsed["pack/openapi.json"]
    refs = validate_api(spec, parsed["tools.json"])
    size = validate_pack(files, spec, parsed["pack/seed.json"])
    validate_sql(files["schema.sql"])
    print("语法与结构检查通过，" + "、".join(f"{key} {n}" for key, n in counts.items()))
    print("指南 CSP 哈希、接力口令、移动端图标、Wrangler 资源规则和模块配置验证通过。")
    print(f"OpenAPI 的 {len(OPERATIONS)} 个操作、{refs} 处引用及 {len(MCP_TOOLS)} 个 MCP 工具一致。")
    print(f"指南与配置包一致，自定义指令 {size} 字符。SQLite 重复建表和版本触发器验证通过。")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, IndexError, TypeError, OSError, ET.ParseError, sqlite3.Error, subprocess.SubprocessError) as exc:
        sys.exit(f"验收失败，{exc}")
