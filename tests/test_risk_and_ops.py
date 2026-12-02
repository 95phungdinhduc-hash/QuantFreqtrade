"""TDD tests for quant_core.risk, market_context, settings, ai_advisor, data, ft_client, and tools."""

from __future__ import annotations

import math
import socket
import sqlite3
import warnings
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from quant_core import ai_advisor, data, market_context, risk, settings
from quant_core.ft_client import FreqtradeClient


# ------------------------------------------------------------------ P0-5: half_kelly
def test_half_kelly_filters_non_finite():
    r = pd.Series([0.02, -0.01, 0.03, -0.01, np.inf, -np.inf, np.nan])
    with warnings.catch_warnings(record=True) as rec:
        warnings.simplefilter("always")
        k = risk.half_kelly(r)
    assert math.isfinite(k) and k > 0
    assert not any("divide by zero" in str(w.message) for w in rec)


def test_half_kelly_breakeven_not_treated_as_full_loss():
    # Expectancy is +0.0025; old bug used q = 1 - p = 0.75 and returned 0.0
    r = pd.Series([0.02, -0.01, 0.0, 0.0])
    assert risk.half_kelly(r) > 0.0


def test_half_kelly_stake_size_unit_and_cap():
    # p=0.55, q=0.45, avg_win=0.20, avg_loss=0.20 -> b=1 -> kelly_risk=0.10 -> stake=0.10/0.20=0.50 -> half=25%
    r = pd.Series([0.20] * 11 + [-0.20] * 9)
    assert risk.half_kelly(r) == pytest.approx(25.0)
    # High edge with small avg loss caps cleanly at 100%
    r_high = pd.Series([0.03] * 6 + [-0.01] * 4)
    assert 0.0 < risk.half_kelly(r_high) <= 100.0


# ------------------------------------------------------------------ P0-6: plan_position
@pytest.mark.parametrize(
    "kwargs",
    [
        dict(capital=1000, risk_pct=1.5, entry=100, std=float("nan"), min_notional=21),
        dict(capital=1000, risk_pct=1.5, entry=100, std=0.0, min_notional=21),
        dict(capital=1000, risk_pct=1.5, entry=100, std=-5.0, min_notional=21),
        dict(capital=1000, risk_pct=1.5, entry=0.0, std=2.0, min_notional=21),
        dict(capital=1000, risk_pct=1.5, entry=-100.0, std=2.0, min_notional=21),
        dict(capital=-100, risk_pct=1.5, entry=100, std=2.0, min_notional=21),
        dict(capital=1000, risk_pct=-1.0, entry=100, std=2.0, min_notional=21),
    ],
)
def test_plan_position_invalid_inputs_return_zero_without_min_notional(kwargs):
    p = risk.plan_position(**kwargs)
    assert p.position_usd == 0.0
    assert p.risk_usd == 0.0
    assert p.coin_amount == 0.0


def test_plan_position_ignores_nan_or_non_positive_mean():
    p_nan = risk.plan_position(1000, 1.5, 100, 2, mean=float("nan"), is_long=True)
    assert p_nan.take_profit == pytest.approx(103.0)
    assert math.isfinite(p_nan.rr_ratio)

    p_neg = risk.plan_position(1000, 1.5, 100, 2, mean=-10.0, is_long=False)
    assert p_neg.take_profit == pytest.approx(97.0)


def test_plan_position_clamps_long_sl_and_short_tp():
    p_long = risk.plan_position(1000, 1.5, 100, 60, is_long=True, sl_std_mult=2.0)
    assert p_long.stop_loss >= 100 * 0.01
    assert p_long.stop_distance_pct <= 0.99

    p_short = risk.plan_position(1000, 1.5, 100, 60, is_long=False, tp_std_mult=2.0)
    assert p_short.take_profit > 0


