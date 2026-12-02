"""
Bối cảnh thị trường: phiên giao dịch + tâm lý tin tức RSS.
Port từ 2_dashboard.py (fetch_crypto_news) và 4_alert_bot.py (get_trading_session, get_news_sentiment).

Các hàm này GỌI MẠNG -> không dùng trong backtest, chỉ dùng ở dashboard / alert bot
(hoặc trong chiến lược khi chạy live, có cache).
"""

from __future__ import annotations

from datetime import datetime

import pytz

VN_TZ = pytz.timezone("Asia/Ho_Chi_Minh")

FEEDS = {
    "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "CoinTelegraph": "https://cointelegraph.com/rss",
}
BULLISH_WORDS = ["surge", "jump", "bull", "high", "gain", "approve", "etf", "buy", "rally",
                 "soar", "upgrade", "adoption", "record"]
BEARISH_WORDS = ["drop", "crash", "bear", "low", "hack", "ban", "sec", "lawsuit", "fall",
                 "plunge", "dump", "fear", "inflation", "cpi"]


def trading_session(now: datetime | None = None) -> str:
    hour = (now or datetime.now(VN_TZ)).astimezone(VN_TZ).hour
    if 6 <= hour < 14:
        return "🇯🇵 Phiên Á (Sideway, biên độ hẹp)"
    if 14 <= hour < 19:
        return "🇬🇧 Phiên Âu (Biến động trung bình)"
    if 19 <= hour < 23:
        return "🇺🇸 Phiên Mỹ + Âu (Thanh khoản cực lớn, sóng mạnh)"
    return "🇺🇸 Phiên Mỹ (Chạy theo xu hướng)"


def _word_re(words: list[str]):
    import re

    # Khớp TỪ NGUYÊN VẸN (+ đuôi số nhiều/quá khứ/tiếp diễn): "drops", "surged", "rallying" vẫn tính,
    # nhưng "security" không còn bị đếm là "sec", "below" không còn là "low", "bank" không còn là "ban".
    alt = "|".join(sorted(map(re.escape, words), key=len, reverse=True))
    return re.compile(rf"\b(?:{alt})(?:s|es|d|ed|ing)?\b")


_BULL_RE = _word_re(BULLISH_WORDS)
_BEAR_RE = _word_re(BEARISH_WORDS)


def score_text(text: str) -> int:
    """>0 tích cực, <0 tiêu cực, 0 trung lập (đếm số từ khoá tăng − số từ khoá giảm)."""
    t = text.lower()
    return len(_BULL_RE.findall(t)) - len(_BEAR_RE.findall(t))


def label_for(score: int) -> str:
    if score > 0:
        return "🟢 Tích cực (Bullish)"
    if score < 0:
        return "🔴 Tiêu cực (Bearish)"
    return "⚪ Trung lập (Neutral)"


def _strip_html(text: str) -> str:
    import html
    import re

    return re.sub(r"<[^>]+>", " ", html.unescape(text or "")).strip()


def fetch_news(per_feed: int = 8, timeout: int = 10) -> list[dict]:
    """Kéo tin RSS và chấm điểm từng bài (dùng requests timeout thay vì socket.setdefaulttimeout)."""
    import feedparser
    import requests

    items: list[dict] = []
    for source, url in FEEDS.items():
        try:
            resp = requests.get(url, timeout=timeout, headers={"User-Agent": "QuantFreqtrade/1.0"})
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
            for entry in parsed.entries[:per_feed]:
                title = _strip_html(entry.get("title", ""))
                summary = _strip_html(entry.get("summary", ""))[:200]
                s = score_text(f"{title} {summary}")
                items.append({
                    "source": source,
                    "title": entry.get("title", ""),
                    "link": entry.get("link", ""),
                    "published": entry.get("published", "Mới cập nhật"),
                    "score": s,
                    "sentiment": label_for(s),
                })
        except Exception:
            continue
    return items


def news_sentiment_score(items: list[dict] | None = None) -> int:
    """Tổng điểm tâm lý toàn thị trường (số tin tốt - số tin xấu)."""
    items = fetch_news() if items is None else items
    return sum(1 if i["score"] > 0 else -1 if i["score"] < 0 else 0 for i in items)


# ------------------------------------------------------------------ bộ lọc thị trường chung
# Cùng quy tắc với các bot Freqtrade (quant_core/strategy_common.py):
# BTC đóng cửa ngày (nến ĐÃ ĐÓNG) dưới SMA200 ngày => thị trường giảm => không Long, chỉ Short.
MARKET_SMA = 200


def market_filter_enabled() -> bool:
    """Đọc "quant.market_filter" trong user_data/config.json (mặc định bật)."""
    import json

    from quant_core.settings import USER_DATA

    try:
        cfg = json.loads((USER_DATA / "config.json").read_text())
        return bool(cfg.get("quant", {}).get("market_filter", True))
    except Exception:
        return True


def btc_regime(max_age_days: float = 3.0) -> dict | None:
    """
    {"up": bool, "close", "sma", "gap" (% so với SMA), "date"} hoặc None nếu thiếu/quá hạn dữ liệu.
    Ưu tiên nến ngày trực tiếp từ Binance, mất mạng thì dùng dữ liệu đã tải.
    """
    import numpy as np
    import pandas as pd

    from quant_core.data import fetch_live_ohlcv, load_ohlcv

    used_fallback = False
    try:
        d = fetch_live_ohlcv("BTC/USDT", "1d", limit=MARKET_SMA + 60).iloc[:-1]  # bỏ nến đang chạy
    except Exception:
        used_fallback = True
        d = load_ohlcv("BTC/USDT", "1d")
    if d is None or len(d) < MARKET_SMA:
        return None
    if used_fallback:
        last_dt = pd.to_datetime(d["date"].iloc[-1], utc=True, errors="coerce")
        if pd.isna(last_dt) or (pd.Timestamp.now(tz="UTC") - last_dt) > pd.Timedelta(days=max_age_days):
            return None
    close = float(d["close"].iloc[-1])
    sma = float(d["close"].rolling(MARKET_SMA).mean().iloc[-1])
    if not (np.isfinite(close) and np.isfinite(sma) and sma > 0):
        return None
    return {"up": close > sma, "close": close, "sma": sma, "gap": (close / sma - 1) * 100,
            "date": d["date"].iloc[-1]}
