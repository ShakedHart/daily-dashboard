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
from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as cffi_requests
except Exception:
    cffi_requests = None

try:
    from deep_translator import GoogleTranslator, MyMemoryTranslator
except Exception:
    GoogleTranslator = None
    MyMemoryTranslator = None

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9,he;q=0.8",
}


# ---------------------------------------------------------------------------
# 0. Journalistic Hebrew Translation (Gemini API Batch + Rate-Safe Fallbacks)
# ---------------------------------------------------------------------------
def _is_mostly_hebrew(text: str) -> bool:
    he_chars = sum(1 for ch in text if "\u0590" <= ch <= "\u05FF")
    en_chars = sum(1 for ch in text if ("A" <= ch <= "Z") or ("a" <= ch <= "z"))
    return he_chars >= 4 and he_chars >= en_chars


def _translate_batch_gemini(titles: List[str], api_key: str) -> Dict[str, str]:
    """Translate all English headlines in a single structured JSON Gemini call."""
    if not titles or not api_key:
        return {}

    prompt = (
        "תרגם את רשימת כותרות החדשות הבאות מאנגלית לעברית עיתונאית טבעית, חדה וקריאה.\n"
        "כללים:\n"
        "1. שמור על שמות חברות, מניות, קבוצות ספורט ואמנים בצורתם המקובלת בעברית (למשל NVIDIA -> אנבידיה, Palantir -> פלנטיר, Arista Networks -> אריסטה נטוורקס, Billie Eilish -> בילי אייליש, Lana Del Rey -> לנה דל ריי, Adele -> אדל).\n"
        "2. אל תתרגם מילולית ביטויים מעולם הפיננסים והספורט — נסח כמו כותרת באתר חדשות ישראלי מוביל.\n"
        "3. החזר אך ורק מערך JSON תקין של מחרוזות בעברית באותו סדר ואורך בדיוק כמו הקלט, ללא הסברים וללא Markdown.\n\n"
        f"קלט:\n{json.dumps(titles, ensure_ascii=False)}"
    )

    for model in ("gemini-3.5-flash-lite", "gemini-3.8-flash"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            resp = requests.post(
                url,
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseMimeType": "application/json"},
                },
                timeout=30,
            )
            if resp.status_code != 200:
                print(f"   [Gemini {model}] HTTP {resp.status_code}: {resp.text[:160]}")
                continue
            data = resp.json()
            raw_text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text)
            arr = json.loads(raw_text)
            if isinstance(arr, list) and len(arr) == len(titles):
                mapping = {}
                for orig, tr in zip(titles, arr):
                    if isinstance(tr, str) and tr.strip() and _is_mostly_hebrew(tr):
                        mapping[orig] = tr.strip()
                if mapping:
                    print(f"   [Gemini {model}] Translated {len(mapping)}/{len(titles)} headlines cleanly.")
                    return mapping
        except Exception as exc:
            print(f"   [Gemini {model}] Error: {exc}")
    return {}


def _translate_single_fallback(text: str) -> str:
    clean = (text or "").strip()
    if not clean or _is_mostly_hebrew(clean):
        return clean

    if GoogleTranslator is not None:
        for target_code in ("iw", "he"):
            try:
                tr = GoogleTranslator(source="en", target=target_code).translate(clean)
                if tr and _is_mostly_hebrew(tr):
                    return tr.strip()
            except Exception:
                time.sleep(0.6)

    if MyMemoryTranslator is not None:
        try:
            tr = MyMemoryTranslator(source="en-US", target="he-IL").translate(clean)
            if tr and _is_mostly_hebrew(tr):
                return tr.strip()
        except Exception:
            pass

    return clean


def batch_translate_news(news_data: Dict[str, Any]) -> Dict[str, Any]:
    """Collect all English headlines across all sections and translate them reliably."""
    unique_en: List[str] = []
    seen = set()
    for grp in news_data.values():
        for topic in grp.get("topics") or []:
            for it in topic.get("items") or []:
                t = (it.get("title") or "").strip()
                if t and not _is_mostly_hebrew(t) and t not in seen:
                    seen.add(t)
                    unique_en.append(t)

    if not unique_en:
        return {"method": "none", "translated": 0, "total_en": 0}

    gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    mapping: Dict[str, str] = {}
    method = "google_fallback"

    if gemini_key:
        for i in range(0, len(unique_en), 35):
            chunk = unique_en[i : i + 35]
            mapping.update(_translate_batch_gemini(chunk, gemini_key))
        if mapping:
            method = "gemini_api"

    remaining = [t for t in unique_en if t not in mapping]
    if remaining:
        for t in remaining:
            tr = _translate_single_fallback(t)
            if tr != t and _is_mostly_hebrew(tr):
                mapping[t] = tr
            time.sleep(0.35)

    applied = 0
    for grp in news_data.values():
        for topic in grp.get("topics") or []:
            for it in topic.get("items") or []:
                orig = it.get("title") or ""
                if orig in mapping:
                    it["title_orig"] = orig
                    it["title"] = mapping[orig]
                    it["translated"] = True
                    applied += 1

    return {"method": method, "translated": len(mapping), "total_en": len(unique_en), "applied": applied}


