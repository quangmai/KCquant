"""Pluggable real-time quote provider interface & sanity validation for KCquant.

Decouples live market data ingestion from downstream charting, mean-reversion,
and Telegram delivery so new trading platforms / APIs can be registered cleanly
without modifying callers.

Environment Variables:
  QUOTE_PROVIDER: Active provider name ('cqg', 'disabled', or any registered
                  provider). Defaults to 'cqg' when CQG credentials exist, or
                  'disabled' otherwise.
"""
from __future__ import annotations

import logging
import os
from typing import Protocol, runtime_checkable

from kcquant.notify import load_env

logger = logging.getLogger(__name__)

# Physical sanity bounds for ICE Coffee 'C' outright futures and calendar spreads (cents/lb)
OUTRIGHT_MIN_CENTS = 80.0
OUTRIGHT_MAX_CENTS = 600.0
SPREAD_MIN_CENTS = -25.0
SPREAD_MAX_CENTS = 35.0


@runtime_checkable
class QuoteProvider(Protocol):
    """Minimal contract every real-time quote provider must satisfy."""

    name: str

    def is_configured(self) -> bool:
        """Return True if credentials/config are present for this provider."""
        ...

    def fetch_quotes(
        self,
        contracts: list[str],
        max_retries: int = 2,
    ) -> dict[str, dict] | None:
        """Fetch live quotes keyed by standard ICE symbol (e.g. 'KCH27').

        Each value dict must include at least:
          price (float), datetime_ny (str), time_str (str), source (str)
        """
        ...


class DisabledQuoteProvider:
    """No-op provider used when live quotes are disabled or awaiting a new platform."""

    name = "disabled"

    def is_configured(self) -> bool:
        return False

    def fetch_quotes(
        self,
        contracts: list[str],
        max_retries: int = 2,
    ) -> dict[str, dict] | None:
        return None


class CQGQuoteProvider:
    """Legacy CQG Desktop Selenium quote provider."""

    name = "cqg"

    def is_configured(self) -> bool:
        try:
            from kcquant.cqg import get_cqg_credentials
            return get_cqg_credentials() is not None
        except Exception:
            return False

    def fetch_quotes(
        self,
        contracts: list[str],
        max_retries: int = 2,
    ) -> dict[str, dict] | None:
        from kcquant.cqg import fetch_cqg_quotes
        return fetch_cqg_quotes(contracts, max_retries=max_retries)


_PROVIDERS: dict[str, QuoteProvider] = {
    "disabled": DisabledQuoteProvider(),
    "none": DisabledQuoteProvider(),
    "cqg": CQGQuoteProvider(),
}


def register_quote_provider(name: str, provider: QuoteProvider) -> None:
    """Register a new real-time quote provider by name."""
    _PROVIDERS[name.strip().lower()] = provider


def get_active_quote_provider(name: str | None = None) -> QuoteProvider:
    """Resolve the active QuoteProvider from explicit `name` or QUOTE_PROVIDER env var."""
    load_env()
    key = (name or os.environ.get("QUOTE_PROVIDER") or "cqg").strip().lower()
    provider = _PROVIDERS.get(key)
    if provider is None:
        logger.warning(f"Unknown QUOTE_PROVIDER='{key}', falling back to disabled provider.")
        return _PROVIDERS["disabled"]
    return provider


def validate_outright_quote(contract: str, quote: dict | None) -> bool:
    """Return True if an outright KC Coffee 'C' futures quote is within physical bounds."""
    if not isinstance(quote, dict):
        return False
    try:
        px = float(quote["price"])
    except (KeyError, TypeError, ValueError):
        return False
    if not (OUTRIGHT_MIN_CENTS <= px <= OUTRIGHT_MAX_CENTS):
        logger.warning(f"Rejected out-of-bounds outright quote for {contract}: {px}")
        return False
    return True


def validate_kc_curve_quotes(quotes: dict[str, dict] | None) -> dict[str, dict] | None:
    """Filter and validate a dict of outright KC quotes and their implied calendar spreads.

    Rejects:
      - Outrights outside [80.0, 600.0] cents/lb (blocks spread/timeframe misparses like 9.05 or 240.0 vs 282.05)
      - Implied H/K or K/N calendar spreads outside [-25.0, +35.0] cents/lb
    """
    if not quotes:
        return None

    clean = {sym: q for sym, q in quotes.items() if validate_outright_quote(sym, q)}
    if not clean:
        return None

    if "KCH27" in clean and "KCK27" in clean:
        hk = float(clean["KCH27"]["price"]) - float(clean["KCK27"]["price"])
        if not (SPREAD_MIN_CENTS <= hk <= SPREAD_MAX_CENTS):
            logger.warning(
                f"Rejected corrupted KC curve: H27={clean['KCH27']['price']}, "
                f"K27={clean['KCK27']['price']} (implied H/K={hk:+.2f}c)"
            )
            return None

    if "KCK27" in clean and "KCN27" in clean:
        kn = float(clean["KCK27"]["price"]) - float(clean["KCN27"]["price"])
        if not (SPREAD_MIN_CENTS <= kn <= SPREAD_MAX_CENTS):
            logger.warning(
                f"Dropped out-of-bounds KCN27={clean['KCN27']['price']} "
                f"(implied K/N={kn:+.2f}c vs K27={clean['KCK27']['price']})"
            )
            clean.pop("KCN27", None)

    return clean or None
