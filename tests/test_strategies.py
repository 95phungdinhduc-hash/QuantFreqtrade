"""TDD tests for Freqtrade strategies, strategy_common.py, and bot configurations."""

from __future__ import annotations

import json
import logging
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
STRAT_DIR = ROOT / "user_data" / "strategies"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(STRAT_DIR) not in sys.path:
    sys.path.insert(0, str(STRAT_DIR))

from freqtrade.enums import CandleType, RunMode
from freqtrade.persistence import Order, Trade, init_db
from QuantBreakoutStrategy import QuantBreakoutStrategy
from QuantHybridStrategy import QuantHybridFuturesStrategy, QuantHybridStrategy
from QuantSmartDCAStrategy import DCA_UNITS, QuantSmartDCAStrategy
from QuantZScoreStrategy import QuantZScoreStrategy

from quant_core.strategy_common import (
    QuantRiskMixin,
    add_market_regime,
    make_corr_fn,
    market_long_ok,
    market_short_ok,
    open_positions,
    portfolio_allows,
)


@pytest.fixture(autouse=True)
def _in_memory_trade_db():
    init_db("sqlite://")
    yield


def _make_strategy(cls, *, capital: float = 1000.0, risk_pct: float = 1.5, max_open_trades: int = 3,
                   df: pd.DataFrame | None = None, runmode: RunMode = RunMode.BACKTEST,
                   news_filter: bool = True, market_filter: bool = True):
    is_fut = getattr(cls, "can_short", False)
    cfg = {
        "dry_run": True,
        "stake_currency": "USDT",
        "max_open_trades": max_open_trades,
        "trading_mode": "futures" if is_fut else "spot",
        "candle_type_def": CandleType.FUTURES if is_fut else CandleType.SPOT,
        "quant": {
            "risk_pct": risk_pct,
            "sync_risk_from_dashboard": False,
            "news_filter": news_filter,
            "market_filter": market_filter,
            "max_leverage": 5,
        },
    }
    strat = cls(cfg)
    strat.config = cfg
    strat.dp = SimpleNamespace(
        runmode=runmode,
        get_analyzed_dataframe=lambda pair, tf: (df, datetime(2026, 1, 1, tzinfo=timezone.utc)),
        get_pair_dataframe=lambda pair, tf: pd.DataFrame(),
    )
    strat.wallets = SimpleNamespace(get_total_stake_amount=lambda: capital)
    return strat


def _candle_df(close: float = 100.0, rolling_std: float = 2.0, atr: float = 2.0,
               z_score: float = -2.5) -> pd.DataFrame:
    return pd.DataFrame({
        "date": [datetime(2026, 1, 1, 0, tzinfo=timezone.utc),
                 datetime(2026, 1, 1, 1, tzinfo=timezone.utc)],
        "open": [close, close],
        "high": [close * 1.01, close * 1.01],
        "low": [close * 0.99, close * 0.99],
        "close": [close, close],
        "volume": [100.0, 100.0],
        "rolling_std": [rolling_std, rolling_std],
        "atr": [atr, atr],
        "z_score": [z_score, z_score],
    })


def _make_trade(*, open_rate: float = 100.0, leverage: float = 1.0, is_short: bool = False,
                stake: float = 100.0, enter_tag: str = "trend") -> Trade:
    t = Trade(
        pair="BTC/USDT:USDT" if is_short else "BTC/USDT",
        stake_amount=stake,
        amount=stake * leverage / open_rate,
        fee_open=0.001,
        fee_close=0.001,
        open_rate=open_rate,
        is_open=True,
        open_date=datetime(2026, 1, 1, 2, tzinfo=timezone.utc),
        exchange="binance",
        leverage=leverage,
        is_short=is_short,
        enter_tag=enter_tag,
        price_precision=4,
        precision_mode_price=2,
    )
    Trade.session.add(t)
    Trade.session.commit()
    return t


# ------------------------------------------------------------------ P0-1: Futures leverage & after_fill
def test_futures_custom_stake_amount_caps_stop_dist_by_leverage():
    df = _candle_df(close=100.0, rolling_std=8.0)  # 2*std/close = 16% > abs(stoploss)/5
    strat = _make_strategy(QuantHybridFuturesStrategy, capital=1000.0, risk_pct=1.5,
                           max_open_trades=1, df=df)
    stake = strat.custom_stake_amount(
        "BTC/USDT:USDT", datetime(2026, 1, 1, 2, tzinfo=timezone.utc), 100.0,
        proposed_stake=100.0, min_stake=5.0, max_stake=1000.0, leverage=5.0,
        entry_tag="trend_short", side="short",
    )
    # Expected: stop_dist is capped at abs(stoploss) / 5.0, so stake * leverage * (abs(stoploss)/5) == 15 USDT
    expected_stop = abs(strat.stoploss) / 5.0
    expected_stake = min(1000.0 * 0.015 / expected_stop / 5.0, 500.0)
    assert stake == pytest.approx(expected_stake, rel=1e-6)


