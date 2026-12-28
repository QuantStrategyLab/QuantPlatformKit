"""Shared FUSE-3 external state-store readback contract and pure port (fail-closed)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from quant_platform_kit.common.jsonio import strict_json_loads
from quant_platform_kit.risk.fuse_readback import (
    FuseReadbackDecision,
    FuseReadbackRecord,
    evaluate_fuse_readback,
)
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding

if TYPE_CHECKING:
    from quant_platform_kit.risk.account_new_risk_gate import InjectedReconciliationSnapshot

DEFAULT_MAX_FUSE_STATE_BYTES = 262_144

_GCS_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")

FuseReadbackGcsReader = Callable[[str, str], bytes]
_REGISTERED_GCS_READER: FuseReadbackGcsReader | None = None


def register_fuse_readback_gcs_reader(reader: FuseReadbackGcsReader | None) -> None:
    """Register or clear the process-level edge adapter used for ``gs://`` URIs."""
    global _REGISTERED_GCS_READER
    if reader is not None and not callable(reader):
        raise TypeError("gcs_reader must be callable or None")
    _REGISTERED_GCS_READER = reader


def get_fuse_readback_gcs_reader() -> FuseReadbackGcsReader | None:
    """Return the currently registered edge adapter for ``gs://`` URIs, if any."""
    return _REGISTERED_GCS_READER


@dataclass(frozen=True)
class FuseReadbackStoreResult:
    """Result of loading FUSE readback state from configured runtime environment."""

    configured: bool
    record: FuseReadbackRecord | None
    source_kind: str | None = None
    error_code: str | None = None


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("FUSE_STATE_DUPLICATE_JSON_KEY")
        out[key] = value
    return out


def _clean_optional_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def parse_fuse_readback_json(
    raw: bytes | str,
    *,
    max_bytes: int = DEFAULT_MAX_FUSE_STATE_BYTES,
    expected_spec_digest: str | None = None,
    expected_calendar_version: str | None = None,
) -> FuseReadbackRecord:
    """Parse and validate FUSE readback JSON payload with strict bounds (fail-closed)."""
    if max_bytes <= 0:
        raise ValueError("FUSE_STATE_INVALID_MAX_BYTES")
    if isinstance(raw, bytes):
        if len(raw) > max_bytes:
            raise ValueError("FUSE_STATE_TOO_LARGE")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("FUSE_STATE_INVALID_UTF8") from exc
    elif isinstance(raw, str):
        encoded = raw.encode("utf-8")
        if len(encoded) > max_bytes:
            raise ValueError("FUSE_STATE_TOO_LARGE")
        text = raw
    else:
        raise ValueError("FUSE_STATE_INVALID_PAYLOAD_TYPE")

    try:
        parsed = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except ValueError as exc:
        if str(exc) == "FUSE_STATE_DUPLICATE_JSON_KEY":
            raise
        raise ValueError("FUSE_STATE_INVALID_JSON") from exc

    if not isinstance(parsed, dict):
        raise ValueError("FUSE_STATE_JSON_NOT_OBJECT")

    record = FuseReadbackRecord.from_mapping(parsed)

    exp_cal = _clean_optional_str(expected_calendar_version)
    if exp_cal is not None and record.calendar_version != exp_cal:
        raise ValueError("FUSE_STATE_CALENDAR_VERSION_MISMATCH")

    exp_digest = _clean_optional_str(expected_spec_digest)
    if exp_digest is not None and record.spec_digest != exp_digest:
        raise ValueError("FUSE_STATE_SPEC_DIGEST_MISMATCH")

    return record


def _parse_gcs_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith("gs://"):
        raise ValueError("FUSE_STATE_URI_INVALID_SCHEME")
    remainder = uri[5:]
    if "?" in remainder or "#" in remainder:
        raise ValueError("FUSE_STATE_URI_INVALID")
    bucket, sep, obj = remainder.partition("/")
    if not sep or not _GCS_BUCKET_RE.fullmatch(bucket) or not obj:
        raise ValueError("FUSE_STATE_URI_INVALID")
    segments = obj.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise ValueError("FUSE_STATE_URI_INVALID_PATH")
    return bucket, obj


def _read_local_file_bounded(path_str: str, max_bytes: int) -> bytes:
    path = Path(path_str)
    if not path.is_file():
        raise ValueError("FUSE_STATE_FILE_MISSING")
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        raise ValueError("FUSE_STATE_FILE_UNREADABLE") from exc
    if len(raw) > max_bytes:
        raise ValueError("FUSE_STATE_TOO_LARGE")
    return raw