# ---------------------------------------------------------------------------
# 1. CNN Fear & Greed Index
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

    if cffi_requests is not None:
        try:
            resp = cffi_requests.get(url, headers=headers, impersonate="chrome", timeout=15)
            if resp.status_code == 200:
                raw = resp.json()
            else:
                last_error = f"CNN HTTP {resp.status_code} (curl_cffi)"
        except Exception as exc:
            last_error = f"curl_cffi: {exc}"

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
        {"x": int(p["x"]), "y": round(float(p["y"]), 1), "rating": p.get("rating", "")}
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
# 2. Markets & Macro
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
        price = prev_close = day_high = day_low = year_high = year_low = None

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
# 3. Sports Standings (Live 2026/27 Israeli Premier League + ESPN + EuroLeague + Avdija)
# ---------------------------------------------------------------------------
def _stat_map(entry: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for s in entry.get("stats") or []:
        name = s.get("name") or s.get("shortDisplayName") or ""
        if name:
            out[name] = s.get("displayValue") if s.get("displayValue") is not None else s.get("value")
    return out


def _fetch_israeli_premier_league_live() -> Optional[Dict[str, Any]]:
    """
    ESPN's isr.1 endpoint serves stale 2025/26 final standings (80 pts).
    Parse the live 2026/27 Israeli Premier League table from FOX Sports directly.
    """
    url = "https://www.foxsports.com/soccer/israeli-premier-league/standings"
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=14)
        if r.status_code != 200:
            return None
        soup = BeautifulSoup(r.text, "html.parser")
        for tr in soup.select("table tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            if len(cells) < 5:
                continue
            row_txt = " ".join(cells).lower()
            if "tel-aviv" in row_txt or "tel aviv" in row_txt:
                nums = [int(x) for x in re.findall(r"\b\d+\b", cells[0])]
                rank = str(nums[0]) if nums else "1"
                mp = cells[2]
                pts = cells[3]
                wdl = cells[4]
                gd = cells[7] if len(cells) > 7 else ""
                if mp.isdigit() and int(mp) <= 36:
                    parts = wdl.split("-")
                    rec_str = f"{parts[0]} נצ׳, {parts[1]} ת׳, {parts[2]} הפ׳" if len(parts) == 3 else wdl
                    return {
                        "ok": True,
                        "league": "ליגת העל (2026/27)",
                        "rank": rank,
                        "summary": f"מקום {rank} · {pts} נק׳ ({mp} מש׳: {rec_str})" + (f" · הפרש {gd}" if gd else ""),
                        "source": "FOX Sports Live Table",
                    }
    except Exception:
        pass
    return None


def _fetch_espn_soccer_standings(league_slug: str, team_matchers: Dict[str, List[str]], league_label: str) -> Dict[str, Dict[str, Any]]:
    url = f"https://site.api.espn.com/apis/v2/sports/soccer/{league_slug}/standings"
    found: Dict[str, Dict[str, Any]] = {}
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=12)
        if r.status_code != 200:
            return found
        data = r.json()
        groups = data.get("children") or [data]
        for grp in groups:
            grp_name = grp.get("name") or league_label
            entries = (grp.get("standings") or {}).get("entries") or []
            for idx, entry in enumerate(entries, start=1):
                team = entry.get("team") or {}
                tname = f"{team.get('displayName', '')} {team.get('name', '')} {team.get('shortDisplayName', '')}".lower()
                for key, needles in team_matchers.items():
                    if key in found:
                        continue
                    if any(n.lower() in tname for n in needles):
                        sm = _stat_map(entry)
                        rank = sm.get("rank") or str(idx)
                        pts = sm.get("points") or "—"
                        gp = sm.get("gamesPlayed") or "—"
                        w = sm.get("wins") or "0"
                        d = sm.get("ties") or sm.get("draws") or "0"
                        l = sm.get("losses") or "0"
                        gd = sm.get("pointDifferential") or sm.get("goalDifference") or ""
                        found[key] = {
                            "ok": True,
                            "league": league_label if len(groups) == 1 else f"{league_label} ({grp_name})",
                            "rank": str(rank),
                            "summary": f"מקום {rank} · {pts} נק׳ ({gp} מש׳: {w} נצ׳, {d} ת׳, {l} הפ׳)" + (f" · הפרש {gd}" if gd else ""),
                            "source": "ESPN",
                        }
    except Exception:
        pass
    return found


