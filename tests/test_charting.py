"""Tests for 5-minute intraday price tracker, chart generator, and photo dispatch."""
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo
import pandas as pd
import pytest

from kcquant.charting import (
    snap_to_5min,
    record_cqg_intraday_snapshot,
    generate_intraday_5m_chart,
    get_prev_day_range,
)
from kcquant.notify import send_telegram_photo

NY_TZ = ZoneInfo("America/New_York")


def test_snap_to_5min():
    dt1 = datetime(2026, 10, 22, 10, 13, 45, tzinfo=NY_TZ)
    snapped1 = snap_to_5min(dt1)
    assert snapped1.minute == 10
    assert snapped1.second == 0

    dt2 = datetime(2026, 10, 22, 10, 17, 2, tzinfo=NY_TZ)
    snapped2 = snap_to_5min(dt2)
    assert snapped2.minute == 15
    assert snapped2.second == 0


def test_record_cqg_intraday_snapshot(tmp_path):
    csv_file = tmp_path / "test_intraday_5m.csv"
    data = {
        "kch27_price": 291.10,
        "kck27_price": 286.75,
        "kcn27_price": 282.30,
        "spread_hk_cents": 4.35,
        "spread_kn_cents": 4.45,
    }

    res_path = record_cqg_intraday_snapshot(data, csv_path=csv_file)
    assert res_path.exists()

    df = pd.read_csv(res_path)
    assert len(df) == 1
    assert df["kch27"].iloc[0] == 291.10
    assert df["kcn27"].iloc[0] == 282.30
    assert df["spread_hk"].iloc[0] == 4.35
    assert df["spread_kn"].iloc[0] == 4.45


def test_get_prev_day_range_fallback(tmp_path):
    with patch("kcquant.charting.ROOT", tmp_path):
        res = get_prev_day_range("KCZ26")
        assert res is not None
        assert res["contract"] == "KCZ26"
        assert res["high"] > 0
        assert res["low"] > 0
        assert res["high"] >= res["low"]


def test_get_prev_day_range_from_cqg_history(tmp_path):
    monitor_dir = tmp_path / "output" / "monitor"
    monitor_dir.mkdir(parents=True, exist_ok=True)
    csv_file = monitor_dir / "kc_cqg_intraday_5m.csv"
    rows = [
        {"datetime_ny": "2026-10-21 09:00", "timestamp": 1729515600, "kcz26": 308.35, "kch27": 292.10, "kck27": 287.00, "spread_zh": 16.25, "spread_hk": 5.10},
        {"datetime_ny": "2026-10-21 10:30", "timestamp": 1729521000, "kcz26": 317.90, "kch27": 298.40, "kck27": 293.00, "spread_zh": 19.50, "spread_hk": 5.40},
        {"datetime_ny": "2026-10-21 13:25", "timestamp": 1729531500, "kcz26": 316.15, "kch27": 296.80, "kck27": 291.50, "spread_zh": 19.35, "spread_hk": 5.30},
        {"datetime_ny": "2026-10-22 04:15", "timestamp": 1729584900, "kcz26": 315.00, "kch27": 295.50, "kck27": 290.20, "spread_zh": 19.50, "spread_hk": 5.30},
    ]
    pd.DataFrame(rows).to_csv(csv_file, index=False)

    with patch("kcquant.charting.ROOT", tmp_path):
        res = get_prev_day_range("KCZ26", target_date="2026-10-22")
        assert res is not None
        assert res["date"] == "2026-10-21"
        assert res["high"] == 317.90
        assert res["low"] == 308.35
        assert res["close"] == 316.15



def test_generate_intraday_5m_chart(tmp_path):
    csv_file = tmp_path / "test_chart_data.csv"
    out_img = tmp_path / "test_chart.png"

    # Seed 3 5-minute points
    rows = [
        {"datetime_ny": "2026-10-22 09:30", "timestamp": 1729603800, "kcz26": 305.0, "kch27": 291.5, "kck27": 287.0, "spread_zh": 13.5, "spread_hk": 4.5},
        {"datetime_ny": "2026-10-22 09:35", "timestamp": 1729604100, "kcz26": 304.8, "kch27": 291.2, "kck27": 286.9, "spread_zh": 13.6, "spread_hk": 4.3},
        {"datetime_ny": "2026-10-22 09:40", "timestamp": 1729604400, "kcz26": 304.5, "kch27": 291.0, "kck27": 286.7, "spread_zh": 13.5, "spread_hk": 4.3},
    ]
    pd.DataFrame(rows).to_csv(csv_file, index=False)

    img_res = generate_intraday_5m_chart(
        csv_path=csv_file,
        output_image=out_img,
        prev_day_high=317.90,
        prev_day_low=308.35
    )
    assert img_res is not None
    assert img_res.exists()
    assert img_res.stat().st_size > 1000  # Non-trivial image file generated


