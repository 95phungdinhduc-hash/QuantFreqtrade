"""
Phần dùng chung cho các chiến lược Freqtrade MỚI (Breakout, Smart DCA):
  * Mức rủi ro % vốn (đọc config "quant" hoặc đồng bộ từ dashboard khi chạy dry-run/live)
  * Tính khối lượng lệnh theo rủi ro cố định
  * Bộ lọc tin tức RSS trước khi vào lệnh (chỉ dry-run/live)
  * Bộ bảo vệ tài khoản (Protections)

Giống hệt logic trong QuantHybridStrategy, tách ra để không phải chép lại.
"""

from __future__ import annotations

import fcntl
import logging
import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ trần rủi ro chung giữa các bot
# Mỗi bot có database riêng nên tự nó không biết bot khác đang giữ gì. Trước khi mở lệnh mới, đọc
# (chỉ đọc) database của TẤT CẢ bot cùng chế độ (dry-run hoặc live) để:
#   * "max_total_open": tổng số lệnh CÙNG HƯỚNG (Long hoặc Short) của mọi bot không vượt mức này
#   * "one_bot_per_pair": một coin chỉ được 1 bot giữ theo cùng hướng (tránh nhân đôi cùng 1 cược)
# BTC/ETH/SOL/BNB thường lên xuống cùng nhau -> nhiều lệnh Long cùng lúc ~ 1 cược lớn vào "crypto tăng".
def portfolio_dbs(dry_run: bool, root: Path = ROOT) -> list[Path]:
    files = sorted({*root.glob("tradesv3*.sqlite"), *(root / "user_data").glob("tradesv3*.sqlite")})
    return [f for f in files if ("dryrun" in f.name) == bool(dry_run)]


@contextmanager
def _portfolio_lock(dbs: list[Path]):
    if not dbs:
        yield
        return
    lock_path = dbs[0].parent / ".portfolio.lock"
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def open_positions(dbs: list[Path]) -> list[tuple[str, bool, str]]:
    """[(coin gốc, is_short, tên database)] của mọi lệnh đang mở. Lỗi đọc DB -> raise (fail closed)."""
    out: list[tuple[str, bool, str]] = []
    for f in dbs:
        try:
            con = sqlite3.connect(f"file:{f}?mode=ro", uri=True, timeout=2)
            try:
                rows = con.execute("SELECT pair, is_short FROM trades WHERE is_open = 1").fetchall()
            finally:
                con.close()
        except Exception as e:
            logger.warning("Không đọc được %s: %s", f.name, e)
            raise
        out += [(str(pair).split("/")[0], bool(short), f.name) for pair, short in rows]
    return out


def make_corr_fn(dp, config: dict, timeframe: str, lookback: int = 720):
    """
    Hàm corr(coin_a, coin_b) = tương quan lợi nhuận log của `lookback` nến gần nhất (khớp theo thời gian),
    lấy từ dữ liệu bot đang có (dp). Không có dữ liệu -> None.
    """
    import numpy as np
    import pandas as pd

    stake = config.get("stake_currency", "USDT")
    suffix = f":{stake}" if config.get("trading_mode") == "futures" else ""
    cache: dict[str, pd.Series | None] = {}

    def returns(coin: str):
        if coin not in cache:
            try:
                df = dp.get_pair_dataframe(f"{coin}/{stake}{suffix}", timeframe)
                if df is None or df.empty:
                    cache[coin] = None
                else:
                    d = df.loc[df["close"].gt(0) & np.isfinite(df["close"])]
                    d = d.loc[~d["date"].duplicated(keep="last")]
                    ret = np.log(d.set_index("date")["close"]).diff().tail(lookback)
                    ret = ret[np.isfinite(ret)]
                    cache[coin] = None if ret.empty else ret
            except Exception:
                cache[coin] = None
        return cache[coin]

    def corr(a: str, b: str):
        ra, rb = returns(a), returns(b)
        if ra is None or rb is None:
            return None
        c = pd.concat([ra, rb], axis=1, join="inner").dropna()
        if len(c) < 48:
            return None
        val = float(c.iloc[:, 0].corr(c.iloc[:, 1]))
        return val if np.isfinite(val) else None

    return corr


