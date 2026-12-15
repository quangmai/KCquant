"""Multi-timeframe Mean Reversion signal engine for KC Coffee 'C' (KCH27).

Combines two complementary layers built exclusively from CQG Desktop data:
1. Intraday 15m Mean Reversion (tactical entry):
   - 15m Bollinger %B (20, 2)
   - 15m Wilder RSI (9)
   - Session Fair-Value Anchor (CQG VWAP when available, else Session Mean/TWAP) & Z-score
   - Failed PDH / PDL liquidity sweep detector
   - H27/K27 calendar spread divergence confirmation
2. Daily Swing Mean Reversion (macro bias & trend-day filter):
   - Daily ADX(10) regime filter (stand aside on runaway trend days)
   - Daily Bollinger %B (20, 2) & distance to 20-DMA in ATR(10) multiples
   - Daily Wilder RSI (9)
   - Uses live CQG Daily study readouts when present, with automatic local
     daily OHLC persistence (`output/monitor/kc_daily_ohlc_kch27.csv`).
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
NY_TZ = ZoneInfo("America/New_York")


def get_default_daily_ohlc_csv(contract: str = "KCH27") -> Path:
    clean = contract.replace(".NYB", "").strip().lower()
    p = ROOT / "output" / "monitor" / f"kc_daily_ohlc_{clean}.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------------------
# Pure Technical Indicator Helpers (Wilder / CQG conventions)
# ---------------------------------------------------------------------------

def compute_rsi(closes: pd.Series, period: int = 9) -> float | None:
    """Compute Wilder's RSI for the latest bar."""
    s = pd.to_numeric(closes, errors="coerce").dropna().reset_index(drop=True)
    if len(s) < period + 1:
        return None
    delta = s.diff().dropna()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)

    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()

    last_gain = float(avg_gain.iloc[-1])
    last_loss = float(avg_loss.iloc[-1])
    if last_loss == 0.0:
        return 100.0 if last_gain > 0 else 50.0
    rs = last_gain / last_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 1)


def compute_bollinger_pct_b(
    closes: pd.Series,
    period: int = 20,
    num_std: float = 2.0,
    min_periods: int = 10,
) -> tuple[float | None, float | None, float | None, float | None]:
    """Return (pct_b, mid, upper, lower) for the latest bar."""
    s = pd.to_numeric(closes, errors="coerce").dropna().reset_index(drop=True)
    if len(s) < min_periods:
        return None, None, None, None
    window = s.tail(period)
    mid = float(window.mean())
    std = float(window.std(ddof=0))
    if std <= 1e-9:
        return 0.5, round(mid, 2), round(mid, 2), round(mid, 2)
    upper = mid + num_std * std
    lower = mid - num_std * std
    last = float(s.iloc[-1])
    pct_b = (last - lower) / (upper - lower)
    return round(pct_b, 2), round(mid, 2), round(upper, 2), round(lower, 2)


def compute_atr(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    period: int = 10,
) -> float | None:
    """Compute Wilder's Average True Range (ATR)."""
    df = pd.DataFrame({
        "h": pd.to_numeric(high, errors="coerce"),
        "l": pd.to_numeric(low, errors="coerce"),
        "c": pd.to_numeric(close, errors="coerce"),
    }).dropna().reset_index(drop=True)
    if len(df) < max(3, period):
        return None
    prev_c = df["c"].shift(1)
    tr = pd.concat([
        df["h"] - df["l"],
        (df["h"] - prev_c).abs(),
        (df["l"] - prev_c).abs(),
    ], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1.0 / period, min_periods=min(period, len(df)), adjust=False).mean()
    val = float(atr.iloc[-1])
    return round(val, 2) if np.isfinite(val) and val > 0 else None


