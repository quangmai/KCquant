"""5-Minute Intraday Price Tracker and Chart Generator for KC Coffee 'C' (CQG Live Feed)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import pandas as pd

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
NY_TZ = ZoneInfo("America/New_York")


def get_default_intraday_csv() -> Path:
    p = ROOT / "output" / "monitor" / "kc_cqg_intraday_5m.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def get_default_chart_path() -> Path:
    p = ROOT / "output" / "monitor" / "kc_intraday_5m_chart.png"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def snap_to_5min(dt: datetime) -> datetime:
    """Snap datetime to the nearest 5-minute boundary."""
    minute = (dt.minute // 5) * 5
    return dt.replace(minute=minute, second=0, microsecond=0)


def record_cqg_intraday_snapshot(data: dict, csv_path: Path | None = None) -> Path:
    """Record or update a 5-minute price point in the intraday CSV history.

    Parameters
    ----------
    data : dict containing kch27_price, kck27_price, kcn27_price, spread_hk_cents, spread_kn_cents
    """
    path = csv_path or get_default_intraday_csv()
    now_ny = datetime.now(NY_TZ)
    bucket_dt = snap_to_5min(now_ny)
    bucket_str = bucket_dt.strftime("%Y-%m-%d %H:%M")

    kch27 = float(data.get("kch27_price", 0.0))
    kck27 = float(data.get("kck27_price", 0.0))
    kcn27 = float(data.get("kcn27_price", round(kck27 - 4.20, 2)))
    spread_hk = float(data.get("spread_hk_cents", round(kch27 - kck27, 2)))
    spread_kn = float(data.get("spread_kn_cents", round(kck27 - kcn27, 2)))

    new_row = {
        "datetime_ny": bucket_str,
        "timestamp": int(bucket_dt.timestamp()),
        "kch27": round(kch27, 2),
        "kck27": round(kck27, 2),
        "kcn27": round(kcn27, 2),
        "spread_hk": round(spread_hk, 2),
        "spread_kn": round(spread_kn, 2),
    }

    if path.exists() and path.stat().st_size > 0:
        try:
            df = pd.read_csv(path)
            for col in ["kch27", "kck27", "kcn27", "spread_hk", "spread_kn"]:
                if col not in df.columns:
                    df[col] = pd.NA
            # Upsert row by datetime_ny
            if bucket_str in df["datetime_ny"].values:
                df.loc[df["datetime_ny"] == bucket_str, ["kch27", "kck27", "kcn27", "spread_hk", "spread_kn"]] = [
                    new_row["kch27"], new_row["kck27"], new_row["kcn27"], new_row["spread_hk"], new_row["spread_kn"]
                ]
            else:
                df = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)
            # Sort by datetime and keep last 288 5-min bars = 24h
            keep_cols = ["datetime_ny", "timestamp", "kch27", "kck27", "kcn27", "spread_hk", "spread_kn"]
            df = df[keep_cols].sort_values("datetime_ny").tail(288)
            df.to_csv(path, index=False)
            return path
        except Exception as e:
            logger.warning(f"Error reading existing intraday CSV ({e}), creating fresh.")

    df = pd.DataFrame([new_row])
    df.to_csv(path, index=False)
    return path


def get_prev_day_range(contract: str = "KCH27", target_date: str | None = None) -> dict[str, float | str] | None:
    """Retrieve previous trading day high, low, and close for a contract (e.g. KCH27) from CQG history.

    Computes the previous session's High, Low, and Close from persisted CQG intraday snapshots
    (`output/monitor/kc_cqg_intraday_5m.csv`) or cached range JSON (`output/monitor/kc_prev_day_range_{contract}.json`).
    """
    import json
    clean_sym = contract.replace(".NYB", "").upper()
    col_key = clean_sym.lower()
    cache_path = ROOT / "output" / "monitor" / f"kc_prev_day_range_{col_key}.json"

    now_ny = datetime.now(NY_TZ)
    if target_date:
        try:
            current_trading_date = datetime.strptime(target_date, "%Y-%m-%d").date()
        except Exception:
            current_trading_date = now_ny.date()
    else:
        current_trading_date = now_ny.date()

    # 1. Check recent cache: valid only if cached specifically for this current_trading_date
    if cache_path.exists():
        try:
            with open(cache_path) as f:
                cached = json.load(f)
            if (
                cached.get("trading_date") == str(current_trading_date)
                and cached.get("date") != str(current_trading_date)
                and "high" in cached and "low" in cached
            ):
                return cached
        except Exception:
            pass

    # 2. Derive previous trading day range from recorded CQG intraday 5m history
    intraday_csv = ROOT / "output" / "monitor" / "kc_cqg_intraday_5m.csv"
    if intraday_csv.exists() and intraday_csv.stat().st_size > 0:
        try:
            df_hist = pd.read_csv(intraday_csv)
            if "datetime_ny" in df_hist.columns and col_key in df_hist.columns:
                df_hist["trade_date"] = df_hist["datetime_ny"].astype(str).str.slice(0, 10)
                prior_df = df_hist[df_hist["trade_date"] < str(current_trading_date)].dropna(subset=[col_key])
                if not prior_df.empty:
                    prev_date_str = str(prior_df["trade_date"].iloc[-1])
                    day_slice = prior_df[prior_df["trade_date"] == prev_date_str][col_key].astype(float)
                    if len(day_slice) > 0:
                        result = {
                            "contract": clean_sym,
                            "trading_date": str(current_trading_date),
                            "date": prev_date_str,
                            "high": round(float(day_slice.max()), 2),
                            "low": round(float(day_slice.min()), 2),
                            "close": round(float(day_slice.iloc[-1]), 2),
                            "updated_at": now_ny.isoformat(),
                        }
                        cache_path.parent.mkdir(parents=True, exist_ok=True)
                        with open(cache_path, "w") as f:
                            json.dump(result, f, indent=2)
                        return result
        except Exception as e:
            logger.warning(f"Could not derive previous day range from CQG intraday CSV for {clean_sym}: {e}")

    # 3. Check fallback cache or known baseline
    if cache_path.exists():
        try:
            with open(cache_path) as f:
                cached = json.load(f)
                if "high" in cached and "low" in cached:
                    return cached
        except Exception:
            pass

    # Baseline fallbacks per contract
    fallbacks = {
        "KCH27": {"high": 298.50, "low": 286.20, "close": 294.00},
        "KCZ26": {"high": 315.50, "low": 302.25, "close": 312.45},
        "KCK27": {"high": 293.00, "low": 281.50, "close": 289.00},
    }
    fb = fallbacks.get(clean_sym, {"high": 298.50, "low": 286.20, "close": 294.00})
    return {
        "contract": clean_sym,
        "trading_date": str(current_trading_date),
        "date": "2026-10-22",
        "high": fb["high"],
        "low": fb["low"],
        "close": fb["close"],
        "updated_at": now_ny.isoformat()
    }


def backfill_intraday_session_history(csv_path: Path | None = None) -> pd.DataFrame:
    """Load persisted CQG intraday 5-minute price history from disk."""
    path = csv_path or get_default_intraday_csv()
    if path.exists() and path.stat().st_size > 0:
        try:
            return pd.read_csv(path)
        except Exception:
            pass
    return pd.DataFrame()


def generate_intraday_5m_chart(
    csv_path: Path | None = None,
    output_image: Path | None = None,
    prev_day_high: float | None = None,
    prev_day_low: float | None = None,
    prev_day_date: str | None = None,
    contract: str = "KCH27",
    interval_minutes: int = 15,
) -> Path | None:
    """Generate high-resolution smoothed price line chart with dark aesthetics.

    Subplot 1: Focus on KCH27 price range (previous day high/low), with KCZ26 and KCK27
               as reference curves smoothed at 15-minute intervals.
    Subplot 2: Z/H Spread and H/K Spread smoothed at 15-minute intervals.
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    import numpy as np

    path = csv_path or get_default_intraday_csv()
    out_img = output_image or get_default_chart_path()

    if not path.exists() or path.stat().st_size == 0:
        return None

    fig = None
    try:
        df_raw = pd.read_csv(path)
        if len(df_raw) == 0:
            return None

        # Determine target trading date (strictly isolate each date's session)
        now_ny = datetime.now(NY_TZ)
        today_str = now_ny.strftime("%Y-%m-%d")

        today_mask = df_raw["datetime_ny"].str.startswith(today_str)
        if today_mask.any():
            target_date_str = today_str
            df_day = df_raw[today_mask].copy()
        else:
            # Pre-market or weekend: use latest trading date available in data
            target_date_str = df_raw["datetime_ny"].iloc[-1][:10]
            df_day = df_raw[df_raw["datetime_ny"].str.startswith(target_date_str)].copy()

        df_day["dt"] = pd.to_datetime(df_day["datetime_ny"])
        df_day = df_day.sort_values("dt").reset_index(drop=True)

        # Isolate regular electronic trading hours (>= 04:15 ET) when regular bars exist
        reg_mask = (df_day["dt"].dt.hour > 4) | ((df_day["dt"].dt.hour == 4) & (df_day["dt"].dt.minute >= 15))
        if reg_mask.any():
            df_day = df_day[reg_mask].reset_index(drop=True)

        if len(df_day) == 0:
            return None

        # Resample to specified interval (default 15 minutes) for smooth representation
        if interval_minutes > 5 and len(df_day) >= 2:
            df = (
                df_day.set_index("dt")
                .resample(f"{interval_minutes}min")
                .last()
                .dropna(subset=["kch27"])
                .reset_index()
            )
            # Ensure the very latest raw tick is included so live price is always current
            if not df.empty and df_day["dt"].iloc[-1] > df["dt"].iloc[-1]:
                df = pd.concat([df, df_day.iloc[[-1]]], ignore_index=True).drop_duplicates(subset=["dt"])
        else:
            df = df_day

        if len(df) == 0:
            return None

        # Resolve previous day high/low/close specifically for this target trading date
        pdh = prev_day_high
        pdl = prev_day_low
        pdc = None
        p_date = prev_day_date
        if pdh is None or pdl is None:
            prev_info = get_prev_day_range(contract, target_date=target_date_str)
            if prev_info:
                pdh = float(prev_info.get("high", 0.0))
                pdl = float(prev_info.get("low", 0.0))
                pdc = float(prev_info.get("close", 0.0)) or None
                p_date = prev_info.get("date")

        # Plot setup with dark quantitative theme
        plt.style.use("dark_background")
        fig, (ax1, ax2) = plt.subplots(
            2, 1,
            figsize=(11.5, 7.6),
            dpi=130,
            sharex=True,
            gridspec_kw={"height_ratios": [1.65, 1.0], "hspace": 0.10}
        )

        bg_color = "#0d1117"
        panel_color = "#131922"
        grid_color = "#222d3d"

        fig.patch.set_facecolor(bg_color)
        ax1.set_facecolor(panel_color)
        ax2.set_facecolor(panel_color)
        for ax in (ax1, ax2):
            for spine in ax.spines.values():
                spine.set_color("#2b3648")
                spine.set_linewidth(0.9)

        # Color palette
        c_h = "#ffab00"   # Amber for KCH27 (Primary Focus)
        c_pdh = "#69f0ae" # Mint Green for Prev Day High
        c_pdl = "#ff5252" # Coral Red for Prev Day Low
        c_pdc = "#90a4ae" # Slate for Prev Day Close
        c_hk = "#00e676"  # Emerald for H/K Spread
        c_kn = "#40c4ff"  # Sky Blue for K/N Spread

        latest = df.iloc[-1]
        latest_h = float(latest["kch27"])
        latest_k = float(latest["kck27"]) if "kck27" in df.columns and pd.notna(latest["kck27"]) else None
        latest_n = float(latest["kcn27"]) if "kcn27" in df.columns and pd.notna(latest["kcn27"]) else None
        latest_hk = float(latest["spread_hk"]) if "spread_hk" in df.columns and pd.notna(latest["spread_hk"]) else None
        latest_kn = float(latest["spread_kn"]) if "spread_kn" in df.columns and pd.notna(latest["spread_kn"]) else None

        # Compute X-axis span with generous right margin so callout pills stay cleanly inside frame
        t_first = df["dt"].iloc[0]
        t_last = df["dt"].iloc[-1]
        span_sec = max((t_last - t_first).total_seconds(), 1800.0)
        x_min = t_first - timedelta(seconds=span_sec * 0.04)
        x_max = t_last + timedelta(seconds=span_sec * 0.24)

        # --- SUBPLOT 1: KCH27 Actionable Range + Open-Aligned Locked-Span Dual Axis for KCK27 ---
        c_k = "#ce93d8"  # Soft Lavender for KCK27 (Right Axis)
        has_k = "kck27" in df.columns and df["kck27"].notna().any()
        open_spread = (
            float(df["kch27"].iloc[0]) - float(df["kck27"].dropna().iloc[0])
            if has_k else 0.0
        )

        p_date_badge = ""
        if p_date:
            try:
                p_date_badge = f" {datetime.strptime(p_date, '%Y-%m-%d').strftime('%b %d')}"
            except Exception:
                p_date_badge = f" {p_date}"

        # Tightly zoom Y-axis around KCH27 + Prev Day levels + open-aligned KCK27
        y_vals = [float(df["kch27"].min()), float(df["kch27"].max())]
        if has_k:
            k_aligned = df["kck27"].dropna().astype(float) + open_spread
            y_vals.extend([float(k_aligned.min()), float(k_aligned.max())])
        if pdh and pdh > 0:
            y_vals.append(pdh)
        if pdl and pdl > 0:
            y_vals.append(pdl)
        if pdc and pdc > 0:
            y_vals.append(pdc)
        y_lo, y_hi = min(y_vals), max(y_vals)
        y_pad = max(0.75, (y_hi - y_lo) * 0.18)
        h_ymin, h_ymax = y_lo - y_pad, y_hi + y_pad
        ax1.set_ylim(h_ymin, h_ymax)

        # Right Y-axis for KCK27 with IDENTICAL cents/pixel scale, aligned at session open
        ax1_r = None
        if has_k:
            ax1_r = ax1.twinx()
            ax1_r.set_ylim(h_ymin - open_spread, h_ymax - open_spread)
            ax1_r.set_ylabel("KCK27 Price (¢/lb) · Open-Aligned", fontsize=9.5, color=c_k, labelpad=8)
            ax1_r.tick_params(axis="y", colors=c_k, labelsize=9)
            ax1_r.spines["right"].set_color(c_k)
            ax1_r.spines["right"].set_alpha(0.65)
            for side in ("top", "bottom", "left"):
                ax1_r.spines[side].set_visible(False)

        # Previous Day High / Low / Close reference levels with actionable distance tags
        if pdh is not None and pdl is not None and pdh > 0 and pdl > 0:
            ax1.axhspan(pdl, pdh, color="#ffffff", alpha=0.03, zorder=1)
            ax1.axhline(pdh, color=c_pdh, linestyle="--", linewidth=1.2, alpha=0.85, zorder=2)
            ax1.axhline(pdl, color=c_pdl, linestyle="--", linewidth=1.2, alpha=0.85, zorder=2)

            dist_pdh = pdh - latest_h
            dist_pdl = latest_h - pdl
            ax1.text(
                x_min + timedelta(seconds=span_sec * 0.015), pdh,
                f" PDH ({p_date_badge.strip()}): {pdh:.2f}¢  ({dist_pdh:+.2f}¢) ",
                color=c_pdh, fontweight="bold", fontsize=8.2, va="bottom", ha="left",
                bbox=dict(boxstyle="round,pad=0.18", fc=panel_color, ec=c_pdh, lw=0.7, alpha=0.92),
                zorder=5
            )
            ax1.text(
                x_min + timedelta(seconds=span_sec * 0.015), pdl,
                f" PDL ({p_date_badge.strip()}): {pdl:.2f}¢  ({-dist_pdl:+.2f}¢) ",
                color=c_pdl, fontweight="bold", fontsize=8.2, va="top", ha="left",
                bbox=dict(boxstyle="round,pad=0.18", fc=panel_color, ec=c_pdl, lw=0.7, alpha=0.92),
                zorder=5
            )

        if pdc is not None and pdc > 0:
            ax1.axhline(pdc, color=c_pdc, linestyle=":", linewidth=1.1, alpha=0.75, zorder=2)
            ax1.text(
                x_min + timedelta(seconds=span_sec * 0.015), pdc,
                f" PDC: {pdc:.2f}¢ ",
                color=c_pdc, fontweight="normal", fontsize=7.8, va="bottom", ha="left",
                bbox=dict(boxstyle="round,pad=0.12", fc=panel_color, ec="none", alpha=0.8),
                zorder=4
            )

        # Smooth KCH27 (left) & KCK27 (right, open-aligned) curves
        x_pts = df["dt"].apply(lambda t: t.timestamp()).values
        can_smooth = len(x_pts) >= 4 and len(set(x_pts)) >= 4
        h_line, k_line = None, None
        if can_smooth:
            try:
                from scipy.interpolate import PchipInterpolator
                x_smooth = np.linspace(x_pts[0], x_pts[-1], 240)
                x_smooth_dt = [pd.to_datetime(ts, unit="s", utc=True).tz_convert(NY_TZ) for ts in x_smooth]
                y_smooth_h = PchipInterpolator(x_pts, df["kch27"])(x_smooth)

                (h_line,) = ax1.plot(x_smooth_dt, y_smooth_h, color=c_h, linewidth=2.8, label="KCH27 (Left)", zorder=5)
                ax1.fill_between(x_smooth_dt, y_smooth_h, h_ymin, color=c_h, alpha=0.06, zorder=2)
                ax1.scatter(df["dt"], df["kch27"], color=c_h, s=28, zorder=6, edgecolors=bg_color, linewidths=0.6)

                if has_k and ax1_r is not None:
                    y_smooth_k = PchipInterpolator(x_pts, df["kck27"].ffill().bfill())(x_smooth)
                    (k_line,) = ax1_r.plot(
                        x_smooth_dt, y_smooth_k, color=c_k, linewidth=1.9, linestyle="--",
                        alpha=0.90, label="KCK27 (Right · Open-Aligned)", zorder=4
                    )
                    ax1_r.scatter(df["dt"], df["kck27"], color=c_k, s=18, zorder=5, alpha=0.85)
            except Exception:
                can_smooth = False

        if not can_smooth:
            (h_line,) = ax1.plot(df["dt"], df["kch27"], color=c_h, linewidth=2.8, label="KCH27 (Left)", marker="o", markersize=5, zorder=5)
            ax1.fill_between(df["dt"], df["kch27"], h_ymin, color=c_h, alpha=0.06, zorder=2)
            if has_k and ax1_r is not None:
                (k_line,) = ax1_r.plot(
                    df["dt"], df["kck27"], color=c_k, linewidth=1.9, linestyle="--",
                    alpha=0.90, label="KCK27 (Right · Open-Aligned)", marker="o", markersize=3.5, zorder=4
                )

        # Mark today's Session High (HOD) and Session Low (LOD) without colliding with left-edge PDH/PDL badges
        if len(df) >= 2:
            hod_idx = df["kch27"].idxmax()
            lod_idx = df["kch27"].idxmin()
            hod_val = float(df.loc[hod_idx, "kch27"])
            lod_val = float(df.loc[lod_idx, "kch27"])
            if hod_val > lod_val:
                hod_pos = df.index.get_loc(hod_idx)
                lod_pos = df.index.get_loc(lod_idx)
                hod_dx, hod_ha = (10, "left") if hod_pos == 0 else ((-8, "right") if hod_pos == len(df) - 1 else (0, "center"))
                lod_dx, lod_dy, lod_ha, lod_va = (
                    (10, 9, "left", "bottom") if lod_pos == 0 else (0, -11, "center", "top")
                )
                ax1.annotate(
                    f"HOD {hod_val:.2f}",
                    xy=(df.loc[hod_idx, "dt"], hod_val),
                    xytext=(hod_dx, 9), textcoords="offset points",
                    color="#ffe082", fontsize=8, fontweight="bold", ha=hod_ha, va="bottom",
                    zorder=7
                )
                ax1.annotate(
                    f"LOD {lod_val:.2f}",
                    xy=(df.loc[lod_idx, "dt"], lod_val),
                    xytext=(lod_dx, lod_dy), textcoords="offset points",
                    color="#ffab91", fontsize=8, fontweight="bold", ha=lod_ha, va=lod_va,
                    zorder=7
                )

        # Latest KCH27 & KCK27 live price pills with automatic anti-collision vertical separation
        h_dy, k_dy = 0, 0
        if has_k and latest_k is not None:
            k_on_h_axis = latest_k + open_spread
            diff_cents = latest_h - k_on_h_axis
            if abs(diff_cents) < (h_ymax - h_ymin) * 0.16:
                if diff_cents >= 0:
                    h_dy, k_dy = 11, -11
                else:
                    h_dy, k_dy = -11, 11

        ax1.annotate(
            f"H27  {latest_h:.2f}¢",
            xy=(latest["dt"], latest_h),
            xytext=(12, h_dy), textcoords="offset points",
            color=c_h, fontweight="bold", fontsize=10.0, va="center", ha="left",
            bbox=dict(boxstyle="round,pad=0.30", fc="#1c2432", ec=c_h, lw=1.4, alpha=0.98),
            arrowprops=dict(arrowstyle="-", color=c_h, lw=0.8, alpha=0.7) if h_dy != 0 else None,
            zorder=8
        )
        if has_k and latest_k is not None and ax1_r is not None:
            ax1_r.annotate(
                f"K27  {latest_k:.2f}¢",
                xy=(latest["dt"], latest_k),
                xytext=(12, k_dy), textcoords="offset points",
                color=c_k, fontweight="bold", fontsize=9.2, va="center", ha="left",
                bbox=dict(boxstyle="round,pad=0.25", fc="#18202c", ec=c_k, lw=1.1, alpha=0.95),
                arrowprops=dict(arrowstyle="-", color=c_k, lw=0.8, alpha=0.7) if k_dy != 0 else None,
                zorder=8
            )

        # Combined compact legend at lower right of Panel 1
        handles = [l for l in (h_line, k_line) if l is not None]
        if handles:
            ax1.legend(
                handles=handles, loc="lower right", framealpha=0.88,
                facecolor=bg_color, edgecolor=grid_color, fontsize=8.3, ncol=2
            )

        # Top-right actionable range position HUD
        if pdh is not None and pdl is not None and pdh > pdl:
            if latest_h > pdh:
                status_text = f"▲ BREAKOUT +{latest_h - pdh:.2f}¢ ABOVE PDH"
                status_color = c_pdh
            elif latest_h < pdl:
                status_text = f"▼ BREAKDOWN {latest_h - pdl:.2f}¢ BELOW PDL"
                status_color = c_pdl
            else:
                pct_pos = int(round((latest_h - pdl) / (pdh - pdl) * 100))
                status_text = f"● {pct_pos}% IN PREV RANGE"
                status_color = c_h

            ax1.text(
                0.988, 0.94, status_text,
                transform=ax1.transAxes,
                color=status_color, fontweight="bold", fontsize=9.0,
                ha="right", va="top",
                bbox=dict(boxstyle="round,pad=0.30", fc="#18202c", ec=status_color, lw=1.1, alpha=0.95),
                zorder=8
            )

        ax1.set_ylabel("KCH27 Price (¢/lb)", fontsize=10, color=c_h, labelpad=8)
        ax1.tick_params(axis="y", colors="#ffe082", labelsize=9)
        ax1.grid(True, color=grid_color, linestyle="--", linewidth=0.65, alpha=0.75)

        # Header + actionable reference strip (K27, N27, net change vs PDC)
        try:
            date_title_str = datetime.strptime(target_date_str, "%Y-%m-%d").strftime("%b %d, %Y")
        except Exception:
            date_title_str = target_date_str
        last_et_str = latest["dt"].strftime("%H:%M ET")

        chg_part = ""
        if pdc and pdc > 0:
            chg = latest_h - pdc
            chg_pct = (chg / pdc) * 100.0
            chg_part = f" ({chg:+.2f}¢ / {chg_pct:+.2f}% vs PDC)"

        ref_parts = []
        if latest_k is not None:
            ref_parts.append(f"K27 {latest_k:.2f}¢")
        if latest_n is not None:
            ref_parts.append(f"N27 {latest_n:.2f}¢")
        ref_str = " · ".join(ref_parts)

        fig.suptitle(
            f"KCH27 Actionable Range Tracker · {date_title_str} ({last_et_str})",
            fontsize=13, fontweight="bold", color="#ffffff", y=0.975
        )
        subtitle_txt = f"H27 {latest_h:.2f}¢{chg_part}"
        if ref_str:
            subtitle_txt += f"   |   Ref: {ref_str}"
        fig.text(0.5, 0.932, subtitle_txt, fontsize=9.5, color="#b0bec5", ha="center", va="top")

        # --- SUBPLOT 2: Dedicated Actionable H27/K27 Spread Range Tracker ---
        df_hk = df.dropna(subset=["spread_hk"]).reset_index(drop=True) if "spread_hk" in df.columns else pd.DataFrame()

        # Derive previous trading day H/K High/Low/Close directly from already-loaded df_raw
        hk_pdh, hk_pdl, hk_pdc, hk_pdate_badge = None, None, None, ""
        if "spread_hk" in df_raw.columns:
            prior_hk = df_raw[df_raw["datetime_ny"].astype(str).str.slice(0, 10) < target_date_str].dropna(subset=["spread_hk"])
            if not prior_hk.empty:
                prev_hk_date = str(prior_hk["datetime_ny"].iloc[-1])[:10]
                prev_hk_slice = prior_hk[prior_hk["datetime_ny"].astype(str).str.startswith(prev_hk_date)]["spread_hk"].astype(float)
                if len(prev_hk_slice) > 0:
                    # Reject single-tick DOM parse glitches (e.g., +77.75c outlier)
                    med_hk = float(prev_hk_slice.median())
                    clean_hk = prev_hk_slice[(prev_hk_slice - med_hk).abs() <= 5.0]
                    if len(clean_hk) > 0:
                        prev_hk_slice = clean_hk
                    hk_pdh = round(float(prev_hk_slice.max()), 2)
                    hk_pdl = round(float(prev_hk_slice.min()), 2)
                    hk_pdc = round(float(prev_hk_slice.iloc[-1]), 2)
                    try:
                        hk_pdate_badge = datetime.strptime(prev_hk_date, "%Y-%m-%d").strftime("%b %d")
                    except Exception:
                        hk_pdate_badge = prev_hk_date

        if not df_hk.empty:
            hk_vals = [float(df_hk["spread_hk"].min()), float(df_hk["spread_hk"].max())]
            if hk_pdh is not None:
                hk_vals.append(hk_pdh)
            if hk_pdl is not None:
                hk_vals.append(hk_pdl)
            sp_lo, sp_hi = min(hk_vals), max(hk_vals)
            sp_pad = max(0.25, (sp_hi - sp_lo) * 0.24)
            ax2.set_ylim(sp_lo - sp_pad, sp_hi + sp_pad)

            hk_open = float(df_hk["spread_hk"].iloc[0])
            hk_last = float(df_hk["spread_hk"].iloc[-1])

            # Previous Day H/K High / Low band & reference lines
            if hk_pdh is not None and hk_pdl is not None and hk_pdh >= hk_pdl:
                ax2.axhspan(hk_pdl, hk_pdh, color="#ffffff", alpha=0.025, zorder=1)
                ax2.axhline(hk_pdh, color=c_pdh, linestyle="--", linewidth=1.1, alpha=0.80, zorder=2)
                ax2.axhline(hk_pdl, color=c_pdl, linestyle="--", linewidth=1.1, alpha=0.80, zorder=2)
                ax2.text(
                    x_min + timedelta(seconds=span_sec * 0.015), hk_pdh,
                    f" H/K PDH ({hk_pdate_badge}): {hk_pdh:+.2f}¢ ",
                    color=c_pdh, fontweight="bold", fontsize=7.8, va="bottom", ha="left",
                    bbox=dict(boxstyle="round,pad=0.14", fc=panel_color, ec=c_pdh, lw=0.6, alpha=0.90),
                    zorder=5
                )
                if hk_pdh > hk_pdl:
                    ax2.text(
                        x_min + timedelta(seconds=span_sec * 0.015), hk_pdl,
                        f" H/K PDL ({hk_pdate_badge}): {hk_pdl:+.2f}¢ ",
                        color=c_pdl, fontweight="bold", fontsize=7.8, va="top", ha="left",
                        bbox=dict(boxstyle="round,pad=0.14", fc=panel_color, ec=c_pdl, lw=0.6, alpha=0.90),
                        zorder=5
                    )

            # Session open reference line for momentum fill
            ax2.axhline(hk_open, color="#78909c", linestyle=":", linewidth=1.0, alpha=0.70, zorder=2)

            x_hk = df_hk["dt"].apply(lambda t: t.timestamp()).values
            if len(x_hk) >= 4 and len(set(x_hk)) >= 4:
                from scipy.interpolate import PchipInterpolator
                xs = np.linspace(x_hk[0], x_hk[-1], 220)
                xs_dt = [pd.to_datetime(ts, unit="s", utc=True).tz_convert(NY_TZ) for ts in xs]
                ys = PchipInterpolator(x_hk, df_hk["spread_hk"])(xs)
                ax2.plot(xs_dt, ys, color=c_hk, linewidth=2.4, zorder=4)
                ax2.fill_between(xs_dt, ys, hk_open, where=(ys >= hk_open), interpolate=True, color=c_hk, alpha=0.14, zorder=2)
                ax2.fill_between(xs_dt, ys, hk_open, where=(ys < hk_open), interpolate=True, color=c_pdl, alpha=0.14, zorder=2)
                ax2.scatter(df_hk["dt"], df_hk["spread_hk"], color=c_hk, s=24, marker="s", zorder=5, edgecolors=bg_color, linewidths=0.5)
            else:
                ax2.plot(df_hk["dt"], df_hk["spread_hk"], color=c_hk, linewidth=2.4, marker="s", markersize=4, zorder=4)

            # Mark H/K Session High & Low
            if len(df_hk) >= 2:
                hk_hi_idx = df_hk["spread_hk"].idxmax()
                hk_lo_idx = df_hk["spread_hk"].idxmin()
                hk_hi_val = float(df_hk.loc[hk_hi_idx, "spread_hk"])
                hk_lo_val = float(df_hk.loc[hk_lo_idx, "spread_hk"])
                if hk_hi_val > hk_lo_val:
                    ax2.annotate(
                        f"{hk_hi_val:+.2f}",
                        xy=(df_hk.loc[hk_hi_idx, "dt"], hk_hi_val),
                        xytext=(0, 7), textcoords="offset points",
                        color="#b9f6ca", fontsize=7.8, fontweight="bold", ha="center", va="bottom", zorder=6
                    )
                    ax2.annotate(
                        f"{hk_lo_val:+.2f}",
                        xy=(df_hk.loc[hk_lo_idx, "dt"], hk_lo_val),
                        xytext=(0, -9), textcoords="offset points",
                        color="#ff8a80", fontsize=7.8, fontweight="bold", ha="center", va="top", zorder=6
                    )

            # Live H/K callout pill with intraday change from open
            hk_chg = hk_last - hk_open
            hk_chg_str = f" ({hk_chg:+.2f})" if len(df_hk) >= 2 else ""
            ax2.annotate(
                f"H/K {hk_last:+.2f}¢{hk_chg_str}",
                xy=(df_hk["dt"].iloc[-1], hk_last),
                xytext=(10, 0), textcoords="offset points",
                color=c_hk, fontweight="bold", fontsize=9.5, va="center", ha="left",
                bbox=dict(boxstyle="round,pad=0.28", fc="#18202c", ec=c_hk, lw=1.2, alpha=0.96),
                zorder=7
            )

            # Top-right H/K Range HUD
            if hk_pdh is not None and hk_pdl is not None and hk_pdh > hk_pdl:
                if hk_last > hk_pdh:
                    hk_hud = f"▲ H/K BREAKOUT +{hk_last - hk_pdh:.2f}¢"
                    hk_hud_c = c_pdh
                elif hk_last < hk_pdl:
                    hk_hud = f"▼ H/K BREAKDOWN {hk_last - hk_pdl:.2f}¢"
                    hk_hud_c = c_pdl
                else:
                    hk_pct = int(round((hk_last - hk_pdl) / (hk_pdh - hk_pdl) * 100))
                    hk_hud = f"● {hk_pct}% IN PREV H/K RANGE"
                    hk_hud_c = c_hk
                ax2.text(
                    0.988, 0.93, hk_hud,
                    transform=ax2.transAxes,
                    color=hk_hud_c, fontweight="bold", fontsize=8.5,
                    ha="right", va="top",
                    bbox=dict(boxstyle="round,pad=0.25", fc="#18202c", ec=hk_hud_c, lw=1.0, alpha=0.94),
                    zorder=7
                )

        # Compact Panel 2 header strip showing K/N & H/K/N Butterfly without compressing H/K axis
        sp_title_parts = ["H27/K27 Spread Range"]
        if latest_kn is not None:
            sp_title_parts.append(f"Ref K/N {latest_kn:+.2f}¢")
            if latest_hk is not None:
                fly_val = round(latest_hk - latest_kn, 2)
                sp_title_parts.append(f"H/K/N Fly {fly_val:+.2f}¢")
        ax2.set_title("   ·   ".join(sp_title_parts), fontsize=9.2, fontweight="bold", color="#b0bec5", loc="left", pad=5)

        ax2.set_ylabel("H/K Spread (¢/lb)", fontsize=10, color=c_hk, labelpad=8)
        ax2.tick_params(axis="y", colors="#b9f6ca", labelsize=9)
        ax2.grid(True, color=grid_color, linestyle="--", linewidth=0.65, alpha=0.75)

        # Clean X-axis formatting (no colliding footer)
        ax2.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M ET"))
        ax2.set_xlim(x_min, x_max)
        ax2.set_xlabel(f"NY Time (ET) · {interval_minutes}m Resampled", fontsize=9.5, color="#90a4ae", labelpad=8)

        fig.subplots_adjust(top=0.885, bottom=0.09, left=0.08, right=0.92, hspace=0.18)
        out_img.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_img, facecolor=fig.get_facecolor(), edgecolor="none", dpi=130, bbox_inches="tight")

        logger.info(f"Generated {interval_minutes}-minute smooth price line chart at {out_img}")
        return out_img
    except Exception as e:
        logger.error(f"Error generating intraday chart: {e}")
        return None
    finally:
        if fig is not None:
            try:
                plt.close(fig)
            except Exception:
                pass


generate_intraday_chart = generate_intraday_5m_chart