def test_futures_custom_stoploss_clamps_after_fill_within_roe_limit():
    df = _candle_df(close=100.0, rolling_std=10.0)  # 2*std = 20.0 -> 20% price move!
    strat = _make_strategy(QuantHybridFuturesStrategy, capital=1000.0, df=df)
    trade = _make_trade(open_rate=100.0, leverage=3.0, is_short=True, enter_tag="trend_short")
    trade.adjust_stop_loss(100.0, strat.stoploss, initial=True)

    sl_ratio = strat.custom_stoploss(
        "BTC/USDT:USDT", trade, datetime(2026, 1, 1, 2, tzinfo=timezone.utc),
        current_rate=100.0, current_profit=0.0, after_fill=True,
    )
    assert sl_ratio is not None
    # Convert returned leveraged stoploss ratio at current_rate=100 into absolute short SL price:
    max_price_move = abs(strat.stoploss) / 3.0
    implied_sl_price = 100.0 * (1.0 + abs(sl_ratio) / 3.0)
    assert implied_sl_price <= 100.0 * (1.0 + max_price_move) + 1e-6


# ------------------------------------------------------------------ P0-2: min_stake skip (no max clamp)
def test_risk_stake_skips_when_below_min_stake_threshold():
    df = _candle_df(close=100.0, rolling_std=5.0, atr=5.0)
    # capital=100, risk=1.5% => 1.5 USDT risk. With 10% stop => stake=15 USDT. min_stake=25 => 15*1.3=19.5 < 25 -> 0.0
    hybrid = _make_strategy(QuantHybridStrategy, capital=100.0, risk_pct=1.5, df=df)
    assert hybrid.custom_stake_amount(
        "BTC/USDT", datetime(2026, 1, 1, 2, tzinfo=timezone.utc), 100.0,
        20.0, min_stake=25.0, max_stake=100.0, leverage=1.0, entry_tag="trend", side="long",
    ) == 0.0

    breakout = _make_strategy(QuantBreakoutStrategy, capital=100.0, risk_pct=1.5, df=df)
    assert breakout.custom_stake_amount(
        "BTC/USDT", datetime(2026, 1, 1, 2, tzinfo=timezone.utc), 100.0,
        20.0, min_stake=25.0, max_stake=100.0, leverage=1.0, entry_tag="breakout", side="long",
    ) == 0.0

    # SmartDCA budget = 100*0.015/0.12 = 12.5 => first slice = 12.5 * 1/3.5 = 3.57; min_stake=10 => 3.57*1.3 < 10 -> 0.0
    dca = _make_strategy(QuantSmartDCAStrategy, capital=100.0, risk_pct=1.5, df=df)
    assert dca.custom_stake_amount(
        "BTC/USDT", datetime(2026, 1, 1, 2, tzinfo=timezone.utc), 100.0,
        20.0, min_stake=10.0, max_stake=100.0, leverage=1.0, entry_tag="dca", side="long",
    ) == 0.0


def test_smart_dca_adjust_trade_position_respects_budget():
    dca = _make_strategy(QuantSmartDCAStrategy, capital=1000.0, risk_pct=1.5, max_open_trades=3)
    budget = dca._budget(1000.0, 1000.0)
    # Simulate entry #1 slightly larger than 1 unit (e.g. +25% min_stake rounding) and DCA #1 already filled
    first_stake = budget * DCA_UNITS[0] / sum(DCA_UNITS) * 1.25
    total_so_far = first_stake * 2.0
    trade = _make_trade(open_rate=97.0, leverage=1.0, is_short=False, stake=total_so_far, enter_tag="dca")
    trade.orders.append(Order(
        order_id="o1", ft_order_side="buy", ft_pair="BTC/USDT", ft_is_open=False,
        ft_amount=first_stake / 100.0, ft_price=100.0,
        status="closed", order_type="limit", side="buy", price=100.0, average=100.0,
        amount=first_stake / 100.0, filled=first_stake / 100.0,
        cost=first_stake,
    ))
    trade.orders.append(Order(
        order_id="o2", ft_order_side="buy", ft_pair="BTC/USDT", ft_is_open=False,
        ft_amount=first_stake / 94.0, ft_price=94.0,
        status="closed", order_type="limit", side="buy", price=94.0, average=94.0,
        amount=first_stake / 94.0, filled=first_stake / 94.0,
        cost=first_stake,
    ))
    Trade.session.commit()

    add2 = dca.adjust_trade_position(
        trade, datetime(2026, 1, 1, 3, tzinfo=timezone.utc), 88.0,
        current_profit=-0.09, min_stake=5.0, max_stake=1000.0,
        current_entry_rate=88.0, current_exit_rate=88.0,
        current_entry_profit=-0.09, current_exit_profit=-0.09,
    )
    assert add2 is not None
    add2_amt, tag2 = add2
    assert tag2 == "dca_add_2"
    assert trade.stake_amount + add2_amt <= budget + 1e-6


