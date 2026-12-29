# Portfolio job

`quant_platform_kit.portfolio_book.job` is the start program of the portfolio book for every broker platform. `quant_platform_kit.portfolio_book.deploy` installs it as a Cloud Run job. Each scheduled start reads one account, reconciles the book and records at most one order intent. The job runs in the lane `shadow` and refuses every broker write. Outside the session it reports `session_closed` without contacting the broker. The engine itself is described in [Portfolio book](portfolio-book.md).

## What a platform supplies

- `scripts/start_portfolio.py`, which passes a `Platform` to `job.main`: the broker name of the approval, the parsed adapter settings, a session with read methods only, closing prices and the probe.
- A manual workflow on `main` that signs in and runs `python -m quant_platform_kit.portfolio_book.deploy`.

## Protected settings

All names below are invented. Use a separate root and status object for each account. `PORTFOLIO_SETTINGS`:

```json
{
  "login": "demo", "account_key": "example-account", "lane": "shadow",
  "root": "gs://<bucket>/example/book",
  "cap": "gs://<bucket>/example/approved/cap.json",
  "limits": "gs://<bucket>/example/approved/limits.json",
  "stop": "gs://<bucket>/example/permit.json",
  "halt": "gs://<bucket>/example/halt.json",
  "status": "gs://<bucket>/example/status.json",
  "history_secret": "example-history-key",
  "adapter": {}
}
```

`PORTFOLIO_LOGIN` and `PORTFOLIO_ACCOUNT` repeat the login and the account alias from a second protected place. Never use a broker account number as the alias. The approval consists of the signed two-step documents `pilot-live-cap.v1` and `pilot-execution-limits.v1` for this broker and alias. `PORTFOLIO_DEPLOY`:

```json
{"job": "example-book", "scheduler": "example-timer", "cron": "10,40 10-15 * * 1-5", "zone": "America/New_York",
 "runtime": "reader@example.invalid", "invoker": "timer@example.invalid"}
```

A call may take up to four minutes. Keep two starts further apart than that.

## Operation

- `probe` installs the job with the schedule off and tests the real connection. The report in the job log has only yes or no, counts, durations and masked names of cash movements. `shadow` also opens the journal if there is none and starts the schedule. `keep` updates the code and leaves the schedule as it was. After any failure the schedule stays paused.
- The status object holds `at`, `state`, `reason`, `broker_reconciliation` and `intended`. The log has state and reason only. To stop, pause the schedule. The permit and the central halt govern broker writes, so this lane does not need them.
- For a new journal stop the schedule, keep the old objects, choose a new root and deploy `shadow` while no order is working. A renewed approval keeps the journal.

## Access

- Runtime identity: the login secrets and the price history key, the two approval objects, list, read and create below `<root>/shadow/<account_key>/journal/` without overwrite or delete, and replacement of the status object.
- Deployer: push and describe images, manage the job, its invoker right and its executions, manage the schedule, act as both identities, read journal step zero.
- Invoker: run this one job.

## Account report

`quant_platform_kit.portfolio_book.report` sends the balances, holdings, deposits and withdrawals of one account to the console once a day. It is a job of its own: it has no book, no approval and no journal, and its image can change while a portfolio job runs. The platform supplies `scripts/report_account.py`, which passes a function to `report.main` that returns a `Reading` in the console contract of that platform.

`MODE=report` of the deployer installs one job per entry of `PORTFOLIO_REPORTS`, runs it and then creates or updates its schedule. An account that fails keeps its previous schedule and does not stop the others.

```json
[{"job": "example-report", "scheduler": "example-report", "cron": "20 16 * * 1-5", "zone": "America/New_York",
  "runtime": "reader@example.invalid", "invoker": "timer@example.invalid",
  "settings": {"login": "demo", "account": "example", "console": "https://console.example.com",
               "token": "example-console-token", "target": "example-target",
               "binding": {"kind": "deployment_runtime_account", "id": "<64 hex digits>"}, "scope": "live", "adapter": {}}}]
```

- `token` names the secret with the console token of the platform. `target`, `binding` and `scope` repeat the entry of the console for this account. The console refuses any other combination.
- The job log has only `ok` or a reason code for `balances` and `movements`. If the movements are refused or cannot be read, the balances still go out and the job fails visibly. Cloud Run repeats a failed run twice.
- The console marks balances older than 36 hours as stale.
