"""Telegram Notification Bot for KC Coffee 'C' Market, Spreads, and Physical Inventory.

Tracks:
  - Outright Prices: KCZ26 (Dec 26), KCH27 (Mar 27), KCK27 (May 27)
  - Consecutive Calendar Spreads:
      • Z/H Spread: KCZ26 - KCH27
      • H/K Spread: KCH27 - KCK27
  - Physical Certified Inventory Pipeline:
      • Certified Warehouse Stocks & daily delta
      • Pending Grading Queue & daily delta
      • Graded Today (passed / failed, pass rate)
      • 7-Day Rolling Grading Pass Rate & weekly delta
      • Total Pipeline (Certified + Pending)

Usage:
  python scripts/telegram_kc_bot.py --test            # Verify Telegram bot credentials
  python scripts/telegram_kc_bot.py --force           # Send single update now regardless of hours
  python scripts/telegram_kc_bot.py                   # Run single check (sends if market is open)
  python scripts/telegram_kc_bot.py --daemon          # Run persistent loop (every 30 mins)
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

_RUNNING = True

def _handle_exit_signal(signum, frame):
    global _RUNNING
    print(f"\n[*] Received exit signal ({signum}). Stopping gracefully...")
    _RUNNING = False

try:
    signal.signal(signal.SIGTERM, _handle_exit_signal)
    signal.signal(signal.SIGINT, _handle_exit_signal)
except Exception:
    pass


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from kcquant.fundamentals import load_cert_stocks
from kcquant.notify import load_env, send_telegram_message
from kcquant.quotes import get_latest_kc_curve_prices
from monitor_kc import (
    download_latest_reports,
    evaluate_market_data,
    persist_results
)

NY_TZ = ZoneInfo("America/New_York")


def is_market_open(dt_ny: datetime | None = None) -> tuple[bool, str]:
    """Check if ICE Futures US Coffee 'C' market is in active electronic trading hours.

    Regular trading hours: Monday - Friday, 04:15 to 13:30 New York Time (ET).
    """
    now = dt_ny or datetime.now(NY_TZ)
    weekday = now.weekday()  # 0=Monday, 4=Friday, 5=Saturday, 6=Sunday

    if weekday >= 5:
        return False, f"Market is closed on weekends (Current NY time: {now:%A %H:%M ET})"

    market_open = now.replace(hour=4, minute=15, second=0, microsecond=0)
    market_close = now.replace(hour=13, minute=30, second=0, microsecond=0)

    if now < market_open:
        return False, f"Pre-market (Opens at 04:15 ET; Current NY time: {now:%H:%M ET})"
    elif now > market_close:
        return False, f"Post-close (Closed at 13:30 ET; Current NY time: {now:%H:%M ET})"

    return True, f"Market is OPEN (04:15 - 13:30 ET; Current: {now:%H:%M ET})"


def format_telegram_html(data: dict, is_forced: bool = False) -> str:
    """Format market prices (H27, K27, N27), spreads (H/K, K/N), and certified inventory as lean Telegram HTML."""
    now_ny = datetime.now(NY_TZ)
    time_str = now_ny.strftime("%b %d, %H:%M ET")
    ad_hoc = " · Ad-hoc" if is_forced else ""

    cqg_ok = data.get("cqg_ok", True)
    warn_line = (
        "\n⚠️ <i>CQG offline (2 retries) — cached price</i>"
        if not cqg_ok else ""
    )

    header = f"☕ <b>KC</b> · {time_str}{ad_hoc}{warn_line}\n\n"

    prices_block = (
        f"⭐ <b>H27: <code>{data['kch27_price']:.2f}¢</code></b>  |  "
        f"H/K <code>{data['spread_hk_cents']:+.2f}</code> · K/N <code>{data['spread_kn_cents']:+.2f}</code>\n"
        f"Ref: K27 <code>{data['kck27_price']:.2f}</code> · N27 <code>{data['kcn27_price']:.2f}</code>\n\n"
    )

    # Compact 2-line Multi-Timeframe Mean Reversion block (15m tactical + Daily swing)
    mr_block = ""
    mr = data.get("mean_reversion")
    if isinstance(mr, dict):
        def _mr_emoji(sig: str) -> str:
            u = (sig or "").upper()
            if "NO FADE" in u:
                return "⛔"
            if "LONG FADE" in u or "SWING LONG" in u or "BUY H/K" in u:
                return "🟢"
            if "SHORT FADE" in u or "SWING SHORT" in u or "SELL H/K" in u:
                return "🔴"
            if "WATCH" in u:
                return "🟡"
            return "⚪"

        intra = mr.get("intraday") or {}
        daily = mr.get("daily") or {}

        i_sig = intra.get("signal", "NEUTRAL")
        i_score = intra.get("score", 0)
        i_head = f"{_mr_emoji(i_sig)} <code>{i_sig}" + (f" ({i_score}/4)" if i_score >= 2 else "") + "</code>"
        i_parts = []
        if intra.get("rsi_9") is not None:
            i_parts.append(f"RSI <code>{intra['rsi_9']:.0f}</code>")
        if intra.get("pct_b") is not None:
            i_parts.append(f"%B <code>{intra['pct_b']:.2f}</code>")
        if intra.get("z_score") is not None:
            i_parts.append(f"<code>{intra['z_score']:+.1f}σ</code>")
        if intra.get("target") is not None:
            i_parts.append(f"Tgt <code>{intra['target']:.2f}</code>")
        i_plan = intra.get("plan")
        if isinstance(i_plan, dict):
            if i_plan.get("actionable"):
                i_parts.append(f"Stop <code>{i_plan['stop']:.2f}</code> (<code>{i_plan['rr']:.1f}R</code>)")
            elif i_plan.get("skip_reason"):
                i_parts.append(f"<i>{i_plan['skip_reason']}</i>")
        intra_line = f"• 15m: {i_head}" + (" · " + " · ".join(i_parts) if i_parts else "")

        d_sig = daily.get("signal", "NEUTRAL")
        d_score = daily.get("score", 0)
        d_regime = daily.get("regime", "RANGE")
        d_head = f"{_mr_emoji(d_sig)} <code>{d_sig}" + (f" ({d_score}/3)" if d_score >= 2 and "NO FADE" not in d_sig else "") + "</code>"
        d_parts = []
        if daily.get("adx_10") is not None:
            d_parts.append(f"{d_regime.title()} ADX <code>{daily['adx_10']:.0f}</code>")
        if daily.get("rsi_9") is not None:
            d_parts.append(f"RSI <code>{daily['rsi_9']:.0f}</code>")
        if daily.get("pct_b") is not None:
            d_parts.append(f"%B <code>{daily['pct_b']:.2f}</code>")
        if daily.get("sma_20") is not None:
            d_parts.append(f"20D <code>{daily['sma_20']:.2f}</code>")
        daily_line = f"• Daily: {d_head}" + (" · " + " · ".join(d_parts) if d_parts else "")

        hk_mr = mr.get("hk_spread") or {}
        hk_line = ""
        if hk_mr.get("z_score") is not None:
            hk_sig = hk_mr.get("signal", "NEUTRAL")
            hk_head = f"{_mr_emoji(hk_sig)} <code>{hk_sig}</code>"
            hk_parts = [f"<code>{hk_mr['z_score']:+.1f}σ</code>"]
            if hk_mr.get("mean_20") is not None:
                hk_parts.append(f"20D <code>{hk_mr['mean_20']:+.2f}</code>")
            hk_plan = hk_mr.get("plan")
            if isinstance(hk_plan, dict) and hk_plan.get("actionable"):
                hk_parts.append(f"Stop <code>{hk_plan['stop']:+.2f}</code> (<code>{hk_plan['rr']:.1f}R</code>)")
            if hk_mr.get("inv_label"):
                hk_parts.append(hk_mr["inv_label"])
            hk_line = f"\n• H/K: {hk_head} · " + " · ".join(hk_parts)

        mr_block = f"🎯 <b>Mean Reversion (H27)</b>\n{intra_line}\n{daily_line}{hk_line}\n\n"

    # Format ICE report date badge (e.g. "2026-12-14" -> "Dec 14")
    as_of_raw = data.get("as_of_report_date", "")
    try:
        report_badge = datetime.strptime(str(as_of_raw), "%Y-%m-%d").strftime("%b %d")
    except Exception:
        report_badge = str(as_of_raw) if as_of_raw else "N/A"

    cert_delta = data["certified_stock_delta_bags"]
    pend_delta = data["pending_delta_bags"]
    pipe_delta = data.get("pipeline_delta_bags", cert_delta + pend_delta)

    if data.get("total_graded_today_bags", 0) > 0:
        graded_line = (
            f"• Graded: <code>{data['total_graded_today_bags']:,}</code> "
            f"({data['passed_today_bags']:,}✓ / {data['failed_today_bags']:,}✗ · {data['pass_rate_today']:.1f}%)"
        )
    else:
        last_dt = data.get("last_grading_date", "N/A")
        last_rate = data.get("last_grading_rate", 0.0)
        graded_line = f"• Graded: <code>0</code> <i>(last {last_dt}: {last_rate:.0f}%)</i>"

    inventory_block = (
        f"📦 <b>ICE Inventory ({report_badge})</b>\n"
        f"• Cert: <code>{data['certified_stocks_bags']:,}</code> ({cert_delta:+,}) · "
        f"Pend: <code>{data['pending_grading_bags']:,}</code> ({pend_delta:+,})\n"
        f"• Pipe: <code>{data['total_pipeline_bags']:,}</code> ({pipe_delta:+,}) · "
        f"7d Pass: <code>{data.get('pass_rate_7d', 0.0):.1f}%</code> ({data.get('pass_rate_7d_delta', 0.0):+.1f}%)\n"
        f"{graded_line}"
    )

    return header + prices_block + mr_block + inventory_block


def run_telegram_update(force: bool = False, h_price: float | None = None,
                        k_price: float | None = None, n_price: float | None = None,
                        no_download: bool = False, prefer_live: bool = True,
                        samples: int = 1, sample_interval: int = 300) -> tuple[bool, str]:
    """Execute monitor check, record 5m intraday snapshot, generate chart, and dispatch to Telegram."""
    now_ny = datetime.now(NY_TZ)
    is_open, reason = is_market_open(now_ny)

    if not is_open and not force:
        return False, f"Skipping Telegram update: {reason} (Use --force to send anyway)"

    stock_dir = ROOT / "data" / "fundamentals" / "ice_cert_stock"
    raw_curve_file = ROOT / "output" / "KC_databento_fixed_raw_curve.csv"
    monitor_dir = ROOT / "output" / "monitor"

    if not no_download:
        download_latest_reports(stock_dir, days_back=10)

    cert_df = load_cert_stocks(ROOT / "data" / "fundamentals")

    from kcquant.charting import record_cqg_intraday_snapshot, generate_intraday_5m_chart
    from kcquant.notify import send_telegram_photo

    result = None
    for s_idx in range(max(1, samples)):
        t_start = time.time()
        prices = get_latest_kc_curve_prices(
            raw_file=raw_curve_file,
            h_override=h_price,
            k_override=k_price,
            n_override=n_price,
            prefer_live=prefer_live
        )
        fetch_dur_ms = int((time.time() - t_start) * 1000)
        result = evaluate_market_data(prices, cert_df)
        result["fetch_duration_ms"] = fetch_dur_ms
        result["cqg_ok"] = prices.get("cqg_ok", True)
        result["cqg_error"] = prices.get("cqg_error")
        persist_results(result, monitor_dir)
        if result["cqg_ok"]:
            record_cqg_intraday_snapshot(result)

        if s_idx < samples - 1:
            time.sleep(sample_interval)

    # Compute Multi-Timeframe Mean Reversion (Intraday 15m + Daily Swing)
    mr_data = None
    try:
        from kcquant.charting import get_prev_day_range
        from kcquant.cqg import extract_cqg_chart_studies
        from kcquant.mean_reversion import evaluate_mean_reversion

        pdr = get_prev_day_range("KCH27")
        cqg_studies = extract_cqg_chart_studies(contract="KCH27")
        mr_data = evaluate_mean_reversion(
            live_price=result.get("kch27_price"),
            prev_day_range=pdr,
            contract="KCH27",
            cqg_studies_15m=cqg_studies.get("intraday"),
            cqg_studies_daily=cqg_studies.get("daily"),
            live_spread_hk=result.get("spread_hk_cents"),
            inventory_data=result,
        )
        result["mean_reversion"] = mr_data
    except Exception as e:
        print(f"[!] Mean reversion evaluation skipped: {e}", flush=True)

    # Generate 15-minute smooth price line chart
    chart_path = generate_intraday_5m_chart(mr_data=mr_data)

    msg_html = format_telegram_html(result, is_forced=force and not is_open)
    ctrl_kb = build_runner_control_keyboard(paused=is_bot_paused())

    # Deliver via photo card with HTML caption and runner control toggle button
    if chart_path and chart_path.exists():
        success, res_str = send_telegram_photo(chart_path, caption=msg_html, reply_markup=ctrl_kb)
        if not success:
            success, res_str = send_telegram_message(msg_html, reply_markup=ctrl_kb)
    else:
        success, res_str = send_telegram_message(msg_html, reply_markup=ctrl_kb)

    # Fire distinct event-driven priority alert only when a live, high-R:R MR entry triggers
    priority_alert_sent = False
    if result.get("cqg_ok", True) and mr_data:
        priority_alert_sent = maybe_dispatch_mr_priority_alert(mr_data, result)

    # Log to jsonl
    log_file = monitor_dir / "kc_telegram_log.jsonl"
    with open(log_file, "a") as f:
        log_entry = {
            "timestamp": datetime.now(ZoneInfo("UTC")).isoformat(),
            "ny_time": now_ny.strftime("%Y-%m-%d %H:%M:%S ET"),
            "market_open": is_open,
            "telegram_sent": success,
            "telegram_result": res_str,
            "chart_attached": bool(chart_path and chart_path.exists()),
            "priority_alert_sent": priority_alert_sent,
            "spread_hk_cents": result["spread_hk_cents"],
            "spread_kn_cents": result["spread_kn_cents"]
        }
        f.write(json.dumps(log_entry) + "\n")

    sync_state_to_git("Auto-sync 15m monitor history [skip ci]")

    return success, res_str


CONTROL_STATE_FILE = ROOT / "output" / "monitor" / "bot_control_state.json"
MR_ALERT_STATE_FILE = ROOT / "output" / "monitor" / "mr_alert_state.json"
_PROCESSED_CALLBACK_IDS: set[str] = set()


def _load_mr_alert_state(state_file: Path | None = None) -> dict:
    path = state_file or MR_ALERT_STATE_FILE
    if not path.exists():
        return {"last_alerts": {}}
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("last_alerts"), dict):
            return data
    except Exception:
        pass
    return {"last_alerts": {}}


def select_mr_priority_alert(
    mr_data: dict | None,
    *,
    state_file: Path | None = None,
    now_utc: datetime | None = None,
    cooldown_15m_min: int = 60,
    cooldown_daily_min: int = 360,
    cooldown_spread_min: int = 240,
) -> dict | None:
    """Return an actionable priority alert payload if a setup passes R:R + cooldown guardrails."""
    if not isinstance(mr_data, dict):
        return None

    now = now_utc or datetime.now(ZoneInfo("UTC"))
    state = _load_mr_alert_state(state_file)
    last_alerts = state.get("last_alerts", {})

    intra = mr_data.get("intraday") or {}
    daily = mr_data.get("daily") or {}
    hk_spread = mr_data.get("hk_spread") or {}

    candidates = [
        ("15m", intra, cooldown_15m_min),
        ("daily", daily, cooldown_daily_min),
        ("hk_spread", hk_spread, cooldown_spread_min),
    ]
    for tf, layer, cd_min in candidates:
        plan = layer.get("plan")
        if not isinstance(plan, dict) or not plan.get("actionable"):
            continue
        direction = plan.get("direction", "NEUTRAL")
        key = f"{tf}:{direction}"
        prev = last_alerts.get(key)
        if isinstance(prev, dict) and prev.get("timestamp_utc"):
            try:
                prev_dt = datetime.fromisoformat(prev["timestamp_utc"])
                elapsed_min = (now - prev_dt).total_seconds() / 60.0
                if elapsed_min < cd_min:
                    continue
            except Exception:
                pass
        return {
            "key": key,
            "timeframe": tf,
            "signal": layer.get("signal", f"{direction} FADE"),
            "score": layer.get("score", 0),
            "max_score": layer.get("max_score", 4 if tf == "15m" else (3 if tf == "daily" else 2)),
            "plan": plan,
            "reasons": layer.get("reasons", []),
            "intraday": intra,
            "daily": daily,
            "hk_spread": hk_spread,
        }

    return None


def record_mr_priority_alert(
    alert: dict,
    *,
    state_file: Path | None = None,
    now_utc: datetime | None = None,
) -> None:
    """Persist last alert timestamp to enforce per-direction cooldown across runner handovers."""
    path = state_file or MR_ALERT_STATE_FILE
    now = now_utc or datetime.now(ZoneInfo("UTC"))
    state = _load_mr_alert_state(path)
    state.setdefault("last_alerts", {})[alert["key"]] = {
        "timestamp_utc": now.isoformat(),
        "signal": alert.get("signal"),
        "entry": alert.get("plan", {}).get("entry"),
        "rr": alert.get("plan", {}).get("rr"),
    }
    from kcquant.io_utils import atomic_write_json
    atomic_write_json(path, state)


def format_mr_priority_alert_html(alert: dict, data: dict) -> str:
    """Format a high-signal priority Telegram HTML alert with Entry / Target / Stop / R:R."""
    tf = alert["timeframe"]
    tf_label = "15m" if tf == "15m" else ("H/K Spread" if tf == "hk_spread" else "Daily")
    sig = alert["signal"]
    score = alert["score"]
    max_score = alert["max_score"]
    plan = alert["plan"]
    daily = alert.get("daily") or {}
    intra = alert.get("intraday") or {}
    hk_spread = alert.get("hk_spread") or {}

    dir_icon = "🟢" if plan["direction"] == "LONG" else "🔴"
    header = f"🚨 <b>MR ENTRY ALERT · {dir_icon} {sig} ({score}/{max_score} · {tf_label})</b>\n\n"

    price_line = (
        f"⭐ <b>H27: <code>{data.get('kch27_price', plan['entry']):.2f}¢</code></b>  |  "
        f"H/K <code>{data.get('spread_hk_cents', 0.0):+.2f}</code>\n"
    )
    fmt = "+.2f" if tf == "hk_spread" else ".2f"
    plan_line = (
        f"📐 <b>Plan:</b> Entry <code>{format(plan['entry'], fmt)}</code> → "
        f"Tgt <code>{format(plan['target'], fmt)}</code> · "
        f"Stop <code>{format(plan['stop'], fmt)}</code> "
        f"(<b><code>{plan['rr']:.1f}R</code></b>)\n"
    )

    reasons = alert.get("reasons") or []
    if not reasons:
        # Build concise daily trigger summary
        if daily.get("pct_b") is not None:
            reasons.append(f"%B {daily['pct_b']:.2f}")
        if daily.get("rsi_9") is not None:
            reasons.append(f"RSI {daily['rsi_9']:.0f}")
        if daily.get("dist_atr") is not None:
            reasons.append(f"{daily['dist_atr']:+.1f}×ATR")
    trig_line = f"📊 <b>Triggers:</b> {' · '.join(reasons)}\n" if reasons else ""

    if tf == "hk_spread":
        regime_line = (
            f"📦 <b>Inventory Bias:</b> {hk_spread.get('inv_label', 'Cert Neutral')} · "
            f"20D Mean <code>{hk_spread.get('mean_20', plan['target']):+.2f}</code>"
        )
    else:
        adx_txt = f" (ADX <code>{daily['adx_10']:.0f}</code>)" if daily.get("adx_10") is not None else ""
        regime_line = f"🛡️ <b>Regime:</b> Daily {daily.get('regime', 'RANGE').title()}{adx_txt}"
        if tf == "15m" and intra.get("anchor") is not None:
            regime_line += f" · {intra.get('anchor_label', 'Mean')} <code>{intra['anchor']:.2f}</code>"

    return header + price_line + plan_line + trig_line + regime_line


def maybe_dispatch_mr_priority_alert(
    mr_data: dict | None,
    data: dict,
    *,
    state_file: Path | None = None,
) -> bool:
    """Send a priority MR alert if an actionable setup passes R:R and cooldown checks."""
    alert = select_mr_priority_alert(mr_data, state_file=state_file)
    if not alert:
        return False
    msg = format_mr_priority_alert_html(alert, data)
    ok, _ = send_telegram_message(msg)
    if ok:
        record_mr_priority_alert(alert, state_file=state_file)
    return ok


def is_bot_paused(state_file: Path | None = None) -> bool:
    """Return True if the runner has been paused from Telegram chat."""
    path = state_file or CONTROL_STATE_FILE
    if not path.exists():
        return False
    try:
        with open(path) as f:
            data = json.load(f)
        return bool(data.get("paused", False))
    except Exception:
        return False


def set_bot_paused(paused: bool, state_file: Path | None = None) -> dict:
    """Persist runner paused/active state so it survives runner restarts and handovers."""
    path = state_file or CONTROL_STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    now_ny = datetime.now(NY_TZ)
    state = {
        "paused": bool(paused),
        "status": "PAUSED" if paused else "ACTIVE",
        "updated_at_ny": now_ny.strftime("%Y-%m-%d %H:%M:%S ET"),
        "updated_at_utc": datetime.now(ZoneInfo("UTC")).isoformat(),
    }
    with open(path, "w") as f:
        json.dump(state, f, indent=2)
    return state


def build_runner_control_keyboard(paused: bool = False) -> dict:
    """Build compact inline Telegram buttons to pause/resume or refresh."""
    if paused:
        return {
            "inline_keyboard": [[
                {"text": "▶️ Resume", "callback_data": "ctrl:resume"},
                {"text": "🔄 Refresh", "callback_data": "ctrl:now"},
            ]]
        }
    return {
        "inline_keyboard": [[
            {"text": "⏸️ Pause", "callback_data": "ctrl:pause"},
            {"text": "🔄 Refresh", "callback_data": "ctrl:now"},
        ]]
    }


def _handle_pause_action(chat_id: str | int | None, state_file: Path | None = None) -> None:
    st = set_bot_paused(True, state_file=state_file)
    msg = (
        "⏸️ <b>KC Monitor Runner PAUSED</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• <b>Status:</b> <code>PAUSED</code>\n"
        f"• <b>Updated:</b> <code>{st['updated_at_ny']}</code>\n\n"
        "<i>Scheduled 15-minute market updates are suspended. "
        "Send <code>/resume</code> or tap the button below anytime to reactivate.</i>"
    )
    send_telegram_message(msg, chat_id=str(chat_id) if chat_id else None, reply_markup=build_runner_control_keyboard(paused=True))
    print(f"[*] Runner PAUSED via Telegram at {st['updated_at_ny']}", flush=True)
    sync_state_to_git("Pause KC runner via Telegram [skip ci]")


def _handle_resume_action(chat_id: str | int | None, state_file: Path | None = None) -> None:
    st = set_bot_paused(False, state_file=state_file)
    msg = (
        "▶️ <b>KC Monitor Runner REACTIVATED</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• <b>Status:</b> <code>ACTIVE (15m Schedule)</code>\n"
        f"• <b>Updated:</b> <code>{st['updated_at_ny']}</code>\n\n"
        "<i>Scheduled 15-minute updates are back online. Dispatching an immediate market snapshot now...</i>"
    )
    send_telegram_message(msg, chat_id=str(chat_id) if chat_id else None, reply_markup=build_runner_control_keyboard(paused=False))
    print(f"[*] Runner REACTIVATED via Telegram at {st['updated_at_ny']}", flush=True)
    sync_state_to_git("Reactivate KC runner via Telegram [skip ci]")


def _handle_status_action(chat_id: str | int | None, state_file: Path | None = None) -> None:
    paused = is_bot_paused(state_file=state_file)
    now_ny = datetime.now(NY_TZ)
    is_open, reason = is_market_open(now_ny)
    status_badge = "⏸️ PAUSED" if paused else "🟢 ACTIVE (Every 15m)"
    msg = (
        "🤖 <b>KC Monitor Runner Status</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Runner State:</b> <code>{status_badge}</code>\n"
        f"• <b>Market Status:</b> <code>{'OPEN' if is_open else 'CLOSED'}</code>\n"
        f"• <b>Detail:</b> <i>{reason}</i>\n"
        f"• <b>Commands:</b> <code>/pause</code> · <code>/resume</code> · <code>/status</code> · <code>/now</code>"
    )
    send_telegram_message(msg, chat_id=str(chat_id) if chat_id else None, reply_markup=build_runner_control_keyboard(paused=paused))


def process_telegram_control_commands(
    offset: int | None = None,
    state_file: Path | None = None
) -> tuple[int, bool]:
    """Poll Telegram for /pause, /resume, /status, /now commands or control button taps.

    Returns:
        (next_offset: int, trigger_immediate_update: bool)
    """
    global _PROCESSED_CALLBACK_IDS
    from kcquant.notify import get_telegram_updates, answer_telegram_callback

    updates = get_telegram_updates(offset=offset, timeout=5)
    next_offset = offset or 0
    trigger_now = False

    if len(_PROCESSED_CALLBACK_IDS) > 500:
        _PROCESSED_CALLBACK_IDS.clear()

    for u in updates:
        up_id = u.get("update_id", 0)
        next_offset = max(next_offset, up_id + 1)

        # 1. Handle Inline Control Button Taps
        cb = u.get("callback_query")
        if cb:
            cb_id = cb.get("id")
            if cb_id in _PROCESSED_CALLBACK_IDS:
                continue
            if cb_id:
                _PROCESSED_CALLBACK_IDS.add(cb_id)

            data = cb.get("data", "")
            chat_id = cb.get("message", {}).get("chat", {}).get("id")

            if data == "ctrl:pause":
                if cb_id:
                    answer_telegram_callback(cb_id, text="⏸️ Runner Paused")
                _handle_pause_action(chat_id, state_file=state_file)
            elif data == "ctrl:resume":
                if cb_id:
                    answer_telegram_callback(cb_id, text="▶️ Runner Reactivated")
                _handle_resume_action(chat_id, state_file=state_file)
                trigger_now = True
            elif data == "ctrl:now":
                if cb_id:
                    answer_telegram_callback(cb_id, text="📊 Generating market snapshot...")
                trigger_now = True

        # 2. Handle Slash Commands in Chat
        msg = u.get("message")
        if msg:
            raw_text = (msg.get("text") or "").strip().lower()
            cmd = raw_text.split()[0].split("@")[0] if raw_text else ""
            chat_id = msg.get("chat", {}).get("id")

            if cmd in ["/pause", "/stop"]:
                _handle_pause_action(chat_id, state_file=state_file)
            elif cmd in ["/resume", "/start", "/activate", "/reactivate"]:
                _handle_resume_action(chat_id, state_file=state_file)
                trigger_now = True
            elif cmd in ["/status"]:
                _handle_status_action(chat_id, state_file=state_file)
            elif cmd in ["/now", "/update"]:
                trigger_now = True

    return next_offset, trigger_now


import threading

_GIT_SYNC_LOCK = threading.Lock()
_GIT_CONFIGURED = False


def _run_git_sync_worker(commit_message: str) -> None:
    global _GIT_CONFIGURED
    if not _GIT_SYNC_LOCK.acquire(blocking=False):
        return
    try:
        import subprocess
        git_env = os.environ.copy()
        git_env["GIT_TERMINAL_PROMPT"] = "0"

        res = subprocess.run(
            ["git", "status", "--porcelain", "output/monitor", "data/fundamentals/ice_cert_stock"],
            capture_output=True, text=True, cwd=str(ROOT), timeout=10, env=git_env
        )
        if res.stdout.strip():
            if not _GIT_CONFIGURED:
                subprocess.run(["git", "config", "user.name", "github-actions[bot]"], cwd=str(ROOT), check=False, timeout=5, env=git_env)
                subprocess.run(["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"], cwd=str(ROOT), check=False, timeout=5, env=git_env)
                _GIT_CONFIGURED = True
            subprocess.run(["git", "add", "output/monitor/", "data/fundamentals/ice_cert_stock/"], cwd=str(ROOT), check=False, timeout=10, env=git_env)
            subprocess.run(["git", "commit", "-m", commit_message], cwd=str(ROOT), check=False, timeout=10, env=git_env)
            subprocess.run(["git", "pull", "--rebase", "-X", "ours", "origin", "main"], cwd=str(ROOT), check=False, timeout=15, env=git_env)
            subprocess.run(["git", "push", "origin", "main"], cwd=str(ROOT), check=False, timeout=15, env=git_env)
    except Exception as e:
        print(f"[!] Git sync notice: {e}", flush=True)
    finally:
        _GIT_SYNC_LOCK.release()


def sync_state_to_git(commit_message: str) -> None:
    """Asynchronously commit and push monitor state in background if running in GitHub Actions."""
    if os.environ.get("GITHUB_ACTIONS") != "true" and os.environ.get("ENABLE_GIT_SYNC") != "1":
        return

    t = threading.Thread(target=_run_git_sync_worker, args=(commit_message,), daemon=True)
    t.start()


def main():
    load_env()
    ap = argparse.ArgumentParser(description="KC Coffee 'C' Market & Physical Inventory Telegram Bot")
    ap.add_argument("--test", action="store_true", help="Send a verification test message to Telegram and exit")
    ap.add_argument("--force", action="store_true", help="Force send message even if market is closed")
    ap.add_argument("--daemon", action="store_true", help="Run continuously in background, checking every 15 minutes")
    ap.add_argument("--interval", type=int, default=900, help="Check interval in seconds for daemon (default: 900 [15 mins])")
    ap.add_argument("--h-price", type=float, help="Override KCH27 price in cents/lb")
    ap.add_argument("--k-price", type=float, help="Override KCK27 price in cents/lb")
    ap.add_argument("--n-price", type=float, help="Override KCN27 price in cents/lb")
    ap.add_argument("--settle-only", action="store_true", help="Use official daily settle instead of live intraday quote")
    ap.add_argument("--no-download", action="store_true", help="Skip ICE report download")
    ap.add_argument("--samples", type=int, default=1, help="Number of samples to record in this run (default: 1)")
    ap.add_argument("--sample-interval", type=int, default=300, help="Interval between samples in seconds (default: 300 [5m])")
    ap.add_argument("--duration", type=int, default=0, help="Max run duration in seconds for daemon (0 = run indefinitely)")
    args = ap.parse_args()

    if args.test:
        print("[*] Testing Telegram Bot configuration...")
        test_msg = (
            "🤖 <b>KCquant Coffee Market Bot Initialized!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "✅ Tracking: <b>KC Futures (H27, K27, N27)</b>\n"
            "📈 Spreads: <b>H/K & K/N Calendar Spreads</b>\n"
            "📦 Inventory: <b>ICE Certified Warehouse & Grading Pass Rate</b>\n"
            f"📅 Time: {datetime.now(NY_TZ):%Y-%m-%d %H:%M:%S ET}"
        )
        ok, res = send_telegram_message(test_msg)
        if ok:
            print("✅ Success! Test message delivered to Telegram.")
            sys.exit(0)
        else:
            print(f"❌ Failed to send Telegram message: {res}")
            sys.exit(1)

    if args.daemon:
        print(f"[*] Starting persistent KC market Telegram bot daemon (Interval: {args.interval}s)...", flush=True)
        try:
            from kcquant.notify import register_telegram_bot_commands
            register_telegram_bot_commands()
        except Exception:
            pass
        print("[*] Refreshing latest ICE certified inventory reports on startup...", flush=True)
        try:
            if not args.no_download:
                dl = download_latest_reports(ROOT / "data" / "fundamentals" / "ice_cert_stock", days_back=10, force_check=True)
                print(f"[*] ICE inventory check complete ({len(dl)} new report(s) downloaded).", flush=True)
        except Exception as e:
            print(f"[!] Notice: Startup ICE report check skipped ({e}).", flush=True)
        from kcquant.quote_provider import get_active_quote_provider
        active_provider = get_active_quote_provider()
        if active_provider.name == "cqg" and active_provider.is_configured():
            print("[*] Pre-warming CQG Desktop live session for instant sub-second execution...", flush=True)
            try:
                from kcquant.cqg import get_warm_cqg_driver
                get_warm_cqg_driver()
                print("[*] CQG Desktop live session ready! Sub-second execution enabled.", flush=True)
            except Exception as e:
                print(f"[!] Notice: CQG pre-warm skipped ({e}). Will use fallback.", flush=True)
        else:
            print(f"[*] Active quote provider: {active_provider.name} (CQG pre-warm skipped).", flush=True)
        print(f"    Sending market updates every {args.interval // 60}m & listening for /pause and /resume. Press Ctrl+C to stop.", flush=True)

        # Read last report timestamp from log file so we resume cleanly
        last_report_ts = 0.0
        log_file = ROOT / "output" / "monitor" / "kc_telegram_log.jsonl"
        if log_file.exists():
            try:
                with open(log_file) as f:
                    lines = [line.strip() for line in f if line.strip()]
                    if lines:
                        last_entry = json.loads(lines[-1])
                        if "timestamp" in last_entry:
                            ts_str = last_entry["timestamp"]
                            dt_obj = datetime.fromisoformat(ts_str)
                            if dt_obj.tzinfo is None:
                                dt_obj = dt_obj.replace(tzinfo=ZoneInfo("UTC"))
                            last_report_ts = dt_obj.timestamp()
            except Exception:
                last_report_ts = 0.0

        offset = 0
        start_time = time.time()
        while _RUNNING:
            if args.duration > 0 and (time.time() - start_time) >= args.duration:
                print(f"[*] Target duration ({args.duration}s) reached. Exiting cleanly for runner handover...", flush=True)
                break
            try:
                # 1. Poll for /pause, /resume, /status, /now commands or control button taps
                offset, trigger_now = process_telegram_control_commands(offset)

                if trigger_now:
                    now_ny = datetime.now(NY_TZ)
                    print(f"[{now_ny:%H:%M:%S ET}] Immediate update requested from Telegram...", flush=True)
                    ok, res = run_telegram_update(
                        force=True, h_price=args.h_price,
                        k_price=args.k_price, n_price=args.n_price,
                        no_download=args.no_download,
                        prefer_live=not args.settle_only,
                        samples=args.samples,
                        sample_interval=args.sample_interval
                    )
                    print(f"    Result: {'Sent' if ok else 'Failed'} ({res})", flush=True)
                    last_report_ts = time.time()

                # 2. Check if it's time for the 15-minute scheduled report
                cur_time = time.time()
                if cur_time - last_report_ts >= args.interval:
                    now_ny = datetime.now(NY_TZ)
                    if is_bot_paused():
                        print(f"[{now_ny:%H:%M:%S ET}] Runner is PAUSED via Telegram. Skipping scheduled update...", flush=True)
                    else:
                        is_open, reason = is_market_open(now_ny)
                        if is_open or args.force:
                            print(f"[{now_ny:%H:%M:%S ET}] Market is open. Running {args.interval // 60}-min update...", flush=True)
                            ok, res = run_telegram_update(
                                force=args.force, h_price=args.h_price,
                                k_price=args.k_price, n_price=args.n_price,
                                no_download=args.no_download,
                                prefer_live=not args.settle_only,
                                samples=args.samples,
                                sample_interval=args.sample_interval
                            )
                            print(f"    Result: {'Sent' if ok else 'Failed'} ({res})", flush=True)
                        else:
                            print(f"[{now_ny:%H:%M:%S ET}] {reason}. Waiting...", flush=True)
                    last_report_ts = cur_time

                time.sleep(0.5)
            except KeyboardInterrupt:
                print("\n[*] Stopping Telegram bot daemon.", flush=True)
                break
            except Exception as e:
                print(f"[!] Error in loop: {e}. Retrying in 5s...", flush=True)
                time.sleep(5)

        print("[*] Telegram bot daemon exited cleanly.")
        try:
            from kcquant.cqg import _SHARED_DRIVER
            if _SHARED_DRIVER is not None:
                _SHARED_DRIVER.quit()
        except Exception:
            pass
        sys.exit(0)

    # Single-run execution
    offset, _ = process_telegram_control_commands()
    if is_bot_paused() and not args.force:
        print("[*] Notice: Runner is currently PAUSED via Telegram (use /resume in Telegram or --force).")
        sys.exit(0)
    ok, res = run_telegram_update(
        force=args.force, h_price=args.h_price,
        k_price=args.k_price, n_price=args.n_price,
        no_download=args.no_download,
        prefer_live=not args.settle_only,
        samples=args.samples,
        sample_interval=args.sample_interval
    )
    process_telegram_control_commands(offset)
    print(f"[*] Status: {'Delivered' if ok else 'Notice'} - {res}")


if __name__ == "__main__":
    main()