def compute_adx(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    period: int = 10,
) -> float | None:
    """Compute Wilder's ADX (trend strength filter: < 25 range, >= 28 trend)."""
    df = pd.DataFrame({
        "h": pd.to_numeric(high, errors="coerce"),
        "l": pd.to_numeric(low, errors="coerce"),
        "c": pd.to_numeric(close, errors="coerce"),
    }).dropna().reset_index(drop=True)
    if len(df) < period + 2:
        return None

    up_move = df["h"].diff()
    down_move = -df["l"].diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    prev_c = df["c"].shift(1)
    tr = pd.concat([
        df["h"] - df["l"],
        (df["h"] - prev_c).abs(),
        (df["l"] - prev_c).abs(),
    ], axis=1).max(axis=1)

    alpha = 1.0 / period
    atr_s = tr.ewm(alpha=alpha, min_periods=period, adjust=False).mean()
    plus_di = 100.0 * pd.Series(plus_dm).ewm(alpha=alpha, min_periods=period, adjust=False).mean() / atr_s.replace(0, np.nan)
    minus_di = 100.0 * pd.Series(minus_dm).ewm(alpha=alpha, min_periods=period, adjust=False).mean() / atr_s.replace(0, np.nan)

    denom = (plus_di + minus_di).replace(0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / denom
    adx = dx.ewm(alpha=alpha, min_periods=min(period, len(dx.dropna())), adjust=False).mean()
    val = adx.iloc[-1]
    return round(float(val), 1) if pd.notna(val) and np.isfinite(val) else None


# ---------------------------------------------------------------------------
# Daily OHLC Persistence (built from CQG intraday history + live quote)
# ---------------------------------------------------------------------------

def update_daily_ohlc_history(
    intraday_df: pd.DataFrame | None = None,
    live_price: float | None = None,
    contract: str = "KCH27",
    daily_csv: Path | None = None,
    today_str: str | None = None,
) -> pd.DataFrame:
    """Merge persisted daily OHLC with intraday CQG bars and live price."""
    path = daily_csv or get_default_daily_ohlc_csv(contract)
    col_key = contract.replace(".NYB", "").strip().lower()
    cols = ["date", "open", "high", "low", "close"]

    existing = pd.DataFrame(columns=cols)
    if path.exists() and path.stat().st_size > 0:
        try:
            existing = pd.read_csv(path)
            existing = existing[[c for c in cols if c in existing.columns]]
        except Exception as e:
            logger.warning(f"Could not read daily OHLC CSV {path}: {e}")
            existing = pd.DataFrame(columns=cols)

    records: dict[str, dict] = {}
    for _, row in existing.iterrows():
        d = str(row["date"])[:10]
        try:
            records[d] = {
                "date": d,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
            }
        except (ValueError, TypeError):
            continue

    if intraday_df is not None and not intraday_df.empty and "datetime_ny" in intraday_df.columns and col_key in intraday_df.columns:
        tmp = intraday_df[["datetime_ny", col_key]].copy()
        tmp[col_key] = pd.to_numeric(tmp[col_key], errors="coerce")
        tmp = tmp.dropna(subset=[col_key])
        tmp = tmp[tmp[col_key] > 50.0]  # Guard against obvious zero/parse glitches
        tmp["date"] = tmp["datetime_ny"].astype(str).str.slice(0, 10)
        tmp = tmp.sort_values("datetime_ny")

        for d, grp in tmp.groupby("date"):
            vals = grp[col_key].astype(float)
            o_val = round(float(vals.iloc[0]), 2)
            h_val = round(float(vals.max()), 2)
            l_val = round(float(vals.min()), 2)
            c_val = round(float(vals.iloc[-1]), 2)
            if d in records:
                records[d]["high"] = round(max(records[d]["high"], h_val), 2)
                records[d]["low"] = round(min(records[d]["low"], l_val), 2)
                records[d]["close"] = c_val
            else:
                records[d] = {
                    "date": d,
                    "open": o_val,
                    "high": h_val,
                    "low": l_val,
                    "close": c_val,
                }

    if live_price is not None and live_price > 50.0:
        t_date = today_str or datetime.now(NY_TZ).strftime("%Y-%m-%d")
        lp = round(float(live_price), 2)
        if t_date in records:
            records[t_date]["high"] = round(max(records[t_date]["high"], lp), 2)
            records[t_date]["low"] = round(min(records[t_date]["low"], lp), 2)
            records[t_date]["close"] = lp
        else:
            records[t_date] = {
                "date": t_date,
                "open": lp,
                "high": lp,
                "low": lp,
                "close": lp,
            }

    if not records:
        return pd.DataFrame(columns=cols)

    out_df = pd.DataFrame(sorted(records.values(), key=lambda r: r["date"])).tail(120).reset_index(drop=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        out_df.to_csv(path, index=False)
    except Exception as e:
        logger.warning(f"Could not persist daily OHLC CSV {path}: {e}")
    return out_df


# ---------------------------------------------------------------------------
# Layer 1: Intraday 15m Mean Reversion Evaluator
# ---------------------------------------------------------------------------

def evaluate_intraday_mr(
    intraday_df: pd.DataFrame,
    live_price: float | None = None,
    prev_day_range: dict | None = None,
    contract: str = "KCH27",
    interval_minutes: int = 15,
    cqg_studies: dict | None = None,
) -> dict:
    """Evaluate Intraday 15m Mean Reversion confluence score (0-4)."""
    col_key = contract.replace(".NYB", "").strip().lower()
    studies = cqg_studies or {}

    empty_res = {
        "signal": "NEUTRAL",
        "direction": "NEUTRAL",
        "score": 0,
        "max_score": 4,
        "rsi_9": None,
        "pct_b": None,
        "anchor": None,
        "anchor_label": "Mean",
        "z_score": None,
        "sweep": None,
        "hk_div": None,
        "target": None,
        "reasons": [],
    }
    if intraday_df is None or intraday_df.empty or col_key not in intraday_df.columns:
        return empty_res

    df = intraday_df.copy()
    df["dt"] = pd.to_datetime(df["datetime_ny"], errors="coerce")
    df[col_key] = pd.to_numeric(df[col_key], errors="coerce")
    df = df.dropna(subset=["dt", col_key]).sort_values("dt").reset_index(drop=True)
    df = df[df[col_key] > 50.0]
    if df.empty:
        return empty_res

    # Resample full history to 15m bars for RSI(9) & BBnds %B(20, 2)
    df_15m = (
        df.set_index("dt")[[col_key]]
        .resample(f"{interval_minutes}min")
        .last()
        .dropna()
    )
    closes_15m = df_15m[col_key]
    current_price = float(live_price) if (live_price is not None and live_price > 50.0) else float(closes_15m.iloc[-1])

    rsi_9 = studies.get("rsi") if studies.get("rsi") is not None else compute_rsi(closes_15m, period=9)
    pct_b_calc, bb_mid, _, _ = compute_bollinger_pct_b(closes_15m, period=20, num_std=2.0, min_periods=10)
    pct_b = studies.get("pct_b") if studies.get("pct_b") is not None else pct_b_calc

    # Isolate latest trading session for Session Mean/VWAP, Z-score, PDH/PDL sweep, and H/K divergence
    latest_date = df["dt"].iloc[-1].strftime("%Y-%m-%d")
    df_today = df[df["dt"].dt.strftime("%Y-%m-%d") == latest_date].copy()
    reg_today = df_today[(df_today["dt"].dt.hour > 4) | ((df_today["dt"].dt.hour == 4) & (df_today["dt"].dt.minute >= 15))]
    if not reg_today.empty:
        df_today = reg_today.reset_index(drop=True)

    df_today_15m = (
        df_today.set_index("dt")[[c for c in [col_key, "spread_hk"] if c in df_today.columns]]
        .resample(f"{interval_minutes}min")
        .last()
        .dropna(subset=[col_key])
    )

    session_prices = df_today_15m[col_key].astype(float)
    session_mean = round(float(session_prices.mean()), 2) if len(session_prices) > 0 else None
    session_std = float(session_prices.std(ddof=0)) if len(session_prices) >= 3 else 0.0

    cqg_vwap = studies.get("vwap")
    if cqg_vwap is not None and cqg_vwap > 50.0:
        anchor = round(float(cqg_vwap), 2)
        anchor_label = "VWAP"
    else:
        anchor = session_mean
        anchor_label = "Mean"

    z_score = None
    if anchor is not None and session_std >= 0.05:
        z_score = round((current_price - anchor) / session_std, 2)

    # Failed PDH / PDL Sweep detection
    sweep = None
    pdh = float(prev_day_range["high"]) if prev_day_range and prev_day_range.get("high") else None
    pdl = float(prev_day_range["low"]) if prev_day_range and prev_day_range.get("low") else None
    pdc = float(prev_day_range["close"]) if prev_day_range and prev_day_range.get("close") else None

    hod = float(session_prices.max()) if len(session_prices) > 0 else current_price
    lod = float(session_prices.min()) if len(session_prices) > 0 else current_price
    if len(session_prices) >= 2:
        if pdh is not None and hod > pdh and current_price <= pdh:
            sweep = "BEAR_SWEEP"
        elif pdl is not None and lod < pdl and current_price >= pdl:
            sweep = "BULL_SWEEP"

    # H27/K27 Spread Divergence confirmation
    hk_div = None
    if "spread_hk" in df_today_15m.columns and len(df_today_15m) >= 3:
        hk_series = pd.to_numeric(df_today_15m["spread_hk"], errors="coerce").dropna()
        if len(hk_series) >= 3:
            hk_open = float(hk_series.iloc[0])
            hk_now = float(hk_series.iloc[-1])
            hod = float(session_prices.max())
            lod = float(session_prices.min())
            rng = hod - lod
            if rng >= 0.50:
                pos_in_day = (current_price - lod) / rng
                if pos_in_day >= 0.75 and (hk_now - hk_open) <= -0.15:
                    hk_div = "BEAR_DIV"
                elif pos_in_day <= 0.25 and (hk_now - hk_open) >= 0.15:
                    hk_div = "BULL_DIV"

    # Score LONG FADE (oversold bounce) vs SHORT FADE (overbought pullback)
    long_reasons: list[str] = []
    short_reasons: list[str] = []

    if pct_b is not None:
        if pct_b <= 0.10:
            long_reasons.append(f"%B {pct_b:.2f}")
        elif pct_b >= 0.90:
            short_reasons.append(f"%B {pct_b:.2f}")

    if rsi_9 is not None:
        if rsi_9 <= 30.0:
            long_reasons.append(f"RSI {rsi_9:.0f}")
        elif rsi_9 >= 70.0:
            short_reasons.append(f"RSI {rsi_9:.0f}")

    if z_score is not None:
        if z_score <= -1.5:
            long_reasons.append(f"{z_score:+.1f}σ")
        elif z_score >= 1.5:
            short_reasons.append(f"{z_score:+.1f}σ")

    if sweep == "BULL_SWEEP" or hk_div == "BULL_DIV":
        tag = "PDL Sweep" if sweep == "BULL_SWEEP" else "H/K Div"
        long_reasons.append(tag)
    if sweep == "BEAR_SWEEP" or hk_div == "BEAR_DIV":
        tag = "PDH Sweep" if sweep == "BEAR_SWEEP" else "H/K Div"
        short_reasons.append(tag)

    long_score = len(long_reasons)
    short_score = len(short_reasons)

    if long_score > short_score and long_score >= 2:
        direction = "LONG"
        score = long_score
        reasons = long_reasons
        signal = "LONG FADE" if score >= 3 else "WATCH LONG"
    elif short_score > long_score and short_score >= 2:
        direction = "SHORT"
        score = short_score
        reasons = short_reasons
        signal = "SHORT FADE" if score >= 3 else "WATCH SHORT"
    else:
        direction = "NEUTRAL"
        score = max(long_score, short_score)
        reasons = long_reasons if long_score >= short_score else short_reasons
        signal = "NEUTRAL"

    # Choose closest fair-value target in the direction of reversion
    target = anchor
    candidates = [v for v in (anchor, pdc, bb_mid) if v is not None]
    if direction == "LONG":
        above = [v for v in candidates if v > current_price]
        target = min(above) if above else anchor
    elif direction == "SHORT":
        below = [v for v in candidates if v < current_price]
        target = max(below) if below else anchor

    return {
        "signal": signal,
        "direction": direction,
        "score": score,
        "max_score": 4,
        "entry": round(float(current_price), 2),
        "hod": round(float(hod), 2),
        "lod": round(float(lod), 2),
        "session_std": round(float(session_std), 3),
        "rsi_9": rsi_9,
        "pct_b": pct_b,
        "anchor": anchor,
        "anchor_label": anchor_label,
        "z_score": z_score,
        "sweep": sweep,
        "hk_div": hk_div,
        "target": round(float(target), 2) if target is not None else None,
        "reasons": reasons,
    }


# ---------------------------------------------------------------------------
# Layer 2: Daily Swing Mean Reversion Evaluator
# ---------------------------------------------------------------------------

def evaluate_daily_mr(
    daily_df: pd.DataFrame,
    live_price: float | None = None,
    cqg_studies: dict | None = None,
) -> dict:
    """Evaluate Daily Swing Mean Reversion & ADX trend-day regime filter (0-3)."""
    studies = cqg_studies or {}
    empty_res = {
        "signal": "NEUTRAL",
        "direction": "NEUTRAL",
        "regime": "UNKNOWN",
        "score": 0,
        "max_score": 3,
        "rsi_9": None,
        "pct_b": None,
        "adx_10": None,
        "atr_10": None,
        "sma_20": None,
        "dist_atr": None,
        "bars_count": 0,
        "target": None,
    }
    if (daily_df is None or daily_df.empty) and not studies:
        return empty_res

    bars_count = len(daily_df) if daily_df is not None else 0
    closes = daily_df["close"] if (daily_df is not None and "close" in daily_df.columns) else pd.Series(dtype=float)
    highs = daily_df["high"] if (daily_df is not None and "high" in daily_df.columns) else pd.Series(dtype=float)
    lows = daily_df["low"] if (daily_df is not None and "low" in daily_df.columns) else pd.Series(dtype=float)

    current_price = float(live_price) if (live_price is not None and live_price > 50.0) else (
        float(closes.iloc[-1]) if len(closes) > 0 else None
    )

    rsi_9 = studies.get("rsi") if studies.get("rsi") is not None else compute_rsi(closes, period=9)
    pct_b_calc, sma_20, _, _ = compute_bollinger_pct_b(closes, period=20, num_std=2.0, min_periods=10)
    pct_b = studies.get("pct_b") if studies.get("pct_b") is not None else pct_b_calc
    atr_10 = studies.get("atr") if studies.get("atr") is not None else compute_atr(highs, lows, closes, period=10)
    adx_10 = studies.get("adx") if studies.get("adx") is not None else compute_adx(highs, lows, closes, period=10)

    dist_atr = None
    if current_price is not None and sma_20 is not None and atr_10 is not None and atr_10 > 0:
        dist_atr = round((current_price - sma_20) / atr_10, 2)

    if adx_10 is None:
        regime = "RANGE" if bars_count >= 10 else "WARMING"
    elif adx_10 >= 28.0:
        regime = "TREND"
    else:
        regime = "RANGE"

    long_score = 0
    short_score = 0

    if pct_b is not None:
        if pct_b <= 0.10:
            long_score += 1
        elif pct_b >= 0.90:
            short_score += 1

    if rsi_9 is not None:
        if rsi_9 <= 30.0:
            long_score += 1
        elif rsi_9 >= 70.0:
            short_score += 1

    if dist_atr is not None:
        if dist_atr <= -1.2:
            long_score += 1
        elif dist_atr >= 1.2:
            short_score += 1

    if long_score > short_score and long_score >= 1:
        direction = "LONG"
        score = long_score
    elif short_score > long_score and short_score >= 1:
        direction = "SHORT"
        score = short_score
    else:
        direction = "NEUTRAL"
        score = 0

    if regime == "TREND" and score >= 2:
        signal = "NO FADE (Trend)"
    elif score >= 2:
        signal = "SWING LONG" if direction == "LONG" else "SWING SHORT"
    elif score == 1:
        signal = "WATCH LONG" if direction == "LONG" else "WATCH SHORT"
    else:
        signal = "NEUTRAL"

    return {
        "signal": signal,
        "direction": direction,
        "regime": regime,
        "score": score,
        "max_score": 3,
        "rsi_9": rsi_9,
        "pct_b": pct_b,
        "adx_10": adx_10,
        "atr_10": atr_10,
        "sma_20": sma_20,
        "dist_atr": dist_atr,
        "bars_count": bars_count,
        "target": sma_20,
    }


# ---------------------------------------------------------------------------
# Execution Guardrails: Stop / Target / R:R Filter
# ---------------------------------------------------------------------------

def build_mr_trade_plan(
    timeframe: str,
    direction: str,
    entry: float | None,
    target: float | None,
    *,
    hod: float | None = None,
    lod: float | None = None,
    daily_atr: float | None = None,
    session_std: float | None = None,
    daily_regime: str = "RANGE",
    min_rr: float = 1.5,
    min_reward_cents: float = 0.40,
) -> dict | None:
    """Build Stop / Target / R:R execution guardrail for an active fade setup."""
    if direction not in ("LONG", "SHORT") or entry is None or target is None:
        return None

    e = float(entry)
    t = float(target)
    if timeframe == "15m":
        atr_buf = (0.25 * float(daily_atr)) if (daily_atr and daily_atr > 0) else 1.10
        std_buf = float(session_std) if (session_std and session_std > 0) else 0.75
        buf = max(0.60, min(atr_buf, max(std_buf, 0.85)))
        if direction == "SHORT":
            extreme = max(e, float(hod) if hod is not None else e)
            stop = round(extreme + buf, 2)
        else:
            extreme = min(e, float(lod) if lod is not None else e)
            stop = round(extreme - buf, 2)
    else:
        buf = float(daily_atr) if (daily_atr and daily_atr > 0) else 4.0
        stop = round(e + buf, 2) if direction == "SHORT" else round(e - buf, 2)

    reward = round((e - t) if direction == "SHORT" else (t - e), 2)
    risk = round((stop - e) if direction == "SHORT" else (e - stop), 2)
    rr = round(reward / risk, 2) if (risk > 0.05 and reward > 0) else 0.0

    skip_reason = None
    if daily_regime == "TREND":
        skip_reason = "Trend Day (Daily ADX >= 28)"
    elif reward < min_reward_cents:
        skip_reason = f"Too close to mean ({reward:.2f}¢)"
    elif rr < min_rr:
        skip_reason = f"Low R:R ({rr:.1f}R < {min_rr:.1f}R)"

    return {
        "timeframe": timeframe,
        "direction": direction,
        "entry": round(e, 2),
        "target": round(t, 2),
        "stop": stop,
        "reward_cents": max(0.0, reward),
        "risk_cents": max(0.0, risk),
        "rr": rr,
        "actionable": skip_reason is None,
        "skip_reason": skip_reason,
    }


# ---------------------------------------------------------------------------
# Unified Multi-Timeframe Entrypoint
# ---------------------------------------------------------------------------

def evaluate_mean_reversion(
    live_price: float | None = None,
    prev_day_range: dict | None = None,
    intraday_csv: Path | None = None,
    daily_csv: Path | None = None,
    contract: str = "KCH27",
    cqg_studies_15m: dict | None = None,
    cqg_studies_daily: dict | None = None,
    min_rr: float = 1.5,
) -> dict:
    """Compute both Intraday 15m and Daily Swing Mean Reversion signals with R:R guardrails."""
    csv_path = intraday_csv or (ROOT / "output" / "monitor" / "kc_cqg_intraday_5m.csv")
    intraday_df = pd.DataFrame()
    if csv_path.exists() and csv_path.stat().st_size > 0:
        try:
            intraday_df = pd.read_csv(csv_path)
        except Exception as e:
            logger.warning(f"Could not load intraday CSV for mean reversion: {e}")

    daily_df = update_daily_ohlc_history(
        intraday_df=intraday_df,
        live_price=live_price,
        contract=contract,
        daily_csv=daily_csv,
    )

    intraday = evaluate_intraday_mr(
        intraday_df=intraday_df,
        live_price=live_price,
        prev_day_range=prev_day_range,
        contract=contract,
        cqg_studies=cqg_studies_15m,
    )
    daily = evaluate_daily_mr(
        daily_df=daily_df,
        live_price=live_price,
        cqg_studies=cqg_studies_daily,
    )

    # Attach execution plan (Entry / Target / Stop / R:R) when a fade signal triggers
    intraday["plan"] = None
    if intraday["score"] >= 3 and intraday["direction"] in ("LONG", "SHORT"):
        intraday["plan"] = build_mr_trade_plan(
            timeframe="15m",
            direction=intraday["direction"],
            entry=intraday.get("entry") or live_price,
            target=intraday.get("target"),
            hod=intraday.get("hod"),
            lod=intraday.get("lod"),
            daily_atr=daily.get("atr_10"),
            session_std=intraday.get("session_std"),
            daily_regime=daily.get("regime", "RANGE"),
            min_rr=min_rr,
        )

    daily["plan"] = None
    if daily["score"] >= 2 and daily["direction"] in ("LONG", "SHORT"):
        daily["plan"] = build_mr_trade_plan(
            timeframe="daily",
            direction=daily["direction"],
            entry=live_price if (live_price is not None and live_price > 50.0) else intraday.get("entry"),
            target=daily.get("target"),
            daily_atr=daily.get("atr_10"),
            daily_regime=daily.get("regime", "RANGE"),
            min_rr=min_rr,
        )

    # Combined headline badge for chart HUD
    if daily["regime"] == "TREND" and intraday["score"] >= 2:
        combined_badge = f"MR: NO FADE (ADX {daily['adx_10']:.0f})"
    elif intraday["score"] >= 3:
        plan = intraday.get("plan")
        rr_tag = f" · {plan['rr']:.1f}R" if (plan and plan.get("actionable")) else ""
        combined_badge = f"MR 15m: {intraday['signal']} ({intraday['score']}/4{rr_tag})"
    elif daily["score"] >= 2 and daily["regime"] != "TREND":
        plan = daily.get("plan")
        rr_tag = f" · {plan['rr']:.1f}R" if (plan and plan.get("actionable")) else ""
        combined_badge = f"MR Daily: {daily['signal']} ({daily['score']}/3{rr_tag})"
    elif intraday["score"] == 2:
        combined_badge = f"MR 15m: {intraday['signal']} (2/4)"
    else:
        rsi_txt = f"RSI {intraday['rsi_9']:.0f}" if intraday["rsi_9"] is not None else "NEUTRAL"
        pct_txt = f"%B {intraday['pct_b']:.2f}" if intraday["pct_b"] is not None else ""
        parts = [p for p in (rsi_txt, pct_txt) if p]
        combined_badge = "MR: " + " · ".join(parts)

    return {
        "intraday": intraday,
        "daily": daily,
        "combined_badge": combined_badge,
    }
