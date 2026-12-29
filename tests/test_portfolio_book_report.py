"""The account report against a console double."""

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as Row

import pytest

from quant_platform_kit.portfolio_book import report

AT = datetime(2027, 1, 4, 21, 20, tzinfo=timezone.utc)
FACTS = dict(broker_reported_balances=[{"currency": "USD", "net_assets": "12.5"}], cash=[])
FLOWS = {"schema_version": "external_flow.v2", "windows": [{}]}


class Console:
    """Answers in the order given: ok, a refusal or a lost connection."""

    def __init__(self, monkeypatch, *answers):
        self.answers, self.calls = list(answers), []
        monkeypatch.setattr(report.requests, "post", self.post)
        monkeypatch.setattr(report, "secret", lambda name: "value of " + name)
        monkeypatch.setenv("PORTFOLIO_REPORT", json.dumps(dict(
            login="demo", account="example", console="https://console.example.com", token="example-token",
            target="example-target", binding=dict(kind="deployment_runtime_account", id="a" * 64), scope="live", adapter={})))

    def post(self, url, *, json, headers, timeout, allow_redirects):
        self.calls.append(json)
        assert url == "https://console.example.com/api/account-facts/sync" and allow_redirects is False
        assert headers["Authorization"] == "Bearer value of example-token"
        answer = self.answers.pop(0)
        if answer == "lost":
            raise report.requests.ConnectionError("https://private.example.com")
        if answer != "ok":
            return Row(status_code=409, json=lambda: {"ok": False, "error": answer})
        return Row(status_code=200, json=lambda: dict(json, ok=True, stored=True))


def read(movements=lambda: None):
    return lambda cfg: report.Reading(dict(FACTS, account_hash=cfg.account), AT, AT + timedelta(seconds=2), movements)


def broken():
    raise RuntimeError("private")


def test_the_reading_becomes_the_console_contract(monkeypatch, capsys):
    console = Console(monkeypatch, "ok")
    report.main("schwab", read())
    assert console.calls == [dict(
        FACTS, account_hash="example", schema_version="schwab_account_snapshot_history.v1",
        snapshot_schema_version="schwab_account_snapshot.v1", account_scope="live", target_id="example-target",
        source_binding=dict(kind="deployment_runtime_account", id="a" * 64, status="bound"),
        observed_started_at="2027-01-04T21:20:00+00:00", observed_finished_at="2027-01-04T21:20:02+00:00",
        observation_date="2027-01-04", snapshot_atomic=False)]
    assert json.loads(capsys.readouterr().out) == {"balances": "ok", "movements": "none"}


@pytest.mark.parametrize("answers,movements,result,sent", [
    (["ok"], lambda: FLOWS, {"balances": "ok", "movements": "ok"}, 1),
    (["external_flow_conflict", "ok"], lambda: FLOWS, {"balances": "ok", "movements": "external_flow_conflict"}, 2),
    (["ok"], broken, {"balances": "ok", "movements": "unavailable"}, 1),
    (["Not a code!"], lambda: None, {"balances": "refused", "movements": "none"}, 1),
])
def test_movements_never_hold_back_the_balances(monkeypatch, capsys, answers, movements, result, sent):
    console = Console(monkeypatch, *answers)
    if result["movements"] == "ok":
        report.main("schwab", read(movements))
    else:
        with pytest.raises(SystemExit, match="incomplete"):
            report.main("schwab", read(movements))
    assert json.loads(capsys.readouterr().out) == result and len(console.calls) == sent
    assert "externalFlow" not in console.calls[-1] or result["movements"] == "ok"


def test_a_failure_names_only_its_kind(monkeypatch, capsys):
    Console(monkeypatch, "lost")
    with pytest.raises(SystemExit, match="^Account report failed: ConnectionError$"):
        report.main("schwab", read())
    monkeypatch.setenv("PORTFOLIO_REPORT", "{}")
    with pytest.raises(SystemExit, match="^Account report failed: TypeError$"):
        report.main("schwab", read())
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("console", ["http://console.example.com", "https://console.example.com/x", "https://user@console.example.com"])
def test_only_an_origin_is_accepted(monkeypatch, console):
    Console(monkeypatch)
    row = json.loads(report.os.environ["PORTFOLIO_REPORT"])
    with pytest.raises(ValueError, match="settings"):
        report.settings({"PORTFOLIO_REPORT": json.dumps(dict(row, console=console))})
