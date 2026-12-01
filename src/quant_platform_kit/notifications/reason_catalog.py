"""Stable reason-code catalog for operator-facing alert text.

Platforms emit short machine codes on digest, heartbeat, candidate and alert
paths.  Those codes must read the same way everywhere, and an unknown code must
stay visible instead of inheriting a plausible but wrong sentence.  This module
owns the text only: it performs no I/O, imports no transport, and contains no
platform, account or deployment identifiers.

``operator_hint`` carries the paired Chinese / English next step, separated by
``" / "``.  Use :func:`render_operator_hint` when the hint is shown next to the
reason text.

Wording rule: a template states only what the emitting code observed.  It never
claims that an order was or was not placed, that a protection is active, or that
a write succeeded unless the emitter checked that fact.  Blocking state belongs
to the decision object (for example ``FuseReadbackDecision.blocks_new_risk``),
not to the reason text.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

__all__ = [
    "CRITICAL",
    "ERROR",
    "INFO",
    "REASON_CATALOG",
    "REASON_CODES",
    "SEVERITIES",
    "WARNING",
    "get_reason",
    "render_operator_hint",
    "render_reason",
]

# Stable severities.  Callers route on these values; do not rename them.
INFO = "info"
WARNING = "warning"
ERROR = "error"
CRITICAL = "critical"
SEVERITIES = frozenset({INFO, WARNING, ERROR, CRITICAL})

_UNKNOWN_TEXT = {
    "zh": "未知原因（{code}）",
    "en": "Unknown reason ({code})",
}
_HINT_SEPARATOR = " / "


def _entry(severity: str, zh_CN: str, en: str, operator_hint: str) -> Mapping[str, str]:
    if severity not in SEVERITIES:
        raise ValueError(f"unknown reason severity: {severity}")
    return MappingProxyType(
        {"severity": severity, "zh_CN": zh_CN, "en": en, "operator_hint": operator_hint}
    )


REASON_CATALOG: Mapping[str, Mapping[str, str]] = MappingProxyType(
    {
        # Candidate projection: no source report is not a storage failure.
        "candidate_source_absent": _entry(
            WARNING,
            "未找到通知候选的来源报告。",
            "No source report was found for the notification candidate.",
            "确认来源报告已生成并归档；不要重试写入。 / "
            "Confirm the source report was produced and archived; do not retry the write.",
        ),
        "candidate_due_source_absent": _entry(
            WARNING,
            "窗口内没有找到来源报告；排期显示应有运行或无法确认是否到期。",
            "No source report was found in the window; the schedule was due or could not be evaluated.",
            "先确认当天是否交易日、服务是否运行；不要重试写入。 / "
            "Confirm whether it was a trading day and whether the service ran; do not retry the write.",
        ),
        "candidate_write_failure": _entry(
            ERROR,
            "通知候选写入未确认；存储状态未知。",
            "Notification candidate write was not confirmed; storage state is unknown.",
            "先核对候选存储；不要重试同一写入。 / "
            "Check candidate storage first; do not retry the same write.",
        ),
        "notification_candidate_write_unconfirmed": _entry(
            ERROR,
            "通知候选写入未确认。",
            "Notification-candidate write was not confirmed.",
            "先核对候选存储；不要重试同一写入。 / "
            "Check candidate storage first; do not retry the same write.",
        ),
        "candidate_archive_read_failed": _entry(
            ERROR,
            "通知候选归档读取失败。",
            "The notification-candidate archive could not be read.",
            "检查归档位置和读取权限；不要假定没有候选。 / "
            "Check the archive location and read access; do not assume there is no candidate.",
        ),
        "candidate_archive_time_missing": _entry(
            WARNING,
            "通知候选归档时间戳缺少时区。",
            "The notification-candidate archive timestamp has no timezone.",
            "检查归档时间戳是否带时区。 / Check whether the archive timestamp carries a timezone.",
        ),
        "candidate_bindings_invalid": _entry(
            WARNING,
            "通知候选目标绑定无效。",
            "The notification-candidate target bindings are invalid.",
            "修正目标绑定后重新运行。 / Fix the target bindings before running again.",
        ),
        "candidate_duplicate_run": _entry(
            WARNING,
            "来源报告中的运行 ID 重复。",
            "The source reports contain a duplicate run ID.",
            "确认重复报告来自同一次运行，不要合并不同运行。 / "
            "Confirm the duplicate reports belong to the same run; do not merge different runs.",
        ),
        "candidate_identity_missing": _entry(
            WARNING,
            "通知候选缺少目标身份。",
            "The notification candidate is missing its target identity.",
            "补齐目标身份后再生成候选。 / Supply the target identity before producing the candidate.",
        ),
        "candidate_run_id_missing": _entry(
            WARNING,
            "来源报告缺少运行 ID。",
            "A source report is missing its run ID.",
            "补写运行 ID 后再生成候选。 / Write the run ID before producing the candidate.",
        ),
        "candidate_source_identity_mismatch": _entry(
            WARNING,
            "来源报告的目标身份不匹配。",
            "A source report has a mismatched target identity.",
            "核对来源报告的运行时目标。 / Check the source report's runtime target.",
        ),
        "candidate_source_incomplete": _entry(
            WARNING,
            "来源报告状态不完整或无法识别。",
            "A source report's status is incomplete or unrecognized.",
            "等待来源运行完成后再生成候选。 / Wait for the source run to complete before producing the candidate.",
        ),
        "candidate_source_invalid": _entry(
            WARNING,
            "来源报告内容无效。",
            "A source report is invalid.",
            "修正来源报告后重新运行。 / Fix the source report before running again.",
        ),
        "candidate_source_time_invalid": _entry(
            WARNING,
            "来源报告时间无效（缺少时区或超出窗口）。",
            "A source report timestamp is invalid (no timezone or outside the window).",
            "核对来源报告时间与时区。 / Check the source timestamp and timezone.",
        ),
        "candidate_store_configuration_missing": _entry(
            ERROR,
            "通知候选存储配置缺失或无效。",
            "Notification-candidate storage configuration is missing or invalid.",
            "补齐或修正存储配置后再生成候选。 / Supply or fix the storage configuration before producing the candidate.",
        ),
        "candidate_store_identity_missing": _entry(
            ERROR,
            "通知候选存储身份缺失或无效。",
            "Notification-candidate storage identity is missing or invalid.",
            "补齐或修正存储身份后再生成候选。 / Supply or fix the storage identity before producing the candidate.",
        ),
        "candidate_target_invalid": _entry(
            WARNING,
            "通知候选目标配置无效。",
            "The notification-candidate target configuration is invalid.",
            "修正目标配置后重新运行。 / Fix the target configuration before running again.",
        ),
        "candidate_target_enablement_unknown": _entry(
            WARNING,
            "通知候选目标的启用状态未知。",
            "The notification-candidate target enablement state is unknown.",
            "明确启用或停用目标；不要当作已启用。 / Set the target enablement explicitly; do not treat it as enabled.",
        ),
        "source_cycle_alert": _entry(
            ERROR,
            "来源运行报告为告警状态。",
            "The source run report is in an alert state.",
            "查看来源运行的错误和风控记录。 / Review the source run's errors and risk record.",
        ),
        "execution_evidence_missing_or_attention": _entry(
            ERROR,
            "执行证据缺失或需要关注。",
            "Execution evidence is missing or needs attention.",
            "查看来源运行的执行摘要和回执。 / Review the source run's execution summary and receipt.",
        ),
        # Receipt and heartbeat paths.
        "receipt_not_accepted": _entry(
            WARNING,
            "日报送达回执未被确认（可能未送达或回执未写入）。",
            "The daily-digest delivery receipt was not confirmed "
            "(it may not have been delivered, or the receipt was not written).",
            "核对当天送达记录；不要重发。 / Check the delivery record for the day; do not resend.",
        ),
        "receipt_unacceptable": _entry(
            WARNING,
            "执行回执未通过校验。",
            "The execution receipt was not accepted.",
            "查看回执缺失或校验失败的字段。 / Inspect the missing or invalid receipt fields.",
        ),
        "receipt_missing": _entry(
            WARNING,
            "未找到回执。",
            "No receipt was found.",
            "核对对应的运行或送达记录；缺少证据时不要假定已送达或保护已生效。 / "
            "Check the matching run or delivery record; without evidence, do not assume delivery or protection is in effect.",
        ),
        "receipt_stale": _entry(
            WARNING,
            "执行回执已过期。",
            "The execution receipt is stale.",
            "确认来源运行仍在检查窗口内。 / Confirm the source run is still inside the check window.",
        ),
        "order_status_unknown": _entry(
            WARNING,
            "订单状态未知。",
            "Order status is unknown.",
            "在券商核对订单和成交记录；不要重复提交。 / Check orders and fills with the broker; do not resubmit.",
        ),
        "alert_delivery_unconfirmed": _entry(
            ERROR,
            "告警发送未确认；不要假定已送达。",
            "Alert delivery was not confirmed; do not assume it was delivered.",
            "核对发送渠道和回执；必要时人工通知。 / Check the channel and delivery receipt; notify manually if needed.",
        ),
        "scheduler_read_failed": _entry(
            ERROR,
            "调度器读取失败。",
            "The scheduler could not be read.",
            "检查调度配置和读取权限；不要假定没有到期任务。 / "
            "Check scheduler configuration and read access; do not assume nothing is due.",
        ),
        # Schedule and market-state paths.
        "target_disabled": _entry(
            INFO,
            "运行目标未启用或目标选择无效",
            "The run target is not enabled, or the target selection is invalid",
            "先核对目标选择配置，再决定是否启用 / "
            "Check the target-selection configuration first, then decide whether to enable it.",
        ),
        "not_due": _entry(
            INFO,
            "当前没有到期的运行窗口。",
            "No scheduled run window is due.",
            "无需操作；等待下一窗口。 / No action required; await the next window.",
        ),
        "non_session_day": _entry(
            INFO,
            "今天是休市日，没有交易时段。",
            "Today is a non-session day; there is no trading session.",
            "无需操作。 / No action required.",
        ),
        "after_close": _entry(
            INFO,
            "常规交易时段已结束。",
            "The regular trading session has ended.",
            "无需操作；等待下一交易时段。 / No action required; await the next session.",
        ),
        "after_early_close": _entry(
            INFO,
            "市场提前收盘，交易时段已结束。",
            "The market closed early; the trading session has ended.",
            "无需操作；等待下一交易时段。 / No action required; await the next session.",
        ),
        "calendar_unresolved": _entry(
            WARNING,
            "交易日历无法判定当前时段。",
            "The trading calendar could not resolve the current session.",
            "检查日历来源；核实前不要假定开市或休市。 / "
            "Check the calendar source; do not assume open or closed until verified.",
        ),
        "dormant": _entry(
            INFO,
            "运行目标处于休眠状态。",
            "The runtime target is dormant.",
            "只有目标恢复后才需要处理。 / No action unless the target is meant to be active.",
        ),
        "market_closed": _entry(
            INFO,
            "市场休市。",
            "The market is closed.",
            "无需操作；等待下一交易时段。 / No action required; await the next session.",
        ),
        "FUSE_SESSION_BLOCKED": _entry(
            CRITICAL,
            "熔断读回记录显示不允许交易（session_allowed=false）",
            "The fuse readback record shows trading is not allowed (session_allowed=false)",
            "核对读回记录时间与交易日历；记录过期时以过期告警为准 / "
            "Check the readback record time against the trading calendar; "
            "if the record is stale, use the stale alert.",
        ),
        # IBKR alert vocabulary.  These four codes are emitted by the IBKR
        # monitor classification; keep reviewed wording so adopting the shared
        # catalog does not downgrade an alert to "Unknown reason".
        "auth_failure": _entry(
            ERROR,
            "⚠️ 认证失败；请检查认证状态。",
            "⚠️ Authentication failed; check authentication status.",
            "核对认证状态后再继续运行。 / Check authentication status before running again.",
        ),
        "real_error": _entry(
            ERROR,
            "⚠️ 运行检查失败；请检查运行记录。",
            "⚠️ Runtime check failed; review the run records.",
            "查看本次运行的错误记录。 / Review this run's error records.",
        ),
        "blocked_run": _entry(
            WARNING,
            "本次运行带有需要关注的保护/风险标记",
            "This run carries protection/risk flags that need attention",
            "查看运行记录中的标记 / Review the flags in the run record.",
        ),
        "drill_error": _entry(
            WARNING,
            "⚠️ 模拟演练未通过核验；请检查运行证据。",
            "⚠️ Dry-run verification failed; review the run evidence.",
            "查看演练证据，确认零下单核验未通过的原因。 / "
            "Review the drill evidence to see why the zero-order check failed.",
        ),
        "candidate_projection_failed": _entry(
            ERROR,
            "通知候选投影失败；不要假定已上传。",
            "Notification-candidate projection failed; do not assume it was uploaded.",
            "查看同次运行的错误阶段码；不要重试同一写入。 / "
            "Check the error-stage code from the same run; do not retry the same write.",
        ),
    }
)

REASON_CODES: frozenset[str] = frozenset(REASON_CATALOG)


def _locale(lang: object) -> str:
    return "zh" if str(lang or "").strip().lower().replace("_", "-").startswith("zh") else "en"


class _FieldValues(dict):
    """Keep a missing placeholder visible instead of failing delivery."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def render_reason(code: object, lang: object = "en", **fields: object) -> str:
    """Render one reason code in ``zh`` or ``en``; unknown codes stay explicit.

    A missing placeholder is preserved verbatim.  Never replace an unknown code
    with a generic sentence: the operator must see that the text is unknown.
    """

    normalized = str(code or "").strip()
    locale = _locale(lang)
    entry = REASON_CATALOG.get(normalized)
    if entry is None:
        return _UNKNOWN_TEXT[locale].format(code=normalized or "unknown")
    return entry["zh_CN" if locale == "zh" else "en"].format_map(_FieldValues(fields))


def render_operator_hint(code: object, lang: object = "en", **fields: object) -> str:
    """Render the paired next-step hint for one known reason code.

    Unknown codes have no hint: the caller still shows the explicit unknown
    reason text rather than a fabricated instruction.
    """

    normalized = str(code or "").strip()
    entry = REASON_CATALOG.get(normalized)
    if entry is None:
        return ""
    zh, _, en = entry["operator_hint"].partition(_HINT_SEPARATOR)
    text = zh if _locale(lang) == "zh" else en or zh
    return text.format_map(_FieldValues(fields))


def get_reason(code: object) -> Mapping[str, str] | None:
    """Return the frozen catalog entry for ``code``, or ``None`` if unknown."""

    return REASON_CATALOG.get(str(code or "").strip())
