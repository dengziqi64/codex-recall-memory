"""Generic local curated memory service adapter adhering strictly to safety & honesty rules.

Protocol contract (standard loopback HTTP JSON worker):
- GET  /health         -> {"healthy": true}
- POST /search/memory  -> relevance search (top_k <= 50), NOT full enumeration
- POST /get_full       -> fetch chunk full content by chunk doc_id
- POST /remember       -> write curated memory markdown & index immediately;
                          returns 200 {ok, path, action, doc_id} or 202 {status: "write_in_flight"}

Capability boundaries:
1. No full-list/cursor HTTP endpoint is assumed for local memories.
2. POST /remember on an existing filename/slug may append instead of safely replacing.
   Therefore supports_in_place_update = False and existing-record updates require review.
3. Never touches any external tool's internal SQLite DBs, never triggers /reindex or /forget.
4. Missing or unreadable configured directories fail verification (complete = False) instead
   of being silently treated as empty directories.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .canonical import canonical_text, canonical_title, content_fingerprint, normalize_business_key, safe_slug
from .recall_adapter import SyncAdapterError

FRONTMATTER_RE = re.compile(r"^---\n([\s\S]*?)\n---\n?")
SYNC_KEY_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
DEFAULT_LOCAL_TOKEN_HEADER = "x-local-memory-worker-token"


@dataclass
class LocalScanResult:
    items: list[dict[str, Any]]
    complete: bool
    reason: str = ""
    unreadable_count: int = 0
    scope_dirs: list[str] = field(default_factory=list)
    inaccessible_sources: list[str] = field(default_factory=list)


def parse_markdown_memory(raw_text: str, file_path: Path, *, project_id: str, from_inbox: bool) -> dict[str, Any]:
    """Parse a local curated memory markdown file without altering its body."""
    normalized = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    fm: dict[str, str] = {}
    body = normalized
    match = FRONTMATTER_RE.match(normalized)
    if match:
        # Accept a conservative, flat subset of markdown front matter.
        for line in match.group(1).splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            m = SYNC_KEY_LINE_RE.fullmatch(line.strip())
            if not m or line[0].isspace():
                fm["_invalid"] = "1"
                continue
            field, value = m[1].lower(), m[2].strip()
            if field in fm:
                fm["_invalid"] = "1"
            if field in {"sync", "recall_sync", "share", "sync_allow", "visibility", "privacy", "tags"}:
                value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
                if field != "tags" and value[:1] in ('"', "'"):
                    if len(value) < 2 or value[-1] != value[0]:
                        fm["_invalid"] = "1"
                    value = value[1:-1]
                if field == "tags" and (not value or value.startswith("[") != value.endswith("]")):
                    fm["_invalid"] = "1"
            fm[field] = value
        body = normalized[match.end() :]

    stem = file_path.stem
    mem_type = fm.get("type") or (stem.split("_", 1)[0] if "_" in stem else "reference")
    title = canonical_title(fm.get("name") or fm.get("title") or stem)
    raw_key = fm.get("key") or fm.get("sync_key") or fm.get("recall_key") or fm.get("slug") or ""
    business_key = normalize_business_key(raw_key)

    tags: list[str] = []
    raw_tags = fm.get("tags") or ""
    if raw_tags:
        cleaned = raw_tags.strip("[]")
        tags = [t.strip().strip("'\"") for t in re.split(r"[,，;；]", cleaned) if t.strip().strip("'\"")]

    stat = file_path.stat()
    body_clean = canonical_text(body)
    c_hash = content_fingerprint(body_clean)
    local_id = hashlib.sha256(str(file_path.resolve()).lower().encode("utf-8")).hexdigest()[:24]
    version = f"{stat.st_mtime_ns}:{stat.st_size}:{c_hash[:16]}"
    return {
        "local_id": local_id,
        "file_name": file_path.name,
        "file_stem": stem,
        "abs_path": str(file_path),
        "project_id": project_id,
        "from_inbox": from_inbox,
        "memory_type": mem_type,
        "business_key": business_key,
        "title": title,
        "description": fm.get("description") or "",
        "content": body_clean,
        "content_hash": c_hash,
        "tags": tags,
        "frontmatter": fm,
        "version": version,
        "mtime_epoch": int(stat.st_mtime),
        "doc_id": f"memory:{stem}",
    }


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LocalMemoryAdapter:
    """Adapter for a loopback local memory HTTP worker + explicitly authorized markdown folders."""

    supports_in_place_update = False
    supports_full_list_api = False

    def __init__(
        self,
        worker_base: str,
        *,
        worker_token: str | None = None,
        worker_token_path: Path | None = None,
        worker_token_header: str = DEFAULT_LOCAL_TOKEN_HEADER,
        service_label: str = "本地记忆库",
        inbox_dir: Path | None = None,
        receive_dir: Path | None = None,
        project_dirs: Mapping[str, Path] | None = None,
        timeout: float = 10.0,
        transport: Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, dict[str, str], bytes]] | None = None,
    ) -> None:
        self.worker_base = worker_base.rstrip("/")
        if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[0-9]{1,5}", self.worker_base):
            raise ValueError("请指定带端口的本机 HTTP 回环地址。")
        if not 1 <= int(self.worker_base.rsplit(":", 1)[1]) <= 65535:
            raise ValueError("本机服务端口无效。")
        self._explicit_token = worker_token
        self.worker_token_path = Path(worker_token_path) if worker_token_path else None
        self.worker_token_header = (worker_token_header or DEFAULT_LOCAL_TOKEN_HEADER).strip()
        self.service_label = (service_label or "本地记忆库").strip()
        self.inbox_dir = Path(inbox_dir) if inbox_dir else None
        self.receive_dir = Path(receive_dir) if receive_dir else (Path(inbox_dir) if inbox_dir else None)
        self.project_dirs: dict[str, Path] = {k: Path(v) for k, v in (project_dirs or {}).items()}
        self.timeout = timeout
        self._transport = transport

    def available_project_ids(self) -> list[str]:
        return sorted(self.project_dirs.keys())

    def _read_token(self) -> str:
        if self._explicit_token is not None:
            return self._explicit_token.strip()
        if self.worker_token_path and self.worker_token_path.is_file():
            try:
                return self.worker_token_path.read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return ""

    def _http(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> tuple[int, Any]:
        url = self.worker_base + path
        headers: dict[str, str] = {"Accept": "application/json"}
        token = self._read_token()
        if token:
            headers[self.worker_token_header] = token
        raw_body: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(dict(body), ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        if self._transport is not None:
            status, _resp_headers, resp_bytes = self._transport(method, path, headers, raw_body, self.timeout)
        else:
            req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects())
            try:
                with opener.open(req, timeout=self.timeout) as resp:
                    status = int(resp.status)
                    resp_bytes = resp.read()
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                resp_bytes = exc.read()
                exc.close()
            except TimeoutError as exc:
                raise SyncAdapterError(
                    "local_timeout",
                    f"连接{self.service_label}超时",
                    ambiguous_write=(method == "POST" and path == "/remember"),
                ) from exc
            except (urllib.error.URLError, OSError) as exc:
                raise SyncAdapterError(
                    "local_offline",
                    f"{self.service_label}服务未响应",
                    ambiguous_write=(method == "POST" and path == "/remember"),
                ) from exc

        parsed: Any = None
        if resp_bytes:
            try:
                parsed = json.loads(resp_bytes.decode("utf-8"))
            except ValueError:
                parsed = None

        if status in (401, 403):
            raise SyncAdapterError("local_auth_failed", f"{self.service_label}本机认证失败，请核对连接权限", status=status)
        if status == 202:
            return status, parsed or {"status": "write_in_flight"}
        if status == 200:
            if parsed is None:
                raise SyncAdapterError("local_invalid_response", f"{self.service_label}返回了无效 JSON", status=status)
            return status, parsed
        if status == 404:
            raise SyncAdapterError("not_found", f"{self.service_label}记录不存在", status=status)
        if status >= 500:
            raise SyncAdapterError(
                "local_server_error",
                f"{self.service_label}服务端异常（HTTP {status}）",
                status=status,
                ambiguous_write=(method == "POST" and path == "/remember"),
            )
        raise SyncAdapterError("local_http_error", f"{self.service_label}请求失败（HTTP {status}）", status=status)

    def health(self) -> bool:
        try:
            status, body = self._http("GET", "/health")
            return status == 200 and isinstance(body, Mapping) and body.get("healthy") is True
        except SyncAdapterError:
            return False

    def search_memory(self, query: str, *, top_k: int = 10) -> list[dict[str, Any]]:
        _status, body = self._http("POST", "/search/memory", {"query": query, "top_k": max(1, min(50, top_k))})
        results = body.get("results") if isinstance(body, Mapping) else None
        return [r for r in results if isinstance(r, dict)] if isinstance(results, list) else []

    def get_full(self, doc_id: str) -> dict[str, Any] | None:
        try:
            _status, body = self._http("POST", "/get_full", {"doc_id": doc_id})
            return dict(body) if isinstance(body, Mapping) else None
        except SyncAdapterError as exc:
            if exc.code == "not_found":
                return None
            raise

    def scan_local_memories(
        self,
        *,
        allow_inbox: bool = True,
        enabled_projects: Sequence[str] = (),
        include_receive_dir: bool = True,
    ) -> LocalScanResult:
        """Scan ONLY explicitly authorized markdown directories (inbox + enabled project dirs).

        Missing or unreadable configured directories NEVER silently pass as empty folders:
        they set complete=False and list inaccessible_sources so the engine never reports synced.
        """
        targets: list[tuple[str, Path | None, bool, bool]] = []
        # Tuple: (label, path, from_inbox, required_must_exist)
        if allow_inbox:
            targets.append(("inbox", self.inbox_dir, True, True))
        if include_receive_dir and self.receive_dir is not None:
            same_as_inbox = self.inbox_dir is not None and self.receive_dir.resolve() == self.inbox_dir.resolve()
            if not same_as_inbox:
                targets.append(("recall_shared", self.receive_dir, True, False))
        for proj in enabled_projects:
            targets.append((proj, self.project_dirs.get(proj), False, True))

        items: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        unreadable = 0
        scope_names: list[str] = []
        inaccessible: list[str] = []

        for proj_id, directory, from_inbox, required in targets:
            scope_names.append(proj_id)
            if directory is None:
                if required:
                    inaccessible.append(proj_id)
                    unreadable += 1
                continue
            if not directory.exists() or not directory.is_dir():
                if required:
                    inaccessible.append(proj_id)
                    unreadable += 1
                continue
            try:
                entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                inaccessible.append(proj_id)
                unreadable += 1
                continue
            for path in entries:
                if path.is_symlink() or path.resolve().parent != directory.resolve():
                    continue
                if not path.is_file() or path.suffix.lower() not in (".md", ".mdc"):
                    continue
                if ".tmp-" in path.name:
                    continue
                resolved = str(path.resolve()).lower()
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                try:
                    raw = path.read_text(encoding="utf-8")
                    items.append(parse_markdown_memory(raw, path, project_id=proj_id, from_inbox=from_inbox))
                except (OSError, UnicodeDecodeError):
                    unreadable += 1

        complete = unreadable == 0 and len(inaccessible) == 0
        if inaccessible:
            reason = f"已选本地目录不可访问或已移除（{', '.join(inaccessible)}），无法核实内容"
        elif unreadable:
            reason = f"有 {unreadable} 个本地记忆文件无法读取或编码异常"
        else:
            reason = ""
        return LocalScanResult(
            items=items,
            complete=complete,
            reason=reason,
            unreadable_count=unreadable,
            scope_dirs=scope_names,
            inaccessible_sources=inaccessible,
        )

    def _find_indexed_match(
        self,
        *,
        expected_stem: str,
        expected_content: str,
        title: str,
        query_hint: str = "",
    ) -> dict[str, Any] | None:
        """Verify via supported /search/memory + /get_full that a record is indexed and matches content."""
        want_fp = content_fingerprint(expected_content)
        body_clean = canonical_text(expected_content)
        # FTS5 indexes chunk.text (body), not frontmatter slug/filename -> prioritize body phrases.
        first_line = next((ln.strip() for ln in body_clean.splitlines() if ln.strip()), "")
        body_tokens = re.findall(r"[A-Za-z0-9_]{3,}|[\u4e00-\u9fff]{3,12}", first_line or body_clean)
        queries: list[str] = []
        if body_tokens:
            queries.append(" ".join(body_tokens[:3])[:48])
            queries.append(body_tokens[0][:24])
        if first_line:
            queries.append(first_line[:36])
        for extra in (title, query_hint, expected_stem):
            if extra and extra.strip():
                queries.append(extra.strip())
        dedup_queries = list(dict.fromkeys(q for q in queries if q and q.strip()))
        seen_chunks: set[str] = set()
        for q in dedup_queries[:5]:
            hits = self.search_memory(q, top_k=10)
            for hit in hits:
                chunk_id = str(hit.get("doc_id") or "")
                if not chunk_id or chunk_id in seen_chunks:
                    continue
                seen_chunks.add(chunk_id)
                meta = hit.get("metadata") if isinstance(hit.get("metadata"), Mapping) else {}
                fname_id = str(meta.get("filename_id") or "")
                full = self.get_full(chunk_id)
                if not full:
                    continue
                full_text = str(full.get("content") or "")
                full_meta = full.get("metadata") if isinstance(full.get("metadata"), Mapping) else {}
                source_path = str(full_meta.get("source_path") or hit.get("source_path") or "")
                stem_match = bool(expected_stem and (fname_id == expected_stem or chunk_id.startswith(f"memory:{expected_stem}")))
                if content_fingerprint(full_text) == want_fp and (stem_match or not expected_stem):
                    return {
                        "chunk_id": chunk_id,
                        "doc_id": f"memory:{fname_id or expected_stem}",
                        "source_path": source_path,
                        "content": full_text,
                        "content_hash": want_fp,
                    }
                if stem_match and source_path and Path(source_path).is_file():
                    try:
                        parsed = parse_markdown_memory(
                            Path(source_path).read_text(encoding="utf-8"),
                            Path(source_path),
                            project_id="recall_shared",
                            from_inbox=True,
                        )
                        if parsed["content_hash"] == want_fp:
                            return {
                                "chunk_id": chunk_id,
                                "doc_id": f"memory:{fname_id or expected_stem}",
                                "source_path": source_path,
                                "content": parsed["content"],
                                "content_hash": want_fp,
                            }
                    except OSError:
                        pass
        return None

    def verify_written(
        self,
        *,
        slug: str,
        title: str,
        content: str,
        mem_type: str = "reference",
    ) -> dict[str, Any] | None:
        """Check whether a previously in-flight /remember actually landed on disk and in index."""
        prefix = {"feedback": "feedback", "preference": "feedback", "reference": "reference", "decision": "decision"}.get(
            mem_type, mem_type
        )
        expected_stem = f"{prefix}_{slug}"
        if self.receive_dir is not None:
            candidate = self.receive_dir / f"{expected_stem}.md"
            if candidate.is_file():
                try:
                    parsed = parse_markdown_memory(
                        candidate.read_text(encoding="utf-8"),
                        candidate,
                        project_id="recall_shared",
                        from_inbox=True,
                    )
                    if parsed["content_hash"] == content_fingerprint(content):
                        indexed = self._find_indexed_match(
                            expected_stem=expected_stem,
                            expected_content=content,
                            title=title,
                            query_hint=slug,
                        )
                        if indexed:
                            return {**parsed, "verified_chunk_id": indexed["chunk_id"]}
                        return parsed
                except OSError:
                    pass
        indexed = self._find_indexed_match(
            expected_stem=expected_stem,
            expected_content=content,
            title=title,
            query_hint=slug,
        )
        if indexed:
            src = Path(indexed["source_path"]) if indexed.get("source_path") else None
            if src and src.is_file():
                return parse_markdown_memory(
                    src.read_text(encoding="utf-8"),
                    src,
                    project_id="recall_shared",
                    from_inbox=True,
                )
            fallback_path = (self.receive_dir / f"{expected_stem}.md").resolve() if self.receive_dir else Path(f"{expected_stem}.md")
            return {
                "local_id": hashlib.sha256(str(fallback_path).lower().encode("utf-8")).hexdigest()[:24],
                "file_name": f"{expected_stem}.md",
                "file_stem": expected_stem,
                "abs_path": indexed.get("source_path") or "",
                "project_id": "recall_shared",
                "from_inbox": True,
                "memory_type": mem_type,
                "business_key": normalize_business_key(slug),
                "title": title,
                "content": canonical_text(content),
                "content_hash": content_fingerprint(content),
                "version": f"indexed:{content_fingerprint(content)[:16]}",
                "doc_id": indexed["doc_id"],
            }
        return None

    def create_memory(
        self,
        *,
        business_key: str,
        title: str,
        content: str,
        mem_type: str = "reference",
        slug_override: str | None = None,
    ) -> dict[str, Any]:
        """Create a brand-new curated memory via POST /remember and read back to verify.

        Never overwrites or appends to an existing filename; if target file already exists,
        raises SyncAdapterError('target_exists_append_only') so the engine never silently appends.
        """
        if self.receive_dir is None:
            raise SyncAdapterError("local_receive_dir_unset", "未配置本地共享接收目录")
        self.receive_dir.mkdir(parents=True, exist_ok=True)
        slug = slug_override or safe_slug(business_key or title, fallback_hash_input=content)
        prefix = {"feedback": "feedback", "preference": "feedback", "reference": "reference", "decision": "decision"}.get(
            mem_type, mem_type
        )
        expected_stem = f"{prefix}_{slug}"
        target_file = self.receive_dir / f"{expected_stem}.md"
        if target_file.exists():
            raise SyncAdapterError(
                "target_exists_append_only",
                f"目标本地文件已存在，{self.service_label} /remember 仅支持追加而非安全覆盖，已转入人工确认",
            )

        body_clean = canonical_text(content)
        desc = re.sub(r"\s+", " ", body_clean)[:180] or title or slug
        payload: dict[str, Any] = {
            "body": body_clean,
            "type": mem_type,
            "name": (title or business_key or slug)[:120],
            "description": desc,
            "slug": slug,
            "targetDirOverride": str(self.receive_dir),
        }
        status, res = self._http("POST", "/remember", payload)
        if status == 202 or (isinstance(res, Mapping) and res.get("status") == "write_in_flight"):
            raise SyncAdapterError(
                "write_in_flight",
                f"{self.service_label}写入尚未确认（HTTP 202），禁止盲目重试，需核查是否已落盘",
                status=202,
                ambiguous_write=True,
            )
        if not isinstance(res, Mapping) or res.get("ok") is not True:
            reason = str(res.get("reason") if isinstance(res, Mapping) else "写入被拒绝")
            raise SyncAdapterError("local_write_failed", f"{self.service_label}写入失败：{reason}")

        written_path = Path(str(res.get("path") or target_file))
        indexed = None
        for _ in range(3):
            indexed = self._find_indexed_match(
                expected_stem=written_path.stem,
                expected_content=body_clean,
                title=payload["name"],
                query_hint=slug,
            )
            if indexed:
                break
            time.sleep(0.05)

        if not indexed:
            raise SyncAdapterError(
                "local_readback_failed",
                f"{self.service_label}写入后通过 /search/memory + /get_full 读回核验未命中",
                ambiguous_write=True,
            )

        if written_path.is_file():
            parsed = parse_markdown_memory(
                written_path.read_text(encoding="utf-8"),
                written_path,
                project_id="recall_shared",
                from_inbox=True,
            )
            parsed["doc_id"] = str(res.get("doc_id") or indexed["doc_id"])
            parsed["verified_chunk_id"] = indexed["chunk_id"]
            if not parsed["business_key"] and business_key:
                parsed["business_key"] = normalize_business_key(business_key)
            return parsed

        return {
            "local_id": hashlib.sha256(str(written_path.resolve()).lower().encode("utf-8")).hexdigest()[:24],
            "file_name": written_path.name,
            "file_stem": written_path.stem,
            "abs_path": str(written_path),
            "project_id": "recall_shared",
            "from_inbox": True,
            "memory_type": mem_type,
            "business_key": normalize_business_key(business_key),
            "title": payload["name"],
            "content": body_clean,
            "content_hash": content_fingerprint(body_clean),
            "version": f"indexed:{content_fingerprint(body_clean)[:16]}",
            "doc_id": str(res.get("doc_id") or indexed["doc_id"]),
            "verified_chunk_id": indexed["chunk_id"],
        }