def load_fuse_readback_from_env(
    *,
    environ: Mapping[str, str] | None = None,
    gcs_reader: FuseReadbackGcsReader | None = None,
    max_bytes: int = DEFAULT_MAX_FUSE_STATE_BYTES,
) -> FuseReadbackStoreResult:
    """Load and validate external FUSE state snapshot configured in ``environ``.

    Configuration keys:
    - ``FUSE_READBACK_STATE_PATH``: bounded local JSON file path
    - ``FUSE_READBACK_STATE_URI``: ``gs://<bucket>/<object>`` JSON object URI
    - ``FUSE_READBACK_EXPECTED_SPEC_DIGEST``: optional pinned ``spec_digest``
    - ``FUSE_READBACK_EXPECTED_CALENDAR_VERSION``: optional pinned ``calendar_version``

    Cloud ``gs://`` reads delegate strictly to the injected ``gcs_reader`` or
    the process-registered edge adapter port (never importing cloud SDKs here).
    Setting both path and URI, omitting a GCS port for ``gs://``, or any
    unreadable/malformed/oversized/mismatched payload returns
    ``configured=True, record=None`` with a fixed ``error_code`` (fail closed).
    """
    env = os.environ if environ is None else environ
    state_path = _clean_optional_str(env.get("FUSE_READBACK_STATE_PATH"))
    state_uri = _clean_optional_str(env.get("FUSE_READBACK_STATE_URI"))
    expected_spec_digest = _clean_optional_str(env.get("FUSE_READBACK_EXPECTED_SPEC_DIGEST"))
    expected_calendar_version = _clean_optional_str(env.get("FUSE_READBACK_EXPECTED_CALENDAR_VERSION"))

    if state_path is None and state_uri is None:
        return FuseReadbackStoreResult(configured=False, record=None)

    if state_path is not None and state_uri is not None:
        return FuseReadbackStoreResult(
            configured=True,
            record=None,
            error_code="FUSE_STATE_SOURCE_AMBIGUOUS",
        )

    source_kind = "file" if state_path is not None else "gcs"
    try:
        if state_path is not None:
            raw = _read_local_file_bounded(state_path, max_bytes)
        else:
            assert state_uri is not None
            bucket, obj = _parse_gcs_uri(state_uri)
            active_reader = _REGISTERED_GCS_READER if gcs_reader is None else gcs_reader
            if active_reader is None:
                raise ValueError("FUSE_STATE_GCS_READER_UNCONFIGURED")
            raw = active_reader(bucket, obj)
            if not isinstance(raw, (bytes, bytearray)):
                raise ValueError("FUSE_STATE_INVALID_PAYLOAD_TYPE")
            raw = bytes(raw)

        record = parse_fuse_readback_json(
            raw,
            max_bytes=max_bytes,
            expected_spec_digest=expected_spec_digest,
            expected_calendar_version=expected_calendar_version,
        )
        return FuseReadbackStoreResult(
            configured=True,
            record=record,
            source_kind=source_kind,
            error_code=None,
        )
    except ValueError as exc:
        code = str(exc) if str(exc).startswith("FUSE_") else "FUSE_STATE_INVALID"
        return FuseReadbackStoreResult(
            configured=True,
            record=None,
            source_kind=source_kind,
            error_code=code,
        )
    except Exception:
        return FuseReadbackStoreResult(
            configured=True,
            record=None,
            source_kind=source_kind,
            error_code="FUSE_STATE_READ_FAILED",
        )


