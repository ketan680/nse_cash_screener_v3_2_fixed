"""
NSE Cash Screener — Local Live Python Backend (FastAPI + SQLite)
Connects to Official NSE Full Bhavcopy + Delivery (MTO) archives for all ~2,000+ NSE listed companies,
with built-in Volume Spike + Near 200 DMA Technical Screener (Corporate Action & Market Cap verification),
plus optional Streamable HTTP JSON-RPC bridge for an NSE Bhavcopy Redis MCP server.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
import uvicorn
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from harmonics import PATTERN_SPECS, render_harmonic_portrait_chart, scan_symbol_harmonic
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Paths & Environment Configuration
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CACHE_DIR = BASE_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = CACHE_DIR / "nse_bhavcopy.db"
SETTINGS_PATH = CACHE_DIR / "settings.json"


def load_dotenv_file() -> None:
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv_file()

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))
# 320 calendar days ~= 215+ NSE trading days (sufficient for exact 200 DMA)
DEFAULT_LOOKBACK_DAYS = int(os.environ.get("SYNC_LOOKBACK_DAYS", "320"))

# ---------------------------------------------------------------------------
# Persistent User Settings (NSE Direct vs Optional MCP Bridge)
# ---------------------------------------------------------------------------
DEFAULT_SETTINGS: Dict[str, Any] = {
    "data_source": "nse_direct",  # "nse_direct" or "mcp_bridge"
    "mcp_server_url": os.environ.get("MCP_SERVER_URL", ""),
    "mcp_auth_token": os.environ.get("MCP_AUTH_TOKEN", ""),
    "lookback_days": DEFAULT_LOOKBACK_DAYS,
}


def get_settings() -> Dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    if SETTINGS_PATH.exists():
        try:
            saved = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                settings.update(saved)
        except Exception:
            pass
    return settings


def save_settings(updates: Dict[str, Any]) -> Dict[str, Any]:
    current = get_settings()
    for key in ("data_source", "mcp_server_url", "mcp_auth_token", "lookback_days"):
        if key in updates and updates[key] is not None:
            current[key] = updates[key]
    SETTINGS_PATH.write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current


# ---------------------------------------------------------------------------
# SQLite Database Layer
# ---------------------------------------------------------------------------
def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = get_db()
    try:
        conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS symbols (
                symbol TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                series TEXT DEFAULT 'EQ',
                isin TEXT DEFAULT '',
                is_etf INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS eod_data (
                symbol TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                series TEXT DEFAULT 'EQ',
                prev_close REAL NOT NULL,
                open_price REAL NOT NULL,
                high_price REAL NOT NULL,
                low_price REAL NOT NULL,
                close_price REAL NOT NULL,
                vwap REAL NOT NULL,
                volume INTEGER NOT NULL,
                turnover_cr REAL NOT NULL,
                no_of_trades INTEGER DEFAULT 0,
                deliv_qty INTEGER DEFAULT 0,
                deliv_pct REAL DEFAULT 0.0,
                PRIMARY KEY (symbol, trade_date)
            );
            CREATE INDEX IF NOT EXISTS idx_eod_symbol_date ON eod_data (symbol, trade_date DESC);
            CREATE INDEX IF NOT EXISTS idx_eod_date ON eod_data (trade_date DESC);
            CREATE TABLE IF NOT EXISTS sync_log (
                trade_date TEXT PRIMARY KEY,
                row_count INTEGER NOT NULL,
                synced_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mcap_cache (
                symbol TEXT PRIMARY KEY,
                mcap_cr REAL,
                company_name TEXT DEFAULT '',
                source TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS corp_actions_cache (
                symbol TEXT PRIMARY KEY,
                has_distortion INTEGER DEFAULT 0,
                flag_text TEXT DEFAULT '',
                actions_json TEXT DEFAULT '[]',
                updated_at TEXT NOT NULL
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


init_db()

# ---------------------------------------------------------------------------
# NSE Official Archives Fetcher (All 2,000+ Equity + ETF Symbols + Delivery)
# ---------------------------------------------------------------------------
NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

NSE_EQUITY_MASTER_URL = "https://archives.nseindia.com/content/equities/EQUITY_L.csv"
NSE_ETF_MASTER_URL = "https://archives.nseindia.com/content/equities/eq_etfseclist.csv"
NSE_BHAV_FULL_URL = "https://archives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv"
NSE_QUOTE_URL = "https://www.nseindia.com/api/quote-equity"
NSE_CORP_ACTIONS_URL = "https://www.nseindia.com/api/corporates-corporateActions"

SYNC_LOCK = threading.Lock()
SYNC_STATE: Dict[str, Any] = {
    "running": False,
    "stage": "idle",
    "message": "Ready",
    "completed": 0,
    "total": 0,
    "synced_days": 0,
    "symbols_loaded": 0,
    "last_error": None,
}


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "NA", "N/A", "null", "None"):
        return default
    try:
        return float(s)
    except ValueError:
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    return int(round(_safe_float(val, float(default))))


def _parse_nse_date(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y", "%d-%B-%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _make_nse_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(NSE_HEADERS)
    try:
        session.get("https://www.nseindia.com", timeout=8)
    except Exception:
        pass
    return session


def sync_symbol_master(session: requests.Session) -> int:
    rows: List[tuple] = []
    # 1. Mainboard Equities
    try:
        resp = session.get(NSE_EQUITY_MASTER_URL, timeout=15)
        if resp.status_code == 200 and resp.text:
            reader = csv.DictReader(io.StringIO(resp.text))
            for r in reader:
                norm = {k.strip().upper(): (v or "").strip() for k, v in r.items() if k}
                sym = norm.get("SYMBOL", "")
                name = norm.get("NAME OF COMPANY", sym)
                series = norm.get("SERIES", "EQ")
                isin = norm.get("ISIN NUMBER", "")
                if sym:
                    rows.append((sym, name, series, isin, 0))
    except Exception:
        pass

    # 2. NSE ETFs (NIFTYBEES, BANKBEES, GOLDBEES, etc.)
    try:
        resp = session.get(NSE_ETF_MASTER_URL, timeout=15)
        if resp.status_code == 200 and resp.text:
            reader = csv.DictReader(io.StringIO(resp.text))
            for r in reader:
                norm = {k.strip().upper(): (v or "").strip() for k, v in r.items() if k}
                sym = norm.get("SYMBOL", "")
                name = norm.get("SECURITY NAME", norm.get("UNDERLYING", sym))
                if sym:
                    rows.append((sym, name, "EQ", norm.get("ISIN", ""), 1))
    except Exception:
        pass

    if not rows:
        return 0

    conn = get_db()
    try:
        conn.executemany(
            """
            INSERT INTO symbols (symbol, name, series, isin, is_etf)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                name=excluded.name,
                series=excluded.series,
                isin=excluded.isin,
                is_etf=excluded.is_etf
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def parse_bhavcopy_full_csv(csv_text: str, fallback_date: Optional[str] = None) -> List[tuple]:
    """Parse NSE official sec_bhavdata_full_DDMMYYYY.csv into eod_data tuples."""
    parsed: List[tuple] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for r in reader:
        norm = {k.strip().upper(): (v or "").strip() for k, v in r.items() if k}
        sym = norm.get("SYMBOL", "")
        series = norm.get("SERIES", "EQ").upper()
        if not sym or series not in ("EQ", "BE", "BZ", "SM", "ST"):
            continue
        trade_date = _parse_nse_date(norm.get("DATE1", norm.get("DATE", ""))) or fallback_date
        if not trade_date:
            continue
        prev_close = _safe_float(norm.get("PREV_CLOSE", norm.get("PREV CLOSE", 0)))
        open_p = _safe_float(norm.get("OPEN_PRICE", norm.get("OPEN", 0)))
        high_p = _safe_float(norm.get("HIGH_PRICE", norm.get("HIGH", 0)))
        low_p = _safe_float(norm.get("LOW_PRICE", norm.get("LOW", 0)))
        close_p = _safe_float(norm.get("CLOSE_PRICE", norm.get("CLOSE", 0)))
        vwap = _safe_float(norm.get("AVG_PRICE", norm.get("VWAP", close_p)))
        if vwap <= 0:
            vwap = close_p
        volume = _safe_int(norm.get("TTL_TRD_QNTY", norm.get("VOLUME", 0)))
        turnover_lacs = _safe_float(norm.get("TURNOVER_LACS", 0))
        turnover_cr = round(turnover_lacs / 100.0, 4) if turnover_lacs > 0 else round((volume * vwap) / 1e7, 4)
        no_of_trades = _safe_int(norm.get("NO_OF_TRADES", norm.get("ACTION", 0)))
        deliv_qty = _safe_int(norm.get("DELIV_QTY", norm.get("DELIV QTY", 0)))
        deliv_pct = _safe_float(norm.get("DELIV_PER", norm.get("% DELIVERY", 0)))
        if deliv_pct <= 0 and volume > 0 and deliv_qty > 0:
            deliv_pct = round((deliv_qty / volume) * 100.0, 2)
        if close_p <= 0:
            continue
        parsed.append(
            (
                sym,
                trade_date,
                series,
                prev_close,
                open_p,
                high_p,
                low_p,
                close_p,
                vwap,
                volume,
                turnover_cr,
                no_of_trades,
                deliv_qty,
                deliv_pct,
            )
        )
    return parsed


