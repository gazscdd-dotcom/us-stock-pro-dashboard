"""
US Stock Live Analysis Dashboard — Master Backend (FastAPI)
Primary live data sources (all official / public, zero API key required):
  1. CNBC Quote API (real-time price, 52W High/Low, P/E, Forward P/E, EPS, Forward EPS,
     P/S, Forward P/S, Revenue TTM, Forward Sales, EBITDA, Margins, ROE, D/E, Cash, Beta, Dividend)
  2. CNBC Harmony Chart API (2Y adjusted daily OHLCV bars) with Yahoo Finance q2 Chart fallback
  3. Official SEC EDGAR API (company_tickers.json, submissions 10-K/10-Q/8-K/S-1/424B4, XBRL companyfacts)
  4. Yahoo Finance Public Search API (ticker/company autocomplete & latest live news)

Computes mathematically on real OHLCV history:
  - SMA(20/50/200), EMA(12/26), MACD(12,26,9), RSI(14), Bollinger Bands(20,2), ATR(14)
  - Support (S1-S3) & Resistance (R1-R3) from real swing pivot clusters + Classic Pivot
  - Fibonacci Retracement (0%-100%) & Extension (127.2%, 161.8%, 261.8%)
  - Algorithmic ZigZag Elliott Wave structure with rule validation & invalidation levels
  - Data-driven Bull / Bear thesis grounded in real valuation, growth, margins, FCF & trend
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"

SEC_HEADERS = {"User-Agent": "USStockAnalysisDashboard research@antigravity.local"}
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json",
}

# In-memory caches
_SEC_TICKERS_CACHE: Dict[str, Any] = {"ts": 0, "by_ticker": {}, "list": []}
_STOCK_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL_SEC = 180  # 3 min cache per ticker for snappy iPhone/iPad switching

app = FastAPI(title="US Stock Live Analysis Dashboard", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------- Parsing Helpers ----------------

def _http_get_json(url: str, headers: Dict[str, str], timeout: int = 12) -> Any:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_num(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip().replace(",", "").replace("$", "").replace("%", "")
    if not s or s.upper() in ("N/A", "NA", "NONE", "--", "-", "UNCH"):
        return None
    mult = 1.0
    if s[-1:] in ("T", "B", "M", "K"):
        suf = s[-1]
        s = s[:-1]
        mult = {"T": 1e12, "B": 1e9, "M": 1e6, "K": 1e3}[suf]
    try:
        return float(s) * mult
    except ValueError:
        return None


def _parse_billions(val: Any) -> Optional[float]:
    n = _parse_num(val)
    if n is None:
        return None
    return round(n / 1e9, 3)


def _fmt_money_str_to_b(val: Any) -> Optional[float]:
    """CNBC fields like mktcapView='3.404T', revenuettm='361.8B', cashmrq='53.5B' -> billions float."""
    n = _parse_num(val)
    if n is None:
        return None
    # If raw string had no suffix and looks like raw dollars (>1e6), divide by 1e9
    s = str(val).strip()
    if s and s[-1:] not in ("T", "B", "M", "K") and abs(n) < 1e6:
        # Already in millions? Check CNBC convention: usually has suffix
        return round(n, 3)
    return round(n / 1e9, 3)


# ---------------- SEC EDGAR Map & Filings ----------------

def get_sec_ticker_map() -> Dict[str, Dict[str, Any]]:
    now = time.time()
    if _SEC_TICKERS_CACHE["by_ticker"] and now - _SEC_TICKERS_CACHE["ts"] < 86400:
        return _SEC_TICKERS_CACHE["by_ticker"]
    try:
        data = _http_get_json("https://www.sec.gov/files/company_tickers.json", SEC_HEADERS, timeout=15)
        by_ticker: Dict[str, Dict[str, Any]] = {}
        items = []
        for entry in data.values():
            tk = str(entry.get("ticker", "")).upper().strip()
            cik = str(entry.get("cik_str", "")).zfill(10)
            title = str(entry.get("title", "")).strip()
            if tk:
                rec = {"ticker": tk, "cik": cik, "title": title}
                by_ticker[tk] = rec
                items.append(rec)
        _SEC_TICKERS_CACHE["ts"] = now
        _SEC_TICKERS_CACHE["by_ticker"] = by_ticker
        _SEC_TICKERS_CACHE["list"] = items
    except Exception:
        pass
    return _SEC_TICKERS_CACHE["by_ticker"]


# ---------------- Live Market Providers ----------------

def fetch_cnbc_quotes(symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    if not symbols:
        return {}
    joined = "|".join(s.upper().strip() for s in symbols)
    url = (
        f"https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
        f"?symbols={urllib.parse.quote(joined)}&requestMethod=itv&output=json"
    )
    data = _http_get_json(url, BROWSER_HEADERS, timeout=10)
    raw = data.get("FormattedQuoteResult", {}).get("FormattedQuote", [])
    if isinstance(raw, dict):
        raw = [raw]
    out: Dict[str, Dict[str, Any]] = {}
    for q in raw:
        sym = str(q.get("symbol", "")).upper().strip()
        if sym and q.get("last"):
            out[sym] = q
    return out


def fetch_cnbc_bars(symbol: str) -> List[Dict[str, Any]]:
    end_dt = datetime.now(timezone.utc).strftime("%Y%m%d235959")
    url = (
        f"https://ts-api.cnbc.com/harmony/app/bars/{urllib.parse.quote(symbol)}"
        f"/1D/20241201000000/{end_dt}/adjusted/EST5EDT.json"
    )
    data = _http_get_json(url, BROWSER_HEADERS, timeout=12)
    bars = data.get("barData", {}).get("priceBars", []) or []
    candles: List[Dict[str, Any]] = []
    for b in bars:
        tt = str(b.get("tradeTime", ""))
        if len(tt) < 8:
            continue
        date_str = f"{tt[:4]}-{tt[4:6]}-{tt[6:8]}"
        o, h, l, c = _parse_num(b.get("open")), _parse_num(b.get("high")), _parse_num(b.get("low")), _parse_num(b.get("close"))
        v = int(_parse_num(b.get("volume")) or 0)
        if None in (o, h, l, c) or c <= 0:
            continue
        # Skip zero-volume synthetic pre-IPO anchor bars (e.g., ANT 2025-12-31)
        if v == 0 and o == h == l == c:
            continue
        candles.append({
            "t": date_str,
            "o": round(o, 2),
            "h": round(h, 2),
            "l": round(l, 2),
            "c": round(c, 2),
            "v": v,
        })
    return candles


def fetch_yahoo_bars_fallback(symbol: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=2y&interval=1d&includePrePost=false"
    data = _http_get_json(url, BROWSER_HEADERS, timeout=12)
    res = (data.get("chart", {}).get("result") or [None])[0]
    if not res:
        raise ValueError(f"ไม่พบข้อมูลกราฟสำหรับ {symbol}")
    meta = res.get("meta", {})
    ts = res.get("timestamp") or []
    q = (res.get("indicators", {}).get("quote") or [{}])[0]
    opens, highs, lows, closes, vols = q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or [], q.get("volume") or []
    candles = []
    for i in range(len(ts)):
        if i >= len(closes) or closes[i] is None or opens[i] is None or highs[i] is None or lows[i] is None:
            continue
        candles.append({
            "t": datetime.fromtimestamp(ts[i], tz=timezone.utc).strftime("%Y-%m-%d"),
            "o": round(float(opens[i]), 2),
            "h": round(float(highs[i]), 2),
            "l": round(float(lows[i]), 2),
            "c": round(float(closes[i]), 2),
            "v": int(vols[i] or 0) if i < len(vols) else 0,
        })
    return meta, candles


def fetch_yahoo_news(symbol: str) -> List[Dict[str, Any]]:
    # Primary: Google News RSS (fast, reliable, zero rate-limit issues)
    try:
        import xml.etree.ElementTree as ET
        q = urllib.parse.quote(f"{symbol} stock")
        url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
        req = urllib.request.Request(url, headers=BROWSER_HEADERS)
        with urllib.request.urlopen(req, timeout=7) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
        out = []
        for item in root.findall(".//item")[:6]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            src_el = item.find("source")
            publisher = (src_el.text or "").strip() if src_el is not None else "Google News"
            if title and " - " in title:
                title = title.rsplit(" - ", 1)[0].strip()
            date_short = ""
            if pub:
                try:
                    from email.utils import parsedate_to_datetime
                    date_short = parsedate_to_datetime(pub).strftime("%d/%m/%Y")
                except Exception:
                    date_short = pub[:16]
            out.append({"title": title, "publisher": publisher, "link": link, "date": date_short})
        if out:
            return out
    except Exception:
        pass
    # Secondary fallback: Yahoo Search
    try:
        url = f"https://query1.finance.yahoo.com/v1/finance/search?q={urllib.parse.quote(symbol)}&quotesCount=2&newsCount=6"
        data = _http_get_json(url, BROWSER_HEADERS, timeout=6)
        out = []
        for n in data.get("news", [])[:6]:
            pub_ts = n.get("providerPublishTime")
            pub_str = datetime.fromtimestamp(pub_ts, tz=timezone.utc).strftime("%d/%m/%Y") if pub_ts else ""
            out.append({
                "title": n.get("title", ""),
                "publisher": n.get("publisher", ""),
                "link": n.get("link", ""),
                "date": pub_str,
            })
        return out
    except Exception:
        return []


# ---------------- Technical Indicators ----------------

def sma(values: List[float], period: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= period:
            s -= values[i - period]
        if i >= period - 1:
            out[i] = round(s / period, 4)
    return out


def ema(values: List[float], period: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < period:
        return out
    k = 2.0 / (period + 1)
    prev = sum(values[:period]) / period
    out[period - 1] = round(prev, 4)
    for i in range(period, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = round(prev, 4)
    return out


def calc_rsi(closes: List[float], period: int = 14) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains, losses = [], []
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains.append(max(0.0, d))
        losses.append(max(0.0, -d))
    ag, al = sum(gains) / period, sum(losses) / period
    out[period] = 100.0 if al == 0 else round(100.0 - 100.0 / (1.0 + ag / al), 2)
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (period - 1) + max(0.0, d)) / period
        al = (al * (period - 1) + max(0.0, -d)) / period
        out[i] = 100.0 if al == 0 else round(100.0 - 100.0 / (1.0 + ag / al), 2)
    return out


def calc_macd(closes: List[float]) -> Dict[str, List[Optional[float]]]:
    e12, e26 = ema(closes, 12), ema(closes, 26)
    ml: List[Optional[float]] = [None] * len(closes)
    vv, vi = [], []
    for i in range(len(closes)):
        if e12[i] is not None and e26[i] is not None:
            m = e12[i] - e26[i]
            ml[i] = round(m, 3)
            vv.append(m)
            vi.append(i)
    sl: List[Optional[float]] = [None] * len(closes)
    hl: List[Optional[float]] = [None] * len(closes)
    if len(vv) >= 9:
        sr = ema(vv, 9)
        for j, idx in enumerate(vi):
            if sr[j] is not None:
                sl[idx] = round(sr[j], 3)
                hl[idx] = round(ml[idx] - sr[j], 3)
    return {"macd": ml, "signal": sl, "hist": hl}


def calc_bollinger(closes: List[float], period: int = 20, mult: float = 2.0) -> Dict[str, List[Optional[float]]]:
    mid = sma(closes, period)
    up: List[Optional[float]] = [None] * len(closes)
    lo: List[Optional[float]] = [None] * len(closes)
    for i in range(period - 1, len(closes)):
        w = closes[i - period + 1: i + 1]
        m = mid[i]
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / period)
        up[i] = round(m + mult * sd, 2)
        lo[i] = round(m - mult * sd, 2)
    return {"upper": up, "middle": mid, "lower": lo}


def calc_atr(candles: List[Dict[str, Any]], period: int = 14) -> Optional[float]:
    if len(candles) <= period:
        return None
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < period:
        return None
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return round(atr, 2)


def compute_fibonacci(high: float, low: float) -> List[Dict[str, Any]]:
    d = max(high - low, 0.01)
    return [
        {"ratio": "161.8%", "label": "Ext 161.8%", "price": round(high + 0.618 * d, 2), "kind": "ext"},
        {"ratio": "127.2%", "label": "Ext 127.2%", "price": round(high + 0.272 * d, 2), "kind": "ext"},
        {"ratio": "0.0%", "label": "0.0% (High)", "price": round(high, 2), "kind": "ret"},
        {"ratio": "23.6%", "label": "23.6%", "price": round(high - 0.236 * d, 2), "kind": "ret"},
        {"ratio": "38.2%", "label": "38.2%", "price": round(high - 0.382 * d, 2), "kind": "ret"},
        {"ratio": "50.0%", "label": "50.0%", "price": round(high - 0.500 * d, 2), "kind": "ret"},
        {"ratio": "61.8%", "label": "61.8% (Golden)", "price": round(high - 0.618 * d, 2), "kind": "ret"},
        {"ratio": "78.6%", "label": "78.6%", "price": round(high - 0.786 * d, 2), "kind": "ret"},
        {"ratio": "100.0%", "label": "100.0% (Low)", "price": round(low, 2), "kind": "ret"},
    ]


def detect_sr_and_pivots(
    candles: List[Dict[str, Any]],
    price: float,
    hi52: float,
    lo52: float,
    sma50_v: Optional[float],
    sma200_v: Optional[float],
) -> Dict[str, Any]:
    window = candles[-252:] if len(candles) >= 252 else candles
    highs = [c["h"] for c in window]
    lows = [c["l"] for c in window]

    lb = 5 if len(window) >= 40 else max(2, len(window) // 10)
    ph, pl = [], []
    for i in range(lb, len(window) - lb):
        if window[i]["h"] == max(highs[i - lb: i + lb + 1]):
            ph.append(window[i]["h"])
        if window[i]["l"] == min(lows[i - lb: i + lb + 1]):
            pl.append(window[i]["l"])

    def cluster(levels: List[float], tol: float = 0.024) -> List[Tuple[float, int]]:
        if not levels:
            return []
        ls = sorted(levels)
        groups: List[List[float]] = [[ls[0]]]
        for lv in ls[1:]:
            ref = sum(groups[-1]) / len(groups[-1])
            if abs(lv - ref) / max(ref, 1e-6) <= tol:
                groups[-1].append(lv)
            else:
                groups.append([lv])
        return [(round(sum(g) / len(g), 2), len(g)) for g in groups]

    fibs = compute_fibonacci(hi52, lo52)
    sup_cands = [x for x in cluster(pl + [lo52]) if x[0] < price * 0.992]
    res_cands = [x for x in cluster(ph + [hi52]) if x[0] > price * 1.008]
    sup_cands.sort(key=lambda x: -x[0])
    res_cands.sort(key=lambda x: x[0])

    def note_conf(lv: float, is_sup: bool) -> str:
        bits = []
        if sma50_v and abs(lv - sma50_v) / sma50_v < 0.028:
            bits.append(f"ใกล้ SMA50 (${sma50_v:.2f})")
        if sma200_v and abs(lv - sma200_v) / sma200_v < 0.028:
            bits.append(f"ใกล้ SMA200 (${sma200_v:.2f})")
        if is_sup and abs(lv - lo52) / max(lo52, 1) < 0.015:
            bits.append("ใกล้ 52W Low")
        if (not is_sup) and abs(lv - hi52) / max(hi52, 1) < 0.015:
            bits.append("ใกล้ 52W High")
        return " · ".join(bits)

    supports = []
    for i, (lv, cnt) in enumerate(sup_cands[:3]):
        ex = note_conf(lv, True)
        supports.append({
            "label": f"S{i + 1} (Swing Support)",
            "price": lv,
            "touches": cnt,
            "note": f"ฐานแนวรับจริง ({cnt} ครั้ง)" + (f" · {ex}" if ex else ""),
        })

    # Fill missing supports with Fibonacci levels below current price
    if len(supports) < 3:
        for f in fibs:
            if f["kind"] == "ret" and f["price"] < price * 0.99:
                if all(abs(f["price"] - s["price"]) / max(price, 1) > 0.02 for s in supports):
                    supports.append({
                        "label": f"S{len(supports) + 1} (Fib {f['ratio']})",
                        "price": f["price"],
                        "touches": 0,
                        "note": f"แนวรับ Fibonacci {f['ratio']} จากกรอบ 52W",
                    })
            if len(supports) >= 3:
                break

    resistances = []
    for i, (lv, cnt) in enumerate(res_cands[:3]):
        ex = note_conf(lv, False)
        resistances.append({
            "label": f"R{i + 1} (Swing Resistance)",
            "price": lv,
            "touches": cnt,
            "note": f"ยอดแนวต้านจริง ({cnt} ครั้ง)" + (f" · {ex}" if ex else ""),
        })

    # Fill missing resistances with Fib Extensions (e.g. stocks near ATH like ANT!)
    if len(resistances) < 3:
        for f in sorted(fibs, key=lambda x: x["price"]):
            if f["price"] > price * 1.01:
                if all(abs(f["price"] - r["price"]) / max(price, 1) > 0.02 for r in resistances):
                    resistances.append({
                        "label": f"R{len(resistances) + 1} (Fib {f['ratio']})",
                        "price": f["price"],
                        "touches": 0,
                        "note": "เป้าขยายตัวเหนือกรอบ 52W (Fibonacci Extension)" if f["kind"] == "ext" else f"แนวต้าน Fibonacci {f['ratio']}",
                    })
            if len(resistances) >= 3:
                break

    supports = sorted(supports, key=lambda x: -x["price"])[:3]
    resistances = sorted(resistances, key=lambda x: x["price"])[:3]
    for i, s in enumerate(supports):
        s["label"] = f"S{i + 1} " + s["label"].split(" ", 1)[1]
    for i, r in enumerate(resistances):
        r["label"] = f"R{i + 1} " + r["label"].split(" ", 1)[1]

    last = candles[-1]
    pivot = round((last["h"] + last["l"] + last["c"]) / 3, 2)
    return {
        "supports": supports,
        "resistances": resistances,
        "pivot": pivot,
        "classicR1": round(2 * pivot - last["l"], 2),
        "classicS1": round(2 * pivot - last["h"], 2),
    }


def zigzag_pivots(candles: List[Dict[str, Any]], threshold_pct: float = 0.085) -> List[Dict[str, Any]]:
    if len(candles) < 6:
        return []
    pivots: List[Dict[str, Any]] = []
    trend = 0
    lhi, lhv = 0, candles[0]["h"]
    lli, llv = 0, candles[0]["l"]

    for i in range(1, len(candles)):
        h, l = candles[i]["h"], candles[i]["l"]
        if trend == 0:
            if h > lhv:
                lhi, lhv = i, h
            if l < llv:
                lli, llv = i, l
            if (lhv - llv) / max(llv, 1e-6) >= threshold_pct:
                if lhi > lli:
                    pivots.append({"idx": lli, "date": candles[lli]["t"], "val": round(llv, 2), "dir": "L"})
                    trend = 1
                else:
                    pivots.append({"idx": lhi, "date": candles[lhi]["t"], "val": round(lhv, 2), "dir": "H"})
                    trend = -1
        elif trend == 1:
            if h >= lhv:
                lhi, lhv = i, h
            elif (lhv - l) / max(lhv, 1e-6) >= threshold_pct:
                pivots.append({"idx": lhi, "date": candles[lhi]["t"], "val": round(lhv, 2), "dir": "H"})
                trend = -1
                lli, llv = i, l
        else:
            if l <= llv:
                lli, llv = i, l
            elif (h - llv) / max(llv, 1e-6) >= threshold_pct:
                pivots.append({"idx": lli, "date": candles[lli]["t"], "val": round(llv, 2), "dir": "L"})
                trend = 1
                lhi, lhv = i, h

    if trend == 1:
        pivots.append({"idx": lhi, "date": candles[lhi]["t"], "val": round(lhv, 2), "dir": "H"})
    elif trend == -1:
        pivots.append({"idx": lli, "date": candles[lli]["t"], "val": round(llv, 2), "dir": "L"})

    last_i = len(candles) - 1
    if pivots and pivots[-1]["idx"] < last_i:
        pivots.append({
            "idx": last_i,
            "date": candles[last_i]["t"],
            "val": round(candles[last_i]["c"], 2),
            "dir": "L" if candles[last_i]["c"] < pivots[-1]["val"] else "H",
        })
    return pivots


def analyze_elliott_wave(candles: List[Dict[str, Any]], hi52: float, lo52: float) -> Dict[str, Any]:
    pivots = []
    # Adaptive ZigZag threshold so both mega-caps & recent IPOs (e.g., ANT) get clean wave counts
    thresholds = [0.11, 0.085, 0.065, 0.05, 0.038, 0.14, 0.18]
    for thr in thresholds:
        p = zigzag_pivots(candles, thr)
        if 5 <= len(p) <= 13:
            pivots = p
            break
    if not pivots:
        pivots = zigzag_pivots(candles, 0.06)

    cur_price = candles[-1]["c"]
    if len(pivots) < 4:
        return {
            "phase": "หุ้นเพิ่งเข้าตลาด / กรอบสั้น (Early Structure)",
            "badge": "Early Wave",
            "badgeType": "primary",
            "summary": f"ข้อมูลแท่งเทียนรายวันมี {len(candles)} วัน แกว่งระหว่าง ${lo52:.2f} – ${hi52:.2f} (กำลังสร้างคลื่น (1)–(2) แรก)",
            "invalidation": f"${lo52:.2f}",
            "nextTarget": f"${round(hi52 + (hi52 - lo52) * 0.272, 2):.2f}",
            "rulesCheck": [],
            "points": [{"idx": p["idx"], "date": p["date"], "val": p["val"], "label": str(i), "type": "impulse"} for i, p in enumerate(pivots)],
            "note": "ข้อมูลประวัติราคายังสั้น การนับคลื่น Elliott Wave จะแม่นยำขึ้นเมื่อมีแท่งเทียนมากขึ้น"
        }

    tail = pivots[-8:] if len(pivots) >= 8 else pivots
    prev_p = tail[-2]
    peak = max(tail, key=lambda x: x["val"])
    peak_pos = tail.index(peak)
    rules = []

    if peak_pos >= 5 and len(tail) - 1 - peak_pos >= 1:
        imp_labels = ["0", "1", "2", "3", "4", "5"]
        pts = []
        base_start = max(0, peak_pos - 5)
        imp_slice = tail[base_start: peak_pos + 1]
        for i, p in enumerate(imp_slice):
            lbl = imp_labels[min(i, 5)] if len(imp_slice) == 6 else str(i)
            pts.append({"idx": p["idx"], "date": p["date"], "val": p["val"], "label": lbl, "type": "impulse"})
        cor_labels = ["A", "B", "C", "C*"]
        for j, p in enumerate(tail[peak_pos + 1:]):
            pts.append({"idx": p["idx"], "date": p["date"], "val": p["val"], "label": cor_labels[min(j, 3)], "type": "corrective"})
        if len(imp_slice) == 6:
            rules.append({"ok": imp_slice[2]["val"] > imp_slice[0]["val"], "text": f"Wave (2) ไม่หลุด (0): ${imp_slice[2]['val']:.2f} vs ${imp_slice[0]['val']:.2f}"})
            rules.append({"ok": imp_slice[4]["val"] > imp_slice[1]["val"], "text": f"Wave (4) ไม่ทับหัว (1): ${imp_slice[4]['val']:.2f} vs ${imp_slice[1]['val']:.2f}"})

        dd = (cur_price / peak["val"] - 1) * 100
        inv_val = min(p["val"] for p in tail[peak_pos + 1:])
        tgt_val = round(inv_val + (peak["val"] - inv_val) * 0.618, 2)
        return {
            "phase": f"ปรับฐาน A–B–C หลังยอดคลื่น (5) ({dd:.1f}%)",
            "badge": "ABC Correction",
            "badgeType": "warning",
            "summary": f"พบโครงสร้างขาขึ้นถึงยอด ${peak['val']:.2f} ({peak['date']}) ก่อนปรับฐาน A–B–C ปัจจุบันเทรดที่ ${cur_price:.2f}",
            "invalidation": f"${inv_val:.2f} (หลุดฐานจะขยายคลื่น C ลงต่อ)",
            "nextTarget": f"${tgt_val:.2f} (Fib 61.8%) → ${peak['val']:.2f}",
            "rulesCheck": rules,
            "points": pts,
            "note": "วิเคราะห์อัตโนมัติด้วยอัลกอริทึม ZigZag บนแท่งเทียนจริง (ใช้ประกอบการวางแผน ไม่ใช่การันตีทิศทาง)"
        }

    if tail[0]["dir"] == "L" and len(tail) >= 5 and cur_price >= prev_p["val"] and (cur_price / hi52 - 1) > -0.18:
        labels = ["0", "1", "2", "3", "4", "5", "a", "b"]
        pts = [{"idx": p["idx"], "date": p["date"], "val": p["val"], "label": labels[i], "type": "impulse" if i <= 5 else "corrective"} for i, p in enumerate(tail)]
        if tail[2]["val"] > tail[0]["val"]:
            rules.append({"ok": True, "text": f"Wave (2) ไม่หลุด (0): ${tail[2]['val']:.2f} > ${tail[0]['val']:.2f}"})
        if len(tail) > 4:
            rules.append({"ok": tail[4]["val"] > tail[1]["val"], "text": f"Wave (4) ไม่ทับหัว (1): ${tail[4]['val']:.2f} vs ${tail[1]['val']:.2f}"})
        swing_lo = min(p["val"] for p in tail[-3:])
        ext_tgt = round(hi52 + (hi52 - lo52) * 0.272, 2)
        return {
            "phase": "โครงสร้างขาขึ้น (Bullish Impulse)",
            "badge": "Impulse Wave",
            "badgeType": "success",
            "summary": f"ราคายกฐานสูงขึ้นจาก ${tail[0]['val']:.2f} ({tail[0]['date']}) โดยมีแรงซื้อคุมโครงสร้าง ปัจจุบันต่อยอดคลื่นขาขึ้น",
            "invalidation": f"${swing_lo:.2f} (ฐานคลื่นย่อยล่าสุด)",
            "nextTarget": f"${hi52:.2f} → ${ext_tgt:.2f} (Fib Ext 127.2%)",
            "rulesCheck": rules,
            "points": pts,
            "note": "วิเคราะห์อัตโนมัติด้วยอัลกอริทึม ZigZag บนแท่งเทียนจริง"
        }

    labels = ["0", "A/1", "B/2", "C/3", "X/4", "5*", "a*", "b*"]
    pts = [{"idx": p["idx"], "date": p["date"], "val": p["val"], "label": labels[min(i, 7)], "type": "corrective" if (p["dir"] == "L" and i > 0) else "impulse"} for i, p in enumerate(tail)]
    is_up = cur_price >= prev_p["val"]
    inv_val = min(p["val"] for p in tail[-3:])
    tgt_val = max(p["val"] for p in tail[-3:])
    return {
        "phase": "ฟื้นตัวสลับพักฐาน (Consolidation)" if is_up else "ปรับฐานในโครงสร้าง W–X–Y / A–B–C",
        "badge": "Corrective / Watch",
        "badgeType": "primary" if is_up else "warning",
        "summary": f"ZigZag แสดงการแกว่งตัวในกรอบ ${lo52:.2f} – ${hi52:.2f} รอเลือกทางเบรกเหนือ ${tgt_val:.2f} หรือหลุด ${inv_val:.2f}",
        "invalidation": f"${inv_val:.2f} (แนวรับฐาน Swing ล่าสุด)",
        "nextTarget": f"${tgt_val:.2f} → ${hi52:.2f}",
        "rulesCheck": rules,
        "points": pts,
        "note": "วิเคราะห์อัตโนมัติด้วยอัลกอริทึม ZigZag บนแท่งเทียนจริง"
    }


# ---------------- SEC EDGAR XBRL & Filings ----------------

def _pick_xbrl(us_gaap: Dict[str, Any], tags: List[str], unit: str = "USD") -> List[Dict[str, Any]]:
    best_items: List[Dict[str, Any]] = []
    best_end = ""
    for tag in tags:
        node = us_gaap.get(tag)
        if not node:
            continue
        units = node.get("units", {})
        cands = []
        if unit in units and units[unit]:
            cands = units[unit]
        else:
            for uk, uvals in units.items():
                if unit == "USD/shares" and "usd/shares" in uk.lower():
                    cands = uvals
                    break
                if unit == "shares" and uk.lower() == "shares":
                    cands = uvals
                    break
        if not cands:
            continue
        max_end = max((it.get("end") or "" for it in cands), default="")
        if max_end > best_end:
            best_end = max_end
            best_items = cands
    return best_items


def _extract_quarterly(items: List[Dict[str, Any]], is_instant: bool = False, scale: float = 1e9) -> Dict[str, float]:
    if not items:
        return {}
    if is_instant:
        by_end: Dict[str, Tuple[str, float]] = {}
        for it in items:
            if it.get("form", "") not in ("10-Q", "10-K", "10-Q/A", "10-K/A", "S-1", "S-1/A"):
                continue
            end, filed, val = it.get("end"), it.get("filed", ""), it.get("val")
            if not end or val is None:
                continue
            if end not in by_end or filed >= by_end[end][0]:
                by_end[end] = (filed, float(val) / scale)
        return {k: round(v[1], 3) for k, v in sorted(by_end.items())}

    q_stand: Dict[str, Tuple[str, float]] = {}
    ytd_by_start: Dict[str, Dict[str, Tuple[str, int, float]]] = {}  # start -> end -> (filed, days, val)
    fy_items: Dict[str, Tuple[str, str, float]] = {}
    for it in items:
        form = it.get("form", "")
        if form not in ("10-Q", "10-K", "10-Q/A", "10-K/A", "S-1", "S-1/A"):
            continue
        start, end, filed, val = it.get("start"), it.get("end"), it.get("filed", ""), it.get("val")
        if not start or not end or val is None:
            continue
        try:
            days = (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")).days
        except Exception:
            continue
        v = float(val) / scale
        if 75 <= days <= 108:
            if end not in q_stand or filed >= q_stand[end][0]:
                q_stand[end] = (filed, v)
            ytd_by_start.setdefault(start, {})
            if end not in ytd_by_start[start] or filed >= ytd_by_start[start][end][0]:
                ytd_by_start[start][end] = (filed, days, v)
        elif 160 <= days <= 300:
            ytd_by_start.setdefault(start, {})
            if end not in ytd_by_start[start] or filed >= ytd_by_start[start][end][0]:
                ytd_by_start[start][end] = (filed, days, v)
        elif 345 <= days <= 385 and form in ("10-K", "10-K/A", "S-1", "S-1/A"):
            if end not in fy_items or filed >= fy_items[end][0]:
                fy_items[end] = (filed, start, v)
            ytd_by_start.setdefault(start, {})
            if end not in ytd_by_start[start] or filed >= ytd_by_start[start][end][0]:
                ytd_by_start[start][end] = (filed, days, v)

    result = {k: round(v[1], 3) for k, v in q_stand.items()}

    # Derive standalone quarters from cumulative YTD series sharing the same fiscal start
    for start, ends_map in ytd_by_start.items():
        ordered = sorted(ends_map.items(), key=lambda kv: kv[1][1])
        for i in range(1, len(ordered)):
            end_cur, (_, d_cur, v_cur) = ordered[i]
            if end_cur in result:
                continue
            # find predecessor ~90 days earlier
            for j in range(i - 1, -1, -1):
                end_prev, (_, d_prev, v_prev) = ordered[j]
                if 75 <= (d_cur - d_prev) <= 108:
                    result[end_cur] = round(v_cur - v_prev, 3)
                    break

    return dict(sorted(result.items()))


def _extract_fy(items: List[Dict[str, Any]], scale: float = 1e9) -> Dict[str, float]:
    fy: Dict[str, Tuple[str, float]] = {}
    for it in items:
        if it.get("form") not in ("10-K", "10-K/A", "S-1", "S-1/A"):
            continue
        start, end, filed, val = it.get("start"), it.get("end"), it.get("filed", ""), it.get("val")
        if not start or not end or val is None:
            continue
        try:
            days = (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")).days
        except Exception:
            continue
        if 345 <= days <= 385:
            if end not in fy or filed >= fy[end][0]:
                fy[end] = (filed, float(val) / scale)
    return {k: round(v[1], 3) for k, v in sorted(fy.items())}


def fetch_sec_fundamentals(ticker: str) -> Optional[Dict[str, Any]]:
    tmap = get_sec_ticker_map()
    info = tmap.get(ticker.upper())
    if not info:
        return None
    cik = info["cik"]
    cik_num = str(int(cik))

    sub_data, facts_data = {}, {}
    try:
        sub_data = _http_get_json(f"https://data.sec.gov/submissions/CIK{cik}.json", SEC_HEADERS, timeout=12)
    except Exception:
        pass
    try:
        facts_data = _http_get_json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json", SEC_HEADERS, timeout=14)
    except Exception:
        pass

    filings_out = []
    rec = sub_data.get("filings", {}).get("recent", {})
    forms = rec.get("form", [])
    dates = rec.get("filingDate", [])
    r_dates = rec.get("reportDate", [])
    acc_nums = rec.get("accessionNumber", [])
    prim_docs = rec.get("primaryDocument", [])
    descs = rec.get("primaryDocDescription", [])
    for i in range(min(len(forms), 150)):
        fm = forms[i]
        if fm in ("10-K", "10-Q", "8-K", "424B4", "S-1", "S-1/A"):
            acc = acc_nums[i].replace("-", "")
            doc = prim_docs[i]
            filings_out.append({
                "form": fm,
                "filingDate": dates[i],
                "reportDate": r_dates[i] if i < len(r_dates) else "",
                "description": (descs[i] if i < len(descs) else "") or fm,
                "url": f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc}/{doc}",
            })
            if len(filings_out) >= 12:
                break

    us_gaap = facts_data.get("facts", {}).get("us-gaap", {})
    dei = facts_data.get("facts", {}).get("dei", {})

    rev_tags = [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "TotalRevenuesAndOtherIncome",
        "RevenuesNetOfInterestExpense",
        "InterestAndDividendIncomeOperating",
    ]
    rev_q = _extract_quarterly(_pick_xbrl(us_gaap, rev_tags))
    cogs_q = _extract_quarterly(_pick_xbrl(us_gaap, ["CostOfGoodsAndServicesSold", "CostOfRevenue", "CostOfGoodsSold"]))
    gp_q = _extract_quarterly(_pick_xbrl(us_gaap, ["GrossProfit"]))
    rd_q = _extract_quarterly(_pick_xbrl(us_gaap, ["ResearchAndDevelopmentExpense", "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost"]))
    op_q = _extract_quarterly(_pick_xbrl(us_gaap, ["OperatingIncomeLoss"]))
    ni_q = _extract_quarterly(_pick_xbrl(us_gaap, ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"]))
    eps_q = _extract_quarterly(_pick_xbrl(us_gaap, ["EarningsPerShareDiluted", "EarningsPerShareBasic"], unit="USD/shares"), scale=1.0)
    ocf_q = _extract_quarterly(_pick_xbrl(us_gaap, ["NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"]))
    cx_q = _extract_quarterly(_pick_xbrl(us_gaap, [
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
        "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
    ]))

    cash_q = _extract_quarterly(_pick_xbrl(us_gaap, ["CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsAndShortTermInvestments"]), is_instant=True)
    st_q = _extract_quarterly(_pick_xbrl(us_gaap, ["ShortTermInvestments", "MarketableSecuritiesCurrent"]), is_instant=True)
    dlt_q = _extract_quarterly(_pick_xbrl(us_gaap, ["LongTermDebtNoncurrent", "LongTermDebt"]), is_instant=True)
    dst_q = _extract_quarterly(_pick_xbrl(us_gaap, ["LongTermDebtCurrent", "ShortTermBorrowings", "CommercialPaper", "DebtCurrent"]), is_instant=True)
    eq_q = _extract_quarterly(_pick_xbrl(us_gaap, ["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"]), is_instant=True)
    sh_q = _extract_quarterly(_pick_xbrl(dei, ["EntityCommonStockSharesOutstanding"], unit="shares"), is_instant=True, scale=1e9)
    rev_fy = _extract_fy(_pick_xbrl(us_gaap, rev_tags))

    all_qd = sorted(set(rev_q.keys()) | set(ni_q.keys()))
    last_8 = all_qd[-8:]
    quarters_out = []
    for qd in last_8:
        rv, cg, oi, ni, ep, rd, ocf, cx = rev_q.get(qd), cogs_q.get(qd), op_q.get(qd), ni_q.get(qd), eps_q.get(qd), rd_q.get(qd), ocf_q.get(qd), cx_q.get(qd)
        gp = gp_q.get(qd) if qd in gp_q else (round(rv - cg, 3) if (rv is not None and cg is not None) else None)
        fcf = round(ocf - cx, 3) if (ocf is not None and cx is not None) else None
        quarters_out.append({
            "date": qd, "rev": rv, "cogs": cg, "gp": gp, "rd": rd, "opInc": oi, "ni": ni, "eps": ep,
            "ocf": ocf, "capex": cx, "fcf": fcf,
            "gm": round((gp / rv) * 100, 2) if (gp is not None and rv) else None,
            "om": round((oi / rv) * 100, 2) if (oi is not None and rv) else None,
            "nm": round((ni / rv) * 100, 2) if (ni is not None and rv) else None,
        })

    def sum_ttm(k: str) -> Optional[float]:
        vs = [q[k] for q in quarters_out[-4:] if q[k] is not None]
        return round(sum(vs), 3) if len(vs) == 4 else None

    ttm_rev, ttm_gp, ttm_op, ttm_ni, ttm_eps, ttm_ocf, ttm_cx = sum_ttm("rev"), sum_ttm("gp"), sum_ttm("opInc"), sum_ttm("ni"), sum_ttm("eps"), sum_ttm("ocf"), sum_ttm("capex")
    ttm_fcf = round(ttm_ocf - ttm_cx, 3) if (ttm_ocf is not None and ttm_cx is not None) else None

    rev_yoy, ni_yoy, eps_yoy = None, None, None
    if len(quarters_out) >= 5:
        c, py = quarters_out[-1], quarters_out[-5]
        if c["rev"] and py["rev"] and py["rev"] > 0:
            rev_yoy = round((c["rev"] / py["rev"] - 1) * 100, 2)
        if c["ni"] is not None and py["ni"] and py["ni"] > 0:
            ni_yoy = round((c["ni"] / py["ni"] - 1) * 100, 2)
        if c["eps"] is not None and py["eps"] and py["eps"] > 0:
            eps_yoy = round((c["eps"] / py["eps"] - 1) * 100, 2)

    def last_kv(d: Dict[str, float]) -> Tuple[Optional[str], Optional[float]]:
        if not d:
            return None, None
        k = sorted(d.keys())[-1]
        return k, d[k]

    bs_date, cash_v = last_kv(cash_q)
    _, st_v = last_kv(st_q)
    tot_cash = round((cash_v or 0) + (st_v or 0), 3) if (cash_v is not None or st_v is not None) else None
    _, dlt_v = last_kv(dlt_q)
    _, dst_v = last_kv(dst_q)
    tot_debt = round((dlt_v or 0) + (dst_v or 0), 3) if (dlt_v is not None or dst_v is not None) else None
    _, eq_v = last_kv(eq_q)
    _, sh_v = last_kv(sh_q)

    return {
        "cik": cik,
        "entityName": sub_data.get("name") or info["title"],
        "sic": sub_data.get("sicDescription") or "—",
        "exchanges": sub_data.get("exchanges") or [],
        "website": sub_data.get("website") or "",
        "quarters": quarters_out,
        "annualRevenue": [{"year": k[:4], "date": k, "rev": v} for k, v in list(rev_fy.items())[-5:]],
        "ttm": {
            "rev": ttm_rev, "gp": ttm_gp, "opInc": ttm_op, "ni": ttm_ni,
            "eps": ttm_eps, "ocf": ttm_ocf, "capex": ttm_cx, "fcf": ttm_fcf,
            "gm": round((ttm_gp / ttm_rev) * 100, 2) if (ttm_gp is not None and ttm_rev) else None,
            "om": round((ttm_op / ttm_rev) * 100, 2) if (ttm_op is not None and ttm_rev) else None,
            "nm": round((ttm_ni / ttm_rev) * 100, 2) if (ttm_ni is not None and ttm_rev) else None,
            "fcfMargin": round((ttm_fcf / ttm_rev) * 100, 2) if (ttm_fcf is not None and ttm_rev) else None,
        },
        "yoy": {"rev": rev_yoy, "ni": ni_yoy, "eps": eps_yoy},
        "balance": {
            "asOf": bs_date, "cash": cash_v, "stInvestments": st_v, "totalCash": tot_cash,
            "debtLT": dlt_v, "debtST": dst_v, "totalDebt": tot_debt,
            "netCash": round((tot_cash or 0) - (tot_debt or 0), 3) if (tot_cash is not None and tot_debt is not None) else None,
            "equity": eq_v, "sharesB": round(sh_v, 3) if sh_v else None,
        },
        "filings": filings_out,
    }


def build_bull_bear(
    price: float, from_hi: float,
    sma50_v: Optional[float], sma200_v: Optional[float], rsi_v: Optional[float],
    val: Dict[str, Any], sec: Optional[Dict[str, Any]]
) -> Dict[str, List[str]]:
    bull, bear = [], []

    pe, fpe = val.get("pe"), val.get("forwardPe")
    gm, nm, roe, de = val.get("grossMargin"), val.get("netMargin"), val.get("roe"), val.get("debtToEquity")
    rev_ttm, f_sales = val.get("revenueTtmB"), val.get("forwardSalesB")
    eps_ttm, f_eps = val.get("epsTtm"), val.get("forwardEps")

    # Forward growth signals from CNBC estimates
    if rev_ttm and f_sales and rev_ttm > 0:
        fg = (f_sales / rev_ttm - 1) * 100
        if fg >= 12:
            bull.append(f"ตลาดคาดรายได้ปีถัดไป (Forward Sales) โตต่อ {fg:+.1f}% (${rev_ttm:.2f}B → ${f_sales:.2f}B)")
        elif fg < 0:
            bear.append(f"ตลาดคาดรายได้ปีถัดไปชะลอ/หดตัว {fg:.1f}% (${rev_ttm:.2f}B → ${f_sales:.2f}B)")

    if pe is not None:
        if 0 < pe <= 18:
            bull.append(f"Valuation น่าสนใจมาก: Trailing P/E อยู่ที่ {pe:.1f}x" + (f" (Forward P/E {fpe:.1f}x)" if fpe else ""))
        elif pe > 42:
            bear.append(f"Valuation ตึงตัวสูง: Trailing P/E {pe:.1f}x" + (f" (Forward P/E {fpe:.1f}x)" if fpe else ""))
        elif pe < 0:
            bear.append(f"บริษัทมีผลขาดทุนสุทธิในรอบ 12 เดือน (P/E {pe:.1f}x, EPS ${eps_ttm:.2f})")

    if fpe and pe and 0 < fpe < pe * 0.8:
        bull.append(f"กำไรเร่งตัวชัดเจน: Forward P/E ลดลงเหลือ {fpe:.1f}x จาก Trailing P/E {pe:.1f}x")

    if gm is not None:
        if gm >= 55:
            bull.append(f"Gross Margin (TTM) แข็งแกร่งระดับสูง {gm:.1f}% สะท้อนอำนาจกำหนดราคา (Pricing Power)")
        elif gm < 25:
            bear.append(f"Gross Margin (TTM) ค่อนข้างบาง {gm:.1f}% อ่อนไหวต่อต้นทุนผลิต")

    if nm is not None:
        if nm >= 25:
            bull.append(f"Net Profit Margin (TTM) สูงเด่น {nm:.1f}%")
        elif nm < 0:
            bear.append(f"Net Profit Margin (TTM) ยังติดลบ ({nm:.1f}%) ต้องจับตาเส้นทางสู่จุดคุ้มทุน")

    if roe is not None:
        if roe >= 25:
            bull.append(f"ผลตอบแทนผู้ถือหุ้น (ROE TTM) ยอดเยี่ยมที่ {roe:.1f}%")
        elif roe < 5:
            bear.append(f"ROE อยู่ในระดับต่ำ ({roe:.1f}%)")

    if de is not None:
        if de <= 35:
            bull.append(f"หนี้สินต่ำมาก: Debt/Equity เพียง {de:.1f}% งบดุลคล่องตัวสูง")
        elif de > 120:
            bear.append(f"ภาระหนี้สินสูง: Debt/Equity {de:.1f}% เสี่ยงต้นทุนดอกเบี้ยและแรงกดดันงบดุล")

    if sec:
        yoy_r = sec["yoy"].get("rev")
        fcf = sec["ttm"].get("fcf")
        if yoy_r is not None:
            if yoy_r >= 15:
                bull.append(f"รายได้ไตรมาสล่าสุด (SEC 10-Q/10-K) พุ่ง {yoy_r:+.1f}% YoY")
            elif yoy_r < 0:
                bear.append(f"รายได้ไตรมาสล่าสุด (SEC EDGAR) ลดลง {yoy_r:.1f}% YoY")
        if fcf is not None:
            if fcf > 0:
                bull.append(f"กระแสเงินสดอิสระ (TTM FCF) เป็นบวก +${fcf:.2f}B")
            else:
                bear.append(f"กระแสเงินสดอิสระ (TTM FCF) ติดลบ ${fcf:.2f}B")

    if sma50_v and sma200_v:
        if price > sma50_v > sma200_v:
            bull.append(f"เทคนิคขาขึ้นแข็งแกร่ง: เทรดเหนือ SMA50 (${sma50_v:.2f}) และ SMA200 (${sma200_v:.2f})")
        elif price < sma50_v and price < sma200_v:
            bear.append(f"เทคนิคอ่อนแรง: ราคาอยู่ต่ำกว่าทั้ง SMA50 (${sma50_v:.2f}) และ SMA200 (${sma200_v:.2f})")
        elif price > sma200_v:
            bull.append(f"แนวโน้มใหญ่ยังยืนเหนือ SMA200 (${sma200_v:.2f}) แต่อยู่ระหว่างพักฐานใต้ SMA50 (${sma50_v:.2f})")

    if rsi_v is not None:
        if rsi_v <= 32:
            bull.append(f"RSI(14) อยู่ในเขต Oversold ({rsi_v:.1f}) ลุ้นเด้งระยะสั้น")
        elif rsi_v >= 72:
            bear.append(f"RSI(14) อยู่ในเขต Overbought ({rsi_v:.1f}) ระวังแรงขายทำกำไร")

    if from_hi < -25:
        bear.append(f"ปรับตัวลง {from_hi:.1f}% จากยอด 52 สัปดาห์ — มีแรงขายสะสมด้านบน")
    elif from_hi > -6:
        bull.append(f"ยืนแข็งใกล้จุดสูงสุด 52 สัปดาห์ ({from_hi:+.1f}%)")

    if not bull:
        bull.append("สภาพคล่องสูงและเปิดเผยข้อมูลทางการครบถ้วนในตลาดสหรัฐ")
    if not bear:
        bear.append("ความเสี่ยงด้านอัตราดอกเบี้ย เศรษฐกิจมหภาค และความผันผวนของตลาดโดยรวม")

    return {"bull": bull[:5], "bear": bear[:5]}


# ---------------- API Routes ----------------

@app.get("/api/health")
def health():
    return {"status": "ok", "ts": datetime.now(timezone.utc).isoformat()}


@app.get("/api/search")
def search_tickers(q: str = Query(..., min_length=1, max_length=40)):
    qc = q.strip()
    qu = qc.upper()
    out, seen = [], set()

    try:
        url = f"https://query1.finance.yahoo.com/v1/finance/search?q={urllib.parse.quote(qc)}&quotesCount=8&newsCount=0"
        data = _http_get_json(url, BROWSER_HEADERS, timeout=6)
        for it in data.get("quotes", []):
            sym = str(it.get("symbol", "")).upper()
            qtype = it.get("quoteType", "")
            if not sym or "." in sym or qtype not in ("EQUITY", "ETF"):
                continue
            if sym in seen:
                continue
            seen.add(sym)
            out.append({
                "symbol": sym,
                "name": it.get("shortname") or it.get("longname") or sym,
                "exchange": it.get("exchDisp") or it.get("exchange") or "US",
                "type": qtype,
            })
    except Exception:
        pass

    if len(out) < 8:
        get_sec_ticker_map()
        exact, prefix, substr = [], [], []
        for rec in _SEC_TICKERS_CACHE.get("list", []):
            tk = rec["ticker"]
            if tk in seen:
                continue
            item = {"symbol": tk, "name": rec["title"], "exchange": "US", "type": "EQUITY"}
            if tk == qu:
                exact.append(item)
            elif tk.startswith(qu):
                prefix.append(item)
            elif qu in rec["title"].upper():
                substr.append(item)
        for item in (exact + prefix + substr):
            if item["symbol"] not in seen:
                seen.add(item["symbol"])
                out.append(item)
                if len(out) >= 10:
                    break

    # Final sort: exact match always first
    out.sort(key=lambda x: (0 if x["symbol"] == qu else 1 if x["symbol"].startswith(qu) else 2))
    return {"results": out[:10]}


@app.get("/api/quotes")
def batch_quotes(symbols: str = Query(..., min_length=1)):
    syms = [s.upper().strip() for s in symbols.split(",") if s.strip()][:20]
    try:
        raw = fetch_cnbc_quotes(syms)
        items = []
        for s in syms:
            q = raw.get(s)
            if not q:
                continue
            items.append({
                "symbol": s,
                "name": q.get("name") or s,
                "price": _parse_num(q.get("last")),
                "chgPct": _parse_num(q.get("change_pct")),
                "mktCap": q.get("mktcapView") or "—",
                "pe": _parse_num(q.get("pe")),
                "forwardPe": _parse_num(q.get("fpe")),
                "gm": _parse_num(q.get("GROSMGNTTM")),
                "nm": _parse_num(q.get("NETPROFTTM")),
                "roe": _parse_num(q.get("ROETTM")),
                "high52": _parse_num(q.get("yrhiprice")),
                "low52": _parse_num(q.get("yrloprice")),
            })
        return {"quotes": items}
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.get("/api/stock/{ticker}")
def get_stock(ticker: str, refresh: bool = False):
    sym = ticker.upper().strip()
    if not sym or len(sym) > 10 or not all(ch.isalnum() or ch in "-." for ch in sym):
        raise HTTPException(status_code=400, detail="รูปแบบชื่อหุ้นไม่ถูกต้อง (เช่น NVDA, ANT, MU, AMD, LLY)")

    now = time.time()
    cached = _STOCK_CACHE.get(sym)
    if not refresh and cached and now - cached[0] < _CACHE_TTL_SEC:
        return JSONResponse(cached[1])

    # 1. Live Quote (CNBC)
    cnbc_q = None
    try:
        cnbc_q = fetch_cnbc_quotes([sym]).get(sym)
    except Exception:
        cnbc_q = None

    # 2. Historical Daily OHLCV (CNBC Harmony primary, Yahoo q2 fallback)
    candles: List[Dict[str, Any]] = []
    bar_source = "CNBC Harmony"
    try:
        candles = fetch_cnbc_bars(sym)
    except Exception:
        candles = []

    y_meta: Dict[str, Any] = {}
    if len(candles) < 3:
        try:
            y_meta, candles = fetch_yahoo_bars_fallback(sym)
            bar_source = "Yahoo Finance"
        except Exception:
            if not cnbc_q:
                raise HTTPException(status_code=404, detail=f"ไม่พบข้อมูลหุ้นสหรัฐสัญลักษณ์ '{sym}' กรุณาตรวจสอบการสะกดอีกครั้ง")

    if not candles and cnbc_q:
        lp = _parse_num(cnbc_q.get("last")) or 0
        candles = [{"t": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "o": lp, "h": lp, "l": lp, "c": lp, "v": 0}]

    # Ensure latest price matches CNBC live quote
    price = _parse_num(cnbc_q.get("last")) if cnbc_q else None
    if price is None:
        price = float(y_meta.get("regularMarketPrice") or candles[-1]["c"])
    price = round(price, 2)

    prev_close = _parse_num(cnbc_q.get("previous_day_closing")) if cnbc_q else None
    if prev_close is None:
        prev_close = candles[-2]["c"] if len(candles) >= 2 else price
    prev_close = round(prev_close, 2)

    chg_abs = _parse_num(cnbc_q.get("change")) if cnbc_q else round(price - prev_close, 2)
    chg_pct = _parse_num(cnbc_q.get("change_pct")) if cnbc_q else (round((chg_abs / prev_close) * 100, 2) if prev_close else 0.0)
    if chg_abs is None:
        chg_abs = round(price - prev_close, 2)
    if chg_pct is None:
        chg_pct = round((chg_abs / prev_close) * 100, 2) if prev_close else 0.0

    # Patch latest bar close to live quote if same/newer
    candles[-1]["c"] = price
    closes = [c["c"] for c in candles]

    # 3. Technicals
    sma20_arr = sma(closes, 20)
    sma50_arr = sma(closes, 50)
    sma200_arr = sma(closes, 200)
    rsi_arr = calc_rsi(closes, 14)
    macd_obj = calc_macd(closes)
    bb_obj = calc_bollinger(closes, 20, 2.0)
    atr_v = calc_atr(candles, 14)

    sma20_v, sma50_v, sma200_v = sma20_arr[-1], sma50_arr[-1], sma200_arr[-1]
    rsi_v = rsi_arr[-1]
    macd_v, sig_v = macd_obj["macd"][-1], macd_obj["signal"][-1]

    # 52W High/Low
    hi52 = _parse_num(cnbc_q.get("yrhiprice")) if cnbc_q else None
    lo52 = _parse_num(cnbc_q.get("yrloprice")) if cnbc_q else None
    w252 = candles[-252:] if len(candles) >= 252 else candles
    bar_hi = max(c["h"] for c in w252)
    bar_lo = min(c["l"] for c in w252)
    hi52 = round(max(hi52 or bar_hi, bar_hi), 2)
    lo52 = round(min(lo52 or bar_lo, bar_lo), 2)
    from_hi = round((price / hi52 - 1) * 100, 2) if hi52 else 0.0
    pos52 = round(((price - lo52) / max(hi52 - lo52, 0.01)) * 100, 1)

    # YTD
    cur_yr = candles[-1]["t"][:4]
    prev_yr = [c for c in candles if c["t"][:4] < cur_yr]
    ytd_base = prev_yr[-1]["c"] if prev_yr else candles[0]["c"]
    ytd_pct = round((price / ytd_base - 1) * 100, 2) if ytd_base else 0.0

    fibs = compute_fibonacci(hi52, lo52)
    sr = detect_sr_and_pivots(candles, price, hi52, lo52, sma50_v, sma200_v)
    wave = analyze_elliott_wave(candles, hi52, lo52)

    # 4. SEC EDGAR Fundamentals + Yahoo News
    sec = fetch_sec_fundamentals(sym)
    news = fetch_yahoo_news(sym)

    # Combine CNBC live institutional valuation + SEC EDGAR audited XBRL
    mkt_cap_str = (cnbc_q.get("mktcapView") if cnbc_q else None) or None
    mkt_cap_b = _fmt_money_str_to_b(mkt_cap_str) if mkt_cap_str else None
    if mkt_cap_b is None and sec and sec["balance"].get("sharesB"):
        mkt_cap_b = round(price * sec["balance"]["sharesB"], 2)

    pe = _parse_num(cnbc_q.get("pe")) if cnbc_q else None
    fpe = _parse_num(cnbc_q.get("fpe")) if cnbc_q else None
    eps_ttm = _parse_num(cnbc_q.get("eps")) if cnbc_q else (sec["ttm"]["eps"] if sec else None)
    f_eps = _parse_num(cnbc_q.get("feps")) if cnbc_q else None
    ps = _parse_num(cnbc_q.get("psales")) if cnbc_q else None
    fps = _parse_num(cnbc_q.get("fpsales")) if cnbc_q else None
    rev_ttm_b = _fmt_money_str_to_b(cnbc_q.get("revenuettm")) if cnbc_q else (sec["ttm"]["rev"] if sec else None)
    f_sales_b = _fmt_money_str_to_b(cnbc_q.get("fsales")) if cnbc_q else None
    ebitda_b = _fmt_money_str_to_b(cnbc_q.get("TTMEBITD")) if cnbc_q else None
    ev_b = _fmt_money_str_to_b(cnbc_q.get("enterpriseValue")) if cnbc_q else None
    cash_mrq_b = _fmt_money_str_to_b(cnbc_q.get("cashmrq")) if cnbc_q else (sec["balance"]["totalCash"] if sec else None)
    gm = _parse_num(cnbc_q.get("GROSMGNTTM")) if cnbc_q else (sec["ttm"]["gm"] if sec else None)
    nm = _parse_num(cnbc_q.get("NETPROFTTM")) if cnbc_q else (sec["ttm"]["nm"] if sec else None)
    roe = _parse_num(cnbc_q.get("ROETTM")) if cnbc_q else None
    de = _parse_num(cnbc_q.get("DEBTEQTYQ")) if cnbc_q else None
    beta = _parse_num(cnbc_q.get("beta")) if cnbc_q else None
    div_yield = _parse_num(cnbc_q.get("dividendyield")) if cnbc_q else None
    div_ps = _parse_num(cnbc_q.get("dividend")) if cnbc_q else None
    shares_b = _fmt_money_str_to_b(cnbc_q.get("sharesout")) if cnbc_q else (sec["balance"]["sharesB"] if sec else None)

    if pe is None and eps_ttm and eps_ttm != 0:
        pe = round(price / eps_ttm, 2)
    if ps is None and mkt_cap_b and rev_ttm_b and rev_ttm_b > 0:
        ps = round(mkt_cap_b / rev_ttm_b, 2)

    valuation = {
        "marketCapB": mkt_cap_b,
        "marketCapView": mkt_cap_str,
        "enterpriseValueB": ev_b,
        "sharesB": shares_b,
        "pe": round(pe, 2) if pe is not None else None,
        "forwardPe": round(fpe, 2) if fpe is not None else None,
        "epsTtm": round(eps_ttm, 2) if eps_ttm is not None else None,
        "forwardEps": round(f_eps, 2) if f_eps is not None else None,
        "ps": round(ps, 2) if ps is not None else None,
        "forwardPs": round(fps, 2) if fps is not None else None,
        "revenueTtmB": rev_ttm_b,
        "forwardSalesB": f_sales_b,
        "ebitdaTtmB": ebitda_b,
        "cashMrqB": cash_mrq_b,
        "grossMargin": round(gm, 2) if gm is not None else None,
        "netMargin": round(nm, 2) if nm is not None else None,
        "roe": round(roe, 2) if roe is not None else None,
        "debtToEquity": round(de, 2) if de is not None else None,
        "beta": round(beta, 2) if beta is not None else None,
        "divYield": round(div_yield, 2) if div_yield is not None else None,
        "divPs": round(div_ps, 2) if div_ps is not None else None,
    }

    bull_bear = build_bull_bear(price, from_hi, sma50_v, sma200_v, rsi_v, valuation, sec)

    last_date_label = (cnbc_q.get("last_timedate") if cnbc_q else None) or candles[-1]["t"]
    ext = cnbc_q.get("ExtendedMktQuote") if cnbc_q else None

    payload = {
        "symbol": sym,
        "name": (cnbc_q.get("name") if cnbc_q else None) or (sec["entityName"] if sec else None) or sym,
        "exchange": (cnbc_q.get("exchange") if cnbc_q else None) or y_meta.get("fullExchangeName") or "US",
        "sector": (sec["sic"] if sec else None) or (cnbc_q.get("subType") if cnbc_q else None) or "US Equity",
        "marketStatus": (cnbc_q.get("curmktstatus") if cnbc_q else None) or "—",
        "sources": {"quote": "CNBC Live" if cnbc_q else "Yahoo", "bars": bar_source, "filings": "SEC EDGAR" if sec else "—"},
        "fetchedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "price": {
            "close": price,
            "prevClose": prev_close,
            "chgAbs": round(chg_abs, 2),
            "chgPct": round(chg_pct, 2),
            "open": round(_parse_num(cnbc_q.get("open")) if cnbc_q and _parse_num(cnbc_q.get("open")) else candles[-1]["o"], 2),
            "dayHigh": round(_parse_num(cnbc_q.get("high")) if cnbc_q and _parse_num(cnbc_q.get("high")) else candles[-1]["h"], 2),
            "dayLow": round(_parse_num(cnbc_q.get("low")) if cnbc_q and _parse_num(cnbc_q.get("low")) else candles[-1]["l"], 2),
            "volume": int(_parse_num(cnbc_q.get("volume")) if cnbc_q and _parse_num(cnbc_q.get("volume")) else candles[-1]["v"]),
            "avgVol10d": int(_parse_num(cnbc_q.get("tendayavgvol")) or 0) if cnbc_q else 0,
            "high52": hi52,
            "low52": lo52,
            "high52Date": (cnbc_q.get("yrhidate") if cnbc_q else "") or "",
            "low52Date": (cnbc_q.get("yrlodate") if cnbc_q else "") or "",
            "ytdPct": ytd_pct,
            "fromHighPct": from_hi,
            "pos52Pct": pos52,
            "lastDate": last_date_label,
            "extPrice": _parse_num(ext.get("last")) if isinstance(ext, dict) else None,
            "extChgPct": _parse_num(ext.get("change_pct")) if isinstance(ext, dict) else None,
        },
        "technicals": {
            "sma20": sma20_v, "sma50": sma50_v, "sma200": sma200_v,
            "rsi14": rsi_v, "macd": macd_v, "macdSignal": sig_v,
            "bbUpper": bb_obj["upper"][-1], "bbLower": bb_obj["lower"][-1],
            "atr14": atr_v,
            "pivot": sr["pivot"], "classicR1": sr["classicR1"], "classicS1": sr["classicS1"],
            "supports": sr["supports"], "resistances": sr["resistances"],
            "fibonacci": fibs,
            "elliottWave": wave,
        },
        "series": {
            "candles": candles,
            "sma50": sma50_arr,
            "sma200": sma200_arr,
            "bbUpper": bb_obj["upper"],
            "bbLower": bb_obj["lower"],
            "rsi": rsi_arr,
            "macd": macd_obj["macd"],
            "macdSignal": macd_obj["signal"],
            "macdHist": macd_obj["hist"],
        },
        "valuation": valuation,
        "sec": sec,
        "bullBear": bull_bear,
        "news": news,
    }

    _STOCK_CACHE[sym] = (now, payload)
    return JSONResponse(payload)


# ---------------- PWA Manifest & Icon (for iPhone & iPad Home Screen) ----------------

@app.get("/manifest.json")
def pwa_manifest():
    return JSONResponse({
        "name": "US Stock Live Dashboard",
        "short_name": "US Stocks",
        "description": "Real-time US stock analysis dashboard (Price, Fundamentals, Bull/Bear, ER, S/R, Fibonacci, Elliott Wave)",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0b0f17",
        "theme_color": "#0b0f17",
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
    })


@app.get("/icon.svg")
def pwa_icon():
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 180">
      <rect width="180" height="180" rx="40" fill="#0b0f17"/>
      <rect x="10" y="10" width="160" height="160" rx="34" fill="#121824" stroke="#243044" stroke-width="3"/>
      <polyline points="30,126 62,96 86,110 122,64 150,48" fill="none" stroke="#22c55e" stroke-width="10" stroke-linecap="round" stroke-linejoin="round"/>
      <circle cx="150" cy="48" r="9" fill="#3b82f6"/>
      <text x="90" y="152" text-anchor="middle" font-family="system-ui,sans-serif" font-size="22" font-weight="800" fill="#e6edf7">US STOCK</text>
    </svg>"""
    return Response(content=svg, media_type="image/svg+xml")


STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def serve_index():
    return FileResponse(str(STATIC_DIR / "index.html"))


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("server:app", host="0.0.0.0", port=port)
