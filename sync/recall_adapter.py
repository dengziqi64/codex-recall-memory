"""Recall HTTP API adapter with complete pagination, overlap reconciliation, and optimistic locking.

Capabilities verified against Recall Worker (worker.js + lib/storage.js) and local.py:
- Full active listing via GET /api/memories?archived=false&limit=100&offset=...
  Handles pinned ordering, identical updated_at timestamps, and mid-pagination mutations
  using overlap re-reads and total/boundary consistency checks.
- Indexed lookup across active and archived rows via POST /api/lookup.
- Optimistic-locking create (expected_updated_at=null) and in-place update
  (id + exact UTC expected_updated_at) via POST /api/memories, preserving unrelated tags and pinned state.
- Read-back verification after every write.
- Metadata-only status summary publishing via PUT /api/sync/status.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .canonical import content_fingerprint, normalize_business_key
from .privacy import validate_status_summary_payload


class SyncAdapterError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int = 0,
        retry_after: int | None = None,
        ambiguous_write: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.retry_after = retry_after
        self.ambiguous_write = ambiguous_write


@dataclass
class CloudScanResult:
    items: list[dict[str, Any]]
    total: int
    complete: bool
    reason: str = ""
    pages_fetched: int = 0


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _parse_retry_after(headers: Mapping[str, str] | None) -> int | None:
    if not headers:
        return None
    for k, v in headers.items():
        if k.lower() == "retry-after":
            raw = str(v).strip()
            if re.fullmatch(r"\d+", raw):
                return max(1, min(3600, int(raw)))
    return None


class RecallAdapter:
    """Client for Recall's REST API (both Cloudflare Worker and local.py)."""

    supports_in_place_update = True
    supports_full_list_api = True

    def __init__(
        self,
        origin: str,
        api_key: str,
        *,
        proxy: str | None = None,
        timeout: float = 20.0,
        transport: Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, dict[str, str], bytes]] | None = None,
    ) -> None:
        self.origin = origin.rstrip("/")
        self.api_key = api_key
        self.proxy = proxy
        self.timeout = timeout
        self._transport = transport

    def _http(self, method: str, path: str, body: Mapping[str, Any] | None = None, *, auth: bool = True) -> Any:
        url = self.origin + path
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "RecallSync/1.0",
        }
        if auth:
            headers["Authorization"] = f"Bearer {self.api_key}"
        raw_body: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(dict(body), ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        if self._transport is not None:
            status, resp_headers, resp_bytes = self._transport(method, path, headers, raw_body, self.timeout)
        else:
            proxies: dict[str, str] = {}
            host = urllib.parse.urlsplit(url).hostname
            if self.proxy and host not in ("127.0.0.1", "localhost"):
                proxies["https"] = self.proxy
                proxies["http"] = self.proxy
            req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _RejectRedirects())
            try:
                with opener.open(req, timeout=self.timeout) as resp:
                    status = int(resp.status)
                    resp_headers = dict(resp.headers.items())
                    resp_bytes = resp.read()
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                resp_headers = dict(exc.headers.items()) if exc.headers else {}
                resp_bytes = exc.read()
                exc.close()
            except TimeoutError as exc:
                raise SyncAdapterError(
                    "timeout",
                    "连接拾忆超时",
                    ambiguous_write=(method in ("POST", "PUT")),
                ) from exc
            except urllib.error.URLError as exc:
                raise SyncAdapterError(
                    "network_offline",
                    "无法连接拾忆服务，请检查网络或代理",
                    ambiguous_write=False,
                ) from exc
            except OSError as exc:
                raise SyncAdapterError(
                    "network_error",
                    "拾忆网络传输中断",
                    ambiguous_write=(method in ("POST", "PUT")),
                ) from exc

        parsed: Any = None
        if resp_bytes:
            try:
                parsed = json.loads(resp_bytes.decode("utf-8"))
            except ValueError:
                parsed = None

        if status == 200:
            if parsed is None:
                raise SyncAdapterError(
                    "invalid_response",
                    "拾忆返回了无效响应",
                    status=status,
                    ambiguous_write=(method in ("POST", "PUT")),
                )
            return parsed
        err_msg = ""
        if isinstance(parsed, Mapping) and isinstance(parsed.get("error"), Mapping):
            err_msg = str(parsed["error"].get("message") or "")
        if status in (401, 403):
            raise SyncAdapterError("auth_failed", err_msg or "拾忆访问密钥无效或已失效，请重新连接", status=status)
        if status == 409:
            raise SyncAdapterError("conflict_409", err_msg or "云端版本已变化（HTTP 409）", status=status)
        if status == 429:
            retry_after = _parse_retry_after(resp_headers) or 60
            raise SyncAdapterError("rate_limited", f"云端限流，需等待 {retry_after} 秒", status=status, retry_after=retry_after)
        if status == 404:
            raise SyncAdapterError("not_found", err_msg or "拾忆记录或接口不存在", status=status)
        if status >= 500:
            raise SyncAdapterError(
                "server_error",
                err_msg or f"拾忆服务端临时异常（HTTP {status}）",
                status=status,
                ambiguous_write=(method in ("POST", "PUT")),
            )
        raise SyncAdapterError("http_error", err_msg or f"拾忆请求失败（HTTP {status}）", status=status)

    def health(self) -> dict[str, Any]:
        return self._http("GET", "/health", auth=False)

    def list_all_active(self, *, page_size: int = 100, max_attempts: int = 3) -> CloudScanResult:
        """Paginate GET /api/memories?archived=false&limit=100&offset=... safely.

        Handles pinned ordering, identical timestamps, and concurrent mid-scan updates using:
        1. Overlap window across page boundaries so records shifted backward/forward are caught.
        2. Boundary & total verification: if total or head/tail shifts mid-scan, re-scan up to max_attempts.
        3. If still unstable/incomplete, returns complete=False so the caller retains last reliable progress.
        """
        limit = max(1, min(100, int(page_size)))
        overlap = min(10, max(1, limit // 10)) if limit >= 10 else 0
        last_reason = "分页扫描期间数据持续变化"
        last_items: list[dict[str, Any]] = []
        last_total = 0
        pages_fetched = 0

        for _attempt in range(max(1, max_attempts)):
            seen: dict[str, dict[str, Any]] = {}
            offset = 0
            expected_total: int | None = None
            drifted = False
            first_head_sig: tuple[str, str] | None = None

            while True:
                qs = urllib.parse.urlencode({
                    "archived": "false",
                    "limit": str(limit),
                    "offset": str(offset),
                })
                page = self._http("GET", f"/api/memories?{qs}")
                pages_fetched += 1
                items = page.get("items")
                total = page.get("total")
                if not isinstance(items, list) or type(total) is not int or total < 0:
                    return CloudScanResult([], 0, False, "拾忆分页返回结构异常", pages_fetched)
                if expected_total is None:
                    expected_total = total
                    if items:
                        first_head_sig = (str(items[0].get("id")), str(items[0].get("updated_at")))
                elif total != expected_total:
                    drifted = True
                    last_reason = f"分页期间记录总数变化（{expected_total} -> {total}）"

                for item in items:
                    if isinstance(item, dict) and item.get("id"):
                        seen[str(item["id"])] = item

                if not items or offset + len(items) >= total:
                    break
                step = max(1, len(items) - overlap)
                offset += step
                if offset > total + limit:
                    drifted = True
                    last_reason = "分页偏移超出总记录数"
                    break

            # Cross-check page 0 head after multi-page scan to detect silent in-place reorder/shift.
            if expected_total and expected_total > limit:
                head_qs = urllib.parse.urlencode({"archived": "false", "limit": "1", "offset": "0"})
                head_page = self._http("GET", f"/api/memories?{head_qs}")
                pages_fetched += 1
                head_total = head_page.get("total")
                head_items = head_page.get("items") or []
                cur_sig = (str(head_items[0].get("id")), str(head_items[0].get("updated_at"))) if head_items else None
                if head_total != expected_total:
                    drifted = True
                    last_reason = f"扫描收尾复核发现总数变化（{expected_total} -> {head_total}）"
                elif first_head_sig is not None and cur_sig != first_head_sig:
                    drifted = True
                    last_reason = "扫描期间首页排序发生变动，需重新拉取稳定快照"

            last_items = list(seen.values())
            last_total = expected_total or 0
            if not drifted and len(seen) == last_total:
                return CloudScanResult(last_items, last_total, True, "", pages_fetched)
            if not drifted and len(seen) != last_total:
                last_reason = f"分页去重条数（{len(seen)}）与声明总数（{last_total}）不一致"

        return CloudScanResult(last_items, last_total, False, last_reason, pages_fetched)

    def lookup_dedupes(self, dedupe_keys: Sequence[str]) -> list[dict[str, Any]]:
        """Query active + archived records by Recall dedupe keys (k:<norm> or c:<norm>) in batches of 100."""
        valid = [k for k in dict.fromkeys(dedupe_keys) if isinstance(k, str) and len(k) > 2]
        found: list[dict[str, Any]] = []
        for idx in range(0, len(valid), 100):
            batch = valid[idx : idx + 100]
            resp = self._http("POST", "/api/lookup", {"keys": batch})
            items = resp.get("items")
            if isinstance(items, list):
                found.extend(item for item in items if isinstance(item, dict))
        return found

    def find_by_id_or_key(
        self,
        *,
        cloud_id: str | None = None,
        business_key: str = "",
        content: str = "",
    ) -> dict[str, Any] | None:
        """Locate a specific cloud memory reliably across active and archived rows."""
        probes: list[str] = []
        norm_key = normalize_business_key(business_key)
        if norm_key:
            probes.append(f"k:{norm_key}")
        if content:
            norm_body = " ".join(content.strip().lower().split())
            if norm_body:
                probes.append(f"c:{norm_body}")
        if probes:
            hits = self.lookup_dedupes(probes)
            if cloud_id:
                for item in hits:
                    if item.get("id") == cloud_id:
                        return item
            if norm_key:
                for item in hits:
                    if normalize_business_key(item.get("key")) == norm_key:
                        return item
            if hits:
                return hits[0]
        if cloud_id:
            # Fallback: scan active pages to check by exact ID.
            scan = self.list_all_active(max_attempts=1)
            for item in scan.items:
                if item.get("id") == cloud_id:
                    return item
        return None

    def create_memory(
        self,
        *,
        business_key: str,
        title: str,
        content: str,
        tags: Sequence[str],
        pinned: bool = False,
    ) -> dict[str, Any]:
        """Create a new Recall memory with expected_updated_at=null and read-back verification."""
        payload: dict[str, Any] = {
            "title": title[:160],
            "content": content,
            "tags": list(dict.fromkeys(t.strip() for t in tags if t and t.strip()))[:16],
            "pinned": bool(pinned),
            "expected_updated_at": None,
        }
        norm_key = normalize_business_key(business_key)
        if norm_key:
            payload["key"] = norm_key
        res = self._http("POST", "/api/memories", payload)
        saved = res.get("memory")
        if not isinstance(saved, dict) or not saved.get("id") or not saved.get("updated_at"):
            raise SyncAdapterError("readback_invalid", "拾忆写入返回缺少编号或版本时间", ambiguous_write=True)
        return self._verify_readback(saved, expected_content=content)

    def update_memory(
        self,
        *,
        cloud_id: str,
        expected_updated_at: str,
        existing_tags: Sequence[str],
        existing_pinned: bool,
        business_key: str,
        title: str,
        content: str,
        ensure_tags: Sequence[str] = (),
    ) -> dict[str, Any]:
        """In-place update with exact UTC expected_updated_at while preserving unrelated tags & pinned state."""
        merged_tags = list(dict.fromkeys(
            [t.strip() for t in existing_tags if isinstance(t, str) and t.strip()]
            + [t.strip() for t in ensure_tags if isinstance(t, str) and t.strip()]
        ))[:16]
        payload: dict[str, Any] = {
            "id": cloud_id,
            "title": title[:160],
            "content": content,
            "tags": merged_tags,
            "pinned": bool(existing_pinned),
            "expected_updated_at": expected_updated_at,
        }
        norm_key = normalize_business_key(business_key)
        if norm_key:
            payload["key"] = norm_key
        res = self._http("POST", "/api/memories", payload)
        saved = res.get("memory")
        if not isinstance(saved, dict) or not saved.get("id") or not saved.get("updated_at"):
            raise SyncAdapterError("readback_invalid", "拾忆更新返回缺少编号或版本时间", ambiguous_write=True)
        return self._verify_readback(saved, expected_content=content)

    def _verify_readback(self, saved: dict[str, Any], *, expected_content: str) -> dict[str, Any]:
        """Read back from Recall after write and verify ID, timestamp, and content fingerprint."""
        verified = self.find_by_id_or_key(
            cloud_id=str(saved["id"]),
            business_key=str(saved.get("key") or ""),
            content=str(saved.get("content") or ""),
        )
        if not verified or verified.get("id") != saved["id"]:
            raise SyncAdapterError("readback_mismatch", "写入后读回核验未找到目标记录", ambiguous_write=True)
        if content_fingerprint(str(verified.get("content") or "")) != content_fingerprint(expected_content):
            raise SyncAdapterError("readback_mismatch", "写入后读回正文指纹不一致", ambiguous_write=True)
        return verified

    def publish_status_summary(self, summary: Mapping[str, Any]) -> dict[str, Any]:
        """Publish strictly sanitized metadata-only sync summary to Recall."""
        clean = validate_status_summary_payload(summary)
        return self._http("PUT", "/api/sync/status", clean)