# ------------------------------------------------------------------ P0-3: SmartDCA after_fill stoploss
def test_smart_dca_updates_stoploss_after_dca_fill():
    dca = _make_strategy(QuantSmartDCAStrategy, capital=1000.0)
    assert dca.use_custom_stoploss is True
    assert "after_fill" in dca.custom_stoploss.__code__.co_varnames
    dca._ft_stop_uses_after_fill = True

    trade = _make_trade(open_rate=100.0, leverage=1.0, is_short=False, stake=35.0, enter_tag="dca")
    now = datetime(2026, 1, 1, 2, tzinfo=timezone.utc)
    trade.adjust_stop_loss(100.0, dca.stoploss, initial=True)
    assert trade.stop_loss == pytest.approx(88.0, abs=1e-3)

    # Simulate DCA #1 fill lowering averaged open_rate to 95.0
    trade.open_rate = 95.0
    dca.ft_stoploss_adjust(92.0, trade, now + timedelta(hours=1), -0.0315, dca.stoploss, after_fill=True)
    assert trade.stop_loss == pytest.approx(95.0 * 0.88, abs=1e-2)

    # Normal tick (after_fill=False) when price bounces must NOT trail stoploss above 83.6
    dca.ft_stoploss_adjust(97.0, trade, now + timedelta(hours=2), 0.021, dca.stoploss, after_fill=False)
    assert trade.stop_loss == pytest.approx(95.0 * 0.88, abs=1e-2)


# ------------------------------------------------------------------ P0-4, P1-11, P1-15: Config hardening
def test_configs_hardening_and_correlation_settings():
    spot_cfg = json.loads((ROOT / "user_data" / "config.json").read_text())
    fut_cfg = json.loads((ROOT / "user_data" / "config.futures.json").read_text())

    assert spot_cfg["order_types"]["stoploss"] == "market"
    assert spot_cfg["quant"]["max_correlated_open"] == 2
    assert spot_cfg["quant"]["corr_threshold"] == pytest.approx(0.8)
    assert spot_cfg["fiat_display_currency"] == ""
    assert spot_cfg["db_url"] == "sqlite:///user_data/tradesv3.hybrid.dryrun.sqlite"
    assert fut_cfg["fiat_display_currency"] == ""


# ------------------------------------------------------------------ P0-7: make_corr_fn & portfolio_allows NaN/Inf
def test_make_corr_fn_handles_nonpositive_duplicates_and_constant_series():
    dates = pd.date_range("2026-01-01", periods=100, freq="1h", tz="UTC")
    btc = pd.DataFrame({
        "date": list(dates) + [dates[-1]],
        "close": [0.0, -5.0] + list(np.linspace(100, 120, 98)) + [125.0],
    })
    flat = pd.DataFrame({"date": dates, "close": [50.0] * 100})

    dp = SimpleNamespace(
        get_pair_dataframe=lambda pair, tf: btc if pair.startswith("BTC") else flat
    )
    corr = make_corr_fn(dp, {"stake_currency": "USDT", "trading_mode": "spot"}, "1h")
    res = corr("BTC", "FLAT")
    assert res is None  # constant series must return None, not NaN


def test_portfolio_allows_fails_closed_on_nan_or_inf_corr(tmp_path):
    import sqlite3

    db = tmp_path / "tradesv3.hybrid.dryrun.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, pair TEXT, is_short INTEGER, is_open INTEGER)")
    con.execute("INSERT INTO trades (pair, is_short, is_open) VALUES ('ETH/USDT', 0, 1)")
    con.commit()
    con.close()

    cfg = {"dry_run": True, "quant": {"max_total_open": 4, "max_correlated_open": 1, "corr_threshold": 0.8}}
    assert not portfolio_allows(cfg, "BTC/USDT", "long", [db], corr_fn=lambda a, b: float("nan"))
    assert not portfolio_allows(cfg, "BTC/USDT", "long", [db], corr_fn=lambda a, b: float("inf"))


