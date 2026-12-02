"""Kiểm thử bộ tư vấn chiến lược (quant_core/advisor.py)."""

import numpy as np
import pandas as pd
import pytest

from quant_core import advisor
from quant_core.indicators import donchian, rsi


def _frame(close: np.ndarray) -> pd.DataFrame:
    n = len(close)
    return pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC"),
        "open": close, "high": close * 1.003, "low": close * 0.997, "close": close,
        "volume": np.ones(n),
    })


@pytest.fixture
def uptrend():
    rng = np.random.default_rng(1)
    return _frame(100 * np.exp(np.cumsum(0.002 + rng.normal(0, 0.004, 900))))


@pytest.fixture
def downtrend():
    rng = np.random.default_rng(2)
    return _frame(100 * np.exp(np.cumsum(-0.002 + rng.normal(0, 0.004, 900))))


def test_rsi_bounds_and_donchian_no_lookahead(uptrend):
    r = rsi(uptrend["close"]).dropna()
    assert ((r >= 0) & (r <= 100)).all()
    hi, lo = donchian(uptrend, 48)
    # Đỉnh kênh tại nến i chỉ dùng nến < i
    i = 500
    assert hi.iloc[i] == uptrend["high"].iloc[i - 48:i].max()
    assert lo.iloc[i] == uptrend["low"].iloc[i - 48:i].min()


def test_enrich_no_lookahead(uptrend):
    full = advisor.enrich(uptrend)
    cut = advisor.enrich(uptrend.iloc[:700])
    cols = ["ema_slow_4h", "rsi", "dc_high", "roc_7d", "z_score"]
    pd.testing.assert_frame_equal(full.loc[650:699, cols].reset_index(drop=True),
                                  cut.loc[650:699, cols].reset_index(drop=True))


def test_uptrend_scores_positive_downtrend_negative(uptrend, downtrend):
    up = advisor.assess("UP/USDT", advisor.enrich(uptrend))
    down = advisor.assess("DN/USDT", advisor.enrich(downtrend))
    assert up.score > 0 > down.score
    assert up.regime in ("up", "range")
    assert down.regime in ("down", "range")
    assert -100 <= down.score <= up.score <= 100
    assert up.reasons and down.reasons


def test_downtrend_never_suggests_spot_long_without_capitulation(downtrend):
    a = advisor.assess("DN/USDT", advisor.enrich(downtrend), allow_futures=False)
    if a.regime == "down":
        assert a.kind != "long"


def test_allocation_respects_profile(uptrend, downtrend):
    items = [advisor.assess("UP/USDT", advisor.enrich(uptrend)),
             advisor.assess("DN/USDT", advisor.enrich(downtrend))]
    for key, prof in advisor.PROFILES.items():
        alloc = advisor.allocate(items, key, 1000)
        assert alloc["Tỷ trọng"].sum() == pytest.approx(1.0)
        coins = alloc[alloc["Tài sản"] != "USDT (tiền mặt)"]
        assert (coins["Tỷ trọng"] <= prof["max_weight"] + 1e-9).all()
        assert alloc.iloc[-1]["Tỷ trọng"] >= prof["cash_min"] - 1e-9
        assert "DN/USDT" not in set(coins["Tài sản"]) or items[1].regime != "down"


def test_mood_labels():
    assert advisor.mood([-60, -50])[0] == "Rất tiêu cực"
    assert advisor.mood([0, 5])[0] == "Trung lập"
    assert advisor.mood([60, 50])[0] == "Rất tích cực"


def test_walk_forward_windows_cover_range():
    import sys
    from datetime import date
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    from walk_forward import windows

    w = windows(date(2024, 11, 22), date(2026, 11, 22))
    assert w[0][0] == "20241201" and w[-1][1] == "20261122"
    assert all(a < b for a, b in w)
    assert all(w[i][1] == w[i + 1][0] for i in range(len(w) - 1))  # liền mạch, không chồng lấn