def portfolio_allows(config: dict, pair: str, side: str, dbs: list[Path] | None = None,
                     corr_fn=None) -> bool:
    """
    Thêm "max_correlated_open" (0 = tắt): tối đa N lệnh CÙNG HƯỚNG trên các coin tương quan cao
    (≥ "corr_threshold", mặc định 0.8). BTC/ETH/SOL/BNB thường tương quan 0.8–0.9 -> 3 lệnh Short cùng lúc
    thực chất là 1 cược x3 rủi ro. Không tính được tương quan (thiếu dữ liệu) -> coi như tương quan (an toàn).
    """
    q = config.get("quant", {})
    max_total = int(q.get("max_total_open", 0) or 0)
    one_per_pair = bool(q.get("one_bot_per_pair", False))
    max_corr = int(q.get("max_correlated_open", 0) or 0)
    threshold = float(q.get("corr_threshold", 0.8))
    if not max_total and not one_per_pair and not max_corr:
        return True
    want_short = side == "short"
    coin = pair.split("/")[0]
    word = "SHORT" if want_short else "LONG"
    target_dbs = dbs if dbs is not None else portfolio_dbs(config.get("dry_run", True))
    try:
        with _portfolio_lock(target_dbs):
            positions = open_positions(target_dbs)
    except Exception as e:
        logger.warning("Chặn lệnh %s %s: lỗi đọc database danh mục (%s)", word, pair, e)
        return False
    same_dir = [p for p in positions if p[1] == want_short]
    if max_total and len(same_dir) >= max_total:
        logger.info("Chặn lệnh %s %s: các bot đã giữ %d lệnh %s (trần chung max_total_open = %d)",
                    word, pair, len(same_dir), word, max_total)
        return False
    if one_per_pair and any(c == coin for c, _, _ in same_dir):
        holder = next(db for c, _, db in same_dir if c == coin)
        logger.info("Chặn lệnh %s %s: %s đã được giữ %s ở %s (one_bot_per_pair)", word, pair, coin, word, holder)
        return False
    if max_corr:
        linked = []
        for c, _, _ in same_dir:
            if c == coin:
                continue
            r = corr_fn(coin, c) if corr_fn else None
            if r is None or not math.isfinite(r) or r >= threshold:
                label = "?" if r is None or not math.isfinite(r) else f"{r:.2f}"
                linked.append(f"{c} {label}")
        if len(linked) >= max_corr:
            logger.info("Chặn lệnh %s %s: đã có %d lệnh %s trên coin tương quan cao (%s) — max_correlated_open = %d",
                        word, pair, len(linked), word, ", ".join(linked), max_corr)
            return False
    return True


# ------------------------------------------------------------------ bộ lọc thị trường chung
# "Thị trường giảm thì đứng ngoài": BTC đóng cửa ngày dưới SMA200 ngày => thị trường crypto đang
# trong xu hướng giảm dài hạn => không mở lệnh LONG mới (Futures: chỉ cho SHORT khi thị trường giảm).
# Bật/tắt trong config: "quant": {"market_filter": true}  (hoặc FREQTRADE__QUANT__MARKET_FILTER=false)
MARKET_TF = "1d"
MARKET_SMA = 200


def market_pair(config: dict) -> str:
    stake = config.get("stake_currency", "USDT")
    return f"BTC/{stake}:{stake}" if config.get("trading_mode") == "futures" else f"BTC/{stake}"


def market_filter_on(config: dict) -> bool:
    return bool(config.get("quant", {}).get("market_filter", True))


def market_informative_pairs(config: dict) -> list[tuple[str, str]]:
    return [(market_pair(config), MARKET_TF)] if market_filter_on(config) else []


def add_market_regime(dp, dataframe, config: dict, timeframe: str):
    """
    Thêm cột `market_up` (1 = BTC trên SMA200 ngày, 0 = dưới) vào DataFrame của mọi cặp.
    Dùng nến NGÀY ĐÃ ĐÓNG (merge_informative_pair dịch thời gian) -> không look-ahead.
    Thiếu dữ liệu khi market_filter bật -> NaN (fail closed: chặn cả Long lẫn Short).
    """
    import numpy as np
    from freqtrade.strategy import merge_informative_pair

    if not market_filter_on(config):
        dataframe["market_up"] = 1.0
        return dataframe
    dataframe["market_up"] = np.nan
    if dp is None:
        logger.warning("Không có DataProvider để kiểm tra bộ lọc BTC %s — đứng ngoài", MARKET_TF)
        return dataframe
    inf = dp.get_pair_dataframe(market_pair(config), MARKET_TF)
    if inf is None or inf.empty:
        logger.warning("Thiếu dữ liệu BTC %s (%s) — đứng ngoài", MARKET_TF, market_pair(config))
        return dataframe
    inf = inf[["date", "close"]].copy()
    sma = inf["close"].rolling(MARKET_SMA).mean()
    if sma.notna().sum() == 0:
        logger.warning("Dữ liệu BTC %s chưa đủ %d nến SMA — đứng ngoài", MARKET_TF, MARKET_SMA)
        return dataframe
    inf["mkt"] = (inf["close"] > sma).astype(float).where(sma.notna())
    merged = merge_informative_pair(dataframe.drop(columns=["market_up"]), inf[["date", "mkt"]],
                                    timeframe, MARKET_TF, ffill=True)
    merged["market_up"] = merged[f"mkt_{MARKET_TF}"]
    return merged.drop(columns=[f"mkt_{MARKET_TF}", f"date_{MARKET_TF}"], errors="ignore")


