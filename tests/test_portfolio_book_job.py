"""The shared start program with a simulated platform, offline cloud objects and synthetic approvals."""

import json
import sys
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from portfolio_book_market import START, offline
from portfolio_book_simulator import Market, MemoryStore
from portfolio_book_support import LIMITS, _approval, _document
from quant_platform_kit.portfolio_book import job
from quant_platform_kit.portfolio_book.journal import Journal
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record


def documents(broker="example"):
    cap = json.dumps(dict(json.loads(_approval(START - timedelta(hours=1))[0]), broker=broker))
    record = parse_pilot_cap_record(cap)
    data = _document(dict(LIMITS, signed_at=record.signed_at.isoformat(), broker=broker,
                          valid_until=record.valid_until.isoformat(), cap_record_digest=record.digest,
                          books=["full", "simplified"]))
    data["lower_limits"] = dict(data, current_step=2, risk_tier="CAPITAL_PRESERVATION", lambda_ref=.35)
    return {"cap": cap, "limits": json.dumps(data)}


@pytest.fixture
def rig(monkeypatch, capsys):
    offline(monkeypatch)
    store = MemoryStore()
    store.data.update(documents())
    store.list = lambda prefix: [name for name in store.data if name.startswith(prefix)]
    store.write_text = lambda path, text, content: store.data.update({path: text})
    store.read_text_versioned = lambda path: (store.data[path], "7")
    funds = json.loads(store.data["limits"])["allowed_symbols"]
    ctx = Row(store=store, b=Market(START, 1000, dict.fromkeys([*funds, "OLD", "NEW"], D(4))), connected=0, asked=[], secrets=[])
    ctx.cfg = dict(login="demo", account_key="account-key", lane="shadow", root="gs://example-bucket/book", cap="cap",
                   limits="limits", stop="stop", halt="halt", status="status", history_secret="history", adapter={})
    ctx.j = Journal(store, ctx.cfg["root"] + "/shadow/account-key")
    ctx.b.submit = ctx.b.cancel = lambda *args: pytest.fail("broker write")

    def connect(cfg, adapter, state):
        ctx.connected += 1
        return ctx.b

    def closes(broker, day, symbols):
        assert broker is ctx.b
        ctx.asked.append(set(symbols))
        return {s: ctx.b.prices[s] for s in symbols}

    def probe(cfg, adapter, symbols, report):
        report["funds"] = len(symbols)
        ctx.b.account()

    adapter = Row(currency="USD", calendar="NYSE", timezone="America/New_York")
    platform = job.Platform("example", lambda cfg: adapter, connect, closes, probe)

    def read(self, ref, *, project_id):
        ctx.secrets.append(ref)
        return Row(value="key", version_name=f"projects/{project_id}/secrets/{ref}/versions/1")

    def launch(role="run"):
        monkeypatch.setenv("PORTFOLIO_SETTINGS", json.dumps(ctx.cfg))
        monkeypatch.setattr(sys, "argv", ["start_portfolio", role])
        job.main(platform)
        out = capsys.readouterr().out
        if role != "run":
            return json.loads(out) if out else None
        result = json.loads(store.data["status"])
        assert out == f'{result["state"]} {result["reason"]}\n'
        return result

    ctx.launch = launch
    for key, value in dict(PORTFOLIO_LOGIN="demo", PORTFOLIO_ACCOUNT="account-key", GCP_PROJECT_ID="example").items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(job, "now", lambda: ctx.b.now)
    monkeypatch.setattr(job.GcpSecretStore, "get_secret_with_metadata", read)
    monkeypatch.setattr(job, "GcpObjectStore", lambda project: store)
    return ctx


def test_opening_first_call_deposit_and_later_day(rig):
    rig.launch("provision")
    assert rig.j.head().sequence == 0 and rig.j.head().opening_cash == {"USD": 1000}
    rig.b.tick()
    first = rig.launch()
    assert first["reason"] == "shadow" and first["at"] == rig.b.now.isoformat()
    assert first["intended"]["symbol"] == rig.j.head().intended.symbol and rig.secrets == ["history"]
    rig.b.movement("deposit", 30, "USD")
    rig.b.tick(START.date() + timedelta(days=1))
    later, head = rig.launch(), rig.j.head()
    assert later["broker_reconciliation"] == "exact" and head.flows == {"USD": 30} and not head.attempts