def upsert_eod_rows(rows: List[tuple], trade_date_label: Optional[str] = None) -> int:
    if not rows:
        return 0
    conn = get_db()
    try:
        conn.executemany(
            """
            INSERT INTO eod_data (
                symbol, trade_date, series, prev_close, open_price, high_price,
                low_price, close_price, vwap, volume, turnover_cr,
                no_of_trades, deliv_qty, deliv_pct
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, trade_date) DO UPDATE SET
                series=excluded.series,
                prev_close=excluded.prev_close,
                open_price=excluded.open_price,
                high_price=excluded.high_price,
                low_price=excluded.low_price,
                close_price=excluded.close_price,
                vwap=excluded.vwap,
                volume=excluded.volume,
                turnover_cr=excluded.turnover_cr,
                no_of_trades=excluded.no_of_trades,
                deliv_qty=excluded.deliv_qty,
                deliv_pct=excluded.deliv_pct
            """,
            rows,
        )
        sym_set = {(r[0], r[0], r[2]) for r in rows}
        conn.executemany(
            "INSERT OR IGNORE INTO symbols (symbol, name, series, isin, is_etf) VALUES (?, ?, ?, '', 0)",
            list(sym_set),
        )
        if trade_date_label:
            conn.execute(
                """
                INSERT INTO sync_log (trade_date, row_count, synced_at)
                VALUES (?, ?, ?)
                ON CONFLICT(trade_date) DO UPDATE SET
                    row_count=excluded.row_count,
                    synced_at=excluded.synced_at
                """,
                (trade_date_label, len(rows), datetime.now().isoformat(timespec="seconds")),
            )
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def run_background_sync(lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> None:
    if not SYNC_LOCK.acquire(blocking=False):
        return
    try:
        SYNC_STATE.update(
            {
                "running": True,
                "stage": "symbols",
                "message": "Fetching all NSE listed companies & ETFs...",
                "completed": 0,
                "total": 0,
                "synced_days": 0,
                "last_error": None,
            }
        )
        session = _make_nse_session()
        sym_count = sync_symbol_master(session)
        SYNC_STATE["symbols_loaded"] = sym_count

        today = date.today()
        candidates: List[date] = []
        for offset in range(lookback_days + 1):
            d = today - timedelta(days=offset)
            if d.weekday() < 5:
                candidates.append(d)

        conn = get_db()
        try:
            existing = {
                r["trade_date"]
                for r in conn.execute("SELECT trade_date FROM sync_log WHERE row_count > 0").fetchall()
            }
        finally:
            conn.close()

        pending = [d for d in candidates if d.strftime("%Y-%m-%d") not in existing]
        SYNC_STATE.update(
            {
                "stage": "bhavcopy",
                "total": len(pending),
                "completed": 0,
                "message": f"Syncing {len(pending)} trading days from NSE Bhavcopy + Delivery archives...",
            }
        )

        synced_days = 0
        for idx, d in enumerate(pending, start=1):
            ddmmyyyy = d.strftime("%d%m%Y")
            iso_date = d.strftime("%Y-%m-%d")
            url = NSE_BHAV_FULL_URL.format(ddmmyyyy=ddmmyyyy)
            SYNC_STATE["message"] = f"Downloading NSE Bhavcopy + Delivery for {iso_date} ({idx}/{len(pending)})..."
            try:
                resp = session.get(url, timeout=15)
                if resp.status_code == 200 and "SYMBOL" in resp.text[:300].upper():
                    parsed = parse_bhavcopy_full_csv(resp.text, fallback_date=iso_date)
                    if parsed:
                        upsert_eod_rows(parsed, trade_date_label=iso_date)
                        synced_days += 1
                elif resp.status_code == 404:
                    pass
            except Exception as exc:
                SYNC_STATE["last_error"] = f"{iso_date}: {exc}"
            SYNC_STATE["completed"] = idx
            SYNC_STATE["synced_days"] = synced_days
            time.sleep(0.16)

        SYNC_STATE.update(
            {
                "running": False,
                "stage": "done",
                "message": f"Sync complete! {synced_days} new trading days synced.",
            }
        )
    except Exception as exc:
        SYNC_STATE.update(
            {
                "running": False,
                "stage": "error",
                "message": f"Sync failed: {exc}",
                "last_error": str(exc),
            }
        )
    finally:
        SYNC_LOCK.release()


# ---------------------------------------------------------------------------
# Optional NSE Bhavcopy Redis MCP HTTP Client
# ---------------------------------------------------------------------------
def call_mcp_tool(tool_name: str, arguments: Dict[str, Any]) -> Any:
    settings = get_settings()
    url = (settings.get("mcp_server_url") or "").strip()
    if not url:
        raise RuntimeError("MCP_SERVER_URL is not configured.")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    token = (settings.get("mcp_auth_token") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = {
        "jsonrpc": "2.0",
        "id": int(time.time() * 1000),
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    resp = requests.post(url, json=payload, headers=headers, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(str(data["error"]))
    result = data.get("result", {})
    content = result.get("content", [])
    if isinstance(content, list) and content:
        text = content[0].get("text", "")
        try:
            return json.loads(text)
        except Exception:
            return text
    return result


# ---------------------------------------------------------------------------
# Live Market Cap & 1-Year Corporate Action Verification (Cached in SQLite)
# ---------------------------------------------------------------------------
def _is_cache_fresh(updated_at_iso: Optional[str], max_hours: int = 24) -> bool:
    if not updated_at_iso:
        return False
    try:
        dt = datetime.fromisoformat(updated_at_iso)
        return (datetime.now() - dt) < timedelta(hours=max_hours)
    except Exception:
        return False


def get_or_fetch_market_cap(
    symbol: str,
    session: Optional[requests.Session] = None,
    allow_live: bool = True,
) -> Tuple[Optional[float], str]:
    """
    Returns (market_cap_in_cr, source).
    Checks 24h SQLite cache first; if stale and allow_live=True, queries NSE India
    trade_info API with fallback to Screener.in.
    """
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT mcap_cr, source, updated_at FROM mcap_cache WHERE symbol = ?",
            (symbol,),
        ).fetchone()
        if row and _is_cache_fresh(row["updated_at"], max_hours=24):
            return (row["mcap_cr"], row["source"] or "cache")
    finally:
        conn.close()

    if not allow_live:
        return (None, "unverified")

    sess = session or _make_nse_session()
    mcap_cr: Optional[float] = None
    source = "unverified"

    # 1. Primary: NSE India quote-equity trade_info API (totalMarketCap is in ₹ Cr)
    try:
        resp = sess.get(
            NSE_QUOTE_URL,
            params={"symbol": symbol, "section": "trade_info"},
            timeout=10,
        )
        if resp.status_code == 200:
            j = resp.json()
            ti = j.get("marketDeptOrderBook", {}).get("tradeInfo", {})
            val = _safe_float(ti.get("totalMarketCap"), 0.0)
            if val > 0:
                mcap_cr = round(val, 2)
                source = "nse_api"
    except Exception:
        pass

    # 2. Secondary: NSE India quote-equity (issuedSize * lastPrice / 1e7)
    if mcap_cr is None:
        try:
            resp = sess.get(NSE_QUOTE_URL, params={"symbol": symbol}, timeout=10)
            if resp.status_code == 200:
                j = resp.json()
                issued = _safe_float(j.get("securityInfo", {}).get("issuedSize"), 0.0)
                lp = _safe_float(j.get("priceInfo", {}).get("lastPrice"), 0.0)
                if issued > 0 and lp > 0:
                    mcap_cr = round((issued * lp) / 1e7, 2)
                    source = "nse_issued"
        except Exception:
            pass

    # 3. Fallback: Screener.in public company page
    if mcap_cr is None:
        try:
            sc_resp = requests.get(
                f"https://www.screener.in/company/{symbol}/consolidated/",
                headers={"User-Agent": NSE_HEADERS["User-Agent"]},
                timeout=10,
            )
            if sc_resp.status_code != 200:
                sc_resp = requests.get(
                    f"https://www.screener.in/company/{symbol}/",
                    headers={"User-Agent": NSE_HEADERS["User-Agent"]},
                    timeout=10,
                )
            if sc_resp.status_code == 200:
                m = re.search(
                    r"Market\s+Cap.*?class=\"number\">([0-9,\.]+)<",
                    sc_resp.text,
                    flags=re.IGNORECASE | re.DOTALL,
                )
                if m:
                    val = _safe_float(m.group(1), 0.0)
                    if val > 0:
                        mcap_cr = round(val, 2)
                        source = "screener"
        except Exception:
            pass

    if mcap_cr is not None:
        conn = get_db()
        try:
            conn.execute(
                """
                INSERT INTO mcap_cache (symbol, mcap_cr, source, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    mcap_cr=excluded.mcap_cr,
                    source=excluded.source,
                    updated_at=excluded.updated_at
                """,
                (symbol, mcap_cr, source, datetime.now().isoformat(timespec="seconds")),
            )
            conn.commit()
        finally:
            conn.close()

    return (mcap_cr, source)


def get_or_fetch_corporate_actions_1y(
    symbol: str,
    session: Optional[requests.Session] = None,
    allow_live: bool = True,
) -> Tuple[bool, str]:
    """
    Checks NSE corporate actions for splits/bonuses in the past 365 days.
    Returns (has_distortion, flag_text). Cached in SQLite for 72 hours.
    """
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT has_distortion, flag_text, updated_at FROM corp_actions_cache WHERE symbol = ?",
            (symbol,),
        ).fetchone()
        if row and _is_cache_fresh(row["updated_at"], max_hours=72):
            return (bool(row["has_distortion"]), row["flag_text"] or "")
    finally:
        conn.close()

    if not allow_live:
        return (False, "")

    cutoff = date.today() - timedelta(days=365)
    flags: List[str] = []
    actions_raw: List[Dict[str, Any]] = []

    settings = get_settings()
    fetched_ok = False

    # 1. Optional MCP bridge corporate actions
    if settings.get("data_source") == "mcp_bridge" and settings.get("mcp_server_url"):
        try:
            mcp_res = call_mcp_tool("get_corporate_actions", {"symbol": symbol})
            items = mcp_res if isinstance(mcp_res, list) else mcp_res.get("actions", mcp_res.get("data", []))
            if isinstance(items, list):
                actions_raw = items
                fetched_ok = True
        except Exception:
            pass

    # 2. Direct NSE India corporate actions API
    if not fetched_ok:
        sess = session or _make_nse_session()
        try:
            resp = sess.get(
                NSE_CORP_ACTIONS_URL,
                params={"index": "equities", "symbol": symbol},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list):
                    actions_raw = data
                    fetched_ok = True
        except Exception:
            pass

    distortion_keywords = ("SPLIT", "SUB-DIVISION", "SUBDIVISION", "FACE VALUE", "BONUS")
    for act in actions_raw:
        if not isinstance(act, dict):
            continue
        subj = str(act.get("subject") or act.get("purpose") or "").strip()
        ex_date_raw = str(act.get("exDate") or act.get("ex_date") or "").strip()
        ex_iso = _parse_nse_date(ex_date_raw)
        if not ex_iso:
            continue
        try:
            ex_dt = datetime.strptime(ex_iso, "%Y-%m-%d").date()
        except ValueError:
            continue
        if ex_dt < cutoff:
            continue
        subj_upper = subj.upper()
        if any(k in subj_upper for k in distortion_keywords):
            flags.append(f"{subj} (Ex: {ex_iso})")

    has_distortion = len(flags) > 0
    flag_text = "; ".join(flags[:2])

    if fetched_ok:
        conn = get_db()
        try:
            conn.execute(
                """
                INSERT INTO corp_actions_cache (symbol, has_distortion, flag_text, actions_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    has_distortion=excluded.has_distortion,
                    flag_text=excluded.flag_text,
                    actions_json=excluded.actions_json,
                    updated_at=excluded.updated_at
                """,
                (
                    symbol,
                    1 if has_distortion else 0,
                    flag_text,
                    json.dumps(actions_raw[:15]),
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    return (has_distortion, flag_text)


# ---------------------------------------------------------------------------
# Exact Excel Cash Screener Calculation Engine
# ---------------------------------------------------------------------------
ROLLING_WINDOWS = [
    ("One Days", 1),
    ("Three Days", 3),
    ("Five Days", 5),
    ("Ten Days", 10),
    ("Fifteen Days", 15),
    ("Twenty Days", 20),
    ("Fifty Days", 50),
]


def _mean(vals: List[float]) -> float:
    return sum(vals) / len(vals) if vals else 0.0


def _is_etf_symbol(symbol: str, name: str, is_etf_flag: int) -> bool:
    if is_etf_flag:
        return True
    s = (symbol or "").upper()
    n = (name or "").upper()
    if s.endswith("BEES") or s.endswith("ETF") or "ETF" in n or "EXCHANGE TRADED FUND" in n:
        return True
    return False


def compute_symbol_analysis(symbol: str, rows_desc: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Replicates the exact Excel Analysis sheet formulas + adds 200 DMA & 5D Volume Spike summary.
    """
    if not rows_desc:
        return {"symbol": symbol, "rows": [], "rolling": [], "baseline": {}, "hasDelivery": False}

    has_delivery = any((r.get("deliv_qty", 0) or 0) > 0 for r in rows_desc)
    avg_vol = _mean([float(r["volume"]) for r in rows_desc]) or 1.0
    avg_trades = _mean([float(r.get("no_of_trades", 0) or 0) for r in rows_desc])
    avg_turnover_cr = _mean([float(r.get("turnover_cr", 0) or 0) for r in rows_desc]) or 1.0

    enriched: List[Dict[str, Any]] = []
    for r in rows_desc:
        prev_c = float(r["prev_close"]) or float(r["close_price"])
        close_p = float(r["close_price"])
        vwap = float(r["vwap"]) or close_p
        vol = int(r["volume"])
        deliv_qty = int(r.get("deliv_qty", 0) or 0)
        deliv_pct = float(r.get("deliv_pct", 0.0) or 0.0)
        if has_delivery and deliv_pct <= 0 and vol > 0:
            deliv_pct = round((deliv_qty / vol) * 100.0, 2)
        vol_idx_pct = round((vol / avg_vol) * 100.0, 2)

        turnover_cr = float(r.get("turnover_cr", 0.0) or 0.0)
        if turnover_cr <= 0:
            turnover_cr = round((vol * vwap) / 1e7, 2)
        deliv_in_cr = round((deliv_qty * vwap) / 1e7, 2) if has_delivery else round(turnover_cr, 2)

        trades = int(r.get("no_of_trades", 0) or 0)
        if avg_trades > 0 and trades > 0:
            action_score = int(round((trades / avg_trades) * 100.0))
        else:
            action_score = int(round((turnover_cr / avg_turnover_cr) * 100.0))

        price_cng = round(close_p - prev_c, 2)
        pct_price_cng = round(((close_p - prev_c) / prev_c) * 100.0, 2) if prev_c > 0 else 0.0

        enriched.append(
            {
                "date": r["trade_date"],
                "symbol": symbol,
                "prevClose": round(prev_c, 2),
                "open": round(float(r.get("open_price", close_p)), 2),
                "high": round(float(r.get("high_price", close_p)), 2),
                "low": round(float(r.get("low_price", close_p)), 2),
                "close": round(close_p, 2),
                "vwap": round(vwap, 2),
                "priceCng": price_cng,
                "pctPriceCng": pct_price_cng,
                "delivPct": round(deliv_pct if has_delivery else vol_idx_pct, 2),
                "action": action_score,
                "delivInCr": deliv_in_cr,
                "delivQty": deliv_qty,
                "volume": vol,
                "turnoverCr": round(turnover_cr, 2),
                "noOfTrades": trades,
            }
        )

    base_deliv_pct = round(_mean([x["delivPct"] for x in enriched]), 2)
    base_action = int(round(_mean([x["action"] for x in enriched])))
    base_deliv_cr = round(_mean([x["delivInCr"] for x in enriched]), 2)
    base_deliv_qty = int(round(_mean([x["delivQty"] for x in enriched])))
    base_volume = int(round(_mean([x["volume"] for x in enriched])))

    n = len(enriched)
    for i, row in enumerate(enriched):
        older_slice = enriched[i + 1 : i + 11]
        if older_slice:
            older_avg = _mean([x["delivInCr"] for x in older_slice])
            avg_deliv_chg = round(((row["delivInCr"] / older_avg) - 1.0) * 100.0, 2) if older_avg > 0 else 0.0
        else:
            avg_deliv_chg = 0.0
        row["avgDelivChg"] = avg_deliv_chg

        # 30-day trailing volume multiple for this row
        vol_slice = enriched[i : min(i + 30, n)]
        avg30_local = _mean([float(x["volume"]) for x in vol_slice])
        row["volMultiple30d"] = round(row["volume"] / avg30_local, 2) if avg30_local > 0 else 1.0

        is_jacpot = (
            row["delivPct"] > base_deliv_pct
            and row["action"] > base_action
            and row["delivInCr"] > base_deliv_cr
            and row["close"] >= row["vwap"]
        )
        is_up = (
            (row["delivPct"] > base_deliv_pct and row["action"] > base_action)
            or (avg_deliv_chg >= 35.0 and row["close"] >= row["vwap"])
        )
        row["result"] = "JACPOT" if is_jacpot else ("^" if is_up else "---")

    rolling: List[Dict[str, Any]] = []
    for label, w in ROLLING_WINDOWS:
        sl = enriched[: min(w, n)]
        if w == 1:
            pct_chg_window = sl[0]["pctPriceCng"]
        else:
            newest_close = sl[0]["close"]
            oldest_prev = sl[-1]["prevClose"] or sl[-1]["close"]
            pct_chg_window = round(((newest_close - oldest_prev) / oldest_prev) * 100.0, 2) if oldest_prev > 0 else 0.0
        rolling.append(
            {
                "label": label,
                "days": w,
                "pctPriceCng": pct_chg_window,
                "delivPct": round(_mean([x["delivPct"] for x in sl]), 2),
                "action": int(round(_mean([x["action"] for x in sl]))),
                "delivInCr": round(_mean([x["delivInCr"] for x in sl]), 2),
                "delivQty": int(round(_mean([x["delivQty"] for x in sl]))),
                "volume": int(round(_mean([x["volume"] for x in sl]))),
            }
        )

    latest = enriched[0]
    oldest = enriched[-1]
    period_return = round(((latest["close"] - oldest["close"]) / oldest["close"]) * 100.0, 2) if oldest["close"] > 0 else 0.0

    # Technical summary: 200 DMA + 5D Volume Spike vs 30D Avg
    sma200 = round(_mean([x["close"] for x in enriched[:200]]), 2) if n >= 200 else None
    pct_above_200 = (
        round(((latest["close"] - sma200) / sma200) * 100.0, 2)
        if (sma200 and sma200 > 0)
        else None
    )
    vol30_slice = enriched[: min(30, n)]
    avg_vol_30d = int(round(_mean([float(x["volume"]) for x in vol30_slice])))
    last5 = enriched[: min(5, n)]
    max_5d_row = max(last5, key=lambda x: x["volume"])
    vol_spike_5d = round(max_5d_row["volume"] / avg_vol_30d, 2) if avg_vol_30d > 0 else 0.0
    if n >= 6 and enriched[5]["close"] > 0:
        pct_change_5d = round(((latest["close"] - enriched[5]["close"]) / enriched[5]["close"]) * 100.0, 2)
    else:
        base_5d = last5[-1]["prevClose"] or last5[-1]["close"]
        pct_change_5d = round(((latest["close"] - base_5d) / base_5d) * 100.0, 2) if base_5d > 0 else 0.0

    return {
        "symbol": symbol,
        "hasDelivery": has_delivery,
        "tradingDays": n,
        "latestDate": latest["date"],
        "earliestDate": oldest["date"],
        "lastClose": latest["close"],
        "lastChange": latest["priceCng"],
        "lastChangePct": latest["pctPriceCng"],
        "periodReturnPct": period_return,
        "technical": {
            "sma200": sma200,
            "pctAbove200Dma": pct_above_200,
            "avgVol30d": avg_vol_30d,
            "maxVol5d": max_5d_row["volume"],
            "maxVol5dDate": max_5d_row["date"],
            "volSpikeMultiple": vol_spike_5d,
            "pctChange5d": pct_change_5d,
        },
        "baseline": {
            "delivPct": base_deliv_pct,
            "action": base_action,
            "delivInCr": base_deliv_cr,
            "delivQty": base_deliv_qty,
            "volume": base_volume,
        },
        "rolling": rolling,
        "rows": enriched[:65],
    }


def compute_market_jacpots(
    target_date: Optional[str] = None,
    days_filter: Optional[str] = None,
    search_q: Optional[str] = None,
    limit: int = 500,
) -> Dict[str, Any]:
    """
    Fast market-wide Jacpots scanner across ALL synced NSE symbols in SQLite.
    Evaluates 1 Day, 5 Day, 20 Day, 50 Day rolling breakouts on target_date.
    """
    conn = get_db()
    try:
        dates_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM eod_data ORDER BY trade_date DESC LIMIT 45"
        ).fetchall()
        available_dates = [r["trade_date"] for r in dates_rows]
        if not available_dates:
            return {"dates": [], "selectedDate": None, "rows": [], "totalScanned": 0}

        sel_date = target_date if (target_date and target_date in available_dates) else available_dates[0]

        sql = """
            SELECT symbol, trade_date, prev_close, open_price, high_price, low_price,
                   close_price, vwap, volume, turnover_cr, no_of_trades, deliv_qty, deliv_pct
            FROM eod_data
            WHERE trade_date <= ?
            ORDER BY symbol ASC, trade_date DESC
        """
        all_rows = conn.execute(sql, (sel_date,)).fetchall()
    finally:
        conn.close()

    grouped: Dict[str, List[sqlite3.Row]] = {}
    for r in all_rows:
        sym = r["symbol"]
        lst = grouped.setdefault(sym, [])
        if len(lst) < 65:
            lst.append(r)

    q_upper = (search_q or "").strip().upper()
    day_buckets = [
        ("1 Day", 1),
        ("5 Day", 5),
        ("20 Day", 20),
        ("50 Day", 50),
    ]
    if days_filter and days_filter != "ALL":
        day_buckets = [b for b in day_buckets if b[0] == days_filter]

    results: List[Dict[str, Any]] = []
    for sym, srows in grouped.items():
        if q_upper and q_upper not in sym:
            continue
        if len(srows) < 5 or srows[0]["trade_date"] != sel_date:
            continue

        has_deliv = any((x["deliv_qty"] or 0) > 0 for x in srows)
        vols = [float(x["volume"]) for x in srows]
        avg_vol = _mean(vols) or 1.0
        avg_vol_30d = _mean(vols[: min(30, len(vols))]) or 1.0
        max_vol_5d = max(vols[: min(5, len(vols))])
        vol_spike_5d = round(max_vol_5d / avg_vol_30d, 2)

        deliv_crs = [
            ((x["deliv_qty"] * (x["vwap"] or x["close_price"])) / 1e7) if has_deliv else float(x["turnover_cr"])
            for x in srows
        ]
        deliv_pcts = [
            float(x["deliv_pct"]) if has_deliv else (float(x["volume"]) / avg_vol) * 100.0
            for x in srows
        ]
        trades_list = [float(x["no_of_trades"] or 0) for x in srows]
        avg_trades = _mean(trades_list)
        avg_turn = _mean([float(x["turnover_cr"]) for x in srows]) or 1.0
        actions = [
            (t / avg_trades) * 100.0 if avg_trades > 0 and t > 0 else (float(x["turnover_cr"]) / avg_turn) * 100.0
            for x, t in zip(srows, trades_list)
        ]

        base_dp = _mean(deliv_pcts)
        base_act = _mean(actions)
        base_dcr = _mean(deliv_crs)

        if base_dcr < 0.25:
            continue

        latest_close = float(srows[0]["close_price"])
        latest_vwap = float(srows[0]["vwap"] or latest_close)
        if latest_close < latest_vwap:
            continue

        for label, w in day_buckets:
            if len(srows) < min(w, 5):
                continue
            w_dp = _mean(deliv_pcts[:w])
            w_act = _mean(actions[:w])
            w_dcr = _mean(deliv_crs[:w])
            if w_dp > base_dp and w_act > base_act and w_dcr > base_dcr:
                results.append(
                    {
                        "date": sel_date,
                        "days": label,
                        "symbol": sym,
                        "result": "JACKPOT",
                        "close": round(latest_close, 2),
                        "delivPct": round(w_dp, 2),
                        "action": int(round(w_act)),
                        "delivInCr": round(w_dcr, 2),
                        "volSpike5d": vol_spike_5d,
                    }
                )

    results.sort(key=lambda x: (x["delivInCr"], x["action"]), reverse=True)
    top_rows = results[:limit]

    # Enrich each unique matched Jacpot stock with its live Bullish Harmonic Pattern (XABCD)
    harmonic_cache: Dict[str, Optional[Dict[str, Any]]] = {}
    for row in top_rows:
        sym = row["symbol"]
        if sym not in harmonic_cache:
            srows = grouped.get(sym, [])
            if len(srows) >= 25:
                candles_asc = [
                    {
                        "date": x["trade_date"],
                        "prevClose": float(x["prev_close"] or x["close_price"]),
                        "open": float(x["open_price"] or x["close_price"]),
                        "high": float(x["high_price"] or x["close_price"]),
                        "low": float(x["low_price"] or x["close_price"]),
                        "close": float(x["close_price"]),
                        "volume": int(x["volume"] or 0),
                        "turnoverCr": float(x["turnover_cr"] or 0.0),
                    }
                    for x in reversed(srows)
                ]
                harmonic_cache[sym] = scan_symbol_harmonic(
                    symbol=sym,
                    company_name=sym,
                    candles_asc=candles_asc,
                    pattern_filter="ALL",
                    prz_proximity_pct=5.0,
                    fib_tol=0.05,
                    include_past=False,
                )
            else:
                harmonic_cache[sym] = None

        hm = harmonic_cache[sym]
        if hm:
            short_pat = hm["pattern"].replace("Bullish ", "")
            row["harmonicPattern"] = hm["pattern"]
            row["harmonicStatus"] = hm["status"]
            row["harmonicLabel"] = f"{short_pat} — {hm['status']}"
            row["harmonicPrz"] = hm["levels"]["przIdeal"]
        else:
            row["harmonicPattern"] = ""
            row["harmonicStatus"] = ""
            row["harmonicLabel"] = ""
            row["harmonicPrz"] = None

    return {
        "dates": available_dates,
        "selectedDate": sel_date,
        "totalScanned": len(grouped),
        "totalMatches": len(results),
        "rows": top_rows,
    }


# ---------------------------------------------------------------------------
# NEW: Volume Spike (Last 5 Days vs 30D Avg) + Near & Above 200 DMA Screener
# ---------------------------------------------------------------------------
def compute_volume_200dma_screener(
    target_date: Optional[str] = None,
    min_spike: float = 2.0,
    min_pct_200: float = 0.0,
    max_pct_200: float = 8.0,
    min_mcap: float = 500.0,
    positive_only: bool = False,
    exclude_corp_action: bool = False,
    verify_live: bool = True,
    search_q: str = "",
    limit: int = 100,
) -> Dict[str, Any]:
    """
    Implements the exact 5-step Indian Equity Technical Screener:
      1. Mainboard Equity (EQ series) only — excludes SME, ETFs, and bonds.
      2. High Volume Spike (Last 5 trading days >= min_spike x 30-day avg volume).
      3. Near & Above 200 DMA (latest close ABOVE 200 SMA and within min_pct_200% to max_pct_200%).
      4. Corporate Action Check (splits/bonuses in past 1 year — flagged or excluded).
      5. Market Cap Filter (> min_mcap ₹ Cr) via live NSE / Screener.in check (cached 24h).
    Sorted by highest volume spike multiple descending.
    """
    conn = get_db()
    try:
        date_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM eod_data ORDER BY trade_date DESC"
        ).fetchall()
        all_dates = [r["trade_date"] for r in date_rows]
        if not all_dates:
            return {
                "dataDate": None,
                "requestedDate": target_date,
                "availableDates": [],
                "tradingDaysAvailable": 0,
                "needsMoreHistory": True,
                "totalEqScanned": 0,
                "totalMatches": 0,
                "rows": [],
            }

        # Dates that have at least 200 trading days of history up to them
        valid_200_dates = all_dates[: max(0, len(all_dates) - 199)] if len(all_dates) >= 200 else []
        selectable_dates = valid_200_dates if valid_200_dates else all_dates[:60]

        # Resolve target_date (snap to nearest trading date <= requested date if holiday/weekend)
        req_iso = _parse_nse_date(target_date) if target_date else None
        if req_iso:
            dates_up_to = [d for d in all_dates if d <= req_iso]
        else:
            dates_up_to = all_dates

        if not dates_up_to:
            return {
                "dataDate": None,
                "requestedDate": req_iso or target_date,
                "availableDates": selectable_dates,
                "tradingDaysAvailable": 0,
                "needsMoreHistory": True,
                "totalEqScanned": 0,
                "totalMatches": 0,
                "rows": [],
            }

        latest_date = dates_up_to[0]
        trading_days_avail = len(dates_up_to)
        if trading_days_avail < 200:
            return {
                "dataDate": latest_date,
                "requestedDate": req_iso or target_date,
                "availableDates": selectable_dates,
                "tradingDaysAvailable": trading_days_avail,
                "needsMoreHistory": True,
                "totalEqScanned": 0,
                "totalMatches": 0,
                "rows": [],
            }

        oldest_needed_date = dates_up_to[min(209, trading_days_avail - 1)]

        sym_rows = conn.execute("SELECT symbol, name, is_etf FROM symbols").fetchall()
        sym_meta = {r["symbol"]: (r["name"], int(r["is_etf"] or 0)) for r in sym_rows}

        eod_rows = conn.execute(
            """
            SELECT symbol, trade_date, series, prev_close, low_price, close_price,
                   vwap, volume, turnover_cr, deliv_pct
            FROM eod_data
            WHERE series = 'EQ' AND trade_date <= ? AND trade_date >= ?
            ORDER BY symbol ASC, trade_date DESC
            """,
            (latest_date, oldest_needed_date),
        ).fetchall()
    finally:
        conn.close()

    grouped: Dict[str, List[sqlite3.Row]] = {}
    for r in eod_rows:
        sym = r["symbol"]
        lst = grouped.setdefault(sym, [])
        if len(lst) < 205:
            lst.append(r)

    q_upper = (search_q or "").strip().upper()
    shortlisted: List[Dict[str, Any]] = []
    total_eq_scanned = 0

    for sym, srows in grouped.items():
        comp_name, is_etf_flag = sym_meta.get(sym, (sym, 0))
        if _is_etf_symbol(sym, comp_name, is_etf_flag):
            continue
        if q_upper and (q_upper not in sym and q_upper not in comp_name.upper()):
            continue
        # Must have latest trading day and at least 200 trading days for exact 200 SMA
        if srows[0]["trade_date"] != latest_date or len(srows) < 200:
            continue

        total_eq_scanned += 1

        closes = [float(x["close_price"]) for x in srows]
        latest_close = closes[0]
        if latest_close <= 0:
            continue

        sma_200 = _mean(closes[:200])
        if sma_200 <= 0:
            continue

        pct_above_200 = ((latest_close - sma_200) / sma_200) * 100.0
        if pct_above_200 < min_pct_200 or pct_above_200 > max_pct_200:
            continue

        vols_30 = [float(x["volume"]) for x in srows[:30]]
        avg_vol_30d = _mean(vols_30)
        if avg_vol_30d <= 0:
            continue

        last_5 = srows[:5]
        max_row = max(last_5, key=lambda x: int(x["volume"]))
        max_vol_5d = int(max_row["volume"])
        spike_multiple = max_vol_5d / avg_vol_30d
        if spike_multiple < min_spike:
            continue

        spike_prev = float(max_row["prev_close"]) or float(max_row["close_price"])
        spike_day_chg_pct = (
            ((float(max_row["close_price"]) - spike_prev) / spike_prev) * 100.0
            if spike_prev > 0
            else 0.0
        )

        # 5-day price change (%)
        close_5d_ago = closes[5] if len(closes) > 5 else (float(last_5[-1]["prev_close"]) or closes[-1])
        pct_change_5d = ((latest_close - close_5d_ago) / close_5d_ago) * 100.0 if close_5d_ago > 0 else 0.0

        if positive_only and (spike_day_chg_pct <= 0 or pct_change_5d < 0):
            continue

        # Delivery trend & breakout/retest observation
        deliv_30 = _mean([float(x["deliv_pct"] or 0.0) for x in srows[:30]])
        deliv_5 = _mean([float(x["deliv_pct"] or 0.0) for x in last_5])
        min_low_5d = min(float(x["low_price"] or x["close_price"]) for x in last_5)
        crossed_above_200 = close_5d_ago < sma_200 <= latest_close
        retested_200 = (not crossed_above_200) and (min_low_5d <= sma_200 * 1.015)

        obs_parts: List[str] = []
        if crossed_above_200:
            obs_parts.append("Fresh 200 DMA breakout")
        elif retested_200:
            obs_parts.append("200 DMA support retest & bounce")
        else:
            obs_parts.append("Holding just above 200 DMA")

        if spike_multiple >= 2.5 and spike_day_chg_pct > 0:
            obs_parts.append("strong positive-day accumulation")
        elif spike_day_chg_pct > 0:
            obs_parts.append("positive price action on spike day")
        else:
            obs_parts.append("mixed/red price action on spike day")

        if deliv_30 > 0 and deliv_5 > deliv_30 * 1.1:
            obs_parts.append(f"higher 5D delivery ({deliv_5:.1f}% vs {deliv_30:.1f}%)")

        shortlisted.append(
            {
                "symbol": sym,
                "companyName": comp_name,
                "latestClose": round(latest_close, 2),
                "sma200": round(sma_200, 2),
                "pctAbove200Dma": round(pct_above_200, 2),
                "maxVol5d": max_vol_5d,
                "avgVol30d": int(round(avg_vol_30d)),
                "spikeMultiple": round(spike_multiple, 2),
                "spikeDate": max_row["trade_date"],
                "spikeDayChgPct": round(spike_day_chg_pct, 2),
                "pctChange5d": round(pct_change_5d, 2),
                "turnoverCrLatest": round(float(srows[0]["turnover_cr"] or 0.0), 2),
                "observationBase": "; ".join(obs_parts),
            }
        )

    # Sort before live enrichment so top spikes get verified first
    shortlisted.sort(key=lambda x: x["spikeMultiple"], reverse=True)
    pre_mcap_count = len(shortlisted)

    # Cap live external enrichment to top 60 candidates per request for snappy UX
    candidates_to_check = shortlisted[:60]
    nse_session = _make_nse_session() if (verify_live and candidates_to_check) else None

    final_rows: List[Dict[str, Any]] = []
    unverified_mcap_count = 0
    excluded_mcap_count = 0
    excluded_corp_count = 0

    for item in candidates_to_check:
        sym = item["symbol"]
        mcap_cr, mcap_source = get_or_fetch_market_cap(sym, session=nse_session, allow_live=verify_live)
        has_corp_flag, corp_flag_text = get_or_fetch_corporate_actions_1y(
            sym, session=nse_session, allow_live=verify_live
        )

        # Market Cap Filter (> min_mcap ₹ Cr)
        if mcap_cr is not None:
            if mcap_cr < min_mcap:
                excluded_mcap_count += 1
                continue
        else:
            unverified_mcap_count += 1
            if verify_live and min_mcap > 0:
                # Strict filter: do not guess or estimate missing market cap when live verification is active
                continue

        # Corporate Action distortion handling
        if has_corp_flag and exclude_corp_action:
            excluded_corp_count += 1
            continue

        obs = item["observationBase"]
        if has_corp_flag:
            obs = f"{obs} | ⚠️ Corp Action Flag (1Y): {corp_flag_text}"

        final_rows.append(
            {
                "symbol": sym,
                "companyName": item["companyName"],
                "marketCapCr": mcap_cr,
                "marketCapSource": mcap_source,
                "latestClose": item["latestClose"],
                "sma200": item["sma200"],
                "pctAbove200Dma": item["pctAbove200Dma"],
                "maxVol5d": item["maxVol5d"],
                "avgVol30d": item["avgVol30d"],
                "spikeMultiple": item["spikeMultiple"],
                "spikeDate": item["spikeDate"],
                "spikeDayChgPct": item["spikeDayChgPct"],
                "pctChange5d": item["pctChange5d"],
                "corpActionFlag": has_corp_flag,
                "corpActionText": corp_flag_text,
                "observation": obs,
            }
        )

    final_rows.sort(key=lambda x: x["spikeMultiple"], reverse=True)
    return {
        "dataDate": latest_date,
        "requestedDate": req_iso or latest_date,
        "availableDates": selectable_dates,
        "tradingDaysAvailable": trading_days_avail,
        "needsMoreHistory": False,
        "totalEqScanned": total_eq_scanned,
        "preMcapMatches": pre_mcap_count,
        "excludedByMcap": excluded_mcap_count,
        "excludedByCorpAction": excluded_corp_count,
        "unverifiedMcapSkipped": unverified_mcap_count if (verify_live and min_mcap > 0) else 0,
        "totalMatches": len(final_rows),
        "rows": final_rows[:limit],
    }


# ---------------------------------------------------------------------------
# FastAPI Application & REST Endpoints
# ---------------------------------------------------------------------------
app = FastAPI(title="NSE Cash Screener Local Server", version="3.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class SettingsPayload(BaseModel):
    data_source: Optional[str] = None
    mcp_server_url: Optional[str] = None
    mcp_auth_token: Optional[str] = None
    lookback_days: Optional[int] = None


@app.get("/")
def serve_home() -> FileResponse:
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend index.html missing.")
    return FileResponse(str(index_file), headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})


@app.get("/api/status")
def api_status() -> Dict[str, Any]:
    conn = get_db()
    try:
        sym_count = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
        eod_syms = conn.execute("SELECT COUNT(DISTINCT symbol) FROM eod_data").fetchone()[0]
        date_stats = conn.execute(
            "SELECT MIN(trade_date) AS min_d, MAX(trade_date) AS max_d, COUNT(DISTINCT trade_date) AS days FROM eod_data"
        ).fetchone()
        all_d_rows = conn.execute("SELECT DISTINCT trade_date FROM eod_data ORDER BY trade_date DESC").fetchall()
        all_d = [r["trade_date"] for r in all_d_rows]
    finally:
        conn.close()
    valid_200 = all_d[: max(0, len(all_d) - 199)] if len(all_d) >= 200 else all_d[:60]
    return {
        "symbolsMasterCount": sym_count,
        "symbolsWithDataCount": eod_syms,
        "earliestDate": date_stats["min_d"],
        "latestDate": date_stats["max_d"],
        "tradingDays": date_stats["days"],
        "readyFor200Dma": (date_stats["days"] or 0) >= 200,
        "availableVolumeDates": valid_200,
        "availableAllDates": all_d[:120],
        "sync": dict(SYNC_STATE),
        "settings": get_settings(),
    }


@app.post("/api/sync")
def api_trigger_sync(lookback_days: int = Query(default=DEFAULT_LOOKBACK_DAYS, ge=5, le=550)) -> Dict[str, Any]:
    if SYNC_STATE["running"]:
        return {"started": False, "message": "Sync already in progress.", "sync": dict(SYNC_STATE)}
    t = threading.Thread(target=run_background_sync, args=(lookback_days,), daemon=True)
    t.start()
    return {"started": True, "message": f"NSE Bhavcopy + Delivery sync ({lookback_days} calendar days) started.", "sync": dict(SYNC_STATE)}


@app.get("/api/sync/status")
def api_sync_status() -> Dict[str, Any]:
    return dict(SYNC_STATE)


@app.get("/api/symbols")
def api_search_symbols(q: str = Query(default=""), limit: int = Query(default=30, ge=1, le=200)) -> Dict[str, Any]:
    settings = get_settings()
    query = q.strip().upper()

    if settings.get("data_source") == "mcp_bridge" and settings.get("mcp_server_url") and query:
        try:
            mcp_res = call_mcp_tool("search_symbols", {"query": query})
            items = mcp_res if isinstance(mcp_res, list) else mcp_res.get("results", mcp_res.get("symbols", []))
            normalized = []
            for item in items[:limit]:
                if isinstance(item, str):
                    normalized.append({"symbol": item, "name": item, "hasData": True})
                elif isinstance(item, dict):
                    sym = item.get("symbol") or item.get("SYMBOL") or ""
                    if sym:
                        normalized.append(
                            {
                                "symbol": sym,
                                "name": item.get("name") or item.get("companyName") or sym,
                                "hasData": True,
                            }
                        )
            if normalized:
                return {"source": "mcp_bridge", "items": normalized}
        except Exception:
            pass

    conn = get_db()
    try:
        if not query:
            rows = conn.execute(
                """
                SELECT s.symbol, s.name, s.is_etf,
                       EXISTS(SELECT 1 FROM eod_data e WHERE e.symbol = s.symbol) AS has_data
                FROM symbols s
                ORDER BY has_data DESC, s.is_etf DESC, s.symbol ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        else:
            like_prefix = f"{query}%"
            like_any = f"%{query}%"
            rows = conn.execute(
                """
                SELECT s.symbol, s.name, s.is_etf,
                       EXISTS(SELECT 1 FROM eod_data e WHERE e.symbol = s.symbol) AS has_data
                FROM symbols s
                WHERE UPPER(s.symbol) LIKE ? OR UPPER(s.name) LIKE ?
                ORDER BY
                    CASE WHEN UPPER(s.symbol) = ? THEN 0
                         WHEN UPPER(s.symbol) LIKE ? THEN 1
                         ELSE 2 END,
                    has_data DESC,
                    s.symbol ASC
                LIMIT ?
                """,
                (like_any, like_any, query, like_prefix, limit),
            ).fetchall()
    finally:
        conn.close()

    return {
        "source": "nse_direct",
        "items": [
            {
                "symbol": r["symbol"],
                "name": r["name"],
                "isEtf": bool(r["is_etf"]),
                "hasData": bool(r["has_data"]),
            }
            for r in rows
        ],
    }


@app.get("/api/analysis/{symbol}")
def api_symbol_analysis(symbol: str, limit: int = Query(default=220, ge=5, le=260)) -> Dict[str, Any]:
    sym = symbol.strip().upper()
    settings = get_settings()

    if settings.get("data_source") == "mcp_bridge" and settings.get("mcp_server_url"):
        try:
            to_d = date.today().strftime("%Y-%m-%d")
            from_d = (date.today() - timedelta(days=int(settings.get("lookback_days", DEFAULT_LOOKBACK_DAYS)))).strftime("%Y-%m-%d")
            mcp_res = call_mcp_tool("get_stock_history", {"symbol": sym, "fromDate": from_d, "toDate": to_d})
            raw_rows = mcp_res if isinstance(mcp_res, list) else mcp_res.get("history", mcp_res.get("data", []))
            if raw_rows:
                converted = []
                for r in raw_rows:
                    vol = _safe_int(r.get("volume", 0))
                    val = _safe_float(r.get("totalTradedValue", 0))
                    close_p = _safe_float(r.get("close", 0))
                    vwap = (val / vol) if (vol > 0 and val > 0) else close_p
                    converted.append(
                        {
                            "trade_date": r.get("date", ""),
                            "prev_close": _safe_float(r.get("prevClose", close_p)),
                            "open_price": _safe_float(r.get("open", close_p)),
                            "high_price": _safe_float(r.get("high", close_p)),
                            "low_price": _safe_float(r.get("low", close_p)),
                            "close_price": close_p,
                            "vwap": vwap,
                            "volume": vol,
                            "turnover_cr": val / 1e7 if val > 0 else (vol * vwap) / 1e7,
                            "no_of_trades": _safe_int(r.get("totalTrades", 0)),
                            "deliv_qty": _safe_int(r.get("deliveryQty", 0)),
                            "deliv_pct": _safe_float(r.get("deliveryPct", 0)),
                        }
                    )
                converted.sort(key=lambda x: x["trade_date"], reverse=True)
                out = compute_symbol_analysis(sym, converted[:limit])
                out["source"] = "mcp_bridge"
                return out
        except Exception:
            pass

    conn = get_db()
    try:
        rows = conn.execute(
            """
            SELECT trade_date, prev_close, open_price, high_price, low_price,
                   close_price, vwap, volume, turnover_cr, no_of_trades,
                   deliv_qty, deliv_pct
            FROM eod_data
            WHERE symbol = ?
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            (sym, limit),
        ).fetchall()
        sym_meta = conn.execute("SELECT name FROM symbols WHERE symbol = ?", (sym,)).fetchone()
    finally:
        conn.close()

    if not rows:
        raise HTTPException(
            status_code=404,
            detail=f"Symbol '{sym}' ke liye local cache me data nahi mila. Pehle 'Sync NSE Data' click karein.",
        )

    out = compute_symbol_analysis(sym, [dict(r) for r in rows])
    out["companyName"] = sym_meta["name"] if sym_meta else sym
    out["source"] = "nse_direct"
    return out


@app.get("/api/jacpots")
def api_jacpots(
    date_str: Optional[str] = Query(default=None, alias="date"),
    days: Optional[str] = Query(default="ALL"),
    q: Optional[str] = Query(default=""),
    limit: int = Query(default=500, ge=10, le=2000),
) -> Dict[str, Any]:
    return compute_market_jacpots(target_date=date_str, days_filter=days, search_q=q, limit=limit)


@app.get("/api/volume-screener")
def api_volume_screener(
    date_str: Optional[str] = Query(default=None, alias="date"),
    min_spike: float = Query(default=2.0, ge=1.0, le=20.0),
    min_pct_200: float = Query(default=0.0, ge=-50.0, le=50.0),
    max_pct_200: float = Query(default=8.0, ge=0.0, le=100.0),
    min_mcap: float = Query(default=500.0, ge=0.0, le=1000000.0),
    positive_only: bool = Query(default=False),
    exclude_corp_action: bool = Query(default=False),
    verify_live: bool = Query(default=True),
    q: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
) -> Dict[str, Any]:
    return compute_volume_200dma_screener(
        target_date=date_str,
        min_spike=min_spike,
        min_pct_200=min_pct_200,
        max_pct_200=max_pct_200,
        min_mcap=min_mcap,
        positive_only=positive_only,
        exclude_corp_action=exclude_corp_action,
        verify_live=verify_live,
        search_q=q,
        limit=limit,
    )



# ---------------------------------------------------------------------------
# NEW (v3): Bullish Harmonic Patterns (XABCD) Screener + Portrait Chart API
# ---------------------------------------------------------------------------
def _fetch_candles_for_symbol(
    symbol: str,
    target_date: Optional[str],
    lookback_bars: int,
) -> Tuple[List[Dict[str, Any]], str]:
    conn = get_db()
    try:
        sym_row = conn.execute("SELECT name FROM symbols WHERE symbol = ?", (symbol,)).fetchone()
        comp_name = sym_row["name"] if sym_row else symbol
        if target_date:
            rows = conn.execute(
                """
                SELECT trade_date, prev_close, open_price, high_price, low_price,
                       close_price, volume, turnover_cr
                FROM eod_data
                WHERE symbol = ? AND trade_date <= ?
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                (symbol, target_date, lookback_bars),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT trade_date, prev_close, open_price, high_price, low_price,
                       close_price, volume, turnover_cr
                FROM eod_data
                WHERE symbol = ?
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                (symbol, lookback_bars),
            ).fetchall()
    finally:
        conn.close()

    candles_asc = [
        {
            "date": r["trade_date"],
            "prevClose": float(r["prev_close"] or r["close_price"]),
            "open": float(r["open_price"] or r["close_price"]),
            "high": float(r["high_price"] or r["close_price"]),
            "low": float(r["low_price"] or r["close_price"]),
            "close": float(r["close_price"]),
            "volume": int(r["volume"] or 0),
            "turnoverCr": float(r["turnover_cr"] or 0.0),
        }
        for r in reversed(rows)
    ]
    return candles_asc, comp_name


def compute_harmonics_screener(
    target_date: Optional[str] = None,
    pattern: str = "ALL",
    status_filter: str = "ALL",
    prz_proximity_pct: float = 5.0,
    fib_tol: float = 0.05,
    lookback_bars: int = 65,
    min_avg_turnover_cr: float = 2.0,
    include_past: bool = False,
    exclude_corp_action: bool = True,
    verify_live_corp: bool = True,
    search_q: str = "",
    limit: int = 60,
) -> Dict[str, Any]:
    conn = get_db()
    try:
        date_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM eod_data ORDER BY trade_date DESC"
        ).fetchall()
        all_dates = [r["trade_date"] for r in date_rows]
        if not all_dates:
            return {
                "dataDate": None,
                "requestedDate": target_date,
                "availableDates": [],
                "tradingDaysAvailable": 0,
                "needsMoreHistory": True,
                "totalEqScanned": 0,
                "totalMatches": 0,
                "patternCounts": {k: 0 for k in PATTERN_SPECS.keys()},
                "rows": [],
            }

        req_iso = _parse_nse_date(target_date) if target_date else None
        dates_up_to = [d for d in all_dates if d <= req_iso] if req_iso else all_dates
        if not dates_up_to:
            return {
                "dataDate": None,
                "requestedDate": req_iso or target_date,
                "availableDates": all_dates[:120],
                "tradingDaysAvailable": 0,
                "needsMoreHistory": True,
                "totalEqScanned": 0,
                "totalMatches": 0,
                "patternCounts": {k: 0 for k in PATTERN_SPECS.keys()},
                "rows": [],
            }

        latest_date = dates_up_to[0]
        trading_days_avail = len(dates_up_to)
        if trading_days_avail < 25:
            return {
                "dataDate": latest_date,
                "requestedDate": req_iso or target_date,
                "availableDates": all_dates[:120],
                "tradingDaysAvailable": trading_days_avail,
                "needsMoreHistory": True,
                "totalEqScanned": 0,
                "totalMatches": 0,
                "patternCounts": {k: 0 for k in PATTERN_SPECS.keys()},
                "rows": [],
            }

        oldest_needed = dates_up_to[min(lookback_bars + 4, trading_days_avail - 1)]
        sym_rows = conn.execute("SELECT symbol, name, is_etf FROM symbols").fetchall()
        sym_meta = {r["symbol"]: (r["name"], int(r["is_etf"] or 0)) for r in sym_rows}

        eod_rows = conn.execute(
            """
            SELECT symbol, trade_date, prev_close, open_price, high_price,
                   low_price, close_price, volume, turnover_cr
            FROM eod_data
            WHERE series = 'EQ' AND trade_date <= ? AND trade_date >= ?
            ORDER BY symbol ASC, trade_date ASC
            """,
            (latest_date, oldest_needed),
        ).fetchall()
    finally:
        conn.close()

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in eod_rows:
        sym = r["symbol"]
        grouped.setdefault(sym, []).append(
            {
                "date": r["trade_date"],
                "prevClose": float(r["prev_close"] or r["close_price"]),
                "open": float(r["open_price"] or r["close_price"]),
                "high": float(r["high_price"] or r["close_price"]),
                "low": float(r["low_price"] or r["close_price"]),
                "close": float(r["close_price"]),
                "volume": int(r["volume"] or 0),
                "turnoverCr": float(r["turnover_cr"] or 0.0),
            }
        )

    q_upper = (search_q or "").strip().upper()
    shortlisted: List[Dict[str, Any]] = []
    total_eq_scanned = 0

    for sym, candles_asc in grouped.items():
        comp_name, is_etf_flag = sym_meta.get(sym, (sym, 0))
        if _is_etf_symbol(sym, comp_name, is_etf_flag):
            continue
        if q_upper and (q_upper not in sym and q_upper not in comp_name.upper()):
            continue
        if len(candles_asc) < 25 or candles_asc[-1]["date"] != latest_date:
            continue

        candles_win = candles_asc[-lookback_bars:]
        avg_turn = _mean([c["turnoverCr"] for c in candles_win])
        if avg_turn < min_avg_turnover_cr:
            continue

        total_eq_scanned += 1
        match = scan_symbol_harmonic(
            symbol=sym,
            company_name=comp_name,
            candles_asc=candles_win,
            pattern_filter=pattern,
            prz_proximity_pct=prz_proximity_pct,
            fib_tol=fib_tol,
            include_past=include_past or (status_filter == "past"),
        )
        if not match:
            continue

        if status_filter == "completed" and not match["status"].startswith("Completed"):
            continue
        if status_filter == "approaching" and match["status"] != "Approaching PRZ":
            continue
        if status_filter == "past" and not match["isPastSetup"]:
            continue

        match["avgTurnoverCr"] = round(avg_turn, 2)
        shortlisted.append(match)

    # Sort cleanest Fibonacci precision first (live setups prioritized over past setups)
    shortlisted.sort(key=lambda x: (1 if x["isPastSetup"] else 0, x["score"]))

    # Verify NSE Corporate Actions (1Y Split/Bonus) on top candidates
    candidates_to_check = shortlisted[: min(len(shortlisted), max(limit + 20, 50))]
    nse_session = _make_nse_session() if (verify_live_corp and candidates_to_check) else None

    final_rows: List[Dict[str, Any]] = []
    excluded_corp = 0
    pattern_counts: Dict[str, int] = {k: 0 for k in PATTERN_SPECS.keys()}

    for item in candidates_to_check:
        has_corp, corp_text = get_or_fetch_corporate_actions_1y(
            item["symbol"], session=nse_session, allow_live=verify_live_corp
        )
        if has_corp and exclude_corp_action:
            excluded_corp += 1
            continue
        item["corpActionFlag"] = has_corp
        item["corpActionText"] = corp_text
        pattern_counts[item["pattern"]] = pattern_counts.get(item["pattern"], 0) + 1
        final_rows.append(item)

    return {
        "dataDate": latest_date,
        "requestedDate": req_iso or latest_date,
        "availableDates": all_dates[:120],
        "tradingDaysAvailable": trading_days_avail,
        "needsMoreHistory": False,
        "totalEqScanned": total_eq_scanned,
        "excludedByCorpAction": excluded_corp,
        "totalMatches": len(final_rows),
        "patternCounts": pattern_counts,
        "rows": final_rows[:limit],
    }


@app.get("/api/harmonics-screener")
def api_harmonics_screener(
    date_str: Optional[str] = Query(default=None, alias="date"),
    pattern: str = Query(default="ALL"),
    status: str = Query(default="ALL"),
    prz_proximity: float = Query(default=5.0, ge=0.5, le=15.0),
    fib_tol: float = Query(default=0.05, ge=0.02, le=0.12),
    lookback_bars: int = Query(default=65, ge=30, le=120),
    min_avg_turnover_cr: float = Query(default=2.0, ge=0.0, le=10000.0),
    include_past: bool = Query(default=False),
    exclude_corp_action: bool = Query(default=True),
    verify_live_corp: bool = Query(default=True),
    q: str = Query(default=""),
    limit: int = Query(default=60, ge=1, le=200),
) -> Dict[str, Any]:
    return compute_harmonics_screener(
        target_date=date_str,
        pattern=pattern,
        status_filter=status,
        prz_proximity_pct=prz_proximity,
        fib_tol=fib_tol,
        lookback_bars=lookback_bars,
        min_avg_turnover_cr=min_avg_turnover_cr,
        include_past=include_past,
        exclude_corp_action=exclude_corp_action,
        verify_live_corp=verify_live_corp,
        search_q=q,
        limit=limit,
    )


@app.get("/api/harmonics/chart/{symbol}")
def api_harmonics_chart(
    symbol: str,
    date_str: Optional[str] = Query(default=None, alias="date"),
    pattern: str = Query(default="ALL"),
    prz_proximity: float = Query(default=5.0, ge=0.5, le=15.0),
    fib_tol: float = Query(default=0.05, ge=0.02, le=0.12),
    lookback_bars: int = Query(default=65, ge=30, le=120),
    include_past: bool = Query(default=False),
    download: bool = Query(default=False),
) -> Response:
    sym = symbol.strip().upper()
    req_iso = _parse_nse_date(date_str) if date_str else None
    candles_asc, comp_name = _fetch_candles_for_symbol(sym, req_iso, lookback_bars)
    if len(candles_asc) < 25:
        raise HTTPException(status_code=404, detail=f"{sym} ke liye sufficient 1D OHLCV data cache me nahi hai.")

    match = scan_symbol_harmonic(
        symbol=sym,
        company_name=comp_name,
        candles_asc=candles_asc,
        pattern_filter=pattern,
        prz_proximity_pct=prz_proximity,
        fib_tol=fib_tol,
        include_past=include_past,
    )
    if not match:
        raise HTTPException(status_code=404, detail=f"{sym} par selected parameters ke saath koi clean Bullish Harmonic pattern nahi mila.")

    png_bytes = render_harmonic_portrait_chart(candles_asc, match)
    headers = {}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{sym}_{match["patternKey"]}_1D.png"'
    return Response(content=png_bytes, media_type="image/png", headers=headers)


@app.post("/api/upload-csv")
async def api_upload_csv(file: UploadFile = File(...)) -> Dict[str, Any]:
    raw_bytes = await file.read()
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    parsed = parse_bhavcopy_full_csv(text)
    if not parsed:
        raise HTTPException(
            status_code=400,
            detail="CSV parse nahi ho paya. Please NSE sec_bhavdata_full CSV format upload karein.",
        )
    count = upsert_eod_rows(parsed)
    return {"uploadedRows": count, "filename": file.filename}


@app.get("/api/settings")
def api_get_settings() -> Dict[str, Any]:
    return get_settings()


@app.post("/api/settings")
def api_save_settings(payload: SettingsPayload) -> Dict[str, Any]:
    return save_settings(payload.model_dump(exclude_none=True))


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


if __name__ == "__main__":
    print(f"Starting NSE Cash Screener Local Server at http://{HOST}:{PORT}")
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
