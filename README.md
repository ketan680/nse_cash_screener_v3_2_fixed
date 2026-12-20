# NSE Cash Screener — Local Live Edition v3 (Bullish Harmonics + Volume Spike + 200 DMA)

Aapki Excel **Cash Screener** workbook (`Analysis` + `Jacpots`) ka local live web version, ab **Volume Spike + Near 200 DMA** aur naye **Bullish Harmonic Patterns (XABCD)** scanner + Portrait TradingView Candlestick Charts ke saath.

## New in v3 — Bullish Harmonic Patterns (XABCD) Scanner
- **5 Classic Bullish Harmonic Patterns (1-Day TF, Last 3 Months Real OHLCV)**:
  1. **Bullish Gartley** (`AB ≈ 0.618 XA`, `BC = 0.382–0.886 AB`, `D/PRZ ≈ 0.786 XA`)
  2. **Bullish Bat** (`AB = 0.382–0.50 XA`, `BC = 0.382–0.886 AB`, `D/PRZ ≈ 0.886 XA`)
  3. **Bullish Butterfly** (`AB ≈ 0.786 XA`, `BC = 0.382–0.886 AB`, `D/PRZ = 1.272–1.618 XA`)
  4. **Bullish Crab** (`AB = 0.382–0.618 XA`, `BC = 0.382–0.886 AB`, `D/PRZ ≈ 1.618 XA`)
  5. **Bullish Cypher / Shark** (Cypher: `AB = 0.382–0.618 XA`, `XC = 1.272–1.414 XA`, `D/PRZ ≈ 0.786 XC` | Shark: `BC = 1.13–1.618 AB`, `D/PRZ = 0.886–1.13 XC`)
- **Strict Verification & Status Rules**: Sirf wahi stocks shortlist hote hain jo abhi Point `D` (PRZ) par complete/reverse ho rahe hain ya PRZ ke 5% ke andar approach kar rahe hain (optional toggle for Past Completed T1/T2 Hit setups). Har shortlisted stock par NSE 1-Year Corporate Action (Split/Bonus) check hota hai.
- **Exact Portrait (4:5) TradingView Dark Candlestick Chart**: Pure black (`#000000`) background, teal-green (`#089981`) & crimson-red (`#f23645`) real OHLC candlesticks, cyan XAB/BCD triangles, pill badges with exact wick prices, golden Fibonacci diagonal pills, green PRZ zone, T1/T2 targets, red SL line, aur anti-overlap placement — directly viewable & downloadable as high-res PNG.
- **Detailed Hinglish Chart Description**: Exact `X, A, B, C, D` dates & wick prices (one-click copy for TradingView), Actual vs Ideal Fibonacci ratio deviation notes, latest candle price action & 3M avg volume confirmation, aur PRZ / SL / T1 / T2 levels.

## Also Included from v2
- **Volume Spike (5D vs 30D Avg) + Near & Above 200 DMA** tab with Market Cap (`> ₹500 Cr`) & Corporate Action verification.
- **Analysis (Excel View)** & **Jacpots Scanner** tabs with click-to-sort **Low → High / High → Low** across numeric columns and historical **Scan Date** backtesting.

## Quick Start (Windows)
1. Is ZIP file ko apne `nse_cash_screener_local` folder me extract karein (purane files replace ho jayenge; aapka `cache/nse_bhavcopy.db` safe rahega).
2. **`run_screener.bat`** par double-click karein (dependencies including `matplotlib` automatically `.venv` me install ho jayengi).
3. App me **`Sync 200D+ Data (320D)`** click karein (Harmonic scan ke liye minimum 3 months / 65 trading days aur 200 DMA ke liye 200+ trading days).
4. **Bullish Harmonics (XABCD)** tab kholein aur **Run Harmonic Scan** click karein.

> **Disclaimer**: Yeh tool sirf educational aur informational chart study ke liye hai. Koi bhi investment decision lene se pehle SEBI-registered investment advisor se salah lein.
