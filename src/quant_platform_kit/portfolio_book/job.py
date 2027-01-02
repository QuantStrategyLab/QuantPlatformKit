"""Start program of every broker platform: one SHADOW call, a journal opening or a read-only probe."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import os
import sys
from typing import Any
from zoneinfo import ZoneInfo

from quant_platform_kit.cloud.gcp_provider import GcpObjectStore, GcpSecretStore
from quant_platform_kit.common.jsonio import strict_json_loads
from quant_platform_kit.markets.sessions import resolve_market_session
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError, parse_pilot_execution_limits
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record
from quant_platform_kit.risk.v2_policy import load_v2_policy

from . import runner
from .journal import Journal, State
from .reconciliation import FINAL
from .sessions import REGULAR, extended_window, regular_calendar


@dataclass(frozen=True)
class Config:
    login: str
    account_key: str
    lane: str
    root: str
    cap: str
    limits: str
    stop: str
    halt: str
    status: str
    history_secret: str
    adapter: dict

    def journal(self, store):
        return Journal(store, f"{self.root}/{self.lane}/{self.account_key}")


@dataclass(frozen=True)
class Platform:
    """What a platform supplies. Its broker session must not expose a write method of the SDK."""

    name: str
    adapter: Callable[[Config], Any]  # Parsed settings with currency, calendar and timezone.
    connect: Callable[[Config, Any, State | None], Any]
    closes: Callable[[Any, Any, list[str]], dict]
    probe: Callable[[Config, Any, list[str], dict], None]


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def now():
    return datetime.now(ZoneInfo("UTC"))


def secret(ref):
    project = os.environ["GCP_PROJECT_ID"]
    item = GcpSecretStore().get_secret_with_metadata(ref, project_id=project)
    _require(item.version_name and item.version_name.startswith(f"projects/{project}/secrets/{ref}/versions/")
             and item.value.strip(), "secret")
    return item.value.strip()


def settings(platform, env):
    cfg = Config(**strict_json_loads(env["PORTFOLIO_SETTINGS"]))
    _require(cfg.lane == "shadow" and cfg.login == env["PORTFOLIO_LOGIN"] and cfg.account_key
             and cfg.account_key == env["PORTFOLIO_ACCOUNT"], "binding")
    return cfg, platform.adapter(cfg)


def _approval(platform, cfg, store):
    cap = parse_pilot_cap_record(store.read_text(cfg.cap))
    _require(cap.lower and (cap.binding.broker, cap.binding.account_key) == (platform.name, cfg.account_key), "approval")
    return parse_pilot_execution_limits(store.read_text(cfg.limits), binding=cap.binding, cap_record=cap,
                                        spec=load_v2_policy(), now=now())


def _permit(store, uri, simulated):
    text, generation = store.read_text_versioned(uri)
    row = strict_json_loads(text)
    schema = "pilot-paper-permit.v1" if simulated else "pilot-live-permit.v1"
    _require(set(row) == {"schema_version", "enabled", "stop_revision"} and row["schema_version"] == schema
             and type(row["enabled"]) is bool and type(row["stop_revision"]) is int and row["stop_revision"] > 0, "stop")
    return runner.Stop(row["enabled"], row["stop_revision"], int(generation))


class _Reader:
    """Pass reads on, remember each symbol that needs a closing price and refuse every write."""

    def __init__(self, broker, state=None, symbols=()):
        self.broker, self.capabilities = broker, broker.capabilities
        self.fills, self.movements, self.quotes = broker.fills, broker.movements, broker.quotes
        self.symbols = set(symbols)
        if state:
            self.symbols.update(state.opening_positions, state.prices, state.share_gap)
            self.symbols.update(row.order.symbol for row in (*state.orders.values(), *state.attempts.values()))
            self.symbols.update(row.symbol for row in state.movements.values() if row.symbol)
            if state.intended:
                self.symbols.add(state.intended.symbol)

    def account(self):
        account = self.broker.account()
        self.symbols.update(account.positions)
        return account

    def orders(self, since):
        orders = self.broker.orders(since)
        self.symbols.update(row.order.symbol for row in orders.rows)
        return orders

    def submit(self, order, tag):
        raise RuntimeError("shadow")

    def cancel(self, id):
        raise RuntimeError("shadow")


def provision(journal, broker):
    """Open the journal between two equal reads of an account without a working order."""
    _require(not journal.store.list(journal.root + "/journal/"), "already_seeded")
    first, since = broker.account(), now()
    orders = broker.orders(since - timedelta(days=30))
    _require(orders.complete is True and all(row.status in FINAL for row in orders.rows), "active_account")
    _require(first == broker.account(), "account_changed")
    opening = State(since, {k: v.total for k, v in first.cash.items()},
                    {k: v.quantity for k, v in first.positions.items()})
    _require(journal.append(opening), "already_seeded")


def _observe(platform, cfg, adapter, store, at):
    try:
        settings = runner.Settings(cfg.lane, adapter.currency, adapter.calendar, adapter.timezone,
                                   enabled_sessions=getattr(adapter, "enabled_sessions", REGULAR))
    except ValueError:
        return dict(state="blocked", reason="invalid_sessions", lane=cfg.lane)
    try:
        if settings.enabled_sessions == REGULAR:
            window, error = resolve_market_session(calendar_name=settings.calendar, timezone_name=settings.timezone, now=at)
            if error:
                raise PilotLimitError("calendar_unavailable")
        else:
            _, window = extended_window(at, settings.enabled_sessions, regular_calendar(settings.calendar))
        if not window or not window.is_open_at(now()):
            raise PilotLimitError("session_closed")
    except PilotLimitError as exc:
        return dict(state="blocked", reason=exc.code, lane=cfg.lane)
    try:
        limits = _approval(platform, cfg, store)
    except Exception:
        return dict(state="blocked", reason="approval_invalid", lane=cfg.lane)
    journal = cfg.journal(store)
    state = journal.head()
    broker = _Reader(platform.connect(cfg, adapter, state), state, limits.allowed_symbols)
    return runner.run(journal, broker, limits, settings,
                      now=now, closes=lambda day: platform.closes(broker.broker, day, sorted(broker.symbols)),
                      history_key=secret(cfg.history_secret),
                      read_stop=lambda: _permit(store, cfg.stop, broker.capabilities.simulated_account),
                      read_halt=lambda: store.read_text(cfg.halt))


def _probe(platform, cfg, adapter, store):
    report = {}
    try:
        platform.probe(cfg, adapter, sorted(_approval(platform, cfg, store).allowed_symbols), report)
    finally:
        # Only yes or no, counts, durations and masked names of cash movements.
        print(json.dumps(report, sort_keys=True))


def main(platform: Platform):
    try:
        _, role = sys.argv
        cfg, adapter = settings(platform, os.environ)
        store = GcpObjectStore(os.environ["GCP_PROJECT_ID"])
        if role == "probe":
            _probe(platform, cfg, adapter, store)
            return
        if role == "provision":
            provision(cfg.journal(store), platform.connect(cfg, adapter, None))
            return
        _require(role == "run", "role")
        at = now()
        try:
            result = _observe(platform, cfg, adapter, store, at)
        except Exception:
            result = dict(state="waiting_for_broker", reason="unavailable", lane=cfg.lane)
        store.write_text(cfg.status, json.dumps(dict(result, at=at.isoformat())), "application/json")
        print(result["state"], result["reason"])
    except Exception:
        raise SystemExit("Portfolio start failed") from None
