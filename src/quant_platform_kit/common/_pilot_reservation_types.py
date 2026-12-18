"""Leaf value types for the pilot reservation guard (re-exported by ``pilot_reservations``)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from ..risk.pilot_execution_limits import PilotExposureFacts, PilotLossFacts, PilotReservation
from ._pilot_cap_shared import PilotAccountFacts


@dataclass(frozen=True)
class PilotFill:
    """Minimal linkage for a deduplicated gross fill, without broker payloads."""

    execution_id: str
    order_key: str
    quantity: Decimal
    notional_usd: Decimal


@dataclass(frozen=True)
class PilotRiskFacts:
    account: PilotAccountFacts
    exposure: PilotExposureFacts
    loss: PilotLossFacts
    fills: tuple[PilotFill, ...]
    continuous_since: datetime
    execution_price_upper_bound: Decimal | None = None


@dataclass(frozen=True)
class PilotOrderEvidence:
    """Broker identity matched to the original journal by the reconciler."""

    attempt_id: str
    broker_order_id: str | None
    order_key: str


@dataclass(frozen=True)
class PilotUnknownResolution:
    """Protected broker terminal totals, independent of the execution snapshot.

    Use a stable account-unique broker ID (never a bare client-local order
    number). Without an ID on the original receipt, order_ref must be the
    attempt ID echoed by the broker. Map executions to the bound order_key
    using that same identity before supplying the complete day's PilotFill set.
    """

    account_id: str
    attempt_id: str
    broker_order_id: str
    status: str
    filled_quantity: Decimal
    filled_notional_usd: Decimal
    order_ref: str | None = None


@dataclass(frozen=True)
class PilotRecovery:
    """Verified evidence from the protected recovery workflow, never request data."""

    approval_id: str
    previous_trade_date: date
    previous_watermark: datetime
    previous_close_nav_usd: Decimal | None = None
    daily_loss_recovery: str | None = None
    max_loss_reapproval: str | None = None
    gap_reconciled: bool = False
    # Confirmed abandoned before grant, after stopping the original submitter.
    unsubmitted_reservation_ids: tuple[str, ...] = ()
    reviewed_at: datetime | None = None
    previous_review_version: int | None = None
    previous_stop_sequence: int | None = None
    # Retained for callers of the original v2 API. Only fresh facts can clear evidence.
    loss_evidence_recovery: str | None = None
    # Protected evidence that the new trading day opened; a day roll needs it.
    day_opened_on: date | None = None
    day_opened_at: datetime | None = None
    # Original cap for an explicit same-step Owner re-authorization only.
    predecessor_json: str | None = None


@dataclass(frozen=True)
class PilotOrderReservation:
    reservation_id: str
    intent_id: str
    order_sha256: str
    created_at: datetime
    order: PilotReservation
    attempt_id: str | None = None
    broker_order_id: str | None = None
    working: PilotReservation | None = None
    reasons: tuple[str, ...] = ()