def _fetch_espn_nba_standings() -> Dict[str, Dict[str, Any]]:
    url = "https://site.api.espn.com/apis/v2/sports/basketball/nba/standings"
    targets = {
        "lakers": ["lakers"],
        "blazers": ["trail blazers", "portland"],
    }
    found: Dict[str, Dict[str, Any]] = {}
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=12)
        if r.status_code != 200:
            return found
        data = r.json()
        for conf in data.get("children") or []:
            conf_name = conf.get("name") or ""
            conf_he = "מערב" if "west" in conf_name.lower() else ("מזרח" if "east" in conf_name.lower() else conf_name)
            entries = (conf.get("standings") or {}).get("entries") or []
            for idx, entry in enumerate(entries, start=1):
                team = entry.get("team") or {}
                tname = f"{team.get('displayName', '')} {team.get('name', '')}".lower()
                for key, needles in targets.items():
                    if key in found:
                        continue
                    if any(n in tname for n in needles):
                        sm = _stat_map(entry)
                        rank = sm.get("playoffSeed") or sm.get("rank") or str(idx)
                        w = sm.get("wins") or "0"
                        l = sm.get("losses") or "0"
                        pct = sm.get("winPercent") or ""
                        streak = sm.get("streak") or ""
                        gb = sm.get("gamesBehind") or ""
                        extra = []
                        if pct:
                            extra.append(f"{pct}")
                        if streak:
                            extra.append(f"רצף {streak}")
                        if gb and gb not in ("0", "-", "0.0"):
                            extra.append(f"פיגור {gb}")
                        found[key] = {
                            "ok": True,
                            "league": f"NBA · {conf_he}",
                            "rank": str(rank),
                            "summary": f"מקום {rank} ב{conf_he} · מאזן {w}-{l}" + (f" ({' · '.join(extra)})" if extra else ""),
                            "source": "ESPN",
                        }
    except Exception:
        pass
    return found


def _fetch_deni_avdija_stats() -> Optional[Dict[str, Any]]:
    athlete_id = "4683021"
    url = f"https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{athlete_id}/stats"
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=12)
        if r.status_code != 200:
            return None
        data = r.json()
        for cat in data.get("categories") or []:
            if cat.get("name") == "averages":
                names = cat.get("names") or []
                labels = cat.get("labels") or []
                seasons = cat.get("statistics") or []
                if not seasons:
                    continue
                latest = max(seasons, key=lambda s: int((s.get("season") or {}).get("year") or 0))
                vals = latest.get("stats") or []
                by_name = dict(zip(names, vals))
                by_label = dict(zip(labels, vals))

                pts = by_name.get("avgPoints") or by_label.get("PTS")
                reb = by_name.get("avgRebounds") or by_label.get("REB")
                ast = by_name.get("avgAssists") or by_label.get("AST")
                fg_pct = by_name.get("fieldGoalPct") or by_label.get("FG%")
                tp_pct = by_name.get("threePointFieldGoalPct") or by_label.get("3P%")
                ft_pct = by_name.get("freeThrowPct") or by_label.get("FT%")
                season_disp = (latest.get("season") or {}).get("displayName") or ""

                if pts is not None:
                    return {
                        "ok": True,
                        "season": season_disp,
                        "pts": pts,
                        "reb": reb,
                        "ast": ast,
                        "fg_pct": fg_pct,
                        "tp_pct": tp_pct,
                        "ft_pct": ft_pct,
                        "line": (
                            f"דני אבדיה ({season_disp}): {pts} נק׳ · {reb} ריב׳ · {ast} אס׳ "
                            f"| {fg_pct}% שדה · {tp_pct}% לשלוש"
                            + (f" · {ft_pct}% עונשין" if ft_pct else "")
                        ),
                        "source": "ESPN",
                    }
    except Exception:
        pass
    return None