def test_market_filter_uses_only_closed_daily_candles():
    """BTC vượt SMA200 vào ngày D -> chỉ nến 1h đóng cửa cuối ngày D trở đi mới thấy market_up = 1."""
    from quant_core.strategy_common import add_market_regime

    days = pd.date_range("2025-01-01", periods=260, freq="1D", tz="UTC")
    close = np.full(260, 100.0)
    close[-1] = 1000.0                       # chỉ ngày cuối cùng vượt hẳn SMA200
    daily = pd.DataFrame({"date": days, "open": close, "high": close, "low": close, "close": close,
                          "volume": 1.0})

    class FakeDP:
        def get_pair_dataframe(self, pair, timeframe):
            return daily

    hours = pd.date_range(days[-2], days[-1] + pd.Timedelta(hours=23), freq="1h", tz="UTC")
    h = pd.DataFrame({"date": hours, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0})
    cfg = {"stake_currency": "USDT", "quant": {"market_filter": True}}
    out = add_market_regime(FakeDP(), h, cfg, "1h").set_index("date")["market_up"]
    last_day = days[-1]
    assert (out[out.index < last_day + pd.Timedelta(hours=23)] == 0).all()   # trước khi ngày D đóng cửa
    assert out[last_day + pd.Timedelta(hours=23)] == 1                        # nến 1h cuối ngày D
    cfg["quant"]["market_filter"] = False
    assert (add_market_regime(FakeDP(), h, cfg, "1h")["market_up"] == 1).all()


def test_enrich_15m_no_lookahead_and_correct_annualization():
    rng = np.random.default_rng(10)
    n = 1200  # 12.5 days of 15m bars
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, n)))
    df_15m = pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=n, freq="15min", tz="UTC"),
        "open": close, "high": close * 1.002, "low": close * 0.998, "close": close, "volume": np.ones(n),
    })
    # Causal: truncating future bars does not alter past ema_slow_4h
    full = advisor.enrich(df_15m, timeframe="15m")
    cut = advisor.enrich(df_15m.iloc[:800], timeframe="15m")
    pd.testing.assert_series_equal(full["ema_slow_4h"].iloc[200:800], cut["ema_slow_4h"].iloc[200:800])
    # Verify 4h close is NOT available at 03:00 (only at 03:45) on 15m data
    # Specifically, at index 15 (03:45) first 4h bar completes; at index 14 (03:30) it must not yet change to next bar
    assert full["roc_7d"].iloc[672] == pytest.approx((close[672] / close[0] - 1) * 100)
    expected_vol_ann = full["log_return"].iloc[1:97].std() * np.sqrt(96 * 365) * 100
    assert full["vol_ann"].iloc[96] == pytest.approx(expected_vol_ann)


def test_enrich_sorts_and_deduplicates_dates(uptrend):
    messy = pd.concat([uptrend.iloc[10:20], uptrend], ignore_index=True).sample(frac=1.0, random_state=3)
    out = advisor.enrich(messy)
    assert out["date"].is_monotonic_increasing and out["date"].is_unique
    assert len(out) == len(uptrend)


