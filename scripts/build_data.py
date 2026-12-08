import argparse
import json
import os
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import feedparser
import requests
import yfinance as yf

try:
    from curl_cffi import requests as cffi_requests
except Exception:
    cffi_requests = None

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9,he;q=0.8",
}

# ---------------------------------------------------------------------------
# 1. CNN Fear & Greed Index (Direct CNN Dataviz API with Chrome impersonation)
# ---------------------------------------------------------------------------
CNN_RATING_HE = {
    "extreme fear": "פחד קיצוני",
    "fear": "פחד",
    "neutral": "ניטרלי",
    "greed": "חמדנות",
    "extreme greed": "חמדנות קיצונית",
}

CNN_SUB_LABELS = [
    ("market_momentum_sp500", "מומנטום שוק (S&P 500)"),
    ("stock_price_strength", "עוצמת מחירי מניות"),
    ("stock_price_breadth", "רוחב שוק (Breadth)"),
    ("put_call_options", "יחס אופציות Put/Call"),
    ("market_volatility_vix", "תנודתיות שוק (VIX)"),
    ("junk_bond_demand", "ביקוש לאג\"ח זבל"),
    ("safe_haven_demand", "ביקוש למקלטי בטוחים"),
]


def fetch_cnn_fear_greed() -> Dict[str, Any]:
    url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
    headers = {
        **BROWSER_HEADERS,
        "Referer": "https://edition.cnn.com/markets/fear-and-greed",
        "Origin": "https://edition.cnn.com",
    }
    raw = None
    last_error = None

    # Attempt 1: curl_cffi with Chrome TLS fingerprint (strongest on cloud IPs)
    if cffi_requests is not None:
        try:
            resp = cffi_requests.get(url, headers=headers, impersonate="chrome", timeout=15)
            if resp.status_code == 200:
                raw = resp.json()
            else:
                last_error = f"CNN HTTP {resp.status_code} (curl_cffi)"
        except Exception as exc:
            last_error = f"curl_cffi: {exc}"

    # Attempt 2: standard requests fallback
    if raw is None:
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code == 200:
                raw = resp.json()
            else:
                last_error = f"CNN HTTP {resp.status_code}"
        except Exception as exc:
            last_error = str(exc)

    if not raw or not isinstance(raw, dict):
        return {
            "ok": False,
            "error": last_error or "לא התקבלה תשובה תקינה מ-CNN",
            "source_url": "https://edition.cnn.com/markets/fear-and-greed",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }

    fg = raw.get("fear_and_greed") or {}
    score = fg.get("score")
    if score is None:
        return {
            "ok": False,
            "error": "תשובת CNN אינה מכילה שדה score",
            "source_url": "https://edition.cnn.com/markets/fear-and-greed",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }

    rating_en = str(fg.get("rating") or "").lower()
    hist_raw = (raw.get("fear_and_greed_historical") or {}).get("data") or []
    history = [
        {
            "x": int(p["x"]),
            "y": round(float(p["y"]), 1),
            "rating": p.get("rating", ""),
        }
        for p in hist_raw[-35:]
        if "x" in p and "y" in p
    ]

    indicators = []
    for key, label_he in CNN_SUB_LABELS:
        item = raw.get(key) or {}
        if item.get("score") is not None:
            r_en = str(item.get("rating") or "").lower()
            indicators.append(
                {
                    "key": key,
                    "label": label_he,
                    "score": round(float(item["score"]), 1),
                    "rating_en": r_en,
                    "rating_he": CNN_RATING_HE.get(r_en, r_en),
                }
            )

    return {
        "ok": True,
        "source": "CNN Business (Dataviz)",
        "source_url": "https://edition.cnn.com/markets/fear-and-greed",
        "score": round(float(score), 1),
        "rating_en": rating_en,
        "rating_he": CNN_RATING_HE.get(rating_en, rating_en),
        "timestamp": fg.get("timestamp"),
        "previous_close": round(float(fg["previous_close"]), 1) if fg.get("previous_close") is not None else None,
        "previous_1_week": round(float(fg["previous_1_week"]), 1) if fg.get("previous_1_week") is not None else None,
        "previous_1_month": round(float(fg["previous_1_month"]), 1) if fg.get("previous_1_month") is not None else None,
        "previous_1_year": round(float(fg["previous_1_year"]), 1) if fg.get("previous_1_year") is not None else None,
        "indicators": indicators,
        "history": history,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# 2. Markets & Macro (Finnhub optional + Binance data-api + yfinance + StockAnalysis fallback)
# ---------------------------------------------------------------------------
MARKET_ASSETS = [
    {"id": "NVDA", "yf": "NVDA", "finnhub": "NVDA", "sa": "NVDA", "name": "אנבידיה", "en": "NVIDIA", "kind": "stock", "currency": "$"},
    {"id": "GOOGL", "yf": "GOOGL", "finnhub": "GOOGL", "sa": "GOOGL", "name": "גוגל (Alphabet)", "en": "Alphabet", "kind": "stock", "currency": "$"},
    {"id": "AMZN", "yf": "AMZN", "finnhub": "AMZN", "sa": "AMZN", "name": "אמזון", "en": "Amazon", "kind": "stock", "currency": "$"},
    {"id": "TSLA", "yf": "TSLA", "finnhub": "TSLA", "sa": "TSLA", "name": "טסלה", "en": "Tesla", "kind": "stock", "currency": "$"},
    {"id": "AMD", "yf": "AMD", "finnhub": "AMD", "sa": "AMD", "name": "AMD", "en": "Advanced Micro Devices", "kind": "stock", "currency": "$"},
    {"id": "ANET", "yf": "ANET", "finnhub": "ANET", "sa": "ANET", "name": "אריסטה נטוורקס", "en": "Arista Networks", "kind": "stock", "currency": "$"},
    {"id": "PLTR", "yf": "PLTR", "finnhub": "PLTR", "sa": "PLTR", "name": "פלנטיר", "en": "Palantir", "kind": "stock", "currency": "$"},
    {"id": "^GSPC", "yf": "^GSPC", "finnhub": None, "sa": None, "name": "S&P 500", "en": "S&P 500 Index", "kind": "index", "currency": ""},
    {"id": "^IXIC", "yf": "^IXIC", "finnhub": None, "sa": None, "name": "נאסד\"ק", "en": "Nasdaq Composite", "kind": "index", "currency": ""},
    {"id": "GC=F", "yf": "GC=F", "finnhub": None, "binance_fallback": "PAXGUSDT", "name": "זהב", "en": "Gold Futures", "kind": "commodity", "currency": "$"},
    {"id": "BTC", "yf": "BTC-USD", "finnhub": None, "binance": "BTCUSDT", "name": "ביטקוין", "en": "Bitcoin", "kind": "crypto", "currency": "$"},
]

MACRO_ASSETS = [
    {"id": "^VIX", "yf": "^VIX", "name": "מדד הפחד (VIX)", "currency": ""},
    {"id": "^TNX", "yf": "^TNX", "name": "אג\"ח ארה\"ב 10Y", "currency": "%", "suffix": True},
    {"id": "DX-Y.NYB", "yf": "DX-Y.NYB", "name": "מדד הדולר (DXY)", "currency": ""},
    {"id": "CL=F", "yf": "CL=F", "name": "נפט WTI", "currency": "$"},
]


def _fetch_binance_ticker(symbol: str) -> Optional[Dict[str, Any]]:
    url = f"https://data-api.binance.vision/api/v3/ticker/24hr?symbol={symbol}"
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=10)
        if r.status_code == 200:
            d = r.json()
            return {
                "price": float(d["lastPrice"]),
                "prev_close": float(d["prevClosePrice"]),
                "change": float(d["priceChange"]),
                "change_pct": float(d["priceChangePercent"]),
                "day_high": float(d["highPrice"]),
                "day_low": float(d["lowPrice"]),
                "source": "Binance (data-api)",
                "is_realtime": True,
            }
    except Exception:
        pass
    return None


