from __future__ import annotations

import pytest

from quant_platform_kit.notifications.reason_catalog import (
    REASON_CATALOG,
    REASON_CODES,
    SEVERITIES,
    get_reason,
    render_operator_hint,
    render_reason,
)

REQUIRED_CODES = frozenset({
    "candidate_source_absent",
    "candidate_due_source_absent",
    "candidate_write_failure",
    "receipt_not_accepted",
    "alert_delivery_unconfirmed",
    "target_disabled",
    "scheduler_read_failed",
    "not_due",
    "non_session_day",
    "after_close",
    "after_early_close",
    "calendar_unresolved",
    "dormant",
    "market_closed",
    "FUSE_SESSION_BLOCKED",
    "auth_failure",
    "real_error",
    "blocked_run",
    "drill_error",
})

FORBIDDEN_IDENTIFIERS = (
    "firstrade", "schwab", "charles", "ibkr", "interactive brokers",
    "longbridge", "quantplatformkit", "account", "acct", "gs://",
    "http://", "https://",
)


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def test_required_codes_are_present_and_catalog_is_frozen():
    assert REQUIRED_CODES <= REASON_CODES
    with pytest.raises(TypeError):
        REASON_CATALOG["new_code"] = {}  # type: ignore[index]
    with pytest.raises(TypeError):
        REASON_CATALOG["candidate_source_absent"]["en"] = "changed"  # type: ignore[index]


@pytest.mark.parametrize("code", sorted(REASON_CATALOG))
def test_every_code_renders_in_both_languages(code):
    zh = render_reason(code, "zh")
    en = render_reason(code, "en")
    assert zh and en
    assert zh != en
    assert _has_cjk(zh)
    assert not _has_cjk(en)
    assert "{" not in zh and "{" not in en


@pytest.mark.parametrize("code", sorted(REASON_CATALOG))
def test_every_entry_has_stable_fields_and_no_identifiers(code):
    entry = get_reason(code)
    assert entry is not None
    assert set(entry) == {"severity", "zh_CN", "en", "operator_hint"}
    assert entry["severity"] in SEVERITIES
    assert entry["zh_CN"] and entry["en"] and entry["operator_hint"]
    for value in (code, *entry.values()):
        lowered = value.lower()
        for forbidden in FORBIDDEN_IDENTIFIERS:
            assert forbidden not in lowered


@pytest.mark.parametrize("code", sorted(REASON_CATALOG))
def test_operator_hint_is_bilingual_and_language_selected(code):
    zh = render_operator_hint(code, "zh")
    en = render_operator_hint(code, "en")
    assert zh and en
    assert zh != en
    assert _has_cjk(zh)
    assert not _has_cjk(en)
    assert zh == render_operator_hint(code, "zh-CN")
    assert en == render_operator_hint(code, "en-US")


def test_unknown_code_fallback_is_explicit_in_each_language():
    assert render_reason("some_new_code", "zh") == "未知原因（some_new_code）"
    assert render_reason("some_new_code", "en") == "Unknown reason (some_new_code)"
    assert render_reason("some_new_code", "zh-CN") == "未知原因（some_new_code）"
    assert render_reason("some_new_code", "fr") == "Unknown reason (some_new_code)"
    assert render_reason(None, "en") == "Unknown reason (unknown)"
    assert render_operator_hint("some_new_code", "en") == ""
    assert get_reason("some_new_code") is None


def test_missing_placeholder_stays_visible_instead_of_raising():
    # The shipped templates have no required placeholders; the renderer still
    # has to tolerate a caller passing fields or a future template adding one.
    assert render_reason("candidate_source_absent", "en", source="synthetic") == (
        "No source report was found for the notification candidate."
    )
    assert render_reason("candidate_source_absent", "zh", source="synthetic") == (
        "未找到通知候选的来源报告。"
    )


def test_storage_failure_text_is_not_used_for_a_missing_source_report():
    write_failure_en = render_reason("candidate_write_failure", "en")
    write_failure_zh = render_reason("candidate_write_failure", "zh")
    assert "storage" in write_failure_en
    assert "存储" in write_failure_zh

    due_en = render_reason("candidate_due_source_absent", "en")
    due_zh = render_reason("candidate_due_source_absent", "zh")
    # The projector raises this code both when a run was due and when the
    # schedule could not be evaluated; the text must not claim either as fact.
    assert "No source report was found in the window" in due_en
    assert "could not be evaluated" in due_en
    assert "窗口内没有找到来源报告" in due_zh
    assert "storage" not in due_en
    assert "存储" not in due_zh
    assert "写入未确认" not in due_zh