def _fetch_euroleague_maccabi() -> Optional[Dict[str, Any]]:
    for season_code in ("E2026", "E2025"):
        url = f"https://feeds.incrowdsports.com/provider/euroleague-feeds/v2/competitions/E/seasons/{season_code}/standings"
        try:
            r = requests.get(url, headers=BROWSER_HEADERS, timeout=12)
            if r.status_code != 200:
                continue
            data = r.json()
            rows = []
            if isinstance(data, dict):
                if isinstance(data.get("standings"), list):
                    rows = data["standings"]
                elif isinstance(data.get("data"), list):
                    rows = data["data"]
                elif isinstance(data.get("groups"), list):
                    for g in data["groups"]:
                        rows.extend(g.get("standings") or [])
            elif isinstance(data, list):
                rows = data

            for idx, row in enumerate(rows, start=1):
                club = row.get("club") or row.get("team") or {}
                cname = f"{club.get('name', '')} {club.get('editorialName', '')} {club.get('code', '')}".lower()
                if "maccabi" in cname or club.get("code") == "TEL":
                    pos = row.get("position") or row.get("rank") or idx
                    w = row.get("gamesWon") if row.get("gamesWon") is not None else row.get("wins")
                    l = row.get("gamesLost") if row.get("gamesLost") is not None else row.get("losses")
                    diff = row.get("pointsDifference")
                    return {
                        "ok": True,
                        "league": "יורוליג",
                        "rank": str(pos),
                        "summary": f"יורוליג: מקום {pos} · מאזן {w}-{l}" + (f" · הפרש {diff:+d}" if isinstance(diff, int) else ""),
                        "source": "EuroLeague Official Feed",
                    }
        except Exception:
            continue
    return None


def fetch_sports_standings() -> Dict[str, Any]:
    standings: Dict[str, Any] = {}

    soccer_jobs = [
        ("esp.1", {"barca": ["barcelona"]}, "לה ליגה"),
        ("ger.1", {"bayern": ["bayern"]}, "בונדסליגה"),
        ("eng.1", {"manutd": ["manchester united", "man united"]}, "פרמייר ליג"),
        ("ita.1", {"juve": ["juventus"]}, "סרייה A"),
        ("uefa.nations", {"israel_nt": ["israel"], "france_nt": ["france"]}, "ליגת האומות"),
    ]

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_fetch_espn_soccer_standings, slug, m, lbl) for slug, m, lbl in soccer_jobs]
        isr_fut = pool.submit(_fetch_israeli_premier_league_live)
        nba_fut = pool.submit(_fetch_espn_nba_standings)
        avdija_fut = pool.submit(_fetch_deni_avdija_stats)
        euro_fut = pool.submit(_fetch_euroleague_maccabi)

        for fut in futs:
            standings.update(fut.result() or {})

        isr = isr_fut.result()
        if isr:
            standings["maccabi_fc"] = isr

        nba_res = nba_fut.result() or {}
        standings.update(nba_res)

        avdija = avdija_fut.result()
        if avdija:
            if "blazers" in standings:
                standings["blazers"]["player_stats"] = avdija
            else:
                standings["blazers"] = {"ok": True, "league": "NBA", "summary": "", "player_stats": avdija, "source": "ESPN"}

        euro = euro_fut.result()
        if euro:
            standings["maccabi_bc"] = euro

    return standings


# ---------------------------------------------------------------------------
# 4. Strict Trusted-Source & Headline-Relevance News Engine
# ---------------------------------------------------------------------------
TRUSTED_OUTLETS = {
    "markets": {
        "he": [
            "כלכליסט", "calcalist", "גלובס", "globes", "דה מרקר", "themarker",
            "ביזפורטל", "bizportal", "גיקטיים", "geektime", "אייס", "ice", "ynet", "וואלה",
        ],
        "en": [
            "reuters", "bloomberg", "cnbc", "yahoo finance", "marketwatch",
            "wall street journal", "wsj", "financial times", "barron's", "barrons",
            "seeking alpha", "investor's business daily", "investopedia",
            "motley fool", "techcrunch", "the verge", "forbes", "business insider",
        ],
    },
    "sports": {
        "he": [
            "ספורט 5", "ספורט5", "sport5", "one", "וואלה", "walla",
            "ynet", "ישראל היום", "israelhayom", "הארץ", "haaretz", "מעריב",
        ],
        "en": [
            "espn", "bbc", "sky sports", "the athletic", "goal", "marca", "as",
            "eurosport", "nba.com", "euroleague", "football italia",
            "manchester evening news", "mundo deportivo", "sport", "cbs sports",
            "yahoo sports", "bleacher report", "associated press", "ap news", "reuters",
        ],
    },
    "music": {
        "he": [
            "מאקו", "mako", "ynet", "וואלה", "walla", "הארץ", "haaretz",
            "ישראל היום", "מעריב", "כלכליסט", "טיים אאוט",
        ],
        "en": [
            "billboard", "rolling stone", "pitchfork", "variety", "nme",
            "the guardian", "consequence", "stereogum", "hollywood reporter",
            "entertainment weekly", "mtv", "bbc", "complex", "uproxx", "people",
        ],
    },
}