def _fetch_finnhub_quote(symbol: str, api_key: str) -> Optional[Dict[str, Any]]:
    url = f"https://finnhub.io/api/v1/quote?symbol={symbol}&token={api_key}"
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=10)
        if r.status_code == 200:
            d = r.json()
            c = d.get("c")
            pc = d.get("pc")
            if c and float(c) > 0:
                price = float(c)
                prev = float(pc) if pc else price
                change = float(d.get("d") if d.get("d") is not None else (price - prev))
                pct = float(d.get("dp") if d.get("dp") is not None else ((change / prev * 100) if prev else 0.0))
                return {
                    "price": price,
                    "prev_close": prev,
                    "change": change,
                    "change_pct": pct,
                    "day_high": float(d.get("h") or price),
                    "day_low": float(d.get("l") or price),
                    "source": "Finnhub API",
                    "is_realtime": True,
                }
    except Exception:
        pass
    return None


def _fetch_stockanalysis_quote(symbol: str) -> Optional[Dict[str, Any]]:
    url = f"https://stockanalysis.com/api/quotes/s/{symbol}"
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=10)
        if r.status_code == 200:
            payload = r.json()
            d = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(d, dict) and d.get("p") is not None:
                price = float(d["p"])
                prev = float(d.get("cl") or price)
                change = float(d.get("c") if d.get("c") is not None else (price - prev))
                pct = float(d.get("cp") if d.get("cp") is not None else ((change / prev * 100) if prev else 0.0))
                return {
                    "price": price,
                    "prev_close": prev,
                    "change": change,
                    "change_pct": pct,
                    "day_high": float(d["h"]) if d.get("h") else None,
                    "day_low": float(d["l"]) if d.get("l") else None,
                    "source": "StockAnalysis",
                    "is_realtime": False,
                }
    except Exception:
        pass
    return None


