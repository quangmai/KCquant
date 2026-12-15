"""Unit tests for the multi-timeframe Mean Reversion engine and CQG study parser."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from kcquant.cqg import parse_cqg_study_text
from kcquant.mean_reversion import (
    compute_adx,
    compute_atr,
    compute_bollinger_pct_b,
    compute_rsi,
    evaluate_daily_mr,
    evaluate_intraday_mr,
    evaluate_mean_reversion,
    update_daily_ohlc_history,
)


def test_rsi_oversold_and_overbought():
    up = pd.Series([260.0 + i * 1.2 for i in range(20)])
    down = pd.Series([290.0 - i * 1.2 for i in range(20)])
    assert compute_rsi(up, period=9) > 85.0
    assert compute_rsi(down, period=9) < 15.0


def test_bollinger_pct_b_extremes():
    base = [275.0 + ((-1) ** i) * 0.5 for i in range(19)]
    high_spike = pd.Series(base + [282.0])
    low_spike = pd.Series(base + [268.0])
    pct_hi, mid_hi, _, _ = compute_bollinger_pct_b(high_spike, period=20)
    pct_lo, mid_lo, _, _ = compute_bollinger_pct_b(low_spike, period=20)
    assert pct_hi is not None and pct_hi > 0.95
    assert pct_lo is not None and pct_lo < 0.05
    assert 274.0 < mid_hi < 276.5
    assert 273.5 < mid_lo < 276.0


def test_atr_and_adx_range_vs_trend():
    # Choppy range series
    chop_c = pd.Series([275.0 + ((-1) ** i) * 1.5 for i in range(25)])
    chop_h = chop_c + 1.0
    chop_l = chop_c - 1.0
    adx_chop = compute_adx(chop_h, chop_l, chop_c, period=10)
    atr_chop = compute_atr(chop_h, chop_l, chop_c, period=10)
    assert atr_chop is not None and atr_chop > 1.0
    assert adx_chop is not None and adx_chop < 25.0

    # Strong directional trend series
    trend_c = pd.Series([260.0 + i * 2.5 for i in range(25)])
    trend_h = trend_c + 0.8
    trend_l = trend_c - 0.5
    adx_trend = compute_adx(trend_h, trend_l, trend_c, period=10)
    assert adx_trend is not None and adx_trend >= 40.0


def test_intraday_mr_short_fade_confluence():
    # Build 20 x 15m bars ending in a sharp rally that sweeps PDH (279.0) and slips back to 278.9
    times = pd.date_range("2026-12-15 04:30", periods=20, freq="15min")
    prices = [274.0 + 0.1 * i for i in range(17)] + [277.5, 279.4, 278.9]
    # H/K spread weakens while flat price rallies -> bearish spread divergence
    hk_spreads = [9.50] * 17 + [9.30, 9.20, 9.15]
    df = pd.DataFrame({
        "datetime_ny": [t.strftime("%Y-%m-%d %H:%M") for t in times],
        "kch27": prices,
        "spread_hk": hk_spreads,
    })
    pdr = {"high": 279.0, "low": 272.0, "close": 274.5}
    res = evaluate_intraday_mr(df, live_price=278.9, prev_day_range=pdr)

    assert res["direction"] == "SHORT"
    assert res["score"] >= 3
    assert res["signal"] == "SHORT FADE"
    assert res["sweep"] == "BEAR_SWEEP"
    assert res["target"] is not None and res["target"] < 278.9


def test_daily_mr_trend_filter_blocks_fade():
    # Strong downtrend -> ADX high, RSI & %B oversold -> must flag NO FADE (Trend)
    dates = pd.date_range("2026-11-01", periods=25, freq="B")
    closes = [300.0 - i * 2.2 for i in range(25)]
    daily_df = pd.DataFrame({
        "date": [d.strftime("%Y-%m-%d") for d in dates],
        "open": [c + 0.5 for c in closes],
        "high": [c + 1.0 for c in closes],
        "low": [c - 1.2 for c in closes],
        "close": closes,
    })
    res = evaluate_daily_mr(daily_df, live_price=closes[-1])
    assert res["regime"] == "TREND"
    assert res["signal"] == "NO FADE (Trend)"


def test_daily_mr_swing_long_in_range():
    dates = pd.date_range("2026-11-01", periods=20, freq="B")
    closes = [275.0 + ((-1) ** i) * 1.2 for i in range(19)] + [268.5]
    daily_df = pd.DataFrame({
        "date": [d.strftime("%Y-%m-%d") for d in dates],
        "open": closes,
        "high": [c + 1.1 for c in closes],
        "low": [c - 1.1 for c in closes],
        "close": closes,
    })
    res = evaluate_daily_mr(daily_df, live_price=268.5, cqg_studies={"adx": 16.0})
    assert res["regime"] == "RANGE"
    assert res["signal"] == "SWING LONG"
    assert res["score"] >= 2


def test_parse_cqg_study_text():
    sample = (
        "KCEH27 (15 Min)\n"
        "VWAP (0, D, Mid, Con): 274.85\n"
        "RSI (9) 28.4\n"
        "BBnds %B (20, Sim, 2) 0.04\n"
        "ADX (10): 18.5\n"
        "ATR (Sim, 10) 4.90\n"
    )
    parsed = parse_cqg_study_text(sample)
    assert parsed == {
        "vwap": 274.85,
        "rsi": 28.4,
        "pct_b": 0.04,
        "adx": 18.5,
        "atr": 4.9,
    }


def test_telegram_html_includes_mr_and_stays_under_caption_limit(tmp_path):
    from telegram_kc_bot import format_telegram_html

    # Seed temporary intraday CSV
    times = pd.date_range("2026-12-15 04:30", periods=15, freq="15min")
    csv_p = tmp_path / "intraday.csv"
    daily_p = tmp_path / "daily.csv"
    pd.DataFrame({
        "datetime_ny": [t.strftime("%Y-%m-%d %H:%M") for t in times],
        "kch27": np.linspace(274.0, 276.0, 15),
        "spread_hk": [9.2] * 15,
    }).to_csv(csv_p, index=False)

    mr = evaluate_mean_reversion(
        live_price=276.0,
        prev_day_range={"high": 279.0, "low": 273.0, "close": 275.0},
        intraday_csv=csv_p,
        daily_csv=daily_p,
    )
    payload = {
        "kch27_price": 276.0,
        "kck27_price": 266.8,
        "kcn27_price": 260.5,
        "spread_hk_cents": 9.2,
        "spread_kn_cents": 6.3,
        "as_of_report_date": "2026-12-14",
        "certified_stocks_bags": 426872,
        "certified_stock_delta_bags": 12995,
        "pending_grading_bags": 102458,
        "pending_delta_bags": -23897,
        "total_pipeline_bags": 529330,
        "pipeline_delta_bags": -10902,
        "pass_rate_7d": 57.1,
        "pass_rate_7d_delta": 13.5,
        "total_graded_today_bags": 29022,
        "passed_today_bags": 18637,
        "failed_today_bags": 10385,
        "pass_rate_today": 64.2,
        "mean_reversion": mr,
    }
    html = format_telegram_html(payload)
    assert "Mean Reversion (H27)" in html
    assert "15m:" in html
    assert "Daily:" in html
    assert len(html) < 1024


def test_trade_plan_rr_guardrail_and_trend_suppression():
    from kcquant.mean_reversion import build_mr_trade_plan

    # Good 15m short fade: Entry 278.90, HOD 279.40, Target 275.40 -> Stop ~280.25 -> Reward 3.50 / Risk 1.35 = ~2.6R
    good = build_mr_trade_plan(
        timeframe="15m",
        direction="SHORT",
        entry=278.90,
        target=275.40,
        hod=279.40,
        daily_atr=4.8,
        session_std=0.80,
        daily_regime="RANGE",
    )
    assert good is not None
    assert good["actionable"] is True
    assert good["rr"] >= 2.0
    assert good["stop"] > 279.40

    # Cramped fade (low R:R < 1.5R) -> suppressed
    cramped = build_mr_trade_plan(
        timeframe="15m",
        direction="SHORT",
        entry=276.00,
        target=275.30,
        hod=276.80,
        daily_atr=5.0,
        session_std=0.80,
        daily_regime="RANGE",
    )
    assert cramped is not None
    assert cramped["actionable"] is False
    assert "Low R:R" in (cramped["skip_reason"] or "")

    # Trend day -> always suppressed
    trend = build_mr_trade_plan(
        timeframe="15m",
        direction="SHORT",
        entry=278.90,
        target=275.40,
        hod=279.40,
        daily_atr=4.8,
        daily_regime="TREND",
    )
    assert trend is not None
    assert trend["actionable"] is False
    assert "Trend Day" in (trend["skip_reason"] or "")


def test_priority_alert_cooldown_and_formatting(tmp_path):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from telegram_kc_bot import (
        format_mr_priority_alert_html,
        record_mr_priority_alert,
        select_mr_priority_alert,
    )

    state_file = tmp_path / "mr_alert_state.json"
    t0 = datetime(2026, 12, 15, 13, 0, tzinfo=ZoneInfo("UTC"))

    mr_data = {
        "intraday": {
            "signal": "SHORT FADE",
            "direction": "SHORT",
            "score": 3,
            "max_score": 4,
            "anchor": 275.40,
            "anchor_label": "VWAP",
            "reasons": ["%B 1.02", "RSI 74", "+2.1σ", "PDH Sweep"],
            "plan": {
                "timeframe": "15m",
                "direction": "SHORT",
                "entry": 278.90,
                "target": 275.40,
                "stop": 280.15,
                "rr": 2.8,
                "actionable": True,
                "skip_reason": None,
            },
        },
        "daily": {"regime": "RANGE", "adx_10": 17.0, "plan": None},
    }

    # First check -> fires!
    alert = select_mr_priority_alert(mr_data, state_file=state_file, now_utc=t0)
    assert alert is not None
    assert alert["timeframe"] == "15m"
    assert alert["plan"]["rr"] == 2.8

    html = format_mr_priority_alert_html(alert, {"kch27_price": 278.90, "spread_hk_cents": 9.15})
    assert "MR ENTRY ALERT" in html
    assert "2.8R" in html
    assert "Stop <code>280.15</code>" in html
    assert "VWAP" in html

    # Record alert -> 30 mins later must be suppressed by 60m cooldown
    record_mr_priority_alert(alert, state_file=state_file, now_utc=t0)
    assert select_mr_priority_alert(mr_data, state_file=state_file, now_utc=t0 + timedelta(minutes=30)) is None

    # 65 mins later -> cooldown expired, eligible again
    assert select_mr_priority_alert(mr_data, state_file=state_file, now_utc=t0 + timedelta(minutes=65)) is not None