SITE_FILTERS = {
    "markets_en": "(site:reuters.com OR site:cnbc.com OR site:finance.yahoo.com OR site:marketwatch.com OR site:bloomberg.com OR site:seekingalpha.com OR site:barrons.com OR site:wsj.com)",
    "markets_he": "(site:calcalist.co.il OR site:globes.co.il OR site:themarker.com OR site:bizportal.co.il OR site:geektime.co.il)",
    "sports_en": "(site:espn.com OR site:bbc.com OR site:skysports.com OR site:goal.com OR site:marca.com OR site:eurosport.com OR site:nba.com OR site:cbssports.com)",
    "sports_he": "(site:sport5.co.il OR site:one.co.il OR site:walla.co.il OR site:ynet.co.il)",
    "music_en": "(site:billboard.com OR site:rollingstone.com OR site:pitchfork.com OR site:variety.com OR site:nme.com OR site:theguardian.com OR site:consequence.net)",
    "music_he": "(site:mako.co.il OR site:ynet.co.il OR site:walla.co.il OR site:haaretz.co.il)",
}

NEWS_TOPICS = {
    "markets": [
        {
            "key": "macro", "title": "מאקרו, פד ושוק ההון", "domain": "markets",
            "q_he": "(וול סטריט OR הפד OR אינפלציה OR ריבית OR נאסד\"ק)",
            "q_en": "(intitle:\"stock market\" OR intitle:Fed OR intitle:inflation OR intitle:\"Wall Street\")",
            "must_en": ["stock", "market", "fed", "inflation", "wall street", "nasdaq", "s&p", "economy", "rates", "treasury"],
            "must_he": ["וול סטריט", "הפד", "ריבית", "אינפלציה", "בורסה", "שוק", "נאסד", "מניות"],
        },
        {
            "key": "NVDA", "title": "אנבידיה (NVDA)", "domain": "markets",
            "q_he": "(intitle:אנבידיה OR intitle:NVDA)",
            "q_en": "(intitle:NVIDIA OR intitle:NVDA)",
            "must_en": ["nvidia", "nvda"],
            "must_he": ["אנבידיה", "nvda"],
        },
        {
            "key": "GOOGL", "title": "גוגל (GOOGL)", "domain": "markets",
            "q_he": "(intitle:גוגל OR intitle:אלפאבית OR intitle:GOOGL)",
            "q_en": "(intitle:Alphabet OR intitle:GOOGL OR (intitle:Google (stock OR AI OR shares)))",
            "must_en": ["alphabet", "googl", "google"],
            "must_he": ["גוגל", "אלפאבית", "googl"],
        },
        {
            "key": "GOLD", "title": "זהב", "domain": "markets",
            "q_he": "(intitle:זהב)",
            "q_en": "(intitle:Gold (price OR bullion OR rally OR drop OR ounce OR XAU))",
            "must_en": ["gold", "bullion", "xau"],
            "must_he": ["זהב"],
        },
        {
            "key": "BTC", "title": "ביטקוין (BTC)", "domain": "markets",
            "q_he": "(intitle:ביטקוין OR intitle:BTC)",
            "q_en": "(intitle:Bitcoin OR intitle:BTC)",
            "must_en": ["bitcoin", "btc"],
            "must_he": ["ביטקוין", "btc"],
        },
        {
            "key": "SP500", "title": "S&P 500 ונאסד\"ק", "domain": "markets",
            "q_he": "(intitle:\"S&P 500\" OR intitle:נאסד\"ק)",
            "q_en": "(intitle:\"S&P 500\" OR intitle:Nasdaq)",
            "must_en": ["s&p", "nasdaq"],
            "must_he": ["s&p", "נאסד"],
        },
        {
            "key": "AMD", "title": "AMD", "domain": "markets",
            "q_he": "(intitle:AMD)",
            "q_en": "(intitle:AMD)",
            "must_en": ["amd"],
            "must_he": ["amd"],
        },
        {
            "key": "TSLA", "title": "טסלה (TSLA)", "domain": "markets",
            "q_he": "(intitle:טסלה OR intitle:TSLA)",
            "q_en": "(intitle:Tesla OR intitle:TSLA)",
            "must_en": ["tesla", "tsla"],
            "must_he": ["טסלה", "tsla"],
        },
        {
            "key": "AMZN", "title": "אמזון (AMZN)", "domain": "markets",
            "q_he": "(intitle:אמזון OR intitle:AMZN)",
            "q_en": "(intitle:Amazon OR intitle:AMZN)",
            "must_en": ["amazon", "amzn", "aws"],
            "must_he": ["אמזון", "amzn"],
        },
        {
            "key": "ANET", "title": "אריסטה נטוורקס (ANET)", "domain": "markets",
            "q_he": "(intitle:אריסטה OR intitle:ANET)",
            "q_en": "(intitle:\"Arista Networks\" OR intitle:Arista OR intitle:ANET)",
            "must_en": ["arista", "anet"],
            "must_he": ["אריסטה", "anet"],
        },
        {
            "key": "PLTR", "title": "פלנטיר (PLTR)", "domain": "markets",
            "q_he": "(intitle:פלנטיר OR intitle:PLTR)",
            "q_en": "(intitle:Palantir OR intitle:PLTR)",
            "must_en": ["palantir", "pltr"],
            "must_he": ["פלנטיר", "pltr"],
        },
    ],
    "football": [
        {
            "key": "maccabi_fc", "title": "מכבי תל אביב (כדורגל)", "domain": "sports",
            "q_he": "(\"מכבי תל אביב\" OR \"מכבי ת\"א\") (כדורגל OR ליגת העל OR לאזטיץ OR בלומפילד OR זהבי OR פרץ)",
            "q_en": None,
            "must_he": ["מכבי ת"],
        },
        {
            "key": "barca", "title": "ברצלונה", "domain": "sports",
            "q_he": "(intitle:ברצלונה)",
            "q_en": "(intitle:Barcelona OR intitle:Barca)",
            "must_en": ["barcelona", "barca", "barça"],
            "must_he": ["ברצלונה"],
        },
        {
            "key": "bayern", "title": "באיירן מינכן", "domain": "sports",
            "q_he": "(intitle:באיירן)",
            "q_en": "(intitle:\"Bayern Munich\" OR intitle:Bayern)",
            "must_en": ["bayern"],
            "must_he": ["באיירן"],
        },
        {
            "key": "manutd", "title": "מנצ'סטר יונייטד", "domain": "sports",
            "q_he": "(intitle:\"מנצ'סטר יונייטד\" OR intitle:יונייטד)",
            "q_en": "(intitle:\"Manchester United\" OR intitle:\"Man Utd\" OR intitle:\"Man United\")",
            "must_en": ["manchester united", "man utd", "man united"],
            "must_he": ["מנצ'סטר יונייטד", "יונייטד"],
        },
        {
            "key": "juve", "title": "יובנטוס", "domain": "sports",
            "q_he": "(intitle:יובנטוס)",
            "q_en": "(intitle:Juventus OR intitle:Juve)",
            "must_en": ["juventus", "juve"],
            "must_he": ["יובנטוס"],
        },
        {
            "key": "israel_nt", "title": "נבחרת ישראל", "domain": "sports",
            "q_he": "(\"נבחרת ישראל\" כדורגל)",
            "q_en": None,
            "must_he": ["נבחרת ישראל", "הנבחרת"],
        },
        {
            "key": "france_nt", "title": "נבחרת צרפת", "domain": "sports",
            "q_he": "(\"נבחרת צרפת\" כדורגל)",
            "q_en": "(intitle:France (football OR \"Nations League\" OR \"World Cup\" OR Deschamps OR Zidane OR Mbappe))",
            "must_en": ["france", "les bleus"],
            "must_he": ["נבחרת צרפת", "צרפת"],
        },
    ],
    "basketball": [
        {
            "key": "maccabi_bc", "title": "מכבי תל אביב (כדורסל)", "domain": "sports",
            "q_he": "(\"מכבי תל אביב\" OR \"מכבי ת\"א\") (יורוליג OR כדורסל OR קטש OR סורקין)",
            "q_en": None,
            "must_he": ["מכבי ת", "יורוליג"],
        },
        {
            "key": "lakers", "title": "לוס אנג'לס לייקרס", "domain": "sports",
            "q_he": "(intitle:לייקרס)",
            "q_en": "(intitle:Lakers)",
            "must_en": ["lakers"],
            "must_he": ["לייקרס"],
        },
        {
            "key": "blazers", "title": "פורטלנד טרייל בלייזרס (דני אבדיה)", "domain": "sports",
            "q_he": "(intitle:אבדיה OR intitle:פורטלנד)",
            "q_en": "(intitle:\"Trail Blazers\" OR intitle:Blazers OR intitle:Avdija)",
            "must_en": ["blazers", "portland", "avdija"],
            "must_he": ["אבדיה", "פורטלנד"],
        },
    ],
    "music": [
        {
            "key": "adele", "title": "אדל (Adele)", "domain": "music",
            "q_he": "(intitle:אדל (שיר OR אלבום OR הופעה OR סיבוב OR מוזיקה))",
            "q_en": "(intitle:Adele (album OR tour OR song OR concert OR music OR Vegas OR residency))",
            "must_en": ["adele"],
            "must_he": ["אדל"],
        },
        {
            "key": "lana", "title": "לנה דל ריי (Lana Del Rey)", "domain": "music",
            "q_he": "(intitle:\"לנה דל ריי\")",
            "q_en": "(intitle:\"Lana Del Rey\")",
            "must_en": ["lana del rey"],
            "must_he": ["לנה דל ריי"],
        },
        {
            "key": "billie", "title": "בילי אייליש (Billie Eilish)", "domain": "music",
            "q_he": "(intitle:\"בילי אייליש\")",
            "q_en": "(intitle:\"Billie Eilish\")",
            "must_en": ["billie eilish"],
            "must_he": ["בילי אייליש"],
        },
    ],
}


