"""
Tests for Phase 2 Ops, Dashboard, Alert Bot, Telegram & Security fixes.
Covers: P0-9, P1-1, P1-2, P1-3, P1-4, P1-5, P1-15, P2-5.
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import numpy as np
import pandas as pd
import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]


def _load_dashboard_helper(name: str):
    """Extract and compile a pure helper function from dashboard/app.py without executing Streamlit UI."""
    src = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            mod = ast.Module(body=[node], type_ignores=[])
            ast.fix_missing_locations(mod)
            ns = {"urlparse": urlparse}
            exec(compile(mod, str(ROOT / "dashboard" / "app.py"), "exec"), ns)
            return ns[name]
    raise AssertionError(f"Helper {name!r} not found in dashboard/app.py")


def _make_ohlcv(closes: list[float], start: str = "2026-01-01") -> pd.DataFrame:
    n = len(closes)
    dates = pd.date_range(start, periods=n, freq="1h", tz="UTC")
    c = np.array(closes, dtype=float)
    return pd.DataFrame({
        "date": dates,
        "open": c,
        "high": c * 1.002,
        "low": c * 0.998,
        "close": c,
        "volume": np.full(n, 1000.0),
    })


# ==============================================================================
# P0-9: Dashboard Local Bind & SSRF Prevention
# ==============================================================================
def test_streamlit_config_binds_loopback():
    cfg = (ROOT / ".streamlit" / "config.toml").read_text(encoding="utf-8")
    assert "[server]" in cfg
    assert 'address = "127.0.0.1"' in cfg


def test_run_sh_dashboard_binds_loopback():
    run_sh = (ROOT / "run.sh").read_text(encoding="utf-8")
    dash_lines = [ln for ln in run_sh.splitlines() if "streamlit" in ln and "dashboard/app.py" in ln]
    assert dash_lines, "dashboard command line missing in run.sh"
    assert "--server.address 127.0.0.1" in dash_lines[0]


def test_dashboard_is_safe_local_api_url():
    fn = _load_dashboard_helper("is_safe_local_api_url")
    assert fn("http://127.0.0.1:8080") is True
    assert fn("http://localhost:8081") is True
    assert fn("http://127.0.0.1:8080/") is True

    # Must reject non-loopback, SSRF, scheme/userinfo/port tricks
    for bad in [
        "",
        None,
        "http://evil.com:8080",
        "http://192.168.1.7:8080",
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1@evil.com:8080",
        "http://localhost.evil.com:8080",
        "https://127.0.0.1:8080",
        "http://127.0.0.1",
        "http://localhost:99999",
        "http://127.0.0.1:8080/api?x=1",
    ]:
        assert fn(bad) is False, f"Should reject unsafe URL: {bad!r}"


def test_dashboard_bot_panel_guards_api_url_before_client():
    src = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
    idx_guard = src.find("is_safe_local_api_url(api_url)")
    idx_client = src.find("FreqtradeClient(url=api_url)")
    assert idx_guard != -1, "bot_panel must check is_safe_local_api_url(api_url)"
    assert idx_client != -1
    assert idx_guard < idx_client, "SSRF guard must execute before constructing FreqtradeClient"


# ==============================================================================
# P1-1: Dashboard Explicit Save Button & app_data.db Capital Reset
# ==============================================================================
def test_dashboard_uses_explicit_save_button_not_autosave():
    src = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
    assert "Lưu cấu hình vốn & rủi ro" in src
    # Ensure every save_user_settings(cap_in, risk_in) is gated by an explicit st.button(...)
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            seg = ast.get_source_segment(src, node.test) or ""
            body_src = ast.get_source_segment(src, node) or ""
            if "save_user_settings(cap_in, risk_in)" in body_src and "st.button" not in seg:
                raise AssertionError(
                    f"Auto-save without explicit st.button click corrupts app_data.db: {seg}"
                )


def test_app_data_db_capital_is_1000():
    con = sqlite3.connect(ROOT / "app_data.db")
    try:
        row = con.execute("SELECT capital, risk_pct FROM user_settings WHERE id = 1").fetchone()
    finally:
        con.close()
    assert row is not None
    assert row[0] == pytest.approx(1000.0)
    assert row[1] == pytest.approx(1.5)


# ==============================================================================
# P1-2: alert_bot Closed Candle Evaluation & MODERATE_GAP Alignment
# ==============================================================================
def test_alert_bot_moderate_gap_aligned_to_1_0():
    from alert_bot import alert_bot

    assert alert_bot.MODERATE_GAP == pytest.approx(1.0)


def test_alert_bot_analyze_drops_unclosed_candle(monkeypatch):
    from alert_bot import alert_bot

    # Construct 260 oscillating ranging bars where all closed bars stay near 100.0,
    # and only the final UNCLOSED candle spikes down to 70.0 (huge negative Z-score).
    rng = np.random.default_rng(42)
    closed = (100.0 + np.sin(np.arange(259) * 0.6) * 1.5 + rng.normal(0, 0.2, 259)).tolist()
    closes = closed + [70.0]
    df_live = _make_ohlcv(closes)

    monkeypatch.setattr(alert_bot, "fetch_live_ohlcv", lambda *a, **kw: df_live.copy())
    monkeypatch.setattr(alert_bot, "min_notional", lambda sym: 5.0)

    row, detail = alert_bot.analyze("BTC/USDT", "1h", 50, legacy=False, regime=None, capital=1000.0, risk_pct=1.5)
    # Must evaluate the last CLOSED candle (~100), NOT the unclosed 70.0 candle
    assert row["price"] == pytest.approx(closed[-1], rel=1e-6)
    assert detail is None


# ==============================================================================
# P1-3: alert_bot._exchange Singleton Poisoning & 24h Refresh
# ==============================================================================
def test_alert_bot_exchange_not_poisoned_on_load_markets_failure(monkeypatch):
    import ccxt
    from alert_bot import alert_bot

    monkeypatch.setattr(alert_bot, "_exchange", None)
    if hasattr(alert_bot, "_exchange_loaded_at"):
        monkeypatch.setattr(alert_bot, "_exchange_loaded_at", 0.0)

    attempts = {"n": 0}

    class FakeExchange:
        def load_markets(self):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("transient network failure")

        def market(self, sym):
            return {"limits": {"cost": {"min": 5.0}}, "info": {"filters": []}}

    monkeypatch.setattr(ccxt, "binance", lambda *a, **kw: FakeExchange())

    # First call fails -> falls back to DEFAULT_MIN_NOTIONAL, must NOT leave broken _exchange cached
    assert alert_bot.min_notional("BTC/USDT") == pytest.approx(alert_bot.DEFAULT_MIN_NOTIONAL)
    assert alert_bot._exchange is None

    # Second call succeeds -> caches working exchange and returns 5.0
    assert alert_bot.min_notional("BTC/USDT") == pytest.approx(5.0)
    assert alert_bot._exchange is not None
    assert attempts["n"] == 2


def test_alert_bot_exchange_refreshes_after_24h(monkeypatch):
    import ccxt
    from alert_bot import alert_bot

    monkeypatch.setattr(alert_bot, "_exchange", None)
    if hasattr(alert_bot, "_exchange_loaded_at"):
        monkeypatch.setattr(alert_bot, "_exchange_loaded_at", 0.0)

    loads = {"n": 0}
    now = {"t": 1_000_000.0}
    monkeypatch.setattr(alert_bot.time, "time", lambda: now["t"])

    class FakeExchange:
        def load_markets(self):
            loads["n"] += 1

        def market(self, sym):
            return {"limits": {"cost": {"min": 5.0 if loads["n"] == 1 else 10.0}}, "info": {"filters": []}}

    monkeypatch.setattr(ccxt, "binance", lambda *a, **kw: FakeExchange())

    assert alert_bot.min_notional("BTC/USDT") == pytest.approx(5.0)
    now["t"] += 3600  # 1h later -> still cached
    assert alert_bot.min_notional("BTC/USDT") == pytest.approx(5.0)
    assert loads["n"] == 1

    now["t"] += 24 * 3600  # 24h+ later -> refreshes markets
    assert alert_bot.min_notional("BTC/USDT") == pytest.approx(10.0)
    assert loads["n"] == 2


# ==============================================================================
# P1-4: alert_bot Cooldown, status="sent", 4096 Split, 429 Retry, Session, trades_reply
# ==============================================================================
def test_alert_bot_save_state_atomic(tmp_path, monkeypatch):
    from alert_bot import alert_bot

    state_file = tmp_path / "alert_state.json"
    monkeypatch.setattr(alert_bot, "STATE_FILE", state_file)

    replaced = []
    orig_replace = os.replace

    def spy_replace(src, dst):
        replaced.append((Path(src).parent, Path(dst)))
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    alert_bot.save_state({"summary_date": "2026-12-02", "sent": []})

    assert replaced, "save_state must write atomically via os.replace"
    assert replaced[0][0] == tmp_path and replaced[0][1] == state_file
    assert json.loads(state_file.read_text())["summary_date"] == "2026-12-02"


def test_alert_bot_scan_cooldown_persistence_and_status_sent(tmp_path, monkeypatch):
    from alert_bot import alert_bot
    from quant_core import market_context, settings

    state_file = tmp_path / "alert_state.json"
    monkeypatch.setattr(alert_bot, "STATE_FILE", state_file)
    monkeypatch.setattr(alert_bot, "_last_sent", {})
    monkeypatch.setattr(settings, "get_user_settings", lambda: (1000.0, 1.5))
    monkeypatch.setattr(market_context, "btc_regime", lambda: None)
    monkeypatch.setattr(alert_bot, "freqtrade_context", lambda sym: "")
    monkeypatch.setattr(alert_bot.ai_advisor, "is_enabled", lambda: False)

    fake_detail = {
        "r": pd.Series({"ema_fast": 100.0, "ema_slow": 98.0}),
        "strategy": "🚀 TREND FOLLOWING",
        "is_long": True,
        "strong": False,
        "leverage": 3,
        "plan": SimpleNamespace(position_usd=100.0, stop_loss=95.0, take_profit=110.0, rr_ratio=2.0, risk_usd=15.0),
        "fplan": SimpleNamespace(position_usd=100.0, stop_loss=95.0, take_profit=110.0, rr_ratio=2.0, risk_usd=15.0),
        "capital": 1000.0,
    }

    def fake_analyze(*a, **kw):
        row = {
            "sym": "BTC/USDT", "price": 100.0, "z": 0.5, "gap": 2.0, "adf": 0.5,
            "chg24": 1.0, "status": "signal", "legacy": False, "min_notional": 5.0,
            "side": "LONG", "strategy": "🚀 TREND FOLLOWING",
        }
        return row, dict(fake_detail)

    monkeypatch.setattr(alert_bot, "analyze", fake_analyze)

    sent_calls = {"n": 0, "ok": False}

    def fake_send(msg, **kw):
        sent_calls["n"] += 1
        return sent_calls["ok"]

    monkeypatch.setattr(alert_bot, "send_telegram", fake_send)

    # 1. If send_telegram fails, status must NOT be marked "sent" and cooldown must NOT engage
    _, rows1 = alert_bot.scan(["BTC/USDT"], "1h", 50, cooldown_min=60, use_market_filter=False)
    assert rows1[0]["status"] == "signal"
    assert sent_calls["n"] == 1

    # 2. If send_telegram succeeds, status becomes "sent" and cooldown is persisted to alert_state.json
    sent_calls["ok"] = True
    _, rows2 = alert_bot.scan(["BTC/USDT"], "1h", 50, cooldown_min=60, use_market_filter=False)
    assert rows2[0]["status"] == "sent"
    assert sent_calls["n"] == 2
    saved = json.loads(state_file.read_text())
    assert saved.get("last_sent"), "Cooldown timestamps must be persisted in alert_state.json"

    # 3. Simulate restart (clear in-memory _last_sent): scan must still respect persisted cooldown
    #    AND row["status"] must NOT be falsely set to "sent" when skipped by cooldown!
    alert_bot._last_sent.clear()
    _, rows3 = alert_bot.scan(["BTC/USDT"], "1h", 50, cooldown_min=60, use_market_filter=False)
    assert sent_calls["n"] == 2, "Persisted cooldown should suppress duplicate alert after restart"
    assert rows3[0]["status"] != "sent", "Cooldown-skipped signal must not report status='sent'"


def test_alert_bot_telegram_split_429_and_fallback_check(monkeypatch):
    from alert_bot import alert_bot
    from quant_core import settings

    assert hasattr(alert_bot, "split_telegram_message")
    long_msg = "\n".join([f"Line {i}: " + ("x" * 100) for i in range(60)])
    chunks = alert_bot.split_telegram_message(long_msg, limit=4000)
    assert len(chunks) >= 2
    assert all(len(c) <= 4000 for c in chunks)
    assert "\n".join(chunks) == long_msg

    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "dummy-token")
    monkeypatch.setattr(settings, "TELEGRAM_CHAT_ID", "12345")
    monkeypatch.setattr(alert_bot.time, "sleep", lambda s: None)

    class FakeResp:
        def __init__(self, status_code, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload or {}
            self.text = text

        def json(self):
            return self._payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}")

    posts = []

    class FakeSession:
        def post(self, url, json=None, timeout=None):
            posts.append((url, json))
            idx = len(posts)
            if idx == 1:
                return FakeResp(429, {"parameters": {"retry_after": 0}})
            return FakeResp(200, {"ok": True})

    monkeypatch.setattr(alert_bot, "_tg_session", FakeSession())
    assert alert_bot.send_telegram("Hello") is True
    assert len(posts) == 2

    # Plain-text fallback failure must return False (not silently succeed)
    posts.clear()

    class FailingFallbackSession:
        def post(self, url, json=None, timeout=None):
            posts.append(json)
            return FakeResp(400, {}, "Bad Request")

    monkeypatch.setattr(alert_bot, "_tg_session", FailingFallbackSession())
    assert alert_bot.send_telegram("Bad *markdown") is False
    assert len(posts) == 2  # markdown attempt + plain-text fallback


def test_alert_bot_trades_reply_retries_transient_error(monkeypatch):
    from alert_bot import alert_bot

    monkeypatch.setattr(alert_bot, "open_trades", lambda: [
        {"bot": "Hybrid", "pair": "BTC/USDT", "short": False, "open": 50000.0,
         "date": "2026-12-02 10:00", "stake": 100.0, "lev": 1.0}
    ])
    monkeypatch.setattr(alert_bot.time, "sleep", lambda s: None)

    calls = {"n": 0}

    def flaky_ohlcv(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionResetError("reset")
        return _make_ohlcv([50000.0, 51000.0])

    monkeypatch.setattr(alert_bot, "fetch_live_ohlcv", flaky_ohlcv)
    reply = alert_bot.trades_reply()
    assert calls["n"] == 2
    assert "$51,000.00" in reply


# ==============================================================================
# P1-5: .env Telegram Collision Disabled
# ==============================================================================
def test_env_disables_freqtrade_telegram_polling():
    env_path = ROOT / ".env"
    if not env_path.exists():
        pytest.skip(".env not present")
    lines = [
        ln.strip() for ln in env_path.read_text(encoding="utf-8").splitlines()
        if ln.strip().startswith("FREQTRADE__TELEGRAM__ENABLED")
    ]
    assert lines == ['FREQTRADE__TELEGRAM__ENABLED="false"']


# ==============================================================================
# P1-15 & P2-5: run.sh Test Exit Status & Watchdog 401/403 Handling
# ==============================================================================
def test_run_sh_test_runs_node_even_when_pytest_fails(tmp_path):
    run_sh = (ROOT / "run.sh").read_text(encoding="utf-8")
    assert "cmd_test" in run_sh, "run.sh should define cmd_test handling both pytest and node exit codes"

    # Extract cmd_test and test it with fake PY / node commands
    fake_py = tmp_path / "fake_py"
    fake_py.write_text("#!/usr/bin/env bash\nexit 1\n")
    fake_py.chmod(0o755)

    node_marker = tmp_path / "node_ran"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_node = fake_bin / "node"
    fake_node.write_text(f"#!/usr/bin/env bash\ntouch '{node_marker}'\nexit 0\n")
    fake_node.chmod(0o755)

    # Source only cmd_test definition from run.sh
    res = subprocess.run(
        ["bash", "-c", f"""