def test_plan_position_fee_pct_accounts_for_fees():
    p_fee = risk.plan_position(1000, 1.5, 100, 2, is_long=True, sl_std_mult=1.0, fee_pct=0.002)
    assert p_fee.risk_usd == pytest.approx(15.0)
    assert p_fee.position_usd == pytest.approx(15.0 / (0.02 + 0.002))


def test_value_at_risk_filters_inf():
    var, cvar = risk.value_at_risk(pd.Series([0.01, -0.02, -0.03, np.inf, -np.inf]))
    assert math.isfinite(var) and math.isfinite(cvar)


# ------------------------------------------------------------------ P2-1: Crypto 365d metrics & legacy_backtest
def test_periods_per_year_crypto_365():
    assert risk.periods_per_year("15m") == 365 * 24 * 4
    assert risk.periods_per_year("1h") == 365 * 24
    assert risk.periods_per_year("4h") == 365 * 6
    assert risk.periods_per_year("1d") == 365
    assert risk.periods_per_year("5m") == 365 * 24 * 12
    with pytest.raises(ValueError):
        risk.periods_per_year("invalid")


def test_sharpe_and_sortino_ratios():
    r = pd.Series([0.01, -0.005, 0.02, -0.01, 0.015, np.nan, np.inf])
    ppy = 365 * 24
    clean = np.array([0.01, -0.005, 0.02, -0.01, 0.015])
    rf_p = (1.0 + 0.04) ** (1.0 / ppy) - 1.0
    ex = clean - rf_p
    expected_sharpe = np.mean(ex) / np.std(ex, ddof=1) * np.sqrt(ppy)
    assert risk.sharpe_ratio(r, timeframe="1h", rf_annual=0.04) == pytest.approx(expected_sharpe)

    # Sortino downside deviation uses ALL N observations
    downside_dev = np.sqrt(np.mean(np.minimum(ex, 0.0) ** 2))
    expected_sortino = np.mean(ex) / downside_dev * np.sqrt(ppy)
    assert risk.sortino_ratio(r, timeframe="1h", mar_annual=0.04) == pytest.approx(expected_sortino)

    assert risk.sharpe_ratio(pd.Series([0.01, 0.01, 0.01]), timeframe="1h") == 0.0
    assert math.isnan(risk.sharpe_ratio(pd.Series([0.01]), timeframe="1h"))


def test_max_drawdown_and_expectancy():
    assert risk.max_drawdown(pd.Series([-0.20])) == pytest.approx(-0.20)
    assert risk.max_drawdown(pd.Series([-1.50])) == pytest.approx(-1.0)
    assert risk.max_drawdown(pd.Series([100.0, 120.0, 90.0, 110.0]), is_equity=True) == pytest.approx(-0.25)
    assert risk.max_drawdown(pd.Series(dtype=float)) == 0.0
    assert risk.expectancy(pd.Series([0.02, -0.01, 0.0, np.nan, np.inf])) == pytest.approx(0.01 / 3)


def test_legacy_backtest_timeframe_validation_and_empty_guard(monkeypatch):
    from tools import legacy_backtest

    df = pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=10, freq="1h", tz="UTC"),
        "open": [100.0] * 10, "high": [101.0] * 10, "low": [99.0] * 10,
        "close": [100.0] * 10, "volume": [1.0] * 10,
    })
    monkeypatch.setattr(legacy_backtest, "load_ohlcv", lambda pair, tf: df)
    with pytest.raises(ValueError):
        legacy_backtest.run("BTC/USDT", "bad_tf", 50, -2.0, 0.0, 0.001)
    res = legacy_backtest.run("BTC/USDT", "1h", 50, -2.0, 0.0, 0.001)
    assert res["Số lệnh"] == 0 and res["Max DD %"] == 0.0

    # Non-empty valid path computes finite Sharpe and Max DD %
    rng = np.random.default_rng(5)
    n = 120
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, n)))
    df_full = pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC"),
        "open": close, "high": close * 1.01, "low": close * 0.99, "close": close, "volume": [1.0] * n,
    })
    monkeypatch.setattr(legacy_backtest, "load_ohlcv", lambda pair, tf: df_full)
    res_full = legacy_backtest.run("BTC/USDT", "1h", 20, -1.0, 0.5, 0.001)
    assert math.isfinite(res_full["Sharpe"]) and res_full["Max DD %"] <= 0.0


