"""Owner-signed capital cap and max-loss latch for ``PILOT_LIVE`` (OD-13).

Pure decision logic: no I/O, no cap values, no live authority.  Every unclear
input refuses new risk.

* Money in the record is a decimal string with at most two decimals, so the
  digest, the comparison and the persisted state all see the same number.
* The record is trusted only when its digest equals the digest pinned in the
  deployment configuration; ``signed_by`` alone proves nothing.
* A replacement here needs a higher step and a later signature. Same-step
  renewal is a separate operation on PilotReservationGuard.
* The max-loss latch is judged before record replacement.  Only a replacement
  signed after the latch tripped clears it.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Context, Decimal, localcontext
from typing import Any

from quant_platform_kit.common.jsonio import strict_json_loads

PILOT_CAP_RECORD_SCHEMA = "pilot-live-cap.v1"
PILOT_CAP_STATE_SCHEMA = "pilot-live-cap-state.v1"

NEW_RISK_ALLOWED = "NEW_RISK_ALLOWED"
RECORD_INVALID = "RECORD_INVALID"
RECORD_UNTRUSTED = "RECORD_UNTRUSTED"
RECORD_BINDING_MISMATCH = "RECORD_BINDING_MISMATCH"
RECORD_NOT_YET_VALID = "RECORD_NOT_YET_VALID"
RECORD_EXPIRED = "RECORD_EXPIRED"
RECORD_NOT_NEWER = "RECORD_NOT_NEWER"
RECORD_PREDATES_LATCH = "RECORD_PREDATES_LATCH"
STATE_INVALID = "STATE_INVALID"
MAX_LOSS_REACHED = "MAX_LOSS_REACHED"
CAPITAL_EXCEEDED = "CAPITAL_EXCEEDED"

_MONEY = re.compile(r"(?:0|[1-9][0-9]{0,14})(?:\.[0-9]{1,2})?")
_HEX64 = re.compile(r"[0-9a-f]{64}")
# The caller's ambient decimal precision must never round a threshold away.
_CONTEXT = Context(prec=60)

_TEXT_FIELDS = ("strategy_id", "spec_digest", "broker", "account_key", "signed_by")
_RECORD_FIELDS = {
    "schema_version", *_TEXT_FIELDS, "signed_at", "valid_until", "current_step", "steps",
}


class PilotCapError(ValueError):
    """A pilot cap record or state document is malformed."""


@dataclass(frozen=True)
class PilotCapBinding:
    """What this deployment trades; the record must name exactly the same."""

    strategy_id: str
    spec_digest: str
    broker: str
    account_key: str


@dataclass(frozen=True)
class PilotCapRecord:
    binding: PilotCapBinding
    signed_by: str
    signed_at: datetime
    valid_until: datetime
    step: int
    max_capital: Decimal
    max_loss: Decimal
    digest: str
    replaces: str | None = None
    lower: tuple[Decimal, Decimal] | None = None


@dataclass(frozen=True)
class PilotCapDecision:
    """``state`` is the document to persist, or ``None`` to leave it untouched."""

    allowed: bool
    reasons: tuple[str, ...]
    latched: bool
    state: str | None
    record_valid_until: datetime | None = None


def exact_decimal(value: Any, name: str) -> Decimal:
    """Read a broker number by its shortest decimal form, rejecting non-finite."""

    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise PilotCapError(f"{name} must be a number")
    number = value if isinstance(value, Decimal) else Decimal(repr(value))
    if not number.is_finite():
        raise PilotCapError(f"{name} must be finite")
    return number


def _money(value: Any, name: str) -> Decimal:
    if not isinstance(value, str) or not _MONEY.fullmatch(value):
        raise PilotCapError(f"{name} must be a decimal string with at most two decimals")
    return Decimal(value)


def _timestamp(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise PilotCapError(f"{name} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.utcoffset() is None:
            raise PilotCapError(f"{name} must carry a timezone")
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise PilotCapError(f"{name} must be an ISO timestamp with a timezone") from None


def _step(value: Any, name: str) -> int:
    if type(value) is not int or value < 1:
        raise PilotCapError(f"{name} must be a positive integer")
    return value


def _decode(text: Any, name: str) -> Any:
    if not isinstance(text, str):
        raise PilotCapError(f"{name} must be JSON text")
    try:
        return strict_json_loads(text)
    except (ValueError, RecursionError):
        raise PilotCapError(f"{name} is not strict JSON") from None


def _exact_fields(data: Any, fields: set[str], name: str) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != fields:
        raise PilotCapError(f"{name} fields must be exactly {sorted(fields)}")
    return data


def _record_data(record_json: str) -> dict[str, Any]:
    data = _decode(record_json, "record")
    fields = _RECORD_FIELDS
    if isinstance(data, dict) and "automatic" in data:
        fields = fields | {"automatic", "combined_max_loss"}
    if isinstance(data, dict) and "replaces" in data:
        if not isinstance(data["replaces"], str) or not _HEX64.fullmatch(data["replaces"]):
            raise PilotCapError("replaces must be a canonical record digest")
        return _exact_fields(data, fields | {"replaces"}, "record")
    return _exact_fields(data, fields, "record")


def _record_digest(data: dict[str, Any]) -> str:
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def pilot_cap_record_digest(record_json: str) -> str:
    """SHA-256 of the canonical record; pin this value in trusted configuration."""

    return _record_digest(_record_data(record_json))


def seal_document(data: dict[str, Any]) -> str:
    """Serialize a stored document with a checksum, so damage is detected.

    This detects corruption, not forgery: the state store itself is trusted.
    """

    body = json.dumps(data, sort_keys=True)
    return json.dumps({"body": body, "sha256": hashlib.sha256(body.encode()).hexdigest()}, sort_keys=True)


def open_document(text: Any, fields: set[str]) -> dict[str, Any]:
    sealed = _exact_fields(_decode(text, "sealed document"), {"body", "sha256"}, "sealed document")
    body = sealed["body"]
    if not isinstance(body, str) or hashlib.sha256(body.encode("utf-8", "replace")).hexdigest() != sealed["sha256"]:
        raise PilotCapError("document checksum mismatch")
    return _exact_fields(_decode(body, "document"), fields, "document")


def _automatic(data, limits, signed, expiry):
    if "automatic" not in data:
        return None
    try:
        anniversary = signed.replace(year=signed.year + 1)
    except ValueError:
        anniversary = signed.replace(year=signed.year + 1, day=28)
    if (data["automatic"] != "monthly-step-down-cash-reduce-after-expiry.v1"
            or len(limits) != 2 or data["current_step"] != 1 or expiry > anniversary
            or limits[2][0] > limits[1][0] or limits[2][1] > limits[1][1]
            or _money(data["combined_max_loss"], "combined") != limits[1][1] + limits[2][1]):
        raise PilotCapError("invalid automatic schedule")
    return limits[2]


def parse_pilot_cap_record(record_json: str) -> PilotCapRecord:
    data = _record_data(record_json)
    if data["schema_version"] != PILOT_CAP_RECORD_SCHEMA:
        raise PilotCapError("unsupported record schema")
    for field in _TEXT_FIELDS:
        if not isinstance(data[field], str) or not data[field] or data[field] != data[field].strip():
            raise PilotCapError(f"{field} must be non-empty text")
    signed_at = _timestamp(data["signed_at"], "signed_at")
    valid_until = _timestamp(data["valid_until"], "valid_until")
    if valid_until <= signed_at:
        raise PilotCapError("valid_until must be after signed_at")
    if not isinstance(data["steps"], list) or not data["steps"]:
        raise PilotCapError("steps must be a non-empty list")
    limits: dict[int, tuple[Decimal, Decimal]] = {}
    for number, item in enumerate(data["steps"], start=1):
        entry = _exact_fields(item, {"step", "max_capital", "max_loss"}, "step")
        if _step(entry["step"], "step") != number:
            raise PilotCapError("steps must be numbered 1..n in order")
        limits[number] = (
            _money(entry["max_capital"], "max_capital"),
            _money(entry["max_loss"], "max_loss"),
        )
        if min(limits[number]) <= 0:
            raise PilotCapError("max_capital and max_loss must be positive")
    step = _step(data["current_step"], "current_step")
    if step not in limits:
        raise PilotCapError("current_step is not in steps")
    return PilotCapRecord(
        binding=PilotCapBinding(*(data[field] for field in _TEXT_FIELDS[:4])),
        signed_by=data["signed_by"],
        signed_at=signed_at,
        valid_until=valid_until,
        step=step,
        max_capital=limits[step][0],
        max_loss=limits[step][1],
        digest=_record_digest(data),
        replaces=data.get("replaces"),
        lower=_automatic(data, limits, signed_at, valid_until),
    )


@dataclass(frozen=True)
class _State:
    """The last accepted record and the time the latch tripped, if it did."""

    step: int
    signed_at: datetime
    digest: str
    max_loss: Decimal
    latched_at: datetime | None

    def dump(self) -> str:
        return seal_document(
            {
                "schema_version": PILOT_CAP_STATE_SCHEMA,
                "step": self.step,
                "signed_at": self.signed_at.isoformat(),
                "digest": self.digest,
                "max_loss": str(self.max_loss),
                "latched_at": None if self.latched_at is None else self.latched_at.isoformat(),
            }
        )


def _parse_state(text: str) -> _State:
    fields = {"schema_version", "step", "signed_at", "digest", "max_loss", "latched_at"}
    data = open_document(text, fields)
    if data["schema_version"] != PILOT_CAP_STATE_SCHEMA:
        raise PilotCapError("unsupported state schema")
    if not isinstance(data["digest"], str) or not _HEX64.fullmatch(data["digest"]):
        raise PilotCapError("state digest is invalid")
    max_loss = _money(data["max_loss"], "max_loss")
    if max_loss <= 0:
        raise PilotCapError("state max_loss must be positive")
    return _State(
        step=_step(data["step"], "step"),
        signed_at=_timestamp(data["signed_at"], "signed_at"),
        digest=data["digest"],
        max_loss=max_loss,
        latched_at=None if data["latched_at"] is None else _timestamp(data["latched_at"], "latched_at"),
    )


def _record_problem(
    record: PilotCapRecord, trusted_digest: str, binding: PilotCapBinding, now: datetime
) -> str | None:
    if record.digest != trusted_digest:
        return RECORD_UNTRUSTED
    if record.binding != binding:
        return RECORD_BINDING_MISMATCH
    if now < record.signed_at:
        return RECORD_NOT_YET_VALID
    if now >= record.valid_until:
        return RECORD_EXPIRED
    return None


def _checked_amounts(
    deployed_capital: Decimal, added_exposure: Decimal, pnl: tuple[Decimal, Decimal]
) -> tuple[Decimal, Decimal]:
    """Reject non-finite or negative amounts; return the two P&L parts."""

    for name, value in (("deployed_capital", deployed_capital), ("added_exposure", added_exposure)):
        if exact_decimal(value, name) < 0:
            raise PilotCapError(f"{name} must not be negative")
    return exact_decimal(pnl[0], "realized_pnl"), exact_decimal(pnl[1], "unrealized_pnl")


def evaluate_pilot_cap(
    *,
    record_json: str | None,
    trusted_digest: str,
    binding: PilotCapBinding,
    state_json: str | None,
    deployed_capital: Decimal,
    pnl_since_start: tuple[Decimal, Decimal],
    added_exposure: Decimal,
    now: datetime,
) -> PilotCapDecision:
    """Decide whether ``added_exposure`` may be opened.

    ``state_json=None`` means that nothing was ever stored; any stored document
    that does not parse is ``STATE_INVALID`` and is never treated as fresh.
    ``pnl_since_start`` is ``(realized, unrealized)`` since the pilot started.
    """

    if now.utcoffset() is None:
        raise PilotCapError("now must carry a timezone")
    now = now.astimezone(timezone.utc)
    realized, unrealized = _checked_amounts(deployed_capital, added_exposure, pnl_since_start)
    try:
        state = None if state_json is None else _parse_state(state_json)
    except PilotCapError:
        return PilotCapDecision(False, (STATE_INVALID,), False, None)

    with localcontext(_CONTEXT):
        loss = -(realized + unrealized)
        projected = deployed_capital + added_exposure

    # The stored copy of an accepted record must agree with the record itself.
    record: PilotCapRecord | None = None
    problem: str | None
    try:
        record = parse_pilot_cap_record(record_json)  # type: ignore[arg-type]
        problem = _record_problem(record, trusted_digest, binding, now)
    except PilotCapError:
        problem = RECORD_INVALID
    if state is not None and record is not None and record.digest == state.digest:
        if (record.step, record.signed_at, record.max_loss) != (state.step, state.signed_at, state.max_loss):
            return PilotCapDecision(False, (STATE_INVALID,), False, None)

    changed = False

    def latch(current: _State) -> _State:
        return _State(current.step, current.signed_at, current.digest, current.max_loss, now)

    # 1. Loss first, against the accepted limit, whatever record is presented.
    if state is not None and state.latched_at is None and loss >= state.max_loss:
        state, changed = latch(state), True

    # 2. Record replacement.
    if problem is None and record is not None and (state is None or record.digest != state.digest):
        if state is not None and not (record.step > state.step and record.signed_at > state.signed_at):
            problem = RECORD_NOT_NEWER
        elif state is not None and state.latched_at is not None and record.signed_at <= state.latched_at:
            problem = RECORD_PREDATES_LATCH
        else:
            state = _State(record.step, record.signed_at, record.digest, record.max_loss, None)
            changed = True
            if loss >= state.max_loss:
                state = latch(state)

    # 3. Collect every reason to refuse.
    latched = state is not None and state.latched_at is not None
    reasons = []
    if problem is not None:
        reasons.append(problem)
    if latched:
        reasons.append(MAX_LOSS_REACHED)
    if problem is None and record is not None and projected > record.max_capital:
        reasons.append(CAPITAL_EXCEEDED)
    return PilotCapDecision(
        allowed=not reasons,
        reasons=tuple(reasons) or (NEW_RISK_ALLOWED,),
        latched=latched,
        state=state.dump() if changed and state is not None else None,
        record_valid_until=record.valid_until if problem is None and record is not None else None,
    )


__all__ = (
    "PILOT_CAP_RECORD_SCHEMA",
    "PILOT_CAP_STATE_SCHEMA",
    "PilotCapBinding",
    "PilotCapDecision",
    "PilotCapError",
    "PilotCapRecord",
    "evaluate_pilot_cap",
    "exact_decimal",
    "open_document",
    "parse_pilot_cap_record",
    "pilot_cap_record_digest",
    "seal_document",
)
