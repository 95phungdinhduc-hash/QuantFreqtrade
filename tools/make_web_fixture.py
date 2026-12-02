"""
Tạo dữ liệu mẫu để kiểm tra web app (docs/js/indicators.js) cho ra ĐÚNG số giống bản Python.

Chạy:  .venv/bin/python tools/make_web_fixture.py     -> ghi tests/web/fixture.json
Sau đó: node --test tests/web

Dữ liệu cố định (sinh ngẫu nhiên có seed) -> chạy lại vẫn ra cùng file, không cần mạng.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from alert_bot.alert_bot import pick_signal  # noqa: E402
from quant_core.indicators import add_quant_indicators, adf_pvalue, rolling_adf_pvalue, rsi  # noqa: E402
from quant_core.risk import plan_position  # noqa: E402
from statsmodels.tsa.adfvalues import mackinnonp  # noqa: E402


def _load_dashboard_funcs(*names: str) -> dict[str, object]:
    src = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns: dict[str, object] = {"ADF_THRESHOLD": 0.20, "Z_ENTRY": 2.0, "TREND_GAP": 1.0, "np": np, "pd": pd}
    wanted = set(names)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            mod = ast.Module(body=[node], type_ignores=[])
            ast.fix_missing_locations(mod)
            exec(compile(mod, str(ROOT / "dashboard" / "app.py"), "exec"), ns)
    return {k: ns[k] for k in names}


def series(seed: int, n: int, kind: str) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    if kind == "trend":
        close = 60000 * np.exp(np.cumsum(rng.normal(0.0015, 0.008, n)))
    elif kind == "range":   # dao động quanh trung bình -> ADF nhỏ
        x = np.zeros(n)
        for i in range(1, n):
            x[i] = 0.85 * x[i - 1] + rng.normal(0, 0.006)
        close = 3000 * np.exp(x)
    else:
        close = 150 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    start = pd.Timestamp("2026-10-01", tz="UTC")
    dates = pd.date_range(start, periods=n, freq="1h")
    return pd.DataFrame({
        "date": dates,
        "open": close * (1 + rng.normal(0, 0.001, n)),
        "high": close * (1 + np.abs(rng.normal(0, 0.004, n))),
        "low": close * (1 - np.abs(rng.normal(0, 0.004, n))),
        "close": close,
        "volume": rng.uniform(1, 10, n),
    })


def f(v) -> float | None:
    v = float(v)
    return v if np.isfinite(v) else None


def main() -> None:
    dash = _load_dashboard_funcs("signal_of", "regime_signal", "signal_markers")
    signal_of = dash["signal_of"]
    regime_signal = dash["regime_signal"]
    signal_markers = dash["signal_markers"]

    out = {"datasets": [], "mackinnon": [], "adf": [], "plans": [], "signals": [],
           "dashboard_signals": [], "corr": [], "rsi_edge": [], "rolling_adf_edge": None}
    for seed, kind in ((1, "trend"), (2, "range"), (3, "walk")):
        df = series(seed, 300, kind)
        ind = add_quant_indicators(df, window=50)
        ind["rsi"] = rsi(df["close"])
        rows = []
        for _, r in ind.iterrows():
            rows.append({k: f(r[c]) for k, c in (("mean", "rolling_mean"), ("std", "rolling_std"), ("z", "z_score"),
                                                  ("emaFast", "ema_fast"), ("emaSlow", "ema_slow"),
                                                  ("gap", "ema_gap_pct"), ("atr", "atr"), ("rsi", "rsi"),
                                                  ("adf", "adf_p"))})
        sig = pick_signal(ind.iloc[-1], legacy=False)
        buy_m, sell_m = signal_markers(ind)
        out["datasets"].append({
            "kind": kind,
            "candles": [{"t": int(d.timestamp() * 1000), "o": o, "h": h, "l": lo, "c": c, "v": v}
                        for d, o, h, lo, c, v in df[["date", "open", "high", "low", "close", "volume"]].itertuples(index=False)],
            "rows": rows,
            "signal": None if sig is None else dict(zip(
                ["strategy", "isLong", "strong", "slMult", "tpMult", "useMean", "leverage"],
                [sig[0], bool(sig[1]), bool(sig[2]), sig[3], sig[4], sig[5], sig[6]])),
            "markers": {
                "buy": [int(i) for i, b in enumerate(buy_m) if b],
                "sell": [int(i) for i, b in enumerate(sell_m) if b],
            },
        })

    for t in (-25.0, -5.2, -3.4, -2.86, -1.61, -1.2, 0.0, 1.5, 3.0):
        out["mackinnon"].append({"t": t, "p": float(mackinnonp(t, regression="c", N=1))})

    rng = np.random.default_rng(7)
    for n in (60, 120, 200):
        walk = 100 + np.cumsum(rng.normal(0, 1, n))
        ar = np.zeros(n)
        for i in range(1, n):
            ar[i] = 0.5 * ar[i - 1] + rng.normal()
        out["adf"] += [{"values": walk.tolist(), "p": adf_pvalue(walk)},
                       {"values": (50 + ar).tolist(), "p": adf_pvalue(50 + ar)}]

    for kw in (dict(capital=1000, risk_pct=1.5, entry=60000, std=900, mean=61000, is_long=True,
                    sl_std_mult=2.0, tp_std_mult=1.5),
               dict(capital=1000, risk_pct=1.5, entry=3000, std=40, mean=None, is_long=False,
                    sl_std_mult=2.0, tp_std_mult=3.0),
               dict(capital=50, risk_pct=2.0, entry=150, std=3, mean=None, is_long=True,
                    sl_std_mult=2.0, tp_std_mult=3.0, min_notional=21),
               dict(capital=1000, risk_pct=1.5, entry=0, std=2, mean=None, is_long=True,
                    sl_std_mult=2.0, tp_std_mult=1.5, min_notional=21),
               dict(capital=-10, risk_pct=1.5, entry=100, std=2, mean=None, is_long=True,
                    sl_std_mult=2.0, tp_std_mult=1.5, min_notional=21),
               dict(capital=1000, risk_pct=1.5, entry=100, std=0, mean=None, is_long=True,
                    sl_std_mult=2.0, tp_std_mult=1.5, min_notional=21),
               dict(capital=1000, risk_pct=1.0, entry=100, std=80, mean=None, is_long=True,
                    sl_std_mult=2.0, tp_std_mult=1.5),
               dict(capital=1000, risk_pct=1.0, entry=100, std=80, mean=-5, is_long=False,
                    sl_std_mult=1.0, tp_std_mult=2.0),
               dict(capital=1000, risk_pct=1.5, entry=100, std=2, mean=None, is_long=True,
                    sl_std_mult=1.0, tp_std_mult=1.5, fee_pct=0.001)):
        p = plan_position(**kw)
        out["plans"].append({"args": kw, "out": {"stopLoss": p.stop_loss, "takeProfit": p.take_profit,
                                                 "riskUsd": p.risk_usd, "positionUsd": p.position_usd,
                                                 "coinAmount": p.coin_amount, "stopDistPct": p.stop_distance_pct,
                                                 "rr": p.rr_ratio}})

    for z, gap, adf in ((-2.7, 0.3, 0.05), (2.1, -0.2, 0.1), (3.2, 0.0, 0.01), (0.5, 1.8, 0.6),
                        (0.2, -2.9, 0.4), (1.9, 1.2, 0.3), (0.0, 1.0, 0.5),
                        (-2.5, 0.0, float("nan")), (-2.7, 0.3, float("nan"))):
        sig = pick_signal(pd.Series({"z_score": z, "ema_gap_pct": gap, "adf_p": adf}), legacy=False)
        out["signals"].append({"row": {"z": z, "gap": gap, "adf": f(adf)},
                               "out": None if sig is None else [sig[0], bool(sig[1]), bool(sig[2]), sig[3],
                                                                 sig[4], sig[5], sig[6]]})

    for z, gap, adf in ((-2.5, 0.2, 0.08), (2.3, -0.2, 0.12), (0.8, 1.5, 0.15),
                        (0.4, 1.5, 0.45), (-0.4, -1.4, 0.55), (0.4, 0.6, float("nan")), (0.0, 1.0, 0.5)):
        sr = pd.Series({"z_score": z, "ema_gap_pct": gap, "adf_p": adf})
        so = signal_of(sr)
        out["dashboard_signals"].append({
            "row": {"z": z, "gap": gap, "adf": f(adf)},
            "signalOf": {"kind": so["kind"], "label": so["label"], "act": bool(so["act"]),
                         **({"isLong": bool(so["is_long"])} if "is_long" in so else {})},
            "regimeSignal": regime_signal(sr),
        })

    for vals in ([1.0, 2.0], [1.0, 2.0], [5.0, 5.0, 5.0],
                 [1.0, float("nan"), 2.0, 3.0, 4.0], [1.0]):
        a = vals
        b = [2.0, 4.0] if len(vals) == 2 and vals == [1.0, 2.0] else [v * 2 if np.isfinite(v) else float("nan") for v in vals]
        out["corr"].append({"a": [f(x) for x in a], "b": [f(x) for x in b],
                            "expected": f(pd.Series(a, dtype=float).corr(pd.Series(b, dtype=float)))})
    out["corr"].append({"a": [1.0, 2.0], "b": [4.0, 2.0],
                        "expected": f(pd.Series([1.0, 2.0]).corr(pd.Series([4.0, 2.0])))})
    out["corr"].append({"a": [1.0, 2.0, 3.0, 4.0], "b": [2.0, 3.0, 5.0, 4.0],
                        "expected": f(pd.Series([1.0, 2.0, 3.0, 4.0]).corr(pd.Series([2.0, 3.0, 5.0, 4.0])))})

    flat_dates = pd.date_range(pd.Timestamp("2026-10-01", tz="UTC"), periods=260, freq="1h")
    flat_close = [100.0 + np.sin(i) if i < 40 else 100.0 for i in range(260)]
    radf = rolling_adf_pvalue(pd.Series(flat_close), window=200, step=12, dates=flat_dates)
    out["rolling_adf_edge"] = {
        "times": [int(d.timestamp() * 1000) for d in flat_dates],
        "close": flat_close,
        "expected": [f(v) for v in radf],
    }

    for arr in ([100.0] * 30, list(range(1, 31))):
        out["rsi_edge"].append({"close": arr, "expected": [f(v) for v in rsi(pd.Series(arr, dtype=float))]})

    # --- tab 🧭 Tư vấn (advisor.py) + kurtosis / VaR của tab Phân tích, Vốn & Rủi ro
    from quant_core import advisor
    from quant_core.risk import value_at_risk

    out["advisor"] = []
    items = []
    for seed, kind, news in ((11, "trend", 2), (12, "range", -5), (13, "down", 0), (14, "walk", 7)):
        rng = np.random.default_rng(seed)
        n = 999
        if kind == "down":
            close = 3000 * np.exp(np.cumsum(rng.normal(-0.0012, 0.007, n)))
        else:
            close = series(seed, n, kind)["close"].to_numpy()
        df = pd.DataFrame({"date": pd.date_range(pd.Timestamp("2026-09-01", tz="UTC"), periods=n, freq="1h"),
                           "open": close * (1 + rng.normal(0, 0.001, n)),
                           "high": close * (1 + np.abs(rng.normal(0, 0.004, n))),
                           "low": close * (1 - np.abs(rng.normal(0, 0.004, n))), "close": close,
                           "volume": rng.uniform(1, 10, n)})
        d = advisor.enrich(df)
        for prof, fut in (("can_bang", True), ("than_trong", False)):
            a = advisor.assess(f"{kind.upper()}/USDT", d, news, 1000.0, advisor.PROFILES[prof]["risk_pct"], fut)
            if prof == "can_bang":
                items.append(a)
            p = a.plan
            out["advisor"].append({
                "kind": kind, "news": news, "profile": prof, "futures": fut,
                "candles": [{"t": int(t.timestamp() * 1000), "o": o, "h": h, "l": lo, "c": c, "v": v}
                            for t, o, h, lo, c, v in df[["date", "open", "high", "low", "close", "volume"]].itertuples(index=False)]
                if prof == "can_bang" else None,
                "tail": [{k: f(r[c]) for k, c in (("emaSlow4h", "ema_slow_4h"), ("roc7d", "roc_7d"), ("volAnn", "vol_ann"),
                                                   ("volPct", "vol_pct"), ("dcHigh", "dc_high"), ("ema200", "ema200"))}
                         for _, r in d.tail(60).iterrows()],
                "out": {"regime": a.regime, "stance": a.stance, "kind": a.kind, "playbook": a.playbook, "score": a.score,
                        "factors": a.factors, "zone": a.zone, "reasons": a.reasons,
                        "plan": None if p is None else {"stopLoss": p.stop_loss, "takeProfit": p.take_profit,
                                                        "positionUsd": p.position_usd, "riskUsd": p.risk_usd}},
                "kurtosis": f(d["log_return"].kurtosis()),
                "var": list(value_at_risk(d["close"].pct_change())),
            })
    alloc = advisor.allocate(items, "mao_hiem", 1000.0)
    out["allocate"] = [{"asset": r["Tài sản"], "weight": r["Tỷ trọng"], "usdt": r["USDT"]} for _, r in alloc.iterrows()]
    now_ts = pd.Timestamp("2026-10-01", tz="UTC")
    edge_items = [
        advisor.Assessment("A/USDT", 100.0, now_ts, "up", "Xu hướng tăng", {}, 80.0, "Mua", "long", "trend", "",
                           metrics={"vol_ann": 10.0}),
        advisor.Assessment("B/USDT", 100.0, now_ts, "up", "Xu hướng tăng", {}, 40.0, "Mua", "long", "trend", "",
                           metrics={"vol_ann": 20.0}),
        advisor.Assessment("C/USDT", 100.0, now_ts, "up", "Xu hướng tăng", {}, 20.0, "Mua", "long", "trend", "",
                           metrics={"vol_ann": float("nan")}),
    ]
    alloc_edge = advisor.allocate(edge_items, "mao_hiem", 1000.0)
    out["allocate_edge"] = [{"asset": r["Tài sản"], "weight": r["Tỷ trọng"], "usdt": r["USDT"]}
                            for _, r in alloc_edge.iterrows()]
    out["mood"] = list(advisor.mood([a.score for a in items]))

    # --- chấm điểm tin tức (market_context.score_text)
    from quant_core.market_context import score_text
    texts = ["Bitcoin surges to record high as ETF approvals rally markets",
             "Security breach: exchange hacked, SEC lawsuit follows; prices plunge below support",
             "Banks ban crypto? Fear drops as CPI inflation cools", "Ethereum dumps, bears in control, rallying fails",
             "Lowest volume since 2020; highs and lows", "<p><img src=\"https://x.io/red-graphs-falling.png\"> Market falls</p>",
             "Upgrade adoption soared; buyers jumped in, gains everywhere", "Nothing to see here", "SEC's ETF decision, BTC/USDT 60k"]
    out["news_scores"] = [{"text": t, "score": score_text(t)} for t in texts]

    dst = ROOT / "tests" / "web" / "fixture.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(out, ensure_ascii=False))
    print(f"Đã ghi {dst.relative_to(ROOT)} ({dst.stat().st_size / 1024:.0f} KB)")


if __name__ == "__main__":
    main()