def _is_trusted_source(source_name: str, domain: str, lang: str) -> bool:
    s_low = (source_name or "").strip().lower()
    if not s_low:
        return False
    allowed = TRUSTED_OUTLETS.get(domain, {}).get(lang, [])
    return any(ok_name in s_low for ok_name in allowed)


def _title_is_relevant(title: str, must_words: List[str]) -> bool:
    if not must_words:
        return True
    t_low = (title or "").lower()
    return any(w.lower() in t_low for w in must_words)


def _pull_trusted_rss(
    query_str: str,
    domain: str,
    lang: str,
    must_words: List[str],
    limit: int,
) -> List[Dict[str, Any]]:
    locale = "hl=he&gl=IL&ceid=IL:he" if lang == "he" else "hl=en-US&gl=US&ceid=US:en"
    site_clause = SITE_FILTERS.get(f"{domain}_{lang}", "")

    query_variants = [f"{query_str} {site_clause}".strip()] if site_clause else []
    query_variants.append(query_str)

    collected: List[Dict[str, Any]] = []
    seen_titles = set()

    for q_base in query_variants:
        for window in ("4d", "21d"):
            q = urllib.parse.quote(f"{q_base} when:{window}")
            url = f"https://news.google.com/rss/search?q={q}&{locale}"
            try:
                resp = requests.get(url, headers=BROWSER_HEADERS, timeout=12)
                if resp.status_code != 200:
                    time.sleep(0.3)
                    continue
                parsed = feedparser.parse(resp.content)
                for e in parsed.entries:
                    title = (e.get("title") or "").strip()
                    source_name = ""
                    if isinstance(e.get("source"), dict):
                        source_name = e["source"].get("title", "")
                    if " - " in title:
                        parts = title.rsplit(" - ", 1)
                        if not source_name:
                            source_name = parts[1].strip()
                        title = parts[0].strip()

                    if not _is_trusted_source(source_name, domain, lang):
                        continue
                    if not _title_is_relevant(title, must_words):
                        continue

                    norm_t = re.sub(r"\W+", "", title.lower())[:55]
                    if not norm_t or norm_t in seen_titles:
                        continue
                    seen_titles.add(norm_t)

                    ts = 0.0
                    iso = None
                    if getattr(e, "published_parsed", None):
                        dt = datetime(*e.published_parsed[:6], tzinfo=timezone.utc)
                        ts = dt.timestamp()
                        iso = dt.isoformat()

                    collected.append(
                        {
                            "title": title,
                            "link": e.get("link") or "",
                            "source": source_name,
                            "published_iso": iso,
                            "ts": ts,
                            "lang": lang,
                            "translated": False,
                        }
                    )
                collected.sort(key=lambda x: x["ts"], reverse=True)
                if len(collected) >= limit:
                    return collected[:limit]
            except Exception:
                continue

    return collected[:limit]