# ------------------------------------------------------------------ P1-7 & P1-9: market_context
def test_fetch_news_preserves_socket_timeout_and_strips_html(monkeypatch):
    old = socket.getdefaulttimeout()
    socket.setdefaulttimeout(42.0)

    class FakeResp:
        content = (
            b"<rss><channel><item>"
            b"<title>Bitcoin surge</title>"
            b"<description><![CDATA[<p><img src='https://x.io/crash-hack-ban.png'>Price rally</p>]]></description>"
            b"<link>https://example.com/1</link>"
            b"</item></channel></rss>"
        )

        def raise_for_status(self):
            pass

    monkeypatch.setattr("requests.get", lambda url, timeout=10, **kw: FakeResp())
    monkeypatch.setattr(market_context, "FEEDS", {"Test": "https://example.com/rss"})
    try:
        items = market_context.fetch_news(per_feed=5, timeout=3)
        assert socket.getdefaulttimeout() == 42.0
        assert len(items) == 1
        assert items[0]["score"] == 2  # surge + rally, NOT polluted by crash/hack/ban in img URL
    finally:
        socket.setdefaulttimeout(old)


def test_btc_regime_returns_none_on_stale_or_nan(monkeypatch):
    # Stale local fallback
    stale_dates = pd.date_range("2020-01-01", periods=220, freq="1D", tz="UTC")
    stale_df = pd.DataFrame({
        "date": stale_dates, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1.0,
    })
    monkeypatch.setattr("quant_core.data.fetch_live_ohlcv", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    monkeypatch.setattr("quant_core.data.load_ohlcv", lambda *a, **k: stale_df)
    assert market_context.btc_regime() is None

    # Fresh candles but NaN close -> NaN sma -> must return None (not Bearish)
    fresh_dates = pd.date_range(pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=219), periods=220, freq="1D")
    fresh_df = pd.DataFrame({
        "date": fresh_dates, "open": 100.0, "high": 100.0, "low": 100.0,
        "close": [100.0] * 219 + [float("nan")], "volume": 1.0,
    })
    monkeypatch.setattr("quant_core.data.load_ohlcv", lambda *a, **k: fresh_df)
    assert market_context.btc_regime() is None


# ------------------------------------------------------------------ P1-10: settings & ai_advisor
def test_settings_closes_connections_and_clamps_risk(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "APP_DB", tmp_path / "app.db")
    closed = []
    orig_connect = sqlite3.connect

    class TrackedConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __enter__(self):
            return self._inner.__enter__()

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def close(self):
            closed.append(True)
            return self._inner.close()

    monkeypatch.setattr(settings.sqlite3, "connect", lambda *a, **kw: TrackedConn(orig_connect(*a, **kw)))
    settings.save_user_settings(1000.0, 50.0)
    cap, r = settings.get_user_settings()
    assert cap == 1000.0 and r == 10.0
    settings.save_user_settings(1000.0, 0.01)
    _, r2 = settings.get_user_settings()
    assert r2 == 0.1
    settings.save_user_settings(2.0, 1.5)
    cap_min, _ = settings.get_user_settings()
    assert cap_min == 5.0
    assert len(closed) == 6


