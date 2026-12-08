"""Publish AttentionLevel ACTION/HALT transitions to Telegram (operator page).

Does not grant live, raise RRL, or auto-resume. Marker recording only after send.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from quant_platform_kit.risk.attention import (
    AttentionDecision,
    AttentionLevel,
    attention_transition_key,
    render_attention_compact,
    should_notify_attention_transition,
)


def publish_attention_telegram_transition(
    *,
    decision: AttentionDecision,
    platform: str,
    account_alias: str,
    strategy_profile: str,
    locale: object | None = None,
    guard_reason_codes: tuple[str, ...] = (),
    daily_loss_context: Mapping[str, Any] | None = None,
    occurred_at: object | None = None,
    run_url: str | None = None,
    previous_level: AttentionLevel | str | None = None,
    previous_reason_codes: Sequence[str] | None = None,
    already_sent_keys: Sequence[str] | None = None,
    record_sent_key: Callable[[str], Any] | None = None,
    telegram_sender: Callable[..., bool] | None = None,
    log_message: Callable[..., Any] = print,
) -> dict[str, int]:
    """Send one compact Telegram page on ACTION/HALT transition.

    Returns counts ``sent`` / ``skipped`` / ``failed`` (sum-friendly for CLI).
    """

    counts = {"sent": 0, "skipped": 0, "failed": 0}
    if not should_notify_attention_transition(
        previous_level=previous_level,
        new_level=decision.level,
        previous_reason_codes=previous_reason_codes,
        new_reason_codes=decision.reason_codes,
    ):
        counts["skipped"] += 1
        return counts

    primary = decision.reason_codes[0] if decision.reason_codes else decision.level.value
    alert_key = attention_transition_key(
        platform=platform,
        account_alias=account_alias,
        strategy_profile=strategy_profile,
        level=decision.level,
        primary_reason=primary,
    )
    seen = {str(key) for key in (already_sent_keys or ())}
    if alert_key in seen:
        counts["skipped"] += 1
        return counts

    text = render_attention_compact(
        locale=locale or os.environ.get("QSL_NOTIFY_LANG") or os.environ.get("NOTIFY_LANG"),
        platform=platform,
        account_alias=account_alias,
        strategy_profile=strategy_profile,
        decision=decision,
        guard_reason_codes=guard_reason_codes,
        daily_loss_context=daily_loss_context,
        occurred_at=occurred_at,
        run_url=run_url,
    )
    sender = telegram_sender or _default_telegram_sender
    # Logging must never expose the account-bearing deduplication key.
    log_key = attention_transition_key(
        platform=platform,
        account_alias="redacted",
        strategy_profile=strategy_profile,
        level=decision.level,
        primary_reason=primary,
    )
    try:
        ok = bool(sender(text=text, alert_key=alert_key))
    except Exception as exc:  # noqa: BLE001
        log_message(f"attention_telegram_failed key={log_key} error={type(exc).__name__}")
        counts["failed"] += 1
        return counts
    if not ok:
        log_message(f"attention_telegram_skipped key={log_key} reason=telegram_not_configured_or_false")
        counts["skipped"] += 1
        return counts
    counts["sent"] += 1
    if record_sent_key is not None:
        record_sent_key(alert_key)
    return counts


def _default_telegram_sender(**kwargs: Any) -> bool:
    from quant_platform_kit.notifications.telegram import send_telegram_message

    token = str(
        os.environ.get("STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN")
        or os.environ.get("TELEGRAM_TOKEN")
        or ""
    ).strip()
    chats = (
        os.environ.get("QSL_GLOBAL_TELEGRAM_CHAT_ID")
        or os.environ.get("STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS")
        or os.environ.get("GLOBAL_TELEGRAM_CHAT_ID")
        or ""
    )
    if not token or not str(chats).strip():
        return False
    text = str(kwargs.get("text") or "").strip()
    if not text:
        return False
    return bool(
        send_telegram_message(
            bot_token=token,
            chat_ids=chats,
            text=text,
            parse_mode=None,
        )
    )


def resolve_attention_account_alias(
    *sources: Mapping[str, Any] | None,
    field_keys: Sequence[str] = ("account_alias", "account_hash", "account_id", "account"),
    env_keys: Sequence[str] = ("ACCOUNT_ALIAS", "RUNTIME_CONTROL_ACCOUNT_KEY"),
    env: Mapping[str, str] | None = None,
    max_len: int = 8,
) -> str:
    """Resolve a bounded display-safe account alias across mappings and env fallbacks."""
    for mapping in sources:
        if not isinstance(mapping, Mapping):
            continue
        for key in field_keys:
            value = mapping.get(key)
            if value is not None and str(value).strip():
                text = str(value).strip()
                return text[-max_len:] if len(text) > max_len else text
    env_source = os.environ if env is None else env
    for env_key in env_keys:
        raw = str(env_source.get(env_key) or "").strip()
        if raw:
            return raw[-max_len:] if len(raw) > max_len else raw
    return "unknown"


def should_suppress_dry_run_attention(
    decision: AttentionDecision,
    *,
    dry_run_only: bool,
    guard_reason_codes: Sequence[str] = (),
    preserve_reason_codes: Sequence[str] = ("PRODUCTION_DRIFT_CRITICAL",),
) -> bool:
    """Suppress routine non-HALT ACTION pages during dry-run/Console-paused cycles.

    HALT emergencies and explicitly preserved critical reason codes continue to page.
    """
    if not dry_run_only:
        return False
    if decision.level.value == "halt":
        return False
    preserved = set(preserve_reason_codes)
    if preserved and any(code in preserved for code in guard_reason_codes):
        return False
    return True


def _is_safe_https_run_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return False
    from urllib.parse import urlparse

    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def extract_attention_run_context(
    *sources: Mapping[str, Any] | None,
    url_fields: Sequence[str] = ("console_run_url", "actions_run_url", "cloud_run_url", "strategy_cycle_url", "run_url"),
) -> dict[str, Any]:
    """Extract run timestamp and validated HTTPS run link from run/execution mappings."""
    valid_sources = [src for src in sources if isinstance(src, Mapping)]
    occurred_at: Any = None
    for source in valid_sources:
        value = source.get("started_at") or source.get("occurred_at")
        if value is not None:
            occurred_at = value
            break
    run_url: str | None = None
    for source in valid_sources:
        for field in url_fields:
            value = source.get(field)
            if _is_safe_https_run_url(value):
                run_url = str(value).strip()
                break
        if run_url:
            break
    return {"occurred_at": occurred_at, "run_url": run_url}


__all__ = [
    "extract_attention_run_context",
    "publish_attention_telegram_transition",
    "resolve_attention_account_alias",
    "should_suppress_dry_run_attention",
]
