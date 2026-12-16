"""OS-backed credential storage for the standalone sync daemon.

Rules:
- Never reads password text files from the Desktop or extracts credentials from other AI clients.
- On Windows, protects user-supplied sync credentials with current-user DPAPI (CryptProtectData)
  and stores only encrypted bytes in %LOCALAPPDATA%\\RecallSync (outside Git and backups).
- In isolated tests, credentials may be provided explicitly via memory/env without touching %LOCALAPPDATA%.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


def default_state_dir() -> Path:
    """Return the user-scoped application data directory excluded from Git and cloud backups."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "RecallSync"
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg) / "recall-sync"


def fingerprint_secret(secret: str, salt: str = "recall-sync-v1") -> str:
    """Irreversible short fingerprint used strictly to isolate account/vault pairs."""
    return hashlib.sha256(f"{salt}:{secret}".encode("utf-8")).hexdigest()[:24]


def _lock_owner_only(path: Path) -> None:
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME") or ""
            if user:
                subprocess.run(
                    ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5,
                )
        else:
            os.chmod(path, 0o600)
    except OSError:
        pass


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_protect(raw: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("DPAPI 仅在 Windows 平台可用。")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DataBlob(len(raw), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DataBlob()
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "RecallSyncCredentials",
        None,
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    ):
        raise OSError("Windows DPAPI 加密凭证失败。")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(cipher: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("DPAPI 仅在 Windows 平台可用。")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(cipher, len(cipher))
    in_blob = _DataBlob(len(cipher), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DataBlob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    ):
        raise OSError("Windows DPAPI 解密凭证失败，请重新配置访问密钥。")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


class CredentialStore:
    """Stores user-authorized Recall/local endpoint credentials protected by OS DPAPI."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self.path = self.state_dir / "credentials.dpapi"

    def save(self, data: dict[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        protected = _dpapi_protect(payload)
        tmp = self.path.with_suffix(".dpapi.tmp")
        tmp.write_bytes(protected)
        _lock_owner_only(tmp)
        tmp.replace(self.path)
        _lock_owner_only(self.path)

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        raw = _dpapi_unprotect(self.path.read_bytes())
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("凭据文件格式异常。")
        return parsed

    def clear(self) -> bool:
        if self.path.exists():
            self.path.unlink()
            return True
        return False
