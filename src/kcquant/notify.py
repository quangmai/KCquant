"""Telegram and system notification utilities for KCquant."""
from __future__ import annotations

import os
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parents[2]
_SESSION = requests.Session()
_ENV_LOADED = False


def load_env(env_path: Path | None = None) -> None:
    """Load key-value pairs from .env into os.environ once if not already present."""
    global _ENV_LOADED
    if env_path is None and _ENV_LOADED:
        return
    path = env_path or (ROOT / ".env")
    if env_path is None:
        _ENV_LOADED = True
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _safe_json(resp: requests.Response) -> dict:
    try:
        return resp.json()
    except ValueError:
        return {}


def _truncate_caption(caption: str, max_len: int = 1024) -> str:
    """Safely trim Telegram photo caption to <= 1024 chars without splitting an HTML tag."""
    if len(caption) <= max_len:
        return caption
    cut = caption[: max_len - 1]
    # Avoid leaving an unclosed '<tag' at the cut boundary
    last_lt = cut.rfind("<")
    last_gt = cut.rfind(">")
    if last_lt > last_gt:
        cut = cut[:last_lt]
    return cut.rstrip() + "…"


def _post_with_retry(url: str, *, retries: int = 1, **kwargs) -> requests.Response:
    """Execute a Telegram POST with 1 retry on transient 5xx / network errors."""
    import time
    last_err = None
    for attempt in range(retries + 1):
        try:
            resp = _SESSION.post(url, **kwargs)
            if resp.status_code < 500 or attempt == retries:
                return resp
        except requests.RequestException as err:
            last_err = err
            if attempt == retries:
                raise
        time.sleep(1.0)
    raise last_err  # pragma: no cover


def send_telegram_message(
    text: str,
    token: str | None = None,
    chat_id: str | None = None,
    parse_mode: str = "HTML",
    reply_markup: dict | None = None
) -> tuple[bool, str]:
    """Send a message to a Telegram chat via the Telegram Bot API.

    Returns:
        (success: bool, response_or_error_message: str)
    """
    load_env()
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") if token is None else token
    target_chat = os.environ.get("TELEGRAM_CHAT_ID") if chat_id is None else chat_id

    if not bot_token or not target_chat:
        return False, "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID in environment / .env"

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": target_chat,
        "text": text,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup

    try:
        resp = _post_with_retry(url, json=payload, timeout=12.0)
        data = _safe_json(resp)
        if resp.status_code == 200 and data.get("ok"):
            return True, "Message sent successfully"
        error_desc = data.get("description", f"HTTP {resp.status_code}")
        return False, f"Telegram API error: {error_desc}"
    except requests.RequestException as err:
        return False, f"Network exception sending Telegram message: {err}"


def send_telegram_photo(
    photo_path: str | Path,
    caption: str | None = None,
    token: str | None = None,
    chat_id: str | None = None,
    parse_mode: str = "HTML",
    reply_markup: dict | None = None
) -> tuple[bool, str]:
    """Send a photo image to a Telegram chat with optional HTML caption and inline keyboard markup.

    Returns:
        (success: bool, response_or_error_message: str)
    """
    import json
    load_env()
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") if token is None else token
    target_chat = os.environ.get("TELEGRAM_CHAT_ID") if chat_id is None else chat_id

    if not bot_token or not target_chat:
        return False, "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID in environment / .env"

    path = Path(photo_path)
    if not path.exists():
        return False, f"Photo file not found: {path}"

    url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
    data = {
        "chat_id": target_chat,
        "parse_mode": parse_mode,
    }
    if caption:
        data["caption"] = _truncate_caption(caption)
    if reply_markup is not None:
        data["reply_markup"] = json.dumps(reply_markup)

    try:
        photo_bytes = path.read_bytes()
        resp = _post_with_retry(
            url,
            data=data,
            files={"photo": (path.name, photo_bytes)},
            timeout=25.0,
        )
        data_resp = _safe_json(resp)
        if resp.status_code == 200 and data_resp.get("ok"):
            return True, "Photo sent successfully"
        error_desc = data_resp.get("description", f"HTTP {resp.status_code}")
        return False, f"Telegram API error: {error_desc}"
    except requests.RequestException as err:
        return False, f"Network exception sending Telegram photo: {err}"


def answer_telegram_callback(
    callback_query_id: str,
    text: str | None = None,
    show_alert: bool = False,
    token: str | None = None
) -> bool:
    """Acknowledge a Telegram inline button tap."""
    load_env()
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") if token is None else token
    if not bot_token:
        return False

    url = f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery"
    payload = {"callback_query_id": callback_query_id, "show_alert": show_alert}
    if text:
        payload["text"] = text

    try:
        resp = _SESSION.post(url, json=payload, timeout=8.0)
        return bool(resp.status_code == 200 and _safe_json(resp).get("ok"))
    except Exception:
        return False


def get_telegram_updates(
    offset: int | None = None,
    timeout: int = 5,
    token: str | None = None
) -> list[dict]:
    """Retrieve new messages and callback query events from Telegram."""
    load_env()
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") if token is None else token
    if not bot_token:
        return []

    url = f"https://api.telegram.org/bot{bot_token}/getUpdates"
    params: dict = {"timeout": timeout}
    if offset is not None:
        params["offset"] = offset

    try:
        resp = _SESSION.get(url, params=params, timeout=timeout + 5)
        if resp.status_code == 200:
            return _safe_json(resp).get("result", [])
    except Exception:
        pass
    return []


def register_telegram_bot_commands(token: str | None = None) -> bool:
    """Register runner control slash commands in the Telegram chat menu."""
    load_env()
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") if token is None else token
    if not bot_token:
        return False

    url = f"https://api.telegram.org/bot{bot_token}/setMyCommands"
    commands = [
        {"command": "pause", "description": "Pause 15-minute scheduled market updates"},
        {"command": "resume", "description": "Reactivate 15-minute scheduled market updates"},
        {"command": "status", "description": "Check runner status (Active / Paused) & market hours"},
        {"command": "now", "description": "Send an immediate market chart snapshot now"},
    ]
    try:
        resp = _SESSION.post(url, json={"commands": commands}, timeout=8.0)
        return bool(resp.status_code == 200 and _safe_json(resp).get("ok"))
    except Exception:
        return False


