"""
Bullish Harmonic Patterns (XABCD) Scanner & Portrait TradingView Chart Engine
Supports 5 classic Bullish Harmonic Patterns on 1-Day (Daily) NSE Bhavcopy OHLCV data:
  1. Bullish Gartley  (AB ≈ 0.618 XA, BC = 0.382–0.886 AB, D/PRZ ≈ 0.786 XA)
  2. Bullish Bat      (AB = 0.382–0.50 XA, BC = 0.382–0.886 AB, D/PRZ ≈ 0.886 XA)
  3. Bullish Butterfly(AB ≈ 0.786 XA, BC = 0.382–0.886 AB, D/PRZ = 1.272–1.618 XA)
  4. Bullish Crab     (AB = 0.382–0.618 XA, BC = 0.382–0.886 AB, D/PRZ ≈ 1.618 XA)
  5. Bullish Cypher   (AB = 0.382–0.618 XA, XC = 1.272–1.414 XA, D/PRZ ≈ 0.786 XC)
     Bullish Shark    (BC = 1.13–1.618 AB, D/PRZ = 0.886–1.13 XC)
"""

from __future__ import annotations

import io
import math
from typing import Any, Dict, List, Optional, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, Polygon, Rectangle


# ---------------------------------------------------------------------------
# Pattern Definitions & Fibonacci Verification
# ---------------------------------------------------------------------------
PATTERN_SPECS: Dict[str, Dict[str, Any]] = {
    "Bullish Gartley": {
        "key": "gartley",
        "ab_range": (0.568, 0.668),
        "ab_ideal": 0.618,
        "bc_range": (0.382, 0.886),
        "d_ref": "XA",
        "d_range": (0.736, 0.836),
        "d_ideal": 0.786,
        "d_zone_low_ratio": 0.816,
        "d_zone_high_ratio": 0.756,
        "c_above_a": False,
        "sl_below_x": True,
    },
    "Bullish Bat": {
        "key": "bat",
        "ab_range": (0.352, 0.540),
        "ab_ideal": 0.441,
        "bc_range": (0.382, 0.886),
        "d_ref": "XA",
        "d_range": (0.836, 0.936),
        "d_ideal": 0.886,
        "d_zone_low_ratio": 0.916,
        "d_zone_high_ratio": 0.856,
        "c_above_a": False,
        "sl_below_x": True,
    },
    "Bullish Butterfly": {
        "key": "butterfly",
        "ab_range": (0.736, 0.836),
        "ab_ideal": 0.786,
        "bc_range": (0.382, 0.886),
        "d_ref": "XA",
        "d_range": (1.222, 1.668),
        "d_ideal": 1.272,
        "d_zone_low_ratio": 1.618,
        "d_zone_high_ratio": 1.272,
        "c_above_a": False,
        "sl_below_x": False,
    },
    "Bullish Crab": {
        "key": "crab",
        "ab_range": (0.362, 0.648),
        "ab_ideal": 0.500,
        "bc_range": (0.382, 0.886),
        "d_ref": "XA",
        "d_range": (1.548, 1.688),
        "d_ideal": 1.618,
        "d_zone_low_ratio": 1.668,
        "d_zone_high_ratio": 1.568,
        "c_above_a": False,
        "sl_below_x": False,
    },
    "Bullish Cypher": {
        "key": "cypher",
        "ab_range": (0.362, 0.648),
        "ab_ideal": 0.500,
        "xc_range": (1.242, 1.444),
        "xc_ideal": 1.272,
        "d_ref": "XC",
        "d_range": (0.736, 0.836),
        "d_ideal": 0.786,
        "d_zone_low_ratio": 0.816,
        "d_zone_high_ratio": 0.756,
        "c_above_a": True,
        "sl_below_x": True,
    },
    "Bullish Shark": {
        "key": "shark",
        "ab_range": (0.350, 0.680),
        "ab_ideal": 0.500,
        "bc_range": (1.100, 1.648),
        "bc_ideal": 1.272,
        "d_ref": "XC",
        "d_range": (0.856, 1.160),
        "d_ideal": 0.886,
        "d_zone_low_ratio": 1.130,
        "d_zone_high_ratio": 0.886,
        "c_above_a": True,
        "sl_below_x": False,
    },
}


def _find_swing_pivots(
    candles: List[Dict[str, Any]], order: int = 3
) -> Tuple[List[int], List[int]]:
    """
    Find local swing highs (using high wick) and swing lows (using low wick).
    candles must be ordered chronologically (oldest -> newest).
    """
    n = len(candles)
    highs_idx: List[int] = []
    lows_idx: List[int] = []
    if n < 2 * order + 1:
        return highs_idx, lows_idx

    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]

    for i in range(order, n - order):
        h = highs[i]
        l = lows[i]
        left_h = highs[i - order : i]
        right_h = highs[i + 1 : i + order + 1]
        if h >= max(left_h) and h > max(right_h):
            highs_idx.append(i)

        left_l = lows[i - order : i]
        right_l = lows[i + 1 : i + order + 1]
        if l <= min(left_l) and l < min(right_l):
            lows_idx.append(i)

    # Also allow the last `order` bars' minimum low as a live/recent D candidate
    recent_start = max(order, n - order - 1)
    if recent_start < n:
        min_recent_idx = min(range(recent_start, n), key=lambda k: lows[k])
        if min_recent_idx not in lows_idx:
            lows_idx.append(min_recent_idx)

    return sorted(set(highs_idx)), sorted(set(lows_idx))


