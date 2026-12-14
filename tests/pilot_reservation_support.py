"""Synthetic Stage A fixtures shared by the durable cap tests."""

from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal as D
import json

from quant_platform_kit.common.execution_state import AccountSubmissionSession, ExecutionMarkerStore
from quant_platform_kit.common.pilot_cap_guarded_execution_port import (
    PilotAccountFacts, StrictPilotCapGuardedExecutionPort,
)
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.common.pilot_reservations import (
    PilotOrderEvidence, PilotRecovery, PilotReservationGuard, PilotRiskFacts,
)
from quant_platform_kit.risk.pilot_execution_limits import PilotLossFacts
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

from test_pilot_execution_limits import BINDING, BUY, DAY, NOW, SIGNED, document, facts, parse, quote

ORDER = replace(BUY, account_id="account-a")
SELL = replace(ORDER, side="sell")
LATER = NOW + timedelta(days=1)


def approval(step=1, signed=SIGNED, approval_id="approval-a", **changes):
    raw = json.dumps({
        **asdict(BINDING), "schema_version": "pilot-live-cap.v1", "signed_by": "owner",
        "signed_at": signed, "valid_until": "2027-01-01T00:00:00Z", "current_step": step,
        "steps": [{"step": i, "max_capital": "1000", "max_loss": "50"} for i in range(1, step + 1)],
    })
    cap = parse_pilot_cap_record(raw)
    data = document() | dict(approval_id=approval_id, signed_at=signed, valid_until=cap.valid_until.isoformat(),
                             current_step=step, cap_record_digest=cap.digest) | changes
    return raw, parse(data, cap_record=cap, now=max(NOW, cap.signed_at))


def snapshot(now=NOW, *, nav=1000, pnl=None, start=1000, deployed=100, sellable=2,
             fills=(), working=(), since=NOW, **loss_changes):
    loss = replace(PilotLossFacts(
        BINDING.account_key, "USD", now, now.date() == DAY, D(start), D(nav), D(0), D(0),
        D(nav - 1000 if pnl is None else pnl), D(0), D(0), D(0), True,
    ), **loss_changes)
    account = PilotAccountFacts(now, D(deployed), loss.realized_pnl_since_start,
                                loss.unrealized_pnl_since_start, {"QLD": D(sellable)})
    exposure = facts(observed_at=now, trade_date=now.date(), nav_usd=D(nav), working=working,
                     quotes={"QLD": quote(as_of=now)}, filled_turnover_usd=sum(
                         (f.notional_usd for f in set(fills)), D(0)))
    return PilotRiskFacts(account, exposure, loss, fills, since, D(50))


def guard(path, *, now=NOW, intent="a", store=None, session=None, config=None, initialize=False):
    record, limits = config or approval()
    session = session or AccountSubmissionSession(
        ExecutionMarkerStore(local_dir=path), broker=BINDING.broker, account_id=ORDER.account_id,
        owner_id="owner", profile="pilot", intent_id=intent * 64, release_id="b" * 64,
    )
    result = PilotReservationGuard(
        session=session, limits=limits, load_record=lambda: record,
        state_store=store or FilePilotCapStateStore(path / "cap"),
        initialized_store=FilePilotCapStateStore(path / "cap-initialized"),
        now=now if callable(now) else lambda: now, max_observation_gap=timedelta(minutes=2),
    )
    if initialize:
        assert not result.initialize(approval_id=limits.approval_id, facts=snapshot()).reasons
    return result


_SEEN_MARKERS = set()


def marker_write(document):
    """True for the CAS that first stores an observation marker; later writes keep it."""
    body = json.loads(json.loads(document)["body"])
    ids = {item["op_id"] for item in body.get("pending_observations", ())}
    fresh = ids - _SEEN_MARKERS
    _SEEN_MARKERS.update(ids)
    return bool(fresh)


def port(risk, delegate, read=lambda order: snapshot()):
    return StrictPilotCapGuardedExecutionPort(
        delegate, delegate_account_id=ORDER.account_id, guard=risk, load_facts=read,
    )


def prepare(risk, order=ORDER):
    item = risk.reserve_order(order, facts=snapshot())
    grant = risk.session.reserve(order, new_risk=True)
    risk.bind_submission(reservation_id=item.reservation_id, grant=grant)
    return item, grant


def reconcile(risk, facts, broker="order-a"):
    item, = risk.read_state().pending
    risk.reconcile_submission(
        reservation_id=item.reservation_id, facts=facts,
        outcome=PilotOrderEvidence(item.attempt_id, broker, item.order.order_key),
    )


def recovery(**changes):
    # Protected day-open evidence for the next trading day; a day roll requires it.
    opened = dict(day_opened_on=LATER.date(), day_opened_at=LATER)
    return replace(PilotRecovery("approval-a", DAY, NOW, **opened), **changes)


def reviewed(risk, **changes):
    state = risk.read_state()
    return recovery(gap_reconciled=True, previous_watermark=state.watermark,
                    previous_review_version=state.review_version, previous_stop_sequence=state.stop_sequence,
                    reviewed_at=state.last_gap_at + timedelta(seconds=1), **changes)
