"""
Kiểm thử tích hợp: chạy Freqtrade backtest thật trên dữ liệu đã import.
Bỏ qua nếu chưa có dữ liệu (chạy ./run.sh import trước).
Nếu môi trường offline (Binance exchangeInfo không truy cập được), tự động dùng
static Binance markets metadata để chạy Freqtrade Backtesting engine thật mà không giả lập chiến lược.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FT = ROOT / ".venv" / "bin" / "freqtrade"
HAS_DATA = (ROOT / "user_data/data/binance/BTC_USDT-1h.feather").exists()
HAS_FUT_DATA = (ROOT / "user_data/data/binance/futures/BTC_USDT_USDT-1h-futures.feather").exists()


def _env():
    from quant_core import settings  # load .env into os.environ

    assert settings.USER_DATA == ROOT / "user_data"
    return os.environ.copy()


def _static_binance_markets(is_fut: bool) -> dict[str, dict]:
    markets = {}
    for base in ("BTC", "ETH", "SOL", "BNB"):
        sym = f"{base}/USDT:USDT" if is_fut else f"{base}/USDT"
        markets[sym] = {
            "id": f"{base}USDT",
            "symbol": sym,
            "base": base,
            "quote": "USDT",
            "settle": "USDT" if is_fut else None,
            "active": True,
            "spot": not is_fut,
            "margin": False,
            "swap": is_fut,
            "future": False,
            "linear": True if is_fut else None,
            "contract": is_fut,
            "contractSize": 1.0 if is_fut else None,
            "type": "swap" if is_fut else "spot",
            "precision": {"amount": 0.0001, "price": 0.01},
            "limits": {
                "amount": {"min": 0.0001, "max": 10000.0},
                "price": {"min": 0.01, "max": 1000000.0},
                "cost": {"min": 5.0, "max": 10000000.0},
                "leverage": {"min": 1.0, "max": 20.0},
            },
            "maker": 0.0002 if is_fut else 0.001,
            "taker": 0.0005 if is_fut else 0.001,
            "percentage": True,
            "tierBased": False,
        }
    return markets


def _run_offline_backtest(strategy: str, config: str, pair: str, monkeypatch) -> dict:
    import quant_core.settings  # load .env into os.environ
    from freqtrade.commands.optimize_commands import setup_optimize_configuration
    from freqtrade.enums import RunMode
    from freqtrade.exchange.binance import Binance
    from freqtrade.optimize.backtesting import Backtesting

    assert quant_core.settings.USER_DATA == ROOT / "user_data"

    def offline_reload(self, force: bool = False, *, load_leverage_tiers: bool = True) -> None:
        is_fut = self.trading_mode.value == "futures"
        markets = _static_binance_markets(is_fut)
        self._markets = markets
        self._api.set_markets(list(markets.values()))
        self._api_async.set_markets(list(markets.values()))
        self._last_markets_refresh = 9999999999999
        if load_leverage_tiers and is_fut:
            self._leverage_tiers = {
                sym: [{
                    "tier": 1, "minNotional": 0.0, "maxNotional": 1000000.0,
                    "maintenanceMarginRate": 0.01, "maxLeverage": 20, "info": {},
                }]
                for sym in markets
            }

    monkeypatch.setattr(Binance, "reload_markets", offline_reload)
    cfg = setup_optimize_configuration(
        {
            "config": [str(ROOT / config)],
            "strategy": strategy,
            "pairs": [pair],
            "timerange": "20260801-20261101",
            "export": "none",
            "cache": "none",
            "datadir": str(ROOT / "user_data/data/binance"),
        },
        RunMode.BACKTEST,
    )
    bt = Backtesting(cfg)
    bt.start()
    return bt.results


@pytest.mark.skipif(not HAS_DATA, reason="chưa có dữ liệu")
@pytest.mark.parametrize("strategy,config,pair", [
    ("QuantZScoreStrategy", "user_data/config.json", "BTC/USDT"),
    ("QuantHybridStrategy", "user_data/config.json", "BTC/USDT"),
    ("QuantBreakoutStrategy", "user_data/config.json", "BTC/USDT"),
    ("QuantSmartDCAStrategy", "user_data/config.json", "BTC/USDT"),
    pytest.param(
        "QuantHybridFuturesStrategy",
        "user_data/config.futures.json",
        "BTC/USDT:USDT",
        marks=pytest.mark.skipif(not HAS_FUT_DATA, reason="chưa có dữ liệu futures"),
    ),
])
def test_backtest_runs(strategy, config, pair, monkeypatch):
    res = subprocess.run(
        [str(FT), "backtesting", "-c", config, "-s", strategy, "-p", pair,
         "--timerange", "20260801-20261101", "--export", "none", "--cache", "none"],
        cwd=ROOT, capture_output=True, text=True, env=_env(), timeout=300)
    if res.returncode == 0:
        assert "STRATEGY SUMMARY" in res.stdout
        return
    if "ExchangeNotAvailable" in res.stderr or "Could not load markets" in res.stderr:
        results = _run_offline_backtest(strategy, config, pair, monkeypatch)
        assert strategy in results.get("strategy", {})
        assert results["strategy"][strategy]["total_trades"] >= 0
        return
    pytest.fail(res.stdout[-2000:] + res.stderr[-2000:])


def test_strategies_are_discoverable():
    res = subprocess.run([str(FT), "list-strategies", "-c", "user_data/config.json", "-1"],
                         cwd=ROOT, capture_output=True, text=True, env=_env(), timeout=120)
    assert res.returncode == 0, res.stderr[-2000:]
    for name in ["QuantZScoreStrategy", "QuantHybridStrategy", "QuantHybridFuturesStrategy",
                 "QuantBreakoutStrategy", "QuantSmartDCAStrategy"]:
        assert name in res.stdout