def test_closes_cover_opening_held_and_approved_symbols(rig):
    rig.b.positions = {"OLD": D(2)}
    rig.launch("provision")
    rig.b.tick()
    rig.b.positions = {"NEW": D(2)}
    rig.launch()
    funds = set(json.loads(rig.store.data["limits"])["allowed_symbols"])
    assert rig.asked[0] == funds | {"OLD", "NEW"}


@pytest.mark.parametrize("key,value", [("account_key", "other"), ("login", "other"), ("lane", "paper"), ("extra", 1)])
def test_wrong_settings_touch_nothing(rig, monkeypatch, key, value):
    rig.cfg[key] = value
    monkeypatch.setattr(job, "GcpObjectStore", lambda project: pytest.fail("store"))
    with pytest.raises(SystemExit, match="^Portfolio start failed$"):
        rig.launch()
    assert not rig.connected


@pytest.mark.parametrize("fault", ["minimum", "lower_label", "named_lower", "mismatched_floor", "named_floor"])
def test_invalid_step_down_refused_before_the_broker(rig, fault):
    data = json.loads(rig.store.data["limits"])
    lower = data["lower_limits"]
    if fault == "minimum":
        data.update(risk_tier="CAPITAL_PRESERVATION", lambda_ref=.35)
    elif fault == "lower_label":
        lower["risk_tier"] = "LOSS_LIMIT_15"
    elif fault == "named_lower":
        data["risk_tier"] = "LOSS_LIMIT_30"
    else:
        lower["trend"]["shy_floor_bps"] = 1000
        if fault == "mismatched_floor":
            data["risk_tier"], lower["risk_tier"] = "LOSS_LIMIT_30", "LOSS_LIMIT_15"
        else:
            data["trend"]["shy_floor_bps"] = 1000
    rig.store.data["limits"] = json.dumps(data)
    assert rig.launch()["reason"] == "approval_invalid" and not rig.connected


def test_refusals_before_the_broker(rig):
    rig.store.data.update(documents("other"))
    assert rig.launch()["reason"] == "approval_invalid"
    del rig.store.data["limits"]
    assert rig.launch()["reason"] == "approval_invalid"
    rig.b.tick(START.date() + timedelta(days=4))
    assert rig.launch()["reason"] == "session_closed" and not rig.connected


def test_outage_missing_journal_and_unwritable_status(rig):
    assert rig.launch()["state"] == "waiting_for_broker"
    rig.launch("provision")
    rig.b.tick()
    rig.b.outage = "account"
    assert rig.launch()["state"] == "waiting_for_broker"
    assert "private" not in rig.store.data["status"]
    rig.store.write_text = lambda *args: 1 / 0
    with pytest.raises(SystemExit):
        rig.launch()


@pytest.mark.parametrize("cause", ["seed", "orphan", "working", "changed"])
def test_opening_is_refused(rig, cause):
    if cause == "seed":
        rig.launch("provision")
    if cause == "orphan":
        rig.store.data[rig.j.path(1)] = "broken"
    if cause == "working":
        rig.b.place("buy", 1)
    if cause == "changed":
        read = rig.b.account
        rig.b.account = lambda: rig.b.movement("deposit", 1, "USD") and read()
    before = rig.store.data.copy()
    with pytest.raises(SystemExit):
        rig.launch("provision")
    assert rig.store.data == before


def test_probe_reports_also_after_a_failure(rig, capsys):
    assert rig.launch("probe") == {"funds": len(json.loads(rig.store.data["limits"])["allowed_symbols"])}
    rig.b.outage = "account"
    with pytest.raises(SystemExit):
        rig.launch("probe")
    assert json.loads(capsys.readouterr().out)["funds"] and not rig.j.store.list(rig.j.root)


def test_writes_are_refused_and_the_permit_is_exact(rig):
    reader = job._Reader(rig.b)
    for call in (lambda: reader.submit(None, "tag"), lambda: reader.cancel("id")):
        with pytest.raises(RuntimeError, match="shadow"):
            call()
    rig.store.data["stop"] = json.dumps(dict(schema_version="pilot-paper-permit.v1", enabled=False, stop_revision=3))
    assert job._permit(rig.store, "stop", True) == job.runner.Stop(False, 3, 7)
    with pytest.raises(ValueError, match="stop"):
        job._permit(rig.store, "stop", False)