def _fetch_hybrid_topic(topic: Dict[str, Any]) -> Dict[str, Any]:
    domain = topic["domain"]
    he_items: List[Dict[str, Any]] = []
    en_items: List[Dict[str, Any]] = []

    if topic.get("q_he") and not topic.get("q_en"):
        he_items = _pull_trusted_rss(topic["q_he"], domain, "he", topic.get("must_he", []), limit=5)
    else:
        if topic.get("q_he"):
            he_items = _pull_trusted_rss(topic["q_he"], domain, "he", topic.get("must_he", []), limit=3)
        if topic.get("q_en"):
            need_en = max(2, 5 - len(he_items))
            en_items = _pull_trusted_rss(topic["q_en"], domain, "en", topic.get("must_en", []), limit=need_en)

    combined = he_items + en_items
    combined.sort(key=lambda x: x["ts"], reverse=True)
    combined = combined[:5]

    return {
        "key": topic["key"],
        "title": topic["title"],
        "ok": len(combined) > 0,
        "he_count": len(he_items),
        "en_count": len(en_items),
        "items": combined,
    }


def fetch_all_news() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for group, topics in NEWS_TOPICS.items():
        results_map: Dict[str, Dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = {pool.submit(_fetch_hybrid_topic, t): t["key"] for t in topics}
            for fut in as_completed(futs):
                res = fut.result()
                results_map[res["key"]] = res
        ordered = [results_map[t["key"]] for t in topics if t["key"] in results_map]
        out[group] = {"ok": any(t["ok"] for t in ordered), "topics": ordered}
        time.sleep(0.25)
    return out


# ---------------------------------------------------------------------------
# 5. Official YouTube RSS Feeds (Highlights — Non-Shorts UULF playlists)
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
            "key": src["key"], "sport": src["sport"], "name": src["name"],
            "ok": False, "error": f"לא ניתן לפענח מזהה ערוץ עבור {src.get('handle')}",
            "videos": [], "channel_url": f"https://www.youtube.com/{src.get('handle', '')}",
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
                "video_id": vid, "title": title,
                "link": link or (f"https://www.youtube.com/watch?v={vid}" if vid else ""),
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else "",
                "published_iso": iso, "ts": ts, "priority": score,
            }
        )

    highlight_vids = [v for v in all_videos if v["priority"] > 0]
    chosen = highlight_vids[:4] if len(highlight_vids) >= 2 else all_videos[:4]
    return {
        "key": src["key"], "sport": src["sport"], "name": src["name"],
        "ok": len(chosen) > 0, "error": last_err if not chosen else None,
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
    return {"ok": any(c["ok"] for c in ordered), "channels": ordered, "fetched_at": datetime.now(timezone.utc).isoformat()}


def main() -> None:
    parser = argparse.ArgumentParser(description="Build daily dashboard JSON (v3: Trusted Sources + Clean Hebrew + Live IPL)")
    parser.add_argument("--out", default="_site/data.json", help="Output JSON path")
    args = parser.parse_args()

    print("1/6 Fetching CNN Fear & Greed...")
    fear_greed = fetch_cnn_fear_greed()
    print(f" -> CNN ok={fear_greed.get('ok')} score={fear_greed.get('score')}")

    print("2/6 Fetching Markets & Macro...")
    markets = fetch_markets()
    print(f" -> Markets ok={sum(1 for a in markets['assets'] if a['ok'])}/{len(markets['assets'])}")

    print("3/6 Fetching Sports Standings & Deni Avdija Stats...")
    standings = fetch_sports_standings()
    print(f" -> Standings fetched: {standings}")

    print("4/6 Fetching Trusted News (Hebrew + Global)...")
    news = fetch_all_news()
    for g, obj in news.items():
        print(f" -> News[{g}] ok={sum(1 for t in obj['topics'] if t['ok'])}/{len(obj['topics'])}")

    print("5/6 Translating English Headlines to Natural Hebrew...")
    tr_stats = batch_translate_news(news)
    print(f" -> Translation stats: {tr_stats}")

    print("6/6 Fetching YouTube Official Highlights...")
    highlights = fetch_highlights()
    print(f" -> YouTube ok={sum(1 for c in highlights['channels'] if c['ok'])}/{len(highlights['channels'])}")

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "translation": tr_stats,
        "fear_greed": fear_greed,
        "markets": markets,
        "standings": standings,
        "news": news,
        "highlights": highlights,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {out_path} ({out_path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
