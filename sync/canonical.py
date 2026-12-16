"""Canonical text normalization, fingerprinting, strict deduplication helpers, and diffs.

Rules:
- Text canonicalization only normalizes unambiguous formatting noise (line endings,
  UTF-8 BOM, leading/trailing blank lines). Code indentation, numbers, URLs, punctuation,
  and semantics are preserved verbatim.
- Never inject tracking markers into memory bodies.
- Same title never implies same record; content edits never turn a mapped record into a new one.
"""

from __future__ import annotations

import difflib
import hashlib
import re
import unicodedata
from typing import Any

# Mirror Recall's JS/Python NFKC whitespace rules for key normalization only.
_KEY_WHITESPACE = " \t\n\r\f\v\u00a0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff" + "".join(
    map(chr, range(0x2000, 0x200b))
)
_SLUG_INVALID_RE = re.compile(r"[^a-z0-9-]+")


def canonical_text(text: str) -> str:
    """Normalize only line endings, BOM, and outer empty lines; keep indentation & semantics."""
    if not isinstance(text, str):
        return ""
    cleaned = text.lstrip("\ufeff")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    lines = cleaned.split("\n")
    # Strip outer completely blank lines only; preserve indentation on every non-empty line.
    start = 0
    while start < len(lines) and lines[start].strip() == "":
        start += 1
    end = len(lines)
    while end > start and lines[end - 1].strip() == "":
        end -= 1
    return "\n".join(lines[start:end])


def canonical_title(title: str) -> str:
    if not isinstance(title, str):
        return ""
    return unicodedata.normalize("NFKC", title.strip())


def normalize_business_key(key: str | None) -> str:
    """Normalize a stable business key consistent with Recall's key rule."""
    if not key or not isinstance(key, str):
        return ""
    norm = unicodedata.normalize("NFKC", key.strip(_KEY_WHITESPACE)).lower()
    if len(norm) > 128:
        norm = norm[:128]
    return norm


def content_fingerprint(text: str) -> str:
    """SHA-256 fingerprint of canonical_text(text)."""
    return hashlib.sha256(canonical_text(text).encode("utf-8")).hexdigest()


def safe_slug(seed: str, fallback_hash_input: str = "") -> str:
    """Create a deterministic ASCII lowercase slug safe for local curated memory filenames."""
    base = unicodedata.normalize("NFKC", (seed or "")).lower().strip()
    slug = _SLUG_INVALID_RE.sub("-", base).strip("-")
    if len(slug) > 48:
        slug = slug[:48].rstrip("-")
    suffix = hashlib.sha256((seed or fallback_hash_input).encode("utf-8")).hexdigest()[:10]
    if not slug:
        return f"recall-{suffix}"
    # If original seed had non-ASCII characters (e.g. Chinese), append deterministic short hash
    # so distinct non-ASCII keys never collide into the same ASCII slug.
    if slug != base.replace("_", "-").replace(" ", "-"):
        return f"{slug}-{suffix}"
    return slug


def _trigrams(text: str) -> set[str]:
    norm = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", canonical_text(text)).lower()).strip()
    if len(norm) < 3:
        return {norm} if norm else set()
    return {norm[i : i + 3] for i in range(len(norm) - 2)}


def similarity_score(a: str, b: str) -> float:
    """Deterministic character-trigram Jaccard similarity for near-duplicate warnings only.

    Never used for automatic merging — only to surface candidates for human review.
    """
    ca, cb = canonical_text(a), canonical_text(b)
    if not ca and not cb:
        return 1.0
    if not ca or not cb:
        return 0.0
    if ca == cb:
        return 1.0
    ta, tb = _trigrams(ca), _trigrams(cb)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def build_diff_lines(old_text: str, new_text: str, max_lines: int = 200) -> list[dict[str, Any]]:
    """Produce structured line diff rows suitable for UI or CLI review."""
    a_lines = canonical_text(old_text).split("\n") if canonical_text(old_text) else []
    b_lines = canonical_text(new_text).split("\n") if canonical_text(new_text) else []
    matcher = difflib.SequenceMatcher(a=a_lines, b=b_lines, autojunk=False)
    rows: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for line in a_lines[i1:i2]:
                rows.append({"kind": "same", "text": line})
        elif tag == "delete":
            for line in a_lines[i1:i2]:
                rows.append({"kind": "del", "text": line})
        elif tag == "insert":
            for line in b_lines[j1:j2]:
                rows.append({"kind": "add", "text": line})
        elif tag == "replace":
            for line in a_lines[i1:i2]:
                rows.append({"kind": "del", "text": line})
            for line in b_lines[j1:j2]:
                rows.append({"kind": "add", "text": line})
        if len(rows) >= max_lines:
            rows = rows[:max_lines]
            rows.append({"kind": "same", "text": "…（差异较长，已截断预览）"})
            break
    return rows