def test_state_texts_do_not_assert_order_or_protection_facts():
    forbidden = {
        "target_disabled": ("未提交订单", "no order was submitted"),
        "not_due": ("未提交订单", "no order was submitted"),
        "market_closed": ("未提交订单", "no order was submitted"),
        "receipt_missing": ("保护保持生效", "protections remain active"),
    }
    for code, phrases in forbidden.items():
        zh = render_reason(code, "zh") + render_operator_hint(code, "zh")
        en = render_reason(code, "en") + render_operator_hint(code, "en")
        for phrase in phrases:
            assert phrase not in zh
            assert phrase not in en.lower()


def test_fuse_text_reports_the_readback_without_claiming_an_order_was_rejected():
    zh = render_reason("FUSE_SESSION_BLOCKED", "zh")
    en = render_reason("FUSE_SESSION_BLOCKED", "en")
    assert "熔断读回" in zh
    assert "readback" in en
    assert "已拒绝下单" not in zh + render_operator_hint("FUSE_SESSION_BLOCKED", "zh")
    assert "blocked by the fuse" not in en


def test_fuse_session_blocked_reports_only_session_allowed_false():
    # An expired readback can raise both FUSE_SESSION_BLOCKED and the stale
    # fail-closed code; the text must defer to the stale alert, not promise
    # automatic recovery or claim the current session is outside trading hours.
    assert render_reason("FUSE_SESSION_BLOCKED", "zh") == (
        "熔断读回记录显示不允许交易（session_allowed=false）"
    )
    assert render_reason("FUSE_SESSION_BLOCKED", "en") == (
        "The fuse readback record shows trading is not allowed (session_allowed=false)"
    )
    assert render_operator_hint("FUSE_SESSION_BLOCKED", "zh") == (
        "核对读回记录时间与交易日历；记录过期时以过期告警为准"
    )
    assert render_operator_hint("FUSE_SESSION_BLOCKED", "en") == (
        "Check the readback record time against the trading calendar; "
        "if the record is stale, use the stale alert."
    )
    assert "当前不在允许交易的时段" not in render_reason("FUSE_SESSION_BLOCKED", "zh")
    assert "常规时段内会恢复" not in render_operator_hint("FUSE_SESSION_BLOCKED", "zh")


def test_blocked_run_reports_attention_flags_not_a_confirmed_block():
    # IBKR emits blocked_run for any non-empty attention reason or risk flag,
    # which does not prove the run itself was blocked.
    assert render_reason("blocked_run", "zh") == "本次运行带有需要关注的保护/风险标记"
    assert render_reason("blocked_run", "en") == (
        "This run carries protection/risk flags that need attention"
    )
    assert render_operator_hint("blocked_run", "zh") == "查看运行记录中的标记"
    assert render_operator_hint("blocked_run", "en") == "Review the flags in the run record."
    assert "被保护规则阻断" not in render_reason("blocked_run", "zh")
    assert "Run blocked by a protection rule" not in render_reason("blocked_run", "en")


def test_target_disabled_covers_invalid_target_selection():
    # IBKR also returns target_disabled for an unsupported selection value,
    # without reading the target's enablement state.
    assert render_reason("target_disabled", "zh") == "运行目标未启用或目标选择无效"
    assert render_reason("target_disabled", "en") == (
        "The run target is not enabled, or the target selection is invalid"
    )
    assert render_operator_hint("target_disabled", "zh") == "先核对目标选择配置，再决定是否启用"
    assert render_operator_hint("target_disabled", "en") == (
        "Check the target-selection configuration first, then decide whether to enable it."
    )
    assert "运行目标已停用" not in render_reason("target_disabled", "zh")


def test_ibkr_codes_keep_the_existing_alert_wording():
    # Copied from the IBKR monitor table so migrating to the shared catalog
    # cannot replace these alerts with "Unknown reason".
    assert render_reason("auth_failure", "zh") == "⚠️ 认证失败；请检查认证状态。"
    assert render_reason("auth_failure", "en") == "⚠️ Authentication failed; check authentication status."
    assert render_reason("real_error", "zh") == "⚠️ 运行检查失败；请检查运行记录。"
    assert render_reason("real_error", "en") == "⚠️ Runtime check failed; review the run records."
    assert render_reason("drill_error", "zh") == "⚠️ 模拟演练未通过核验；请检查运行证据。"
    assert render_reason("drill_error", "en") == "⚠️ Dry-run verification failed; review the run evidence."

