"""Report one account to the console. The job reads the broker, sends balances and knows no book."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import json
import os
import re
from typing import Any

import requests

from quant_platform_kit.common.jsonio import strict_json_loads

from .job import _require, now, secret


@dataclass(frozen=True)
class Config:
    login: str
    account: str
    console: str  # Origin of the console.
    token: str  # Name of the secret that holds the console token of this platform.
    target: str
    binding: dict  # Kind and id under which the console knows the account.
    scope: str
    adapter: dict


@dataclass(frozen=True)
class Reading:
    facts: dict  # Balances, cash and holdings in the console contract of the platform.
    started: datetime
    finished: datetime
    movements: Callable[[], dict | None]  # Deposits and withdrawals. None if the account has none to report.


def settings(env):
    cfg = Config(**strict_json_loads(env["PORTFOLIO_REPORT"]))
    _require(re.fullmatch(r"https://[a-z0-9-]+(\.[a-z0-9-]+)+", cfg.console) and set(cfg.binding) == {"kind", "id"}, "settings")
    return cfg


def _send(cfg, token, body) -> str:
    """Return ok or the reason of the refusal. A lost answer raises, the next attempt sends a newer reading."""
    answer = requests.post(cfg.console + "/api/account-facts/sync", json=body, timeout=(5, 20), allow_redirects=False,
                           headers={"Authorization": "Bearer " + token, "User-Agent": "QSL-Account-Report/1.0"})
    row = answer.json()
    if (answer.status_code == 200 and row.get("ok") is row.get("stored") is True
            and all(row.get(key) == body[key] for key in ("target_id", "observation_date", "observed_finished_at"))):
        return "ok"
    reason = str(row.get("error"))
    return reason if re.fullmatch("[a-z0-9_]{3,64}", reason) else "refused"


def run(name: str, read: Callable[[Config], Reading], cfg: Config) -> dict[str, Any]:
    reading = read(cfg)
    body = dict(
        reading.facts, schema_version=name + "_account_snapshot_history.v1", snapshot_schema_version=name + "_account_snapshot.v1",
        account_scope=cfg.scope, target_id=cfg.target, source_binding=dict(cfg.binding, status="bound"),
        observed_started_at=reading.started.isoformat(), observed_finished_at=reading.finished.isoformat(),
        observation_date=reading.started.date().isoformat(), snapshot_atomic=False)
    token = secret(cfg.token)
    try:
        flows = reading.movements()
    except Exception:
        # The balances still go out. The run fails afterwards so that the next attempt asks again.
        return dict(balances=_send(cfg, token, body), movements="unavailable")
    if flows is None:
        return dict(balances=_send(cfg, token, body), movements="none")
    sent = _send(cfg, token, dict(body, externalFlow=flows))
    if sent == "ok":
        return dict(balances="ok", movements="ok")
    return dict(balances=_send(cfg, token, body), movements=sent)


def main(name: str, read: Callable[[Config], Reading]):
    try:
        result = run(name, read, settings(os.environ))
    except Exception as error:
        raise SystemExit("Account report failed: " + type(error).__name__) from None
    print(json.dumps(result, sort_keys=True))
    if result["balances"] != "ok" or result["movements"] not in ("ok", "none"):
        raise SystemExit("Account report incomplete")