class PilotFuseRejected(RuntimeError):
    """The pilot must stop. The reason never includes source or account data."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass
class PilotFuseSource:
    """Approved object and pins, supplied by the deployment, never by a strategy.

    Reuse one source per account and session. The producer owns durable latch
    history. Seed latest_generated_at from trusted prior evidence on restart.
    """

    uri: str
    gcs_reader: FuseReadbackGcsReader
    spec_digest: str
    calendar_version: str
    producer_version: str
    session_state: str
    max_fuse_age_seconds: int
    latest_generated_at: datetime | None = None
    _verified: tuple[str, PilotCapBinding, datetime, FuseReadbackRecord, bool] | None = field(
        default=None, init=False, repr=False,
    )


@dataclass(frozen=True)
class PilotFuseEvidence:
    """Account-bound observation returned only after checking the protected object."""

    source: PilotFuseSource
    source_uri: str
    binding: PilotCapBinding
    generated_at: datetime
    valid_until: datetime
    producer_version: str
    enforcement_mode: str
    loss_breakers_armed: bool
    readback: FuseReadbackRecord
    reductions_only: bool = False


def _pilot_fuse_payload(source: PilotFuseSource) -> dict[str, Any]:
    if (
        not callable(source.gcs_reader)
        or any(not isinstance(v, str) or not v.strip() for v in (
            source.uri, source.spec_digest, source.calendar_version, source.producer_version,
        ))
        or source.session_state not in ("regular", "half_day")
        or type(source.max_fuse_age_seconds) is not int or source.max_fuse_age_seconds <= 0
    ):
        raise PilotFuseRejected("FUSE_STATE_SOURCE_INVALID")
    try:
        bucket, obj = _parse_gcs_uri(source.uri)
    except ValueError:
        raise PilotFuseRejected("FUSE_STATE_SOURCE_INVALID") from None
    try:
        raw = source.gcs_reader(bucket, obj)
    except Exception:
        raise PilotFuseRejected("FUSE_STATE_READ_FAILED") from None
    if not isinstance(raw, bytes) or not raw:
        raise PilotFuseRejected("FUSE_READBACK_MISSING_FAIL_CLOSED")
    if len(raw) > DEFAULT_MAX_FUSE_STATE_BYTES:
        raise PilotFuseRejected("FUSE_STATE_TOO_LARGE")
    return strict_json_loads(raw.decode("utf-8"))


def _loss_only(allowed, record, data):
    return bool(allowed and record.fuse_level == "L1" and record.fuse_latched
                and record.session_allowed and record.blocks_orders and record.blocks_eligibility
                and data.get("reason") == "LOSS_LOCK_REDUCE_ONLY")


def load_pilot_fuse_readback(
    *,
    source: PilotFuseSource,
    expected_binding: PilotCapBinding,
    trade_date: date,
    now: datetime,
    allow_reductions: bool = False,
) -> PilotFuseEvidence:
    """Read the pinned object directly. No file, process registry or env fallback."""
    if not isinstance(source, PilotFuseSource):
        raise PilotFuseRejected("FUSE_STATE_SOURCE_INVALID")
    # Failed refreshes invalidate the old evidence, including on transport failure.
    previous, source._verified = source._verified, None
    try:
        source_uri = source.uri
        data = _pilot_fuse_payload(source)
        binding = PilotCapBinding(
            strategy_id=data["strategy_id"], spec_digest=data["strategy_spec_digest"],
            broker=data["broker"], account_key=data["account_key"],
        )
        if binding != expected_binding or any(
            not isinstance(v, str) or not v.strip()
            for v in (binding.account_key, binding.strategy_id, binding.spec_digest, binding.broker)
        ):
            raise PilotFuseRejected("FUSE_STATE_BINDING_MISMATCH")
        record = FuseReadbackRecord.from_mapping(data["readback"])
        if data["trade_date"] != record.trade_date:
            raise PilotFuseRejected("FUSE_READBACK_STALE_FAIL_CLOSED")
        if data["spec_digest"] != source.spec_digest or record.spec_digest != source.spec_digest:
            raise PilotFuseRejected("FUSE_STATE_SPEC_DIGEST_MISMATCH")
        if data["calendar_version"] != source.calendar_version or record.calendar_version != source.calendar_version:
            raise PilotFuseRejected("FUSE_STATE_CALENDAR_VERSION_MISMATCH")
        evidence = PilotFuseEvidence(
            source=source,
            source_uri=source_uri,
            binding=binding,
            generated_at=datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00")),
            valid_until=datetime.fromisoformat(data["valid_until"].replace("Z", "+00:00")),
            producer_version=data["producer_version"],
            enforcement_mode=data["enforcement_mode"],
            loss_breakers_armed=data["loss_breakers_armed"],
            readback=record,
            reductions_only=_loss_only(allow_reductions, record, data),
        )
        _check_pilot_observation(evidence, trade_date, now)
        observation = (source_uri, binding, evidence.valid_until, record, evidence.reductions_only)
        latest = source.latest_generated_at
        if latest is not None and (
            latest.utcoffset() is None or evidence.generated_at < latest
            or (evidence.generated_at == latest and observation != previous)
        ):
            raise PilotFuseRejected("FUSE_READBACK_STALE_FAIL_CLOSED")
        # Even expired or blocking observations supersede older healthy snapshots.
        source.latest_generated_at = evidence.generated_at
        _evaluate_pilot_fuse(evidence, trade_date, now, reduction=allow_reductions)
        source._verified = observation
        return evidence
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        raise PilotFuseRejected("FUSE_READBACK_INVALID_FAIL_CLOSED") from None


def _check_pilot_observation(evidence: PilotFuseEvidence, trade_date: date, now: datetime) -> None:
    if (
        evidence.producer_version != evidence.source.producer_version
        or evidence.enforcement_mode != "enforce" or evidence.loss_breakers_armed is not True
    ):
        raise PilotFuseRejected("FUSE_STATE_PRODUCER_INVALID")
    if (
        any(not isinstance(t, datetime) or t.utcoffset() is None
            for t in (now, evidence.generated_at))
        or evidence.generated_at > now
        or now.astimezone(ZoneInfo("America/New_York")).date() != trade_date
        or evidence.readback.trade_date != trade_date.isoformat()
    ):
        raise PilotFuseRejected("FUSE_READBACK_STALE_FAIL_CLOSED")


def _evaluate_pilot_fuse(evidence: PilotFuseEvidence, trade_date: date, now: datetime, *, reduction=False) -> FuseReadbackDecision:
    source, record = evidence.source, evidence.readback
    if (
        evidence.valid_until.utcoffset() is None or now >= evidence.valid_until
        or (now - evidence.generated_at).total_seconds() > source.max_fuse_age_seconds
    ):
        raise PilotFuseRejected("FUSE_READBACK_STALE_FAIL_CLOSED")
    decision = evaluate_fuse_readback(
        record, current_trade_date=trade_date.isoformat(), mode="enforce", legacy_switch_enabled=True,
    )
    exempt = reduction and evidence.reductions_only and record.fuse_level == "L1"
    if decision.stale_or_invalid or (decision.blocks_new_risk and not exempt):
        raise PilotFuseRejected(decision.reason_codes[0])
    if record.session_state != source.session_state:
        raise PilotFuseRejected("FUSE_SESSION_BLOCKED")
    if record.fuse_level != "L0" and not exempt:
        raise PilotFuseRejected("FUSE_LEVEL_BLOCKED")
    return decision


def require_pilot_fuse(
    *,
    evidence: PilotFuseEvidence,
    trade_date: date,
    now: datetime,
    reduction: bool = False,
) -> FuseReadbackDecision:
    """Recheck the last verified observation at the final trusted clock reading."""
    if not isinstance(evidence, PilotFuseEvidence):
        raise PilotFuseRejected("FUSE_READBACK_MISSING_FAIL_CLOSED")
    source = evidence.source
    if (
        not isinstance(source, PilotFuseSource)
        or source.latest_generated_at != evidence.generated_at
        or source._verified != (evidence.source_uri, evidence.binding, evidence.valid_until, evidence.readback, evidence.reductions_only)
    ):
        raise PilotFuseRejected("FUSE_READBACK_STALE_FAIL_CLOSED")
    if (
        source.uri != evidence.source_uri
        or source.spec_digest != evidence.readback.spec_digest
        or source.calendar_version != evidence.readback.calendar_version
    ):
        source._verified = None
        raise PilotFuseRejected("FUSE_STATE_SOURCE_INVALID")
    _check_pilot_observation(evidence, trade_date, now)
    return _evaluate_pilot_fuse(evidence, trade_date, now, reduction=reduction)


def inject_pilot_fuse(
    snapshot: InjectedReconciliationSnapshot,
    *,
    evidence: PilotFuseEvidence,
    trade_date: date,
    now: datetime,
) -> InjectedReconciliationSnapshot:
    """Force verified FUSE inputs while retaining independent legacy restrictions."""
    require_pilot_fuse(evidence=evidence, trade_date=trade_date, now=now)
    return replace(
        snapshot, fuse_enabled=True, fuse_mode="enforce", fuse_trade_date=trade_date.isoformat(),
        fuse_readback=evidence.readback, fuse_observe_until=None,
    )


__all__ = [
    "DEFAULT_MAX_FUSE_STATE_BYTES",
    "FuseReadbackGcsReader",
    "FuseReadbackStoreResult",
    "PilotFuseEvidence",
    "PilotFuseRejected",
    "PilotFuseSource",
    "get_fuse_readback_gcs_reader",
    "inject_pilot_fuse",
    "load_fuse_readback_from_env",
    "load_pilot_fuse_readback",
    "parse_fuse_readback_json",
    "register_fuse_readback_gcs_reader",
    "require_pilot_fuse",
]