def _fetch_yf_batch(tickers: List[str]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    try:
        df = yf.download(
            tickers=tickers,
            period="1mo",
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            progress=False,
            threads=True,
        )
    except Exception:
        df = None

    for sym in tickers:
        spark: List[float] = []
        price = None
        prev_close = None
        day_high = None
        day_low = None
        year_high = None
        year_low = None

        if df is not None and not df.empty:
            try:
                sub = df[sym] if len(tickers) > 1 else df
                closes = sub["Close"].dropna()
                if len(closes) >= 1:
                    spark = [round(float(x), 2) for x in closes.tail(22).tolist()]
                    price = float(closes.iloc[-1])
                    if len(closes) >= 2:
                        prev_close = float(closes.iloc[-2])
                highs = sub["High"].dropna()
                lows = sub["Low"].dropna()
                if len(highs) >= 1:
                    day_high = float(highs.iloc[-1])
                if len(lows) >= 1:
                    day_low = float(lows.iloc[-1])
            except Exception:
                pass

        try:
            fi = yf.Ticker(sym).fast_info
            lp = fi.get("last_price") or fi.get("lastPrice")
            pc = fi.get("previous_close") or fi.get("previousClose") or fi.get("regularMarketPreviousClose")
            if lp and float(lp) > 0:
                price = float(lp)
            if pc and float(pc) > 0:
                prev_close = float(pc)
            if fi.get("day_high"):
                day_high = float(fi["day_high"])
            if fi.get("day_low"):
                day_low = float(fi["day_low"])
            if fi.get("year_high"):
                year_high = float(fi["year_high"])
            if fi.get("year_low"):
                year_low = float(fi["year_low"])
        except Exception:
            pass

        if price is not None:
            if prev_close is None or prev_close == 0:
                prev_close = price
            change = price - prev_close
            pct = (change / prev_close * 100.0) if prev_close else 0.0
            out[sym] = {
                "price": round(price, 2),
                "prev_close": round(prev_close, 2),
                "change": round(change, 2),
                "change_pct": round(pct, 2),
                "day_high": round(day_high, 2) if day_high else None,
                "day_low": round(day_low, 2) if day_low else None,
                "year_high": round(year_high, 2) if year_high else None,
                "year_low": round(year_low, 2) if year_low else None,
                "sparkline": spark,
                "source": "Yahoo Finance",
                "is_realtime": False,
            }
    return out


def fetch_markets() -> Dict[str, Any]:
    finnhub_key = (os.getenv("FINNHUB_API_KEY") or "").strip()
    all_yf_tickers = [a["yf"] for a in MARKET_ASSETS] + [m["yf"] for m in MACRO_ASSETS]
    yf_data = _fetch_yf_batch(all_yf_tickers)

    live_overrides: Dict[str, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {}
        for asset in MARKET_ASSETS:
            if asset.get("binance"):
                futures[pool.submit(_fetch_binance_ticker, asset["binance"])] = asset["id"]
            elif asset.get("finnhub") and finnhub_key:
                futures[pool.submit(_fetch_finnhub_quote, asset["finnhub"], finnhub_key)] = asset["id"]
            elif asset.get("sa") and asset["yf"] not in yf_data:
                futures[pool.submit(_fetch_stockanalysis_quote, asset["sa"])] = asset["id"]
            elif asset.get("binance_fallback") and asset["yf"] not in yf_data:
                futures[pool.submit(_fetch_binance_ticker, asset["binance_fallback"])] = asset["id"]

        for fut in as_completed(futures):
            aid = futures[fut]
            res = fut.result()
            if res:
                live_overrides[aid] = res

    assets_out = []
    for asset in MARKET_ASSETS:
        base = yf_data.get(asset["yf"], {})
        live = live_overrides.get(asset["id"], {})
        merged = {**base, **live}
        if base.get("sparkline"):
            merged["sparkline"] = base["sparkline"]
        if base.get("year_high"):
            merged["year_high"] = base["year_high"]
        if base.get("year_low"):
            merged["year_low"] = base["year_low"]

        price = merged.get("price")
        assets_out.append(
            {
                "id": asset["id"],
                "yf_symbol": asset["yf"],
                "name": asset["name"],
                "en": asset["en"],
                "kind": asset["kind"],
                "currency": asset["currency"],
                "ok": price is not None,
                "price": round(float(price), 2) if price is not None else None,
                "prev_close": round(float(merged["prev_close"]), 2) if merged.get("prev_close") is not None else None,
                "change": round(float(merged["change"]), 2) if merged.get("change") is not None else None,
                "change_pct": round(float(merged["change_pct"]), 2) if merged.get("change_pct") is not None else None,
                "day_high": round(float(merged["day_high"]), 2) if merged.get("day_high") is not None else None,
                "day_low": round(float(merged["day_low"]), 2) if merged.get("day_low") is not None else None,
                "year_high": merged.get("year_high"),
                "year_low": merged.get("year_low"),
                "sparkline": merged.get("sparkline") or [],
                "source": merged.get("source") or "לא זמין",
                "is_realtime": bool(merged.get("is_realtime")),
                "yahoo_url": f"https://finance.yahoo.com/quote/{urllib.parse.quote(asset['yf'])}",
            }
        )

    macro_out = []
    for m in MACRO_ASSETS:
        d = yf_data.get(m["yf"], {})
        macro_out.append(
            {
                "id": m["id"],
                "name": m["name"],
                "currency": m["currency"],
                "suffix": bool(m.get("suffix")),
                "ok": d.get("price") is not None,
                "price": d.get("price"),
                "change": d.get("change"),
                "change_pct": d.get("change_pct"),
                "source": d.get("source") or "לא זמין",
            }
        )

    return {
        "ok": any(a["ok"] for a in assets_out),
        "finnhub_enabled": bool(finnhub_key),
        "assets": assets_out,
        "macro": macro_out,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# 3. Google News RSS (Direct fetch with freshness filter, sorted newest first)
# ---------------------------------------------------------------------------
NEWS_TOPICS = {
    "markets": [
        {"key": "macro", "title": "מאקרו, פד ושוק ההון", "q": "Federal Reserve OR inflation OR stock market wall street", "lang": "en"},
        {"key": "NVDA", "title": "אנבידיה (NVDA)", "q": "NVIDIA NVDA stock", "lang": "en"},
        {"key": "GOOGL", "title": "גוגל (GOOGL)", "q": "Alphabet Google GOOGL stock", "lang": "en"},
        {"key": "GOLD", "title": "זהב", "q": "gold price bullion XAU", "lang": "en"},
        {"key": "BTC", "title": "ביטקוין (BTC)", "q": "Bitcoin BTC price crypto", "lang": "en"},
        {"key": "SP500", "title": "S&P 500 ונאסד\"ק", "q": "\"S&P 500\" OR Nasdaq stocks", "lang": "en"},
        {"key": "AMD", "title": "AMD", "q": "AMD stock AI chips", "lang": "en"},
        {"key": "TSLA", "title": "טסלה (TSLA)", "q": "Tesla TSLA stock", "lang": "en"},
        {"key": "AMZN", "title": "אמזון (AMZN)", "q": "Amazon AMZN stock AWS", "lang": "en"},
        {"key": "ANET", "title": "אריסטה נטוורקס (ANET)", "q": "\"Arista Networks\" OR ANET stock", "lang": "en"},
        {"key": "PLTR", "title": "פלנטיר (PLTR)", "q": "Palantir PLTR stock", "lang": "en"},
    ],
    "football": [
        {"key": "maccabi_fc", "title": "מכבי תל אביב (כדורגל)", "q": "\"מכבי תל אביב\" כדורגל", "lang": "he"},
        {"key": "barca", "title": "ברצלונה", "q": "\"FC Barcelona\" football", "lang": "en"},
        {"key": "bayern", "title": "באיירן מינכן", "q": "\"Bayern Munich\" football", "lang": "en"},
        {"key": "manutd", "title": "מנצ'סטר יונייטד", "q": "\"Manchester United\" football", "lang": "en"},
        {"key": "juve", "title": "יובנטוס", "q": "Juventus Serie A football", "lang": "en"},
        {"key": "israel_nt", "title": "נבחרת ישראל", "q": "\"נבחרת ישראל\" כדורגל", "lang": "he"},
        {"key": "france_nt", "title": "נבחרת צרפת", "q": "France national football team Les Bleus", "lang": "en"},
    ],
    "basketball": [
        {"key": "maccabi_bc", "title": "מכבי תל אביב (כדורסל)", "q": "\"מכבי תל אביב\" כדורסל OR יורוליג", "lang": "he"},
        {"key": "lakers", "title": "לוס אנג'לס לייקרס", "q": "\"Los Angeles Lakers\" NBA", "lang": "en"},
        {"key": "blazers", "title": "פורטלנד טרייל בלייזרס", "q": "\"Portland Trail Blazers\" OR \"Deni Avdija\" NBA", "lang": "en"},
    ],
    "music": [
        {"key": "adele", "title": "אדל (Adele)", "q": "Adele singer music tour album", "lang": "en"},
        {"key": "lana", "title": "לנה דל ריי (Lana Del Rey)", "q": "\"Lana Del Rey\" music album tour", "lang": "en"},
        {"key": "billie", "title": "בילי אייליש (Billie Eilish)", "q": "\"Billie Eilish\" music tour concert", "lang": "en"},
    ],
}


def _fetch_google_news_topic(topic: Dict[str, str], limit: int = 5) -> Dict[str, Any]:
    lang = topic.get("lang", "en")
    locale = "hl=he&gl=IL&ceid=IL:he" if lang == "he" else "hl=en-US&gl=US&ceid=US:en"

    entries_clean: List[Dict[str, Any]] = []
    used_window = "3d"
    error_msg = None

    for window in ("3d", "14d"):
        used_window = window
        query = urllib.parse.quote(f"{topic['q']} when:{window}")
        url = f"https://news.google.com/rss/search?q={query}&{locale}"
        try:
            resp = requests.get(url, headers=BROWSER_HEADERS, timeout=12)
            if resp.status_code != 200:
                error_msg = f"HTTP {resp.status_code}"
                time.sleep(0.4)
                continue
            parsed = feedparser.parse(resp.content)
            items = []
            for e in parsed.entries:
                ts = 0.0
                iso = None
                if getattr(e, "published_parsed", None):
                    dt = datetime(*e.published_parsed[:6], tzinfo=timezone.utc)
                    ts = dt.timestamp()
                    iso = dt.isoformat()
                title = (e.get("title") or "").strip()
                source_name = ""
                if isinstance(e.get("source"), dict):
                    source_name = e["source"].get("title", "")
                if not source_name and " - " in title:
                    parts = title.rsplit(" - ", 1)
                    title, source_name = parts[0].strip(), parts[1].strip()
                items.append(
                    {
                        "title": title,
                        "link": e.get("link") or "",
                        "source": source_name or "Google News",
                        "published_iso": iso,
                        "ts": ts,
                    }
                )
            items.sort(key=lambda x: x["ts"], reverse=True)
            entries_clean = items[:limit]
            if len(entries_clean) >= 3:
                error_msg = None
                break
        except Exception as exc:
            error_msg = str(exc)

    return {
        "key": topic["key"],
        "title": topic["title"],
        "window": used_window,
        "ok": len(entries_clean) > 0,
        "error": error_msg if not entries_clean else None,
        "items": entries_clean,
    }


def fetch_all_news() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for group, topics in NEWS_TOPICS.items():
        results_map: Dict[str, Dict[str, Any]] = {}
        # Gentle concurrency (3 workers) so Google News RSS does not return 503 on cloud IP
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = {pool.submit(_fetch_google_news_topic, t, 5): t["key"] for t in topics}
            for fut in as_completed(futs):
                res = fut.result()
                results_map[res["key"]] = res
        ordered = [results_map[t["key"]] for t in topics if t["key"] in results_map]
        out[group] = {
            "ok": any(t["ok"] for t in ordered),
            "topics": ordered,
        }
        time.sleep(0.3)
    return out


# ---------------------------------------------------------------------------
# 4. Official YouTube RSS Feeds (Highlights — Non-Shorts UULF playlists)
# ---------------------------------------------------------------------------
YT_SOURCES = [
    {"key": "maccabi_fc", "sport": "football", "name": "מכבי תל אביב (כדורגל)", "channel_id": "UC-oWQqnf8B8a_TsmVi0mTUg", "handle": "@MaccabiTLVFC", "keywords": ["תקציר", "Highlights", "Goals", "שערים", "Matchday", "מחזור"]},
    {"key": "barca", "sport": "football", "name": "ברצלונה", "channel_id": "UC14UlmYlSNiQCBe9Eookf_A", "handle": "@FCBarcelona", "keywords": ["HIGHLIGHTS", "vs", "GOAL", "LALIGA", "CHAMPIONS", "PREVIEW"]},
    {"key": "bayern", "sport": "football", "name": "באיירן מינכן", "channel_id": "UCZkcxFIsqW5htimoUQKA0iA", "handle": "@fcbayern", "keywords": ["Highlights", "vs", "Goals", "Bundesliga", "Champions", "Pokal"]},
    {"key": "manutd", "sport": "football", "name": "מנצ'סטר יונייטד", "channel_id": "UC6yW44UGJJBvYTlfC7CRg2Q", "handle": "@manutd", "keywords": ["Highlights", "Goals", "Premier League", "vs", "Match"]},
    {"key": "juve", "sport": "football", "name": "יובנטוס", "channel_id": "UCLzKhsxrExAC6yAdtZ-BOWw", "handle": "@Juventus", "keywords": ["HIGHLIGHTS", "vs", "Serie A", "Coppa", "Goals"]},
    {"key": "israel_nt", "sport": "football", "name": "נבחרת ישראל", "channel_id": "UC-5AVLhL2v04-lfbVzejRZQ", "handle": "@israel_football_association", "keywords": ["תקציר", "ישראל", "Highlights", "ליגת האומות", "מוקדמות"]},
    {"key": "france_nt", "sport": "football", "name": "נבחרת צרפת", "channel_id": None, "handle": "@FFF", "keywords": ["buts", "résumé", "Highlights", "Bleus", "France"]},
    {"key": "maccabi_bc", "sport": "basketball", "name": "מכבי ת\"א כדורסל (יורוליג)", "channel_id": None, "handle": "@euroleague", "must_match": ["Maccabi", "Tel Aviv"], "keywords": ["Highlights", "Maccabi"]},
    {"key": "lakers", "sport": "basketball", "name": "לוס אנג'לס לייקרס (NBA)", "channel_id": "UCWJ2lWNubArHWmf3FIHbfcQ", "handle": "@NBA", "must_match": ["Lakers", "LAL", "Doncic", "LeBron"], "keywords": ["HIGHLIGHTS", "Lakers"]},
    {"key": "blazers", "sport": "basketball", "name": "פורטלנד טרייל בלייזרס", "channel_id": "UCXk66yyzXo7-2M1BMqLhltQ", "handle": "@trailblazers", "keywords": ["Highlights", "Avdija", "Recap", "vs", "Blazers"]},
]


def _resolve_channel_id(handle: str) -> Optional[str]:
    try:
        url = f"https://www.youtube.com/{handle}"
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=12)
        if r.status_code == 200:
            m = re.search(r"feeds/videos\.xml\?channel_id=(UC[A-Za-z0-9_-]{22})", r.text)
            if not m:
                m = re.search(r'"channelId":"(UC[A-Za-z0-9_-]{22})"', r.text)
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def _fetch_single_yt(src: Dict[str, Any]) -> Dict[str, Any]:
    cid = src.get("channel_id")
    if not cid and src.get("handle"):
        cid = _resolve_channel_id(src["handle"])

    if not cid:
        return {
            "key": src["key"],
            "sport": src["sport"],
            "name": src["name"],
            "ok": False,
            "error": f"לא ניתן לפענח מזהה ערוץ עבור {src.get('handle')}",
            "videos": [],
            "channel_url": f"https://www.youtube.com/{src.get('handle', '')}",
        }

    feed_urls = []
    if cid.startswith("UC"):
        feed_urls.append(f"https://www.youtube.com/feeds/videos.xml?playlist_id=UULF{cid[2:]}")
    feed_urls.append(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}")

    entries = []
    last_err = None
    for furl in feed_urls:
        try:
            r = requests.get(furl, headers=BROWSER_HEADERS, timeout=12)
            if r.status_code == 200:
                parsed = feedparser.parse(r.content)
                if parsed.entries:
                    entries = parsed.entries
                    last_err = None
                    break
            else:
                last_err = f"HTTP {r.status_code}"
        except Exception as exc:
            last_err = str(exc)

    must_match = [k.lower() for k in src.get("must_match", [])]
    keywords = [k.lower() for k in src.get("keywords", [])]

    all_videos = []
    for e in entries:
        vid = getattr(e, "yt_videoid", None)
        link = e.get("link") or ""
        if not vid and "v=" in link:
            vid = link.split("v=")[-1].split("&")[0]
        title = (e.get("title") or "").strip()
        low = title.lower()

        if must_match and not any(m in low for m in must_match):
            continue

        score = sum(1 for k in keywords if k in low)
        iso = None
        ts = 0.0
        if getattr(e, "published_parsed", None):
            dt = datetime(*e.published_parsed[:6], tzinfo=timezone.utc)
            ts = dt.timestamp()
            iso = dt.isoformat()

        all_videos.append(
            {
                "video_id": vid,
                "title": title,
                "link": link or (f"https://www.youtube.com/watch?v={vid}" if vid else ""),
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else "",
                "published_iso": iso,
                "ts": ts,
                "priority": score,
            }
        )

    highlight_vids = [v for v in all_videos if v["priority"] > 0]
    chosen = highlight_vids[:4] if len(highlight_vids) >= 2 else all_videos[:4]

    return {
        "key": src["key"],
        "sport": src["sport"],
        "name": src["name"],
        "ok": len(chosen) > 0,
        "error": last_err if not chosen else None,
        "channel_url": f"https://www.youtube.com/channel/{cid}/videos",
        "videos": chosen,
    }


def fetch_highlights() -> Dict[str, Any]:
    results_map: Dict[str, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(_fetch_single_yt, s): s["key"] for s in YT_SOURCES}
        for fut in as_completed(futs):
            res = fut.result()
            results_map[res["key"]] = res

    ordered = [results_map[s["key"]] for s in YT_SOURCES if s["key"] in results_map]
    return {
        "ok": any(c["ok"] for c in ordered),
        "channels": ordered,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Build daily dashboard JSON for GitHub Pages")
    parser.add_argument("--out", default="_site/data.json", help="Output JSON path")
    args = parser.parse_args()

    print("Fetching CNN Fear & Greed...")
    fear_greed = fetch_cnn_fear_greed()
    print(f" -> CNN ok={fear_greed.get('ok')} score={fear_greed.get('score')} err={fear_greed.get('error')}")

    print("Fetching Markets & Macro...")
    markets = fetch_markets()
    ok_assets = sum(1 for a in markets["assets"] if a["ok"])
    print(f" -> Markets ok={ok_assets}/{len(markets['assets'])} finnhub={markets['finnhub_enabled']}")

    print("Fetching Google News RSS...")
    news = fetch_all_news()
    for g, obj in news.items():
        ok_t = sum(1 for t in obj["topics"] if t["ok"])
        print(f" -> News[{g}] ok={ok_t}/{len(obj['topics'])}")

    print("Fetching YouTube Official Highlights...")
    highlights = fetch_highlights()
    ok_ch = sum(1 for c in highlights["channels"] if c["ok"])
    print(f" -> YouTube ok={ok_ch}/{len(highlights['channels'])}")

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "fear_greed": fear_greed,
        "markets": markets,
        "news": news,
        "highlights": highlights,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {out_path} ({out_path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
