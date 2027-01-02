"""Unit tests for repository hardening: pluggable quote providers, sanity validation,
atomic JSON/CSV persistence, and Telegram delivery safeguards.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kcquant.io_utils import atomic_write_csv, atomic_write_json
from kcquant.notify import _truncate_caption
from kcquant.quote_provider import (
    DisabledQuoteProvider,
    get_active_quote_provider,
    register_quote_provider,
    validate_kc_curve_quotes,
)


class _DummyProvider:
    name = "dummy_api"

    def is_configured(self) -> bool:
        return True

    def fetch_quotes(self, contracts: list[str], max_retries: int = 2) -> dict[str, dict] | None:
        return {
            "KCH27": {"price": 275.50, "datetime_ny": "2026-12-31 09:00 ET", "time_str": "09:00 ET", "source": "Dummy API"},
            "KCK27": {"price": 267.00, "datetime_ny": "2026-12-31 09:00 ET", "time_str": "09:00 ET", "source": "Dummy API"},
            "KCN27": {"price": 261.20, "datetime_ny": "2026-12-31 09:00 ET", "time_str": "09:00 ET", "source": "Dummy API"},
        }


def test_quote_provider_registration_and_disabled_fallback(monkeypatch):
    register_quote_provider("dummy_api", _DummyProvider())
    monkeypatch.setenv("QUOTE_PROVIDER", "dummy_api")
    prov = get_active_quote_provider()
    assert prov.name == "dummy_api"
    assert prov.is_configured() is True

    monkeypatch.setenv("QUOTE_PROVIDER", "disabled")
    dis = get_active_quote_provider()
    assert isinstance(dis, DisabledQuoteProvider)
    assert dis.fetch_quotes(["KCH27"]) is None

    monkeypatch.setenv("QUOTE_PROVIDER", "nonexistent_platform")
    unknown = get_active_quote_provider()
    assert isinstance(unknown, DisabledQuoteProvider)


def test_validate_kc_curve_quotes_blocks_corrupted_spreads_and_timeframes():
    # Rejects spread price misparsed as outright (9.05c)
    bad_low = {
        "KCH27": {"price": 9.05},
        "KCK27": {"price": 6.15},
    }
    assert validate_kc_curve_quotes(bad_low) is None

    # Rejects chart timeframe 240.0 vs K27 282.05 (implied H/K = -42.05c)
    bad_spread = {
        "KCH27": {"price": 240.0},
        "KCK27": {"price": 282.05},
        "KCN27": {"price": 253.85},
    }
    assert validate_kc_curve_quotes(bad_spread) is None

    # Accepts clean KC curve
    good = {
        "KCH27": {"price": 275.50},
        "KCK27": {"price": 267.00},
        "KCN27": {"price": 261.20},
    }
    res = validate_kc_curve_quotes(good)
    assert res is not None
    assert set(res.keys()) == {"KCH27", "KCK27", "KCN27"}


def test_atomic_write_json_and_csv(tmp_path):
    jp = tmp_path / "state.json"
    atomic_write_json(jp, {"status": "OK", "count": 42})
    assert json.loads(jp.read_text()) == {"status": "OK", "count": 42}
    # Ensure no leftover .tmp files
    assert list(tmp_path.glob("*.tmp")) == []

    cp = tmp_path / "data.csv"
    df = pd.DataFrame([{"a": 1, "b": 2.5}, {"a": 3, "b": 4.0}])
    atomic_write_csv(df, cp, index=False)
    loaded = pd.read_csv(cp)
    assert len(loaded) == 2
    assert float(loaded.iloc[1]["b"]) == 4.0
    assert list(tmp_path.glob("*.tmp")) == []


def test_telegram_caption_truncation_preserves_html():
    short = "<b>KC</b> · ok"
    assert _truncate_caption(short) == short

    long_html = "A" * 1018 + "<code>12345</code>"
    trimmed = _truncate_caption(long_html, max_len=1024)
    assert len(trimmed) <= 1024
    assert not trimmed.endswith("<code…")
    assert trimmed.endswith("…")
