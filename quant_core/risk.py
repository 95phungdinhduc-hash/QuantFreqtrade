"""
Quản lý vốn & rủi ro — port từ tab 3 của 2_dashboard.py và phần sizing của 4_alert_bot.py.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np
import pandas as pd

_TF_RE = re.compile(r"^(\d+)([mhdw])$")
_TF_MINUTES = {"m": 1, "h": 60, "d": 1440, "w": 10080}


def periods_per_year(timeframe: str) -> float:
    """Số nến mỗi năm cho thị trường Crypto 24/7 (365 ngày). Báo ValueError nếu timeframe không hợp lệ."""
    m = _TF_RE.match(timeframe.strip()) if isinstance(timeframe, str) else None
    if not m or int(m.group(1)) <= 0:
        raise ValueError(f"Unsupported timeframe: {timeframe!r}")
    minutes = int(m.group(1)) * _TF_MINUTES[m.group(2)]
    return (365.0 * 24.0 * 60.0) / minutes


def _finite_1d(values: pd.Series | np.ndarray | list[float]) -> np.ndarray:
    arr = np.asarray(values, dtype=float).ravel()
    return arr[np.isfinite(arr)]


@dataclass
class PositionPlan:
    entry: float
    stop_loss: float
    take_profit: float
    risk_usd: float          # số tiền chấp nhận mất nếu chạm SL
    position_usd: float      # quy mô lệnh (notional)
    coin_amount: float
    stop_distance_pct: float  # khoảng cách tới SL (0.02 = 2%)
    rr_ratio: float           # tỷ lệ lợi nhuận / rủi ro
    leverage_needed: float    # đòn bẩy cần nếu position > vốn


def _zero_plan(entry: float) -> PositionPlan:
    return PositionPlan(
        entry=float(entry) if np.isfinite(entry) else 0.0,
        stop_loss=0.0,
        take_profit=0.0,
        risk_usd=0.0,
        position_usd=0.0,
        coin_amount=0.0,
        stop_distance_pct=0.0,
        rr_ratio=0.0,
        leverage_needed=1.0,
    )


def plan_position(
    capital: float,
    risk_pct: float,
    entry: float,
    std: float,
    mean: float | None = None,
    is_long: bool = True,
    sl_std_mult: float = 1.0,
    tp_std_mult: float = 1.5,
    min_notional: float = 0.0,
    fee_pct: float = 0.0,
) -> PositionPlan:
    """
    Tính kế hoạch vào lệnh theo quy tắc "rủi ro cố định % vốn".

    risk_pct: % vốn chấp nhận mất (1.5 = 1.5%).
    SL = entry -/+ sl_std_mult * std ; TP = max/min(mean, entry +/- tp_std_mult * std)
    """
    if not (
        np.isfinite(entry) and entry > 0
        and np.isfinite(capital) and capital >= 0
        and np.isfinite(risk_pct) and risk_pct >= 0
        and np.isfinite(std) and std > 0
        and np.isfinite(sl_std_mult) and sl_std_mult > 0
        and np.isfinite(tp_std_mult) and tp_std_mult > 0
    ):
        return _zero_plan(entry)

    use_mean = mean is not None and np.isfinite(mean) and mean > 0
    if is_long:
        sl = max(entry * 0.01, entry - sl_std_mult * std)
        tp = entry + tp_std_mult * std
        if use_mean:
            tp = max(float(mean), tp)
    else:
        sl = entry + sl_std_mult * std
        tp = max(entry * 0.01, entry - tp_std_mult * std)
        if use_mean:
            tp = max(entry * 0.01, min(float(mean), tp))

    stop_dist = abs(entry - sl) / entry
    if not np.isfinite(stop_dist) or stop_dist <= 0:
        return _zero_plan(entry)

    fee = float(fee_pct) if (np.isfinite(fee_pct) and fee_pct > 0) else 0.0
    min_not = float(min_notional) if (np.isfinite(min_notional) and min_notional > 0) else 0.0
    effective_stop = stop_dist + fee
    risk_usd = capital * risk_pct / 100.0
    position = max(risk_usd / effective_stop, min_not)
    reward_dist = abs(tp - entry) / entry
    net_reward = max(0.0, reward_dist - fee) if fee > 0 else reward_dist
    rr = net_reward / effective_stop if effective_stop > 0 else 0.0
    return PositionPlan(
        entry=float(entry),
        stop_loss=float(sl),
        take_profit=float(tp),
        risk_usd=float(position * effective_stop),
        position_usd=float(position),
        coin_amount=float(position / entry),
        stop_distance_pct=float(stop_dist),
        rr_ratio=float(rr),
        leverage_needed=max(1.0, round(position / capital, 1)) if capital > 0 else 1.0,
    )


def value_at_risk(returns: pd.Series, level: float = 0.95) -> tuple[float, float]:
    """Trả về (VaR, CVaR) lịch sử. Giá trị âm, ví dụ -0.012 = -1.2% mỗi nến."""
    r = _finite_1d(returns)
    if r.size == 0:
        return float("nan"), float("nan")
    var = float(np.percentile(r, (1 - level) * 100))
    tail = r[r <= var]
    return var, float(tail.mean()) if tail.size > 0 else var


def half_kelly(trade_returns: pd.Series, max_pct: float = 100.0) -> float:
    """
    Half-Kelly (% vốn nên dùng cho 1 lệnh) tính trên LỢI NHUẬN TỪNG LỆNH.

    Chia Kelly nhị phân (p - q/b) cho mức lỗ trung bình |L| để quy về tỷ trọng vốn,
    tránh coi lệnh hoà vốn (r == 0) là thua toàn phần và giới hạn trần max_pct.
    """
    r = _finite_1d(trade_returns)
    wins, losses = r[r > 0], r[r < 0]
    if r.size == 0 or wins.size == 0 or losses.size == 0:
        return 0.0
    p = wins.size / r.size
    q = losses.size / r.size
    avg_win = float(wins.mean())
    avg_loss = float(abs(losses.mean()))
    if avg_win <= 0 or avg_loss <= 0:
        return 0.0
    b = avg_win / avg_loss
    kelly_risk = p - q / b
    if kelly_risk <= 0:
        return 0.0
    stake_pct = (kelly_risk / avg_loss) / 2.0 * 100.0
    return float(min(max_pct, max(0.0, stake_pct)))


def sharpe_ratio(returns: pd.Series | np.ndarray, timeframe: str = "1h", rf_annual: float = 0.0) -> float:
    """Sharpe ratio quy đổi năm theo Crypto 24/7 (365 ngày)."""
    ppy = periods_per_year(timeframe)
    r = _finite_1d(returns)
    if r.size < 2:
        return float("nan")
    rf_period = (1.0 + rf_annual) ** (1.0 / ppy) - 1.0
    excess = r - rf_period
    std = float(np.std(excess, ddof=1))
    if std <= 0.0 or not np.isfinite(std):
        return 0.0
    return float(np.mean(excess) / std * np.sqrt(ppy))


def sortino_ratio(returns: pd.Series | np.ndarray, timeframe: str = "1h", mar_annual: float = 0.0) -> float:
    """Sortino ratio quy đổi năm (downside deviation tính trên toàn bộ N quan sát)."""
    ppy = periods_per_year(timeframe)
    r = _finite_1d(returns)
    if r.size < 2:
        return float("nan")
    mar_period = (1.0 + mar_annual) ** (1.0 / ppy) - 1.0
    excess = r - mar_period
    mean_ex = float(np.mean(excess))
    downside_dev = float(np.sqrt(np.mean(np.minimum(excess, 0.0) ** 2)))
    if downside_dev <= 0.0 or not np.isfinite(downside_dev):
        return float("inf") if mean_ex > 0 else 0.0
    return float(mean_ex / downside_dev * np.sqrt(ppy))


def max_drawdown(returns_or_equity: pd.Series | np.ndarray, is_equity: bool = False) -> float:
    """Sụt giảm tối đa (<= 0.0, chặn đáy -1.0). Nếu truyền chuỗi return thì ghép mốc 1.0 ban đầu."""
    arr = _finite_1d(returns_or_equity)
    if arr.size == 0:
        return 0.0
    if not is_equity:
        eq = np.concatenate(([1.0], np.cumprod(1.0 + arr)))
    else:
        if arr.size < 2:
            return 0.0
        eq = arr
    peak = np.maximum.accumulate(eq)
    dd = np.where(peak > 0.0, (eq - peak) / peak, 0.0)
    return float(max(-1.0, min(0.0, float(np.min(dd)))))


def expectancy(trade_returns: pd.Series | np.ndarray) -> float:
    """Kỳ vọng lợi nhuận trung bình mỗi lệnh."""
    r = _finite_1d(trade_returns)
    return float(np.mean(r)) if r.size > 0 else 0.0
