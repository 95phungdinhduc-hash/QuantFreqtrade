"""
Client nhỏ gọn đọc REST API của Freqtrade (bot đang chạy dry-run/live).
Dashboard dùng nó để hiển thị lệnh đang mở, lợi nhuận, số dư... của bot.
Tài liệu API: https://www.freqtrade.io/en/stable/rest-api/
"""

from __future__ import annotations

import warnings
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from quant_core import settings

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class FreqtradeClient:
    def __init__(self, url: str | None = None, username: str | None = None,
                 password: str | None = None, timeout: float = 5.0):
        self.url = (url or settings.FT_API_URL).rstrip("/")
        self.auth = (username or settings.FT_API_USERNAME, password or settings.FT_API_PASSWORD)
        self.timeout = timeout

        parsed = urlparse(self.url)
        if parsed.scheme == "http" and parsed.hostname not in _LOOPBACK_HOSTS and any(self.auth):
            warnings.warn(
                f"FreqtradeClient Basic Auth over non-loopback HTTP ({self.url}) exposes credentials in plaintext.",
                UserWarning,
                stacklevel=2,
            )

        self._session = requests.Session()
        self._session.auth = self.auth
        retry = Retry(
            total=2,
            backoff_factor=0.3,
            status_forcelist=(502, 503, 504),
            allowed_methods=frozenset({"GET"}),
        )
        adapter = HTTPAdapter(max_retries=retry)
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)

    def _get(self, path: str, **params):
        r = self._session.get(f"{self.url}/api/v1/{path}", params=params, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def ping(self) -> bool:
        try:
            r = self._session.get(f"{self.url}/api/v1/ping", timeout=self.timeout)
            r.raise_for_status()
            data = r.json()
            return isinstance(data, dict) and data.get("status") == "pong"
        except Exception:
            return False

    def show_config(self) -> dict:
        data = self._get("show_config")
        return data if isinstance(data, dict) else {}

    def status(self) -> list[dict]:
        """Các lệnh đang mở."""
        data = self._get("status")
        return data if isinstance(data, list) else []

    def profit(self) -> dict:
        data = self._get("profit")
        return data if isinstance(data, dict) else {}

    def balance(self) -> dict:
        data = self._get("balance")
        return data if isinstance(data, dict) else {}

    def trades(self, limit: int = 100) -> list[dict]:
        data = self._get("trades", limit=limit)
        if not isinstance(data, dict):
            return []
        trades = data.get("trades", [])
        return trades if isinstance(trades, list) else []

    def daily(self, days: int = 30) -> list[dict]:
        data = self._get("daily", timescale=days)
        if not isinstance(data, dict):
            return []
        rows = data.get("data", [])
        return rows if isinstance(rows, list) else []