set -euo pipefail
PY='{fake_py}'
eval "$(sed -n '/^cmd_test()/,/^}}/p' '{ROOT}/run.sh')"
PATH='{fake_bin}':"$PATH" cmd_test
"""],
        capture_output=True,
        text=True,
    )
    assert node_marker.exists(), "node --test must still execute when pytest fails"
    assert res.returncode != 0, "cmd_test must exit non-zero when pytest fails"


def test_run_sh_watchdog_distinguishes_401_403_from_hang(tmp_path):
    run_sh = (ROOT / "run.sh").read_text(encoding="utf-8")
    assert "401" in run_sh and "403" in run_sh, "cmd_watchdog must explicitly check HTTP 401/403"

    logdir = tmp_path / "logs"
    st = logdir / ".watchdog"
    st.mkdir(parents=True)
    # Pre-seed .bad=1 so any hang would immediately trigger a restart on next failure
    (st / "hybrid.bad").write_text("1")
    (logdir / "hybrid.pid").write_text("99999")
    (st / "last_run").write_text("9999999999")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    # Mock curl: Binance ping -> 0, /api/v1/health -> returns body + \n401
    fake_curl = fake_bin / "curl"
    fake_curl.write_text("""#!/usr/bin/env bash
if [[ "$*" == *"api.binance.com"* ]]; then
  exit 0
fi
printf '{"detail":"Unauthorized"}\\n401'
""")
    fake_curl.chmod(0o755)

    restart_marker = tmp_path / "restarted"
    script = f"""
set -euo pipefail
LOGDIR='{logdir}'
SERVICES=(hybrid)
FREQTRADE__API_SERVER__USERNAME=u
FREQTRADE__API_SERVER__PASSWORD=p
svc_port() {{ echo 8080; }}
svc_label() {{ echo "Bot Spot (Hybrid)"; }}
svc_pid() {{ echo "99999"; }}
svc_running() {{ return 0; }}
bot_notify_on() {{ return 1; }}
cmd_start() {{ touch '{restart_marker}'; }}
cmd_stop() {{ touch '{restart_marker}'; }}
stat() {{ echo 0; }}
eval "$(sed -n '/^cmd_watchdog()/,/^}}/p' '{ROOT}/run.sh')"
PATH='{fake_bin}':"$PATH" cmd_watchdog
"""
    res = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert not restart_marker.exists(), "Watchdog must NOT restart bot on HTTP 401/403 auth mismatch"
    assert not (st / "hybrid.bad").exists(), "Watchdog should clear .bad counter on 401/403"
    assert "401" in (logdir / "watchdog.log").read_text()