def _evaluate_xabcd(
    candles: List[Dict[str, Any]],
    xi: int,
    ai: int,
    bi: int,
    ci: int,
    di: int,
    pattern_filter: str = "ALL",
    prz_proximity_pct: float = 5.0,
    fib_tol: float = 0.05,
    include_past: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Verify exact Fibonacci ratios on wick prices for (X, A, B, C, D) and return
    the cleanest matching Bullish Harmonic pattern, or None if invalid.
    """
    n = len(candles)
    if not (0 <= xi < ai < bi < ci < di < n):
        return None
    # Minimum bar separation so swings aren't 1-bar noise
    if (ai - xi) < 2 or (bi - ai) < 2 or (ci - bi) < 2 or (di - ci) < 2:
        return None

    x_p = candles[xi]["low"]
    a_p = candles[ai]["high"]
    b_p = candles[bi]["low"]
    c_p = candles[ci]["high"]
    d_p = candles[di]["low"]

    if x_p <= 0 or a_p <= x_p or b_p >= a_p or b_p <= x_p or c_p <= b_p or d_p >= c_p:
        return None

    xa = a_p - x_p
    # Require meaningful XA impulse (>= 4% move)
    if (xa / x_p) < 0.04:
        return None

    # Validate no extreme wick violations inside intermediate legs
    # Between X and A, low shouldn't break below X; high shouldn't exceed A
    for k in range(xi + 1, ai):
        if candles[k]["low"] < x_p * 0.995 or candles[k]["high"] > a_p * 1.005:
            return None
    # Between A and B, low shouldn't break below B
    for k in range(ai + 1, bi):
        if candles[k]["low"] < b_p * 0.995:
            return None
    # Between B and C, high shouldn't exceed C; low shouldn't break below B
    for k in range(bi + 1, ci):
        if candles[k]["high"] > c_p * 1.005 or candles[k]["low"] < b_p * 0.995:
            return None
    # Between C and D, low shouldn't break below D
    for k in range(ci + 1, di):
        if candles[k]["low"] < d_p * 0.995:
            return None

    ab = a_p - b_p
    bc = c_p - b_p
    cd = c_p - d_p
    xc = c_p - x_p

    ab_xa = ab / xa
    bc_ab = bc / ab if ab > 0 else 0.0
    xc_xa = xc / xa
    xd_xa = (a_p - d_p) / xa
    cd_xc = cd / xc if xc > 0 else 0.0
    cd_bc = cd / bc if bc > 0 else 0.0

    latest = candles[-1]
    latest_close = latest["close"]
    latest_low = latest["low"]

    # Post-D candles (for checking invalidation and past T1/T2 hit)
    post_d = candles[di + 1 :]
    bars_since_d = (n - 1) - di

    best_match: Optional[Dict[str, Any]] = None
    best_score = 999.0

    extra_tol = max(0.0, fib_tol - 0.05)

    for pname, spec in PATTERN_SPECS.items():
        if pattern_filter != "ALL" and spec["key"] != pattern_filter.lower():
            continue

        # 1. Check C relative to A
        if spec["c_above_a"]:
            if c_p <= a_p:
                continue
        else:
            if c_p > a_p * 1.005:
                continue

        # 2. Check AB/XA
        ab_lo, ab_hi = spec["ab_range"]
        if not (ab_lo - extra_tol <= ab_xa <= ab_hi + extra_tol):
            continue

        # 3. Check BC/AB or XC/XA
        if pname == "Bullish Cypher":
            xc_lo, xc_hi = spec["xc_range"]
            if not (xc_lo - extra_tol <= xc_xa <= xc_hi + extra_tol):
                continue
            mid_ratio_err = abs(xc_xa - spec["xc_ideal"])
        elif pname == "Bullish Shark":
            bc_lo, bc_hi = spec["bc_range"]
            if not (bc_lo - extra_tol <= bc_ab <= bc_hi + extra_tol):
                continue
            mid_ratio_err = abs(bc_ab - spec["bc_ideal"]) * 0.5
        else:
            bc_lo, bc_hi = spec["bc_range"]
            if not (bc_lo - extra_tol <= bc_ab <= bc_hi + extra_tol):
                continue
            mid_ratio_err = 0.0

        # 4. Compute Ideal PRZ price & zone
        if spec["d_ref"] == "XA":
            ideal_prz = a_p - spec["d_ideal"] * xa
            prz_low = a_p - spec["d_zone_low_ratio"] * xa
            prz_high = a_p - spec["d_zone_high_ratio"] * xa
            actual_d_ratio = xd_xa
        else:
            ideal_prz = c_p - spec["d_ideal"] * xc
            prz_low = c_p - spec["d_zone_low_ratio"] * xc
            prz_high = c_p - spec["d_zone_high_ratio"] * xc
            actual_d_ratio = cd_xc

        if ideal_prz <= 0:
            continue
        if prz_low > prz_high:
            prz_low, prz_high = prz_high, prz_low

        # 5. Determine SL / Invalidation level
        if spec["sl_below_x"]:
            sl_price = round(x_p * 0.992, 2)
            sl_label = f"SL < X (₹{x_p:.1f})"
        else:
            sl_price = round(min(d_p, prz_low) * 0.975, 2)
            sl_label = f"SL < D (₹{sl_price:.1f})"

        # Check if SL was violated after D (or on latest bar)
        min_post_d_low = min((c["low"] for c in post_d), default=d_p)
        sl_violated = (min_post_d_low < sl_price) or (latest_close < sl_price)
        if sl_violated:
            continue

        # 6. Compute T1 (38.2% AD) & T2 (61.8% AD) — for Cypher/Shark where C > A, use max(A, C) - D
        anchor_high = max(a_p, c_p) if spec["c_above_a"] else a_p
        ad_span = anchor_high - d_p
        if ad_span <= 0:
            continue
        t1_price = round(d_p + 0.382 * ad_span, 2)
        t2_price = round(d_p + 0.618 * ad_span, 2)

        # 7. Check whether D is Completed (in PRZ) or Approaching PRZ (within prz_proximity_pct)
        d_lo, d_hi = spec["d_range"]
        d_in_ratio = (d_lo - extra_tol <= actual_d_ratio <= d_hi + extra_tol)

        dist_to_prz_pct = ((latest_close - ideal_prz) / ideal_prz) * 100.0
        d_dist_to_prz_pct = abs((d_p - ideal_prz) / ideal_prz) * 100.0

        status = ""
        is_past_setup = False
        peak_price = latest["high"]
        peak_idx = n - 1
        peak_rally_pct = ((latest_close - d_p) / d_p) * 100.0
        t1_hit = False
        t2_hit = False

        if post_d:
            peak_rel = max(range(len(post_d)), key=lambda k: post_d[k]["high"])
            peak_idx = di + 1 + peak_rel
            peak_price = post_d[peak_rel]["high"]
            peak_rally_pct = ((peak_price - d_p) / d_p) * 100.0
            t1_hit = peak_price >= t1_price
            t2_hit = peak_price >= t2_price

        if d_in_ratio:
            if bars_since_d <= 8 and not t2_hit:
                if latest_close > d_p and latest_close >= latest["open"]:
                    status = "Completed (Reversing)"
                else:
                    status = "Completed (At PRZ)"
            elif include_past and bars_since_d > 3 and t1_hit:
                status = "Past Completed (T1 & T2 Hit)" if t2_hit else "Past Completed (T1 Hit)"
                is_past_setup = True
            else:
                continue
        else:
            # Approaching PRZ: D must be very recent (last 3 bars), above PRZ, and within prz_proximity_pct%
            if (
                bars_since_d <= 2
                and d_p > prz_high
                and 0.0 <= dist_to_prz_pct <= prz_proximity_pct
                and latest_low <= ideal_prz * (1.0 + prz_proximity_pct / 100.0)
            ):
                status = "Approaching PRZ"
            else:
                continue

        # 8. Quality score (lower is better)
        ab_err = abs(ab_xa - spec["ab_ideal"])
        d_err = abs(actual_d_ratio - spec["d_ideal"]) if d_in_ratio else (abs(dist_to_prz_pct) / 100.0 + 0.08)
        score = ab_err * 1.2 + d_err * 2.0 + mid_ratio_err * 0.8 + (0.05 if is_past_setup else 0.0)

        if score < best_score:
            best_score = score
            # Build deviation notes in Hinglish
            dev_notes: List[str] = []
            ab_diff = ab_xa - spec["ab_ideal"]
            if abs(ab_diff) <= 0.02:
                dev_notes.append(f"AB/XA ({ab_xa:.3f}) ideal {spec['ab_ideal']:.3f} ke bilkul kareeb hai.")
            else:
                dev_notes.append(f"AB/XA = {ab_xa:.3f} (ideal {spec['ab_ideal']:.3f}, deviation {ab_diff:+.3f}).")

            if pname == "Bullish Cypher":
                dev_notes.append(f"XC/XA = {xc_xa:.3f} (ideal 1.272–1.414 range ke andar).")
                dev_notes.append(f"CD/XC = {cd_xc:.3f} (ideal 0.786).")
            elif pname == "Bullish Shark":
                dev_notes.append(f"BC/AB = {bc_ab:.3f} (ideal 1.13–1.618 Shark extension).")
                dev_notes.append(f"CD/XC = {cd_xc:.3f} (ideal 0.886–1.130 PRZ).")
            else:
                dev_notes.append(f"BC/AB = {bc_ab:.3f} (valid 0.382–0.886 range).")
                dev_notes.append(f"XD/XA = {xd_xa:.3f} (ideal {spec['d_ideal']:.3f}, deviation {xd_xa - spec['d_ideal']:+.3f}).")

            best_match = {
                "pattern": pname,
                "patternKey": spec["key"],
                "status": status,
                "isPastSetup": is_past_setup,
                "score": round(score, 4),
                "pivots": {
                    "X": {"idx": xi, "date": candles[xi]["date"], "price": round(x_p, 2)},
                    "A": {"idx": ai, "date": candles[ai]["date"], "price": round(a_p, 2)},
                    "B": {"idx": bi, "date": candles[bi]["date"], "price": round(b_p, 2)},
                    "C": {"idx": ci, "date": candles[ci]["date"], "price": round(c_p, 2)},
                    "D": {"idx": di, "date": candles[di]["date"], "price": round(d_p, 2)},
                },
                "ratios": {
                    "abXa": round(ab_xa, 3),
                    "abIdeal": spec["ab_ideal"],
                    "bcAb": round(bc_ab, 3),
                    "xcXa": round(xc_xa, 3),
                    "xdXa": round(xd_xa, 3),
                    "cdXc": round(cd_xc, 3),
                    "cdBc": round(cd_bc, 3),
                    "dRef": spec["d_ref"],
                    "dActual": round(actual_d_ratio, 3),
                    "dIdeal": spec["d_ideal"],
                },
                "levels": {
                    "przIdeal": round(ideal_prz, 2),
                    "przLow": round(prz_low, 2),
                    "przHigh": round(prz_high, 2),
                    "distToPrzPct": round(dist_to_prz_pct, 2),
                    "dDistToPrzPct": round(d_dist_to_prz_pct, 2),
                    "sl": sl_price,
                    "slLabel": sl_label,
                    "t1": t1_price,
                    "t2": t2_price,
                    "t1Pct": round(((t1_price - latest_close) / latest_close) * 100.0, 2),
                    "t2Pct": round(((t2_price - latest_close) / latest_close) * 100.0, 2),
                    "t1Hit": t1_hit,
                    "t2Hit": t2_hit,
                    "peakPrice": round(peak_price, 2),
                    "peakDate": candles[peak_idx]["date"],
                    "peakIdx": peak_idx,
                    "peakRallyPct": round(peak_rally_pct, 2),
                },
                "deviationNotes": dev_notes,
            }

    return best_match


def scan_symbol_harmonic(
    symbol: str,
    company_name: str,
    candles_asc: List[Dict[str, Any]],
    pattern_filter: str = "ALL",
    prz_proximity_pct: float = 5.0,
    fib_tol: float = 0.05,
    include_past: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Scan a single stock's chronological daily OHLCV candles (~3 months / 65 trading days)
    for the cleanest Bullish Harmonic Pattern (XABCD).
    """
    n = len(candles_asc)
    if n < 25:
        return None

    # Gather multi-scale swing pivots (order 2, 3, 4) to capture both medium and wider 3M swings
    highs_set = set()
    lows_set = set()
    for order in (2, 3, 4):
        hi_idx, lo_idx = _find_swing_pivots(candles_asc, order=order)
        highs_set.update(hi_idx)
        lows_set.update(lo_idx)

    # Always include the latest bar as a potential D if it's a local low
    lows_set.add(n - 1)
    if n >= 2:
        lows_set.add(n - 2)

    highs = sorted(highs_set)
    lows = sorted(lows_set)

    # Cap combinations gracefully so scan stays blazing fast across 2,000 NSE stocks
    best: Optional[Dict[str, Any]] = None

    # Candidate D indices: recent lows (last 20 bars if include_past else last 10 bars)
    d_min_idx = max(12, n - (28 if include_past else 10))
    d_candidates = [idx for idx in lows if idx >= d_min_idx]

    for di in reversed(d_candidates):
        c_candidates = [idx for idx in highs if 6 <= idx <= di - 2]
        for ci in reversed(c_candidates[-8:]):
            b_candidates = [idx for idx in lows if 4 <= idx <= ci - 2]
            for bi in reversed(b_candidates[-8:]):
                a_candidates = [idx for idx in highs if 2 <= idx <= bi - 2]
                for ai in reversed(a_candidates[-8:]):
                    x_candidates = [idx for idx in lows if 0 <= idx <= ai - 2]
                    for xi in reversed(x_candidates[-6:]):
                        match = _evaluate_xabcd(
                            candles_asc,
                            xi,
                            ai,
                            bi,
                            ci,
                            di,
                            pattern_filter=pattern_filter,
                            prz_proximity_pct=prz_proximity_pct,
                            fib_tol=fib_tol,
                            include_past=include_past,
                        )
                        if match is not None:
                            if best is None or match["score"] < best["score"]:
                                best = match

    if best is None:
        return None

    latest = candles_asc[-1]
    prev_close = latest.get("prevClose") or (candles_asc[-2]["close"] if n >= 2 else latest["close"])
    day_chg_pct = ((latest["close"] - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0
    avg_vol_3m = sum(c["volume"] for c in candles_asc) / max(1, n)
    vol_ratio_3m = latest["volume"] / avg_vol_3m if avg_vol_3m > 0 else 1.0

    # Hinglish price action & volume confirmation text
    body = latest["close"] - latest["open"]
    rng = max(0.01, latest["high"] - latest["low"])
    lower_wick = min(latest["open"], latest["close"]) - latest["low"]
    if body > 0 and lower_wick / rng >= 0.35:
        candle_desc = "Bullish hammer / lower-wick rejection candle dikh rahi hai (buyers PRZ par active)"
    elif body > 0:
        candle_desc = "Positive green closing candle bani hai (bullish reversal follow-through)"
    elif lower_wick / rng >= 0.45:
        candle_desc = "Long lower wick ke saath intraday demand rejection dikh raha hai"
    else:
        candle_desc = "Red/consolidation candle hai — bullish confirmation candle ka wait karein"

    if vol_ratio_3m >= 1.5:
        vol_desc = f"Strong volume confirmation: latest volume ({latest['volume']:,}) 3M average ({int(avg_vol_3m):,}) ka {vol_ratio_3m:.2f}x hai."
    elif vol_ratio_3m >= 1.0:
        vol_desc = f"Healthy volume: latest volume ({latest['volume']:,}) 3M average ({int(avg_vol_3m):,}) ke upar ({vol_ratio_3m:.2f}x) hai."
    else:
        vol_desc = f"Subdued volume: latest volume ({latest['volume']:,}) 3M average ({int(avg_vol_3m):,}) ka {vol_ratio_3m:.2f}x hai — breakout par volume expansion dekhein."

    r = best["ratios"]
    if best["pattern"] == "Bullish Cypher":
        key_fib_str = f"AB={r['abXa']:.3f} XA | XC={r['xcXa']:.3f} XA | CD={r['cdXc']:.3f} XC"
    elif best["pattern"] == "Bullish Shark":
        key_fib_str = f"AB={r['abXa']:.3f} XA | BC={r['bcAb']:.3f} AB | CD={r['cdXc']:.3f} XC"
    else:
        key_fib_str = f"AB={r['abXa']:.3f} XA | BC={r['bcAb']:.3f} AB | XD={r['xdXa']:.3f} XA"

    best.update(
        {
            "symbol": symbol,
            "companyName": company_name,
            "latestDate": latest["date"],
            "latestClose": round(latest["close"], 2),
            "latestOpen": round(latest["open"], 2),
            "latestHigh": round(latest["high"], 2),
            "latestLow": round(latest["low"], 2),
            "dayChgPct": round(day_chg_pct, 2),
            "latestVolume": int(latest["volume"]),
            "avgVol3m": int(round(avg_vol_3m)),
            "volRatio3m": round(vol_ratio_3m, 2),
            "keyFibSummary": key_fib_str,
            "priceActionNote": candle_desc,
            "volumeNote": vol_desc,
        }
    )
    return best


# ---------------------------------------------------------------------------
# Exact Portrait (4:5) TradingView Dark Candlestick Chart Renderer
# ---------------------------------------------------------------------------
def _rects_overlap(r1: Tuple[float, float, float, float], r2: Tuple[float, float, float, float]) -> bool:
    return not (r1[2] < r2[0] or r1[0] > r2[2] or r1[3] < r2[1] or r1[1] > r2[3])


def _place_pill_non_overlapping(
    ax: plt.Axes,
    x: float,
    y: float,
    text: str,
    edge_color: str,
    face_color: str,
    text_color: str,
    placed_boxes: List[Tuple[float, float, float, float]],
    x_span: float,
    y_span: float,
    prefer_dir: int = 1,
    fontsize: float = 8.5,
    ha: str = "center",
    zorder: int = 12,
) -> Tuple[float, float]:
    """
    Place a rounded pill badge with simple bounding-box collision avoidance in data space.
    prefer_dir: +1 pushes upward first, -1 pushes downward first.
    """
    box_w = max(3.0, len(text) * 0.56) * (x_span / 75.0)
    box_h = 0.036 * y_span

    offsets = [0.0, 1.0, -1.0, 2.0, -2.0, 3.0, -3.0, 4.0, -4.0]
    if prefer_dir < 0:
        offsets = [0.0, -1.0, 1.0, -2.0, 2.0, -3.0, 3.0, -4.0, 4.0]

    best_y = y
    for step in offsets:
        cand_y = y + step * box_h * 1.12
        if ha == "center":
            rect = (x - box_w / 2.0, cand_y - box_h / 2.0, x + box_w / 2.0, cand_y + box_h / 2.0)
        elif ha == "right":
            rect = (x - box_w, cand_y - box_h / 2.0, x, cand_y + box_h / 2.0)
        else:
            rect = (x, cand_y - box_h / 2.0, x + box_w, cand_y + box_h / 2.0)

        if not any(_rects_overlap(rect, b) for b in placed_boxes):
            placed_boxes.append(rect)
            best_y = cand_y
            break
    else:
        best_y = y + prefer_dir * box_h * 1.4

    ax.text(
        x,
        best_y,
        text,
        color=text_color,
        fontsize=fontsize,
        fontweight="bold",
        ha=ha,
        va="center",
        zorder=zorder,
        bbox=dict(
            boxstyle="round,pad=0.32,rounding_size=0.35",
            facecolor=face_color,
            edgecolor=edge_color,
            linewidth=1.15,
        ),
    )
    return x, best_y


def render_harmonic_portrait_chart(
    candles_asc: List[Dict[str, Any]],
    match: Dict[str, Any],
) -> bytes:
    """
    Generate a high-resolution vertical/portrait (4:5 mobile-friendly) TradingView
    pure-black candlestick chart PNG with exact harmonic XABCD overlay, pill badges,
    Fibonacci ratio pills, PRZ zone, T1/T2 targets, SL line, and anti-overlap placement.
    """
    n = len(candles_asc)
    piv = match["pivots"]
    rat = match["ratios"]
    lvl = match["levels"]
    is_past = bool(match.get("isPastSetup"))

    # Focus window slightly before X through latest candle + right margin for target pills
    start_idx = max(0, piv["X"]["idx"] - 5)
    view = candles_asc[start_idx:]
    vn = len(view)

    def _vx(orig_idx: int) -> int:
        return orig_idx - start_idx

    xi = _vx(piv["X"]["idx"])
    ai = _vx(piv["A"]["idx"])
    bi = _vx(piv["B"]["idx"])
    ci = _vx(piv["C"]["idx"])
    di = _vx(piv["D"]["idx"])

    xp = piv["X"]["price"]
    ap = piv["A"]["price"]
    bp = piv["B"]["price"]
    cp = piv["C"]["price"]
    dp = piv["D"]["price"]

    # Determine Y bounds cleanly including SL, T1, T2, PRZ, and candles
    all_highs = [c["high"] for c in view] + [lvl["t2"], lvl["przHigh"]]
    all_lows = [c["low"] for c in view] + [lvl["sl"], lvl["przLow"]]
    y_max_raw = max(all_highs)
    y_min_raw = min(all_lows)
    y_range = max(y_max_raw - y_min_raw, y_max_raw * 0.05)
    y_min = y_min_raw - y_range * 0.14
    y_max = y_max_raw + y_range * 0.18
    y_span = y_max - y_min

    right_pad = max(10, int(vn * 0.24))
    x_min = -1.5
    x_max = vn - 1 + right_pad
    x_span = x_max - x_min

    # Portrait 4:5 (8 x 10 in @ 180 DPI -> 1440 x 1800 px)
    fig, ax = plt.subplots(figsize=(8.0, 10.0), dpi=180)
    fig.patch.set_facecolor("#000000")
    ax.set_facecolor("#000000")

    # Adjust subplot margins for header & footer
    fig.subplots_adjust(left=0.04, right=0.88, top=0.895, bottom=0.095)

    # Ultra-subtle dark gridlines
    ax.grid(True, color="#161b22", linestyle="-", linewidth=0.65, alpha=0.85, zorder=0)
    ax.set_axisbelow(True)

    # Spines & right-side price axis
    for sp in ("top", "left"):
        ax.spines[sp].set_visible(False)
    ax.spines["right"].set_color("#222a35")
    ax.spines["bottom"].set_color("#222a35")
    ax.yaxis.tick_right()
    ax.yaxis.set_label_position("right")
    ax.tick_params(axis="y", colors="#94a3b8", labelsize=8.5, length=3)
    ax.tick_params(axis="x", colors="#94a3b8", labelsize=8.0, length=3)

    # 1. Real OHLC Candlesticks (TradingView Teal-Green #089981 & Crimson-Red #f23645)
    candle_w = 0.62
    for i, c in enumerate(view):
        is_bull = c["close"] >= c["open"]
        col = "#089981" if is_bull else "#f23645"
        # Full wick
        ax.plot([i, i], [c["low"], c["high"]], color=col, linewidth=1.05, zorder=2)
        # Candle body
        body_lo = min(c["open"], c["close"])
        body_h = max(abs(c["close"] - c["open"]), y_span * 0.0022)
        rect = Rectangle(
            (i - candle_w / 2.0, body_lo),
            candle_w,
            body_h,
            facecolor=col,
            edgecolor=col,
            linewidth=0.6,
            zorder=3,
        )
        ax.add_patch(rect)

    # 2. Semi-transparent cyan shaded XAB & BCD triangles
    poly_xab = Polygon([(xi, xp), (ai, ap), (bi, bp)], closed=True, facecolor="#00e5ff", alpha=0.12, edgecolor="none", zorder=4)
    poly_bcd = Polygon([(bi, bp), (ci, cp), (di, dp)], closed=True, facecolor="#00e5ff", alpha=0.14, edgecolor="none", zorder=4)
    ax.add_patch(poly_xab)
    ax.add_patch(poly_bcd)

    # Solid cyan X-A-B-C-D lines
    ax.plot(
        [xi, ai, bi, ci, di],
        [xp, ap, bp, cp, dp],
        color="#00e5ff",
        linewidth=1.9,
        zorder=6,
    )

    # Golden dashed diagonals (X-B, A-C, B-D) & Green dashed X-D line
    ax.plot([xi, bi], [xp, bp], color="#f59e0b", linestyle="--", linewidth=1.1, alpha=0.9, zorder=5)
    ax.plot([ai, ci], [ap, cp], color="#f59e0b", linestyle="--", linewidth=1.1, alpha=0.9, zorder=5)
    ax.plot([bi, di], [bp, dp], color="#f59e0b", linestyle="--", linewidth=1.1, alpha=0.9, zorder=5)
    ax.plot([xi, di], [xp, dp], color="#22c55e", linestyle="--", linewidth=1.25, alpha=0.95, zorder=5)

    # White-bordered cyan dots (X, A, B, C) & green dot (D)
    ax.scatter([xi, ai, bi, ci], [xp, ap, bp, cp], s=58, facecolor="#00e5ff", edgecolor="#ffffff", linewidth=1.4, zorder=8)
    ax.scatter([di], [dp], s=72, facecolor="#22c55e", edgecolor="#ffffff", linewidth=1.6, zorder=9)

    placed_boxes: List[Tuple[float, float, float, float]] = []

    # 3. PRZ Zone Box, T1/T2 Targets, SL Line
    prz_x_start = max(di - 2, ci)
    prz_rect = Rectangle(
        (prz_x_start, lvl["przLow"]),
        (x_max - 0.5) - prz_x_start,
        max(lvl["przHigh"] - lvl["przLow"], y_span * 0.012),
        facecolor="#22c55e",
        alpha=0.14,
        edgecolor="#22c55e",
        linestyle=":",
        linewidth=0.9,
        zorder=3,
    )
    ax.add_patch(prz_rect)

    line_x_start = di
    line_x_end = x_max - 0.8

    # T1 & T2 horizontal dashed lines + right-aligned green pills
    t1_txt = f"T1 (38.2%) ₹{lvl['t1']:.1f}" + (" ✓" if (is_past and lvl["t1Hit"]) else "")
    t2_txt = f"T2 (61.8%) ₹{lvl['t2']:.1f}" + (" ✓" if (is_past and lvl["t2Hit"]) else "")

    ax.plot([line_x_start, line_x_end], [lvl["t1"], lvl["t1"]], color="#22c55e", linestyle="--", linewidth=1.05, alpha=0.85, zorder=5)
    ax.plot([line_x_start, line_x_end], [lvl["t2"], lvl["t2"]], color="#10b981", linestyle="--", linewidth=1.05, alpha=0.85, zorder=5)

    _place_pill_non_overlapping(
        ax, line_x_end, lvl["t2"], t2_txt, "#10b981", "#052014", "#6ee7b7",
        placed_boxes, x_span, y_span, prefer_dir=1, fontsize=7.6, ha="right", zorder=11,
    )
    _place_pill_non_overlapping(
        ax, line_x_end, lvl["t1"], t1_txt, "#22c55e", "#052014", "#86efac",
        placed_boxes, x_span, y_span, prefer_dir=1, fontsize=7.6, ha="right", zorder=11,
    )

    # Red dashed SL / Invalidation line
    sl_txt = lvl["slLabel"] + (" — Safe ✓" if is_past else "")
    ax.plot([xi, line_x_end], [lvl["sl"], lvl["sl"]], color="#ef4444", linestyle="--", linewidth=1.15, alpha=0.9, zorder=5)
    _place_pill_non_overlapping(
        ax, line_x_end, lvl["sl"], sl_txt, "#ef4444", "#280909", "#fca5a5",
        placed_boxes, x_span, y_span, prefer_dir=-1, fontsize=7.6, ha="right", zorder=11,
    )

    # 4. Pivot Pill Badges (X, A, B, C cyan-bordered, D green-bordered)
    _place_pill_non_overlapping(
        ax, xi, xp - y_span * 0.042, f"X  {xp:.1f}", "#00e5ff", "#061822", "#e0f2fe",
        placed_boxes, x_span, y_span, prefer_dir=-1, fontsize=8.3, ha="center", zorder=13,
    )
    _place_pill_non_overlapping(
        ax, ai, ap + y_span * 0.042, f"A  {ap:.1f}", "#00e5ff", "#061822", "#e0f2fe",
        placed_boxes, x_span, y_span, prefer_dir=1, fontsize=8.3, ha="center", zorder=13,
    )
    _place_pill_non_overlapping(
        ax, bi, bp - y_span * 0.042, f"B  {bp:.1f}", "#00e5ff", "#061822", "#e0f2fe",
        placed_boxes, x_span, y_span, prefer_dir=-1, fontsize=8.3, ha="center", zorder=13,
    )
    _place_pill_non_overlapping(
        ax, ci, cp + y_span * 0.042, f"C  {cp:.1f}", "#00e5ff", "#061822", "#e0f2fe",
        placed_boxes, x_span, y_span, prefer_dir=1, fontsize=8.3, ha="center", zorder=13,
    )
    _place_pill_non_overlapping(
        ax, di, dp - y_span * 0.048, f"D  {dp:.1f} (PRZ)", "#22c55e", "#052014", "#86efac",
        placed_boxes, x_span, y_span, prefer_dir=-1, fontsize=8.5, ha="center", zorder=14,
    )

    # 5. Fibonacci Ratio Pills on Diagonals
    _place_pill_non_overlapping(
        ax, (xi + bi) / 2.0, (xp + bp) / 2.0, f"AB = {rat['abXa']:.3f}",
        "#f59e0b", "#1c1404", "#fde68a", placed_boxes, x_span, y_span, prefer_dir=-1, fontsize=7.5, ha="center", zorder=12,
    )
    mid_ac_label = f"XC = {rat['xcXa']:.3f}" if match["pattern"] == "Bullish Cypher" else f"BC = {rat['bcAb']:.3f}"
    _place_pill_non_overlapping(
        ax, (ai + ci) / 2.0, (ap + cp) / 2.0, mid_ac_label,
        "#f59e0b", "#1c1404", "#fde68a", placed_boxes, x_span, y_span, prefer_dir=1, fontsize=7.5, ha="center", zorder=12,
    )
    _place_pill_non_overlapping(
        ax, (bi + di) / 2.0, (bp + dp) / 2.0, f"CD/BC = {rat['cdBc']:.2f}",
        "#f59e0b", "#1c1404", "#fde68a", placed_boxes, x_span, y_span, prefer_dir=1, fontsize=7.4, ha="center", zorder=12,
    )

    d_ratio_lbl = f"{'CD/XC' if rat['dRef'] == 'XC' else 'XD'} = {rat['dActual']:.3f} (Ideal {rat['dIdeal']:.3f})"
    _place_pill_non_overlapping(
        ax, (xi + di) / 2.0, (xp + dp) / 2.0, d_ratio_lbl,
        "#22c55e", "#052014", "#86efac", placed_boxes, x_span, y_span, prefer_dir=-1, fontsize=7.7, ha="center", zorder=13,
    )

    # 6. Active Reversal Arrow OR Past Completed Peak Breakout Box
    if is_past:
        pk_i = _vx(lvl["peakIdx"])
        pk_p = lvl["peakPrice"]
        hit_lbl = "T1 & T2 Hit ✓" if lvl["t2Hit"] else ("T1 Hit ✓" if lvl["t1Hit"] else "Rebounded")
        peak_txt = f"Peak: ₹{pk_p:.1f} (+{lvl['peakRallyPct']:.1f}%)\n{hit_lbl}"
        ax.annotate(
            "",
            xy=(pk_i, pk_p),
            xytext=(di, dp),
            arrowprops=dict(arrowstyle="->", color="#22c55e", lw=2.0, ls="-", shrinkA=6, shrinkB=6),
            zorder=10,
        )
        _place_pill_non_overlapping(
            ax, pk_i, pk_p + y_span * 0.06, peak_txt,
            "#22c55e", "#14532d", "#ffffff", placed_boxes, x_span, y_span, prefer_dir=1, fontsize=7.8, ha="center", zorder=15,
        )
    else:
        arrow_top = min(lvl["t1"], dp + y_span * 0.14)
        ax.annotate(
            "",
            xy=(di + 1.5, arrow_top),
            xytext=(di, dp + y_span * 0.01),
            arrowprops=dict(arrowstyle="->,head_width=0.4,head_length=0.55", color="#22c55e", lw=2.3),
            zorder=10,
        )

    # 7. Axis Limits & MM-DD Date Ticks
    ax.set_xlim(x_min, x_max)
    ax.set_ylim(y_min, y_max)

    tick_step = max(1, vn // 7)
    tick_positions = list(range(0, vn, tick_step))
    if (vn - 1) not in tick_positions and (vn - 1 - tick_positions[-1]) >= max(2, tick_step // 2):
        tick_positions.append(vn - 1)
    ax.set_xticks(tick_positions)
    ax.set_xticklabels([view[idx]["date"][5:] for idx in tick_positions], color="#94a3b8", fontsize=8.0)

    # 8. Header & Footer
    title_str = f"{match['symbol']} (1D) — {match['pattern']} ({match['status']})"
    fig.text(0.04, 0.955, title_str, color="#22d3ee", fontsize=12.5, fontweight="bold", ha="left", va="top")

    if is_past:
        sub_str = (
            f"Close: ₹{match['latestClose']:.2f} ({match['dayChgPct']:+.2f}%)  |  "
            f"D Date: {piv['D']['date']}  |  Post-D Peak: +{lvl['peakRallyPct']:.1f}%"
        )
    else:
        sub_str = (
            f"Close: ₹{match['latestClose']:.2f} ({match['dayChgPct']:+.2f}%)  |  "
            f"Vol: {match['volRatio3m']:.2f}x 3M Avg  |  Date: {match['latestDate']}"
        )
    fig.text(0.04, 0.922, sub_str, color="#94a3b8", fontsize=9.0, ha="left", va="top")

    footer_str = "Source: NSE Bhavcopy EOD Data (1-Day TF) | Educational Chart Study Only (Not Investment Advice)"
    fig.text(0.04, 0.025, footer_str, color="#64748b", fontsize=7.6, ha="left", va="bottom")

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=180, facecolor="#000000")
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()