def test_ai_advisor_models_zero_ema_and_timeout(monkeypatch):
    assert all(m.startswith("gemini-2.") for m in ai_advisor.FALLBACK_MODELS)
    calls = []

    def fake_gen(prompt, max_tokens, temperature, timeout_ms):
        calls.append(prompt)
        return "ok"

    monkeypatch.setattr(ai_advisor, "_generate", fake_gen)
    out = ai_advisor.analyze("BTC/USDT", "1h", 100.0, 0.0, 100.0, 0.0, 0.1, "Asia", "Neutral")
    assert out == "ok" and len(calls) == 1

    # Restore _generate and verify overall timeout budget stops remaining fallback calls
    monkeypatch.undo()
    attempted = []
    ticks = iter([0.0, 0.0, 10.0])  # start=0s, model1 check=0s (1.5s left), model2 check=10s (expired)

    class FakeModels:
        def generate_content(self, model, contents, config):
            attempted.append(model)
            raise RuntimeError("503 overloaded")

    class FakeClient:
        models = FakeModels()

    monkeypatch.setattr(ai_advisor, "_get_client", lambda: FakeClient())
    monkeypatch.setattr(ai_advisor.time, "monotonic", lambda: next(ticks, 10.0))
    assert ai_advisor._generate("hi", 100, 0.1, timeout_ms=1500) is None
    assert len(attempted) == 1


# ------------------------------------------------------------------ P1-14 & P2-5: data, ft_client, readiness
def test_data_caches_exchange_and_deduplicates(tmp_path, monkeypatch):
    created = []

    class FakeEx:
        def __init__(self, cfg):
            created.append(cfg["options"]["defaultType"])

        def fetch_ohlcv(self, pair, tf, limit=300):
            return [
                [1700000000000, 1, 2, 1, 1.5, 10],
                [1700000000000, 1, 2, 1, 1.6, 12],  # duplicate ts
                [1700003600000, 1.6, 2, 1, 1.8, 15],
            ]

    monkeypatch.setitem(data._EXCHANGE_CACHE, "spot", None)
    data._EXCHANGE_CACHE.clear()
    import ccxt
    monkeypatch.setattr(ccxt, "binance", FakeEx)
    df1 = data.fetch_live_ohlcv("BTC/USDT", "1h")
    df2 = data.fetch_live_ohlcv("ETH/USDT", "1h")
    assert len(created) == 1  # cached!
    assert len(df1) == 2 and df1["close"].iloc[0] == 1.6 and len(df2) == 2


def test_ft_client_session_timeout_warning_and_validation(monkeypatch):
    with pytest.warns(UserWarning):
        c = FreqtradeClient(url="http://192.168.1.50:8080", username="u", password="p", timeout=3.5)
    assert hasattr(c, "_session")

    seen_timeouts = []

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"status": "pong"}

    def fake_get(url, **kw):
        seen_timeouts.append(kw.get("timeout"))
        return FakeResp()

    monkeypatch.setattr(c._session, "get", fake_get)
    assert c.ping() is True
    assert seen_timeouts == [3.5]

    monkeypatch.setattr(c, "_get", lambda *a, **kw: ["unexpected-list"])
    assert c.trades() == []
    assert c.daily() == []


def test_readiness_utc_open_date_comparison(tmp_path, monkeypatch):
    from tools import readiness

    ud = tmp_path / "user_data"
    ud.mkdir()
    db_path = ud / "tradesv3.hybrid.dryrun.sqlite"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, open_date TEXT, close_profit_abs REAL, is_open INTEGER)")
    # 59 days + 22 hours ago in UTC -> strictly < 60 full days
    open_dt = (datetime.now(timezone.utc) - timedelta(days=59, hours=22)).strftime("%Y-%m-%d %H:%M:%S")
    for _ in range(35):
        con.execute("INSERT INTO trades (open_date, close_profit_abs, is_open) VALUES (?, 1.0, 0)", (open_dt,))
    con.commit()
    con.close()

    monkeypatch.setattr(readiness, "UD", ud)
    monkeypatch.setattr(readiness, "BOTS", {"Hybrid": "tradesv3.hybrid.dryrun.sqlite"})
    readiness.results.clear()
    readiness.check_strategy()
    hybrid_row = [r for r in readiness.results if "Hybrid" in r[2]][0]
    assert hybrid_row[1] == "❌"
    assert "59 ngày" in hybrid_row[3]