# ------------------------------------------------------------------ P1-7: add_market_regime & _news_allows
def test_add_market_regime_fails_closed_with_warning_when_btc_missing_or_short(caplog):
    base_df = pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=5, freq="1h", tz="UTC"),
        "close": [100.0] * 5,
    })
    cfg = {"stake_currency": "USDT", "trading_mode": "spot", "quant": {"market_filter": True}}

    dp_empty = SimpleNamespace(get_pair_dataframe=lambda pair, tf: pd.DataFrame())
    with caplog.at_level(logging.WARNING):
        out_empty = add_market_regime(dp_empty, base_df.copy(), cfg, "1h")
    assert len(caplog.records) >= 1
    assert out_empty["market_up"].isna().all()
    assert not market_long_ok(out_empty, cfg).any()
    assert not market_short_ok(out_empty, cfg).any()

    short_btc = pd.DataFrame({
        "date": pd.date_range("2025-11-01", periods=50, freq="1D", tz="UTC"),
        "close": [90000.0] * 50,
    })
    dp_short = SimpleNamespace(get_pair_dataframe=lambda pair, tf: short_btc)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        out_short = add_market_regime(dp_short, base_df.copy(), cfg, "1h")
    assert len(caplog.records) >= 1
    assert out_short["market_up"].isna().all()
    assert not market_long_ok(out_short, cfg).any()
    assert not market_short_ok(out_short, cfg).any()


def test_news_allows_blocks_short_on_very_bullish_and_uses_bot_loop_cache(monkeypatch):
    import quant_core.market_context as mc

    calls = []
    monkeypatch.setattr(mc, "news_sentiment_score", lambda: (calls.append(1) or 5))

    class DummyBot(QuantRiskMixin):
        timeframe = "1h"

        def __init__(self):
            self.config = {"dry_run": True, "quant": {"news_filter": True}}
            self.dp = SimpleNamespace(runmode=RunMode.DRY_RUN, get_pair_dataframe=lambda p, t: pd.DataFrame())
            self.wallets = None

    bot = DummyBot()
    bot.bot_loop_start(current_time=datetime.now(timezone.utc))
    assert len(calls) == 1
    # confirm_trade_entry / _news_allows must NOT re-fetch synchronously when cache is warm
    assert bot._news_allows("BTC/USDT:USDT", "short") is False
    assert bot._news_allows("BTC/USDT:USDT", "long") is True
    assert len(calls) == 1


# ------------------------------------------------------------------ P1-11: open_positions & portfolio_allows fail-closed
def test_open_positions_raises_and_portfolio_allows_fails_closed_on_corrupt_db(tmp_path):
    bad_db = tmp_path / "tradesv3.broken.dryrun.sqlite"
    bad_db.write_text("not a sqlite database")

    with pytest.raises(Exception):
        open_positions([bad_db])

    cfg = {"dry_run": True, "quant": {"max_total_open": 4, "one_bot_per_pair": True}}
    assert portfolio_allows(cfg, "BTC/USDT", "long", [bad_db]) is False


# ------------------------------------------------------------------ P1-12: Spot custom_stoploss clamp
def test_spot_strategies_clamp_custom_stoploss_within_stoploss_limit():
    df = _candle_df(close=100.0, rolling_std=15.0, atr=10.0)  # 2*std=30 (30%), 2.5*atr=25 (25%)
    hybrid = _make_strategy(QuantHybridStrategy, df=df)
    t_h = _make_trade(open_rate=100.0, leverage=1.0, is_short=False, enter_tag="trend")
    t_h.adjust_stop_loss(100.0, hybrid.stoploss, initial=True)
    sl_h = hybrid.custom_stoploss(
        "BTC/USDT", t_h, datetime(2026, 1, 1, 2, tzinfo=timezone.utc),
        current_rate=100.0, current_profit=0.0, after_fill=True,
    )
    assert sl_h is not None
    assert 100.0 * (1.0 - abs(sl_h)) >= 100.0 * (1.0 - abs(hybrid.stoploss)) - 1e-6

    breakout = _make_strategy(QuantBreakoutStrategy, df=df)
    t_b = _make_trade(open_rate=100.0, leverage=1.0, is_short=False, enter_tag="breakout")
    t_b.adjust_stop_loss(100.0, breakout.stoploss, initial=True)
    sl_b = breakout.custom_stoploss(
        "BTC/USDT", t_b, datetime(2026, 1, 1, 2, tzinfo=timezone.utc),
        current_rate=100.0, current_profit=0.0, after_fill=True,
    )
    assert sl_b is not None
    assert 100.0 * (1.0 - abs(sl_b)) >= 100.0 * (1.0 - abs(breakout.stoploss)) - 1e-6