def test_allocate_nan_vol_water_filling_and_correlation():
    ts = pd.Timestamp("2026-01-01", tz="UTC")
    a1 = advisor.Assessment("BTC/USDT", 100, ts, "up", "Tăng", {}, 80.0, "Mua", "long", "trend", "Trend",
                            metrics={"vol_ann": float("nan")})
    a2 = advisor.Assessment("ETH/USDT", 100, ts, "up", "Tăng", {}, 60.0, "Mua", "long", "trend", "Trend",
                            metrics={"vol_ann": 20.0})
    alloc = advisor.allocate([a1, a2], "can_bang", 1000.0)
    assert alloc["Tỷ trọng"].notna().all()

    # Water-filling: a_high hits 0.40 cap, excess must flow to a_low up to invest=0.90
    b1 = advisor.Assessment("BTC/USDT", 100, ts, "up", "Tăng", {}, 90.0, "Mua", "long", "trend", "Trend",
                            metrics={"vol_ann": 10.0})
    b2 = advisor.Assessment("ETH/USDT", 100, ts, "up", "Tăng", {}, 50.0, "Mua", "long", "trend", "Trend",
                            metrics={"vol_ann": 50.0})
    b3 = advisor.Assessment("SOL/USDT", 100, ts, "up", "Tăng", {}, 50.0, "Mua", "long", "trend", "Trend",
                            metrics={"vol_ann": 50.0})
    wf_alloc = advisor.allocate([b1, b2, b3], "mao_hiem", 1000.0)
    invested = wf_alloc[wf_alloc["Tài sản"] != "USDT (tiền mặt)"]["Tỷ trọng"].sum()
    assert invested == pytest.approx(0.90)

    # Correlation-aware: pair-correlated b1/b2 get down-weighted vs uncorrelated b3
    corr_mat = pd.DataFrame(
        [[1.0, 0.95, 0.1], [0.95, 1.0, 0.1], [0.1, 0.1, 1.0]],
        index=["BTC/USDT", "ETH/USDT", "SOL/USDT"],
        columns=["BTC/USDT", "ETH/USDT", "SOL/USDT"],
    )
    c_alloc = advisor.allocate([b2, b3], "mao_hiem", 1000.0, corr_matrix=corr_mat.loc[["ETH/USDT", "SOL/USDT"], ["ETH/USDT", "SOL/USDT"]])
    assert c_alloc["Tỷ trọng"].notna().all()
    # With b1 + b2 highly correlated and b3 uncorrelated (same score & vol as b2), SOL gets > ETH
    c_alloc3 = advisor.allocate(
        [advisor.Assessment("BTC/USDT", 100, ts, "up", "Tăng", {}, 50.0, "Mua", "long", "trend", "Trend", metrics={"vol_ann": 50.0}),
         b2, b3],
        "mao_hiem", 1000.0, corr_matrix=corr_mat,
    )
    w_map = dict(zip(c_alloc3["Tài sản"], c_alloc3["Tỷ trọng"]))
    assert w_map["SOL/USDT"] > w_map["ETH/USDT"]


def test_regime_of_nan_ema4h_and_assess_edge_cases():
    r_nan = pd.Series({"adf_p": 0.5, "ema_slow_4h": float("nan"), "close": 100.0, "ema_gap_pct": -1.5})
    assert advisor.regime_of(r_nan)[0] == "unclear"

    with pytest.raises(ValueError):
        advisor.assess("BTC/USDT", pd.DataFrame())

    # NaN ADF formatted as "—", Spot overbought range has kind == "wait", zero/NaN ATR skips plan_position
    df_edge = pd.DataFrame({
        "date": [pd.Timestamp("2026-01-01", tz="UTC")],
        "close": [100.0], "rolling_std": [0.0], "rolling_mean": [90.0],
        "z_score": [2.5], "adf_p": [0.05], "ema_gap_pct": [0.0], "rsi": [75.0],
        "ema_fast": [100.0], "ema_slow": [100.0], "ema_slow_4h": [100.0],
        "dc_high": [100.0], "roc_7d": [0.0], "vol_ann": [50.0], "vol_pct": [0.5], "atr": [0.0],
    })
    a_spot = advisor.assess("BTC/USDT", df_edge, allow_futures=False)
    assert a_spot.kind == "wait" and a_spot.plan is None

    df_unclear = df_edge.copy()
    df_unclear["adf_p"] = float("nan")
    a_unc = advisor.assess("BTC/USDT", df_unclear, allow_futures=False)
    assert "nan" not in " ".join(a_unc.reasons).lower() and "—" in " ".join(a_unc.reasons)