def test_generate_intraday_chart_15m_smoothing(tmp_path):
    csv_file = tmp_path / "test_15m_data.csv"
    out_img = tmp_path / "test_15m_chart.png"

    # Create 8 5-minute points spanning > 30 minutes
    rows = []
    base_ts = 1729603800
    for i in range(8):
        dt_str = f"2026-10-22 09:{i*5:02d}"
        rows.append({
            "datetime_ny": dt_str,
            "timestamp": base_ts + i * 300,
            "kcz26": 305.0 - i * 0.2,
            "kch27": 291.5 - i * 0.15,
            "kck27": 287.0 - i * 0.1,
            "spread_zh": 13.5 - i * 0.05,
            "spread_hk": 4.5 - i * 0.05,
        })
    pd.DataFrame(rows).to_csv(csv_file, index=False)

    img = generate_intraday_5m_chart(
        csv_path=csv_file,
        output_image=out_img,
        interval_minutes=15,
        prev_day_high=317.90,
        prev_day_low=308.35
    )
    assert img is not None
    assert img.exists()
    assert img.stat().st_size > 1000


def test_send_telegram_photo_success(tmp_path):
    fake_img = tmp_path / "chart.png"
    fake_img.write_bytes(b"\x89PNG\r\n\x1a\nfakeimagebytes")

    with patch("kcquant.notify._SESSION.post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"ok": True, "result": {"message_id": 999}}
        mock_post.return_value = mock_resp

        ok, msg = send_telegram_photo(
            fake_img,
            caption="☕ <b>KC Monitor</b>",
            token="fake_token",
            chat_id="fake_chat"
        )
        assert ok is True
        assert "successfully" in msg


def test_send_telegram_photo_missing_token(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    fake_img = tmp_path / "chart.png"
    fake_img.write_bytes(b"data")

    ok, msg = send_telegram_photo(fake_img, token="", chat_id="")
    assert ok is False
    assert "Missing" in msg


def test_daily_chart_isolates_new_trading_day(tmp_path):
    csv_file = tmp_path / "mixed_intraday.csv"
    out_img = tmp_path / "daily_chart.png"

    # Yesterday: 2026-10-22, Today: 2026-10-23
    rows = [
        # Yesterday bars
        {"datetime_ny": "2026-10-22 04:15", "timestamp": 1729584900, "kcz26": 315.0, "kch27": 300.0, "kck27": 295.0, "spread_zh": 15.0, "spread_hk": 5.0},
        {"datetime_ny": "2026-10-22 10:00", "timestamp": 1729605600, "kcz26": 316.0, "kch27": 301.0, "kck27": 296.0, "spread_zh": 15.0, "spread_hk": 5.0},
        # Today bars
        {"datetime_ny": "2026-10-23 04:15", "timestamp": 1729671300, "kcz26": 311.0, "kch27": 296.0, "kck27": 291.5, "spread_zh": 15.0, "spread_hk": 4.5},
        {"datetime_ny": "2026-10-23 04:30", "timestamp": 1729672200, "kcz26": 311.5, "kch27": 296.2, "kck27": 291.7, "spread_zh": 15.3, "spread_hk": 4.5},
    ]
    pd.DataFrame(rows).to_csv(csv_file, index=False)

    img = generate_intraday_5m_chart(
        csv_path=csv_file,
        output_image=out_img,
        interval_minutes=15,
        prev_day_high=315.50,
        prev_day_low=302.25,
        prev_day_date="2026-10-22",
    )
    assert img is not None
    assert img.exists()


def test_h27_focus_chart_generation(tmp_path):
    csv_file = tmp_path / "h27_focus_intraday.csv"
    out_img = tmp_path / "h27_focus_chart.png"

    rows = [
        {"datetime_ny": "2026-11-17 04:15", "timestamp": 1794888900, "kcz26": 305.0, "kch27": 299.0, "kck27": 294.5, "spread_zh": 6.0, "spread_hk": 4.5},
        {"datetime_ny": "2026-11-17 04:30", "timestamp": 1794889800, "kcz26": 304.8, "kch27": 299.2, "kck27": 294.7, "spread_zh": 5.6, "spread_hk": 4.5},
        {"datetime_ny": "2026-11-17 04:45", "timestamp": 1794890700, "kcz26": 305.2, "kch27": 299.5, "kck27": 295.0, "spread_zh": 5.7, "spread_hk": 4.5},
        {"datetime_ny": "2026-11-17 05:00", "timestamp": 1794891600, "kcz26": 305.5, "kch27": 300.0, "kck27": 295.3, "spread_zh": 5.5, "spread_hk": 4.7},
    ]
    pd.DataFrame(rows).to_csv(csv_file, index=False)

    img = generate_intraday_5m_chart(
        csv_path=csv_file,
        output_image=out_img,
        prev_day_high=298.50,
        prev_day_low=286.20,
        contract="KCH27"
    )
    assert img is not None
    assert img.exists()
    assert img.stat().st_size > 1000