# ------------------------------------------------------------------ P1-13: Breakout zero-vol, warmup, SmartDCA params
def test_breakout_zero_volume_window_yields_nan_not_inf():
    n = 120
    dates = pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC")
    vols = [0.0] * 60 + [10.0] * 60
    close = np.linspace(100.0, 120.0, n)
    df = pd.DataFrame({
        "date": dates,
        "open": close * 0.999,
        "high": close * 1.005,
        "low": close * 0.995,
        "close": close,
        "volume": vols,
    })
    breakout = _make_strategy(QuantBreakoutStrategy, market_filter=False)
    out = breakout.populate_indicators(df, {"pair": "BTC/USDT"})
    assert not np.isinf(out["vol_ratio"].dropna()).any()
    assert pd.isna(out["vol_ratio"].iloc[60])


def test_startup_candle_count_at_least_400():
    for cls in (QuantHybridStrategy, QuantHybridFuturesStrategy, QuantBreakoutStrategy, QuantSmartDCAStrategy):
        assert cls.startup_candle_count >= 400


def test_smart_dca_non_overlapping_add_drops_and_fee_aware_z_revert():
    assert QuantSmartDCAStrategy.add_drop_1.high < QuantSmartDCAStrategy.add_drop_2.low

    df = _candle_df(close=100.0, z_score=1.5)
    dca = _make_strategy(QuantSmartDCAStrategy, df=df)
    trade = _make_trade(open_rate=100.0, stake=50.0, enter_tag="dca")
    # At 0.6% profit, fee + slippage leaves too little margin -> must NOT exit on z_revert
    assert dca.custom_exit("BTC/USDT", trade, datetime(2026, 1, 1, 2, tzinfo=timezone.utc), 100.6, 0.006) is None
    # Above profit floor (e.g. 1.2%), z_revert exits
    assert dca.custom_exit("BTC/USDT", trade, datetime(2026, 1, 1, 2, tzinfo=timezone.utc), 101.2, 0.012) == "z_revert"


# ------------------------------------------------------------------ P2-2: Capital cap, enter_tag guard, ZScore warning
def test_single_trade_stake_cap_prevents_concentration():
    df = _candle_df(close=100.0, rolling_std=0.1, atr=0.1)  # tiny stop_dist -> risk formula wants huge stake
    hybrid = _make_strategy(QuantHybridStrategy, capital=1000.0, risk_pct=10.0, max_open_trades=3, df=df)
    stake_h = hybrid.custom_stake_amount(
        "BTC/USDT", datetime(2026, 1, 1, 2, tzinfo=timezone.utc), 100.0,
        proposed_stake=333.0, min_stake=5.0, max_stake=990.0, leverage=1.0, entry_tag="trend", side="long",
    )
    assert stake_h <= 1000.0 / 3 + 1e-6

    breakout = _make_strategy(QuantBreakoutStrategy, capital=1000.0, risk_pct=10.0, max_open_trades=3, df=df)
    stake_b = breakout.custom_stake_amount(
        "BTC/USDT", datetime(2026, 1, 1, 2, tzinfo=timezone.utc), 100.0,
        proposed_stake=333.0, min_stake=5.0, max_stake=990.0, leverage=1.0, entry_tag="breakout", side="long",
    )
    assert stake_b <= 1000.0 / 3 + 1e-6


def test_hybrid_enter_tag_guard_raises_on_overlap():
    df = pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=3, freq="1h", tz="UTC"),
        "open": [100.0, 100.0, 100.0],
        "close": [101.0, 101.0, 101.0],
        "volume": [10.0, 10.0, 10.0],
        "adf_p": [0.1, 0.1, 0.1],
        "z_score": [-3.0, -1.0, 0.0],
        "ema_gap_pct": [0.5, 2.0, 2.0],
        "ema_slow_4h": [90.0, 90.0, 90.0],
        "market_up": [1.0, 1.0, 1.0],
    })
    strat = _make_strategy(QuantHybridStrategy, market_filter=True)
    # Force an overlap by monkeypatching _trend_long to return True where _mean_rev_long is True
    strat._trend_long = lambda d: pd.Series([False, True, False], index=d.index)
    with pytest.raises(ValueError, match="enter_tag|Overlapping"):
        strat.populate_entry_trend(df.copy(), {"pair": "BTC/USDT"})


def test_zscore_strategy_marked_backtest_only():
    doc = (QuantZScoreStrategy.__doc__ or "") + (__import__("QuantZScoreStrategy").__doc__ or "")
    assert "backtest" in doc.lower() and "live" in doc.lower()
