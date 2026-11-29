"""
Gangtise OpenAPI client (sync; callers run it in a thread like Tushare).

Credentials, first match wins:
  GANGTISE_AUTHORIZATION / GTS_AUTHORIZATION   ready-made bearer token
  GANGTISE_ACCESS_KEY + GANGTISE_SECRET_KEY    (or GTS_ACCESS_KEY / GTS_SECRET_KEY) → loginV2

Login tokens are cached in memory and refreshed on expiry or on an auth
error code. Nothing here logs credentials or tokens.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

BASE_URL = os.getenv("GANGTISE_BASE_URL", "https://open.gangtise.com/application").rstrip("/")
OK_CODES = frozenset({"000000", "0"})
AUTH_EXPIRED_CODES = frozenset({"8000013", "8000014", "8000015", "999002", "0000001008"})
INVALID_CODE = "120001"       # 证券代码无效（格式/市场）
OUT_OF_RANGE = "110003"       # 超出时间范围限制（本账号日线约近 3 年）


class GangtiseError(RuntimeError):
    def __init__(self, msg: str, code: str = "") -> None:
        super().__init__(msg)
        self.code = code


def _env(*names: str) -> str:
    for n in names:
        v = (os.getenv(n) or "").strip()
        if v:
            return v
    return ""


def has_credentials() -> bool:
    return bool(_env("GANGTISE_AUTHORIZATION", "GTS_AUTHORIZATION")
                or (_env("GANGTISE_ACCESS_KEY", "GTS_ACCESS_KEY") and _env("GANGTISE_SECRET_KEY", "GTS_SECRET_KEY")))


class GangtiseClient:
    def __init__(self, timeout: float = 20.0) -> None:
        self._http = httpx.Client(timeout=timeout)
        self._lock = threading.Lock()
        self._token = ""
        self._expires_at = 0.0

    # ── auth ──
    def _bearer(self, value: str) -> str:
        return value if value.lower().startswith("bearer ") else f"Bearer {value}"

    def _login(self) -> None:
        ak = _env("GANGTISE_ACCESS_KEY", "GTS_ACCESS_KEY")
        sk = _env("GANGTISE_SECRET_KEY", "GTS_SECRET_KEY")
        if not (ak and sk):
            raise GangtiseError("Gangtise credentials not configured")
        resp = self._http.post(f"{BASE_URL}/auth/oauth/open/loginV2", json={"accessKey": ak, "secretKey": sk})
        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or not data.get("accessToken"):
            raise GangtiseError(f"Gangtise login failed: {str(body.get('msg') if isinstance(body, dict) else '')[:80]}")
        self._token = self._bearer(str(data["accessToken"]))
        try:
            ttl = float(data.get("expiresIn") or 3600)
        except (TypeError, ValueError):
            ttl = 3600.0
        self._expires_at = time.time() + ttl - 120

    def token(self, force: bool = False) -> str:
        direct = _env("GANGTISE_AUTHORIZATION", "GTS_AUTHORIZATION")
        if direct:
            return self._bearer(direct)
        with self._lock:
            if force or not self._token or time.time() >= self._expires_at:
                self._login()
            return self._token

    # ── requests ──
    def post(self, path: str, body: dict) -> Any:
        """POST and return the envelope's ``data``; raise GangtiseError otherwise."""
        for attempt in (0, 1):
            resp = self._http.post(f"{BASE_URL}{path}", json=body,
                                   headers={"Authorization": self.token(force=attempt > 0)})
            try:
                env = resp.json()
            except ValueError as exc:
                raise GangtiseError(f"HTTP {resp.status_code}") from exc
            code = str(env.get("code", "")).strip() if isinstance(env, dict) else ""
            if code in OK_CODES:
                return env.get("data")
            if code in AUTH_EXPIRED_CODES and attempt == 0:
                continue
            msg = env.get("msg") if isinstance(env, dict) else ""
            raise GangtiseError(str(msg or code or f"HTTP {resp.status_code}"), code)
        raise GangtiseError("Gangtise auth failed")


def rows(data: Any) -> List[Dict[str, Any]]:
    """``{fieldList, list: [[...]]}`` → list of dicts."""
    if not isinstance(data, dict):
        return []
    fields = data.get("fieldList") or []
    out: List[Dict[str, Any]] = []
    for r in data.get("list") or []:
        if isinstance(r, dict):
            out.append(r)
        elif isinstance(r, (list, tuple)) and fields:
            out.append(dict(zip(fields, r)))
    return out


_client: Optional[GangtiseClient] = None
_client_lock = threading.Lock()


def get_client() -> GangtiseClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = GangtiseClient()
        return _client