def market_long_ok(dataframe, config: dict):
    import pandas as pd

    if not market_filter_on(config):
        return pd.Series(True, index=dataframe.index)
    up = dataframe["market_up"]
    return up.notna() & (up >= 0.5)


def market_short_ok(dataframe, config: dict):
    import pandas as pd

    if not market_filter_on(config):
        return pd.Series(True, index=dataframe.index)
    up = dataframe["market_up"]
    return up.notna() & (up < 0.5)


class QuantRiskMixin:
    default_risk_pct = 1.5
    news_block_score = -4
    _news_cache: tuple[datetime, int] | None = None

    @property
    def protections(self):
        return [
            {"method": "CooldownPeriod", "stop_duration_candles": 2},
            {"method": "StoplossGuard", "lookback_period_candles": 24, "trade_limit": 3,
             "stop_duration_candles": 12, "only_per_pair": False},
            {"method": "MaxDrawdown", "lookback_period_candles": 168, "trade_limit": 5,
             "stop_duration_candles": 24, "max_allowed_drawdown": 0.15},
        ]

    def bot_start(self, **kwargs) -> None:
        from quant_core.logfilter import install_log_dedup

        install_log_dedup()                        # gộp cảnh báo lặp lại khi mất mạng (log khỏi phình)

    def _refresh_news(self) -> None:
        now = datetime.now(timezone.utc)
        if self._news_cache is None or now - self._news_cache[0] > timedelta(minutes=15):
            try:
                from quant_core.market_context import news_sentiment_score

                self._news_cache = (now, news_sentiment_score())
            except Exception as e:
                logger.warning("Không lấy được tin tức: %s", e)
                self._news_cache = (now, self._news_cache[1] if self._news_cache else 0)

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        if self.dp and self.dp.runmode.value in ("live", "dry_run") \
                and self.config.get("quant", {}).get("news_filter", True):
            self._refresh_news()

    def _risk_pct(self) -> float:
        qcfg = self.config.get("quant", {})
        risk = float(qcfg.get("risk_pct", self.default_risk_pct))
        if qcfg.get("sync_risk_from_dashboard") and self.dp.runmode.value in ("live", "dry_run"):
            from quant_core.settings import get_user_settings

            _, risk = get_user_settings(default_risk=risk)
        return max(0.1, min(risk, 10.0))

    def _single_trade_cap(self, capital: float, max_stake: float) -> float:
        cap = min(max_stake, 0.5 * capital)
        max_trades = int(self.config.get("max_open_trades", 0) or 0) if hasattr(self, "config") else 0
        if max_trades > 0:
            cap = min(cap, capital / max_trades)
        return cap

    def _risk_stake(self, stop_dist: float, proposed_stake: float, min_stake: float | None,
                    max_stake: float, leverage: float = 1.0) -> float:
        """Khối lượng (ký quỹ) để nếu chạm cắt lỗ cách `stop_dist` (0.03 = 3%) thì mất đúng risk_pct% vốn."""
        stop_dist = max(stop_dist, 0.005)
        capital = self.wallets.get_total_stake_amount() if self.wallets else proposed_stake
        stake = capital * self._risk_pct() / 100 / stop_dist / max(leverage, 1.0)
        stake = min(stake, self._single_trade_cap(capital, max_stake))
        if min_stake and stake * 1.3 < min_stake:
            return 0.0
        return stake

    def _news_allows(self, pair: str, side: str) -> bool:
        if self.dp.runmode.value not in ("live", "dry_run"):
            return True
        if not self.config.get("quant", {}).get("news_filter", True):
            return True
        if self._news_cache is None:
            self._refresh_news()
        score = self._news_cache[1]
        if side == "long" and score <= self.news_block_score:
            logger.info("Chặn lệnh LONG %s vì tin tức quá tiêu cực (score=%s)", pair, score)
            return False
        if side == "short" and score >= -self.news_block_score:
            logger.info("Chặn lệnh SHORT %s vì tin tức quá tích cực (score=%s)", pair, score)
            return False
        return True

    def confirm_trade_entry(self, pair: str, order_type: str, amount: float, rate: float,
                            time_in_force: str, current_time: datetime, entry_tag: str | None,
                            side: str, **kwargs) -> bool:
        if self.dp.runmode.value in ("live", "dry_run") and not portfolio_allows(
                self.config, pair, side, corr_fn=make_corr_fn(self.dp, self.config, self.timeframe)):
            return False
        return self._news_allows(pair, side)
