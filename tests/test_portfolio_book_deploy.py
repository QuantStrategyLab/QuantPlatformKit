"""The deployment dispatcher with local command and storage doubles."""

import json

import pytest

from quant_platform_kit.portfolio_book import deploy


BUILD = ["cat-file", "merge-base", "auth", "archive", "build", "push", "artifacts"]
INSTALL = ["executions", "deploy", "add-iam-policy-binding", "probe"]
SEED = ["exists", "provision", "exists"]
STEPS = BUILD + ["list", "pause"] + INSTALL + SEED + ["update", "resume"]


class Cloud:
    def __init__(self):
        self.calls, self.executions = [], []
        self.state, self.seed, self.fail = "ENABLED", False, None
        settings = dict(login="paper", account_key="sample", root="gs://example-bucket/book", lane="shadow",
                        cap="cap", limits="limits", stop="stop", halt="halt", status="status",
                        history_secret="example", adapter={})
        self.item = dict(runtime="example-runtime", invoker="example-invoker", job="sample", scheduler="timer",
                         cron="10,40 10-15 * * 1-5", zone="America/New_York")
        self.env = dict(GCP_PROJECT_ID="example", GCP_PROJECT_NUMBER="123", CLOUD_RUN_REGION="region",
                        CLOUD_SCHEDULER_LOCATION="region", PORTFOLIO_ACCOUNT="sample",
                        PORTFOLIO_IMAGE="example/book", GCP_ARTIFACT_REGISTRY_HOSTNAME="example.invalid",
                        GITHUB_RUN_ID="7", SOURCE_COMMIT="a" * 40,
                        PORTFOLIO_LOGIN="paper", PORTFOLIO_SETTINGS=json.dumps(settings),
                        PORTFOLIO_DEPLOY=json.dumps(self.item))

    def run(self, mode="shadow"):
        deploy.deploy(dict(self.env, MODE=mode))

    def record(self, step):
        self.calls.append(step)
        if len(self.calls) == self.fail:
            raise RuntimeError("lost response")

    def exists(self, path):
        assert path == "gs://example-bucket/book/shadow/sample/journal/000000000000.json"
        self.record("exists")
        return self.seed

    def command(self, *args, data=None):
        step = args[1]
        if step in ("run", "scheduler"):
            step = args[3]
        if step == "execute":
            assert "--wait" in args and args[-1].startswith("--args=-m,scripts.start_portfolio,")
            step = args[-1].split(",")[-1]
        getattr(self, "on_" + step.replace("-", "_"), lambda args: None)(args)
        self.record(step)
        answers = {"cat-file": lambda: b"commit", "artifacts": lambda: ("sha256:" + "e" * 64).encode(),
                   "list": lambda: json.dumps([dict(name="jobs/timer", state=self.state)] if self.state else []),
                   "executions": lambda: json.dumps(self.executions)}
        return answers.get(step, lambda: b"")()

    def on_deploy(self, args):
        self.installed = args

    def on_pause(self, args):
        assert args[4] == "timer"
        if self.fail == len(self.calls) + 1:
            self.record("pause")  # Simulate a failure before the pause takes effect.
        self.state = "PAUSED"

    def on_update(self, args):
        assert self.seed and self.item["cron"] in args and "America/New_York" in args
        assert "--max-retry-attempts=0" in args and "example-invoker" in args
        assert "https://run.googleapis.com/v2/projects/example/locations/region/jobs/sample:run" in args

    def on_create(self, args):
        self.on_update(args)
        assert self.state is None
        self.state = "ENABLED"

    def on_resume(self, args):
        assert self.state == "PAUSED"
        self.state = "ENABLED"

    def on_provision(self, args):
        assert not self.seed
        self.seed = True


@pytest.fixture
def cloud(monkeypatch):
    cloud = Cloud()
    monkeypatch.setattr(deploy, "command", cloud.command)
    monkeypatch.setattr(deploy, "GcpObjectStore", lambda project: cloud)
    return cloud


def test_update_create_and_keep(cloud):
    cloud.run()
    assert cloud.calls == STEPS and cloud.state == "ENABLED"
    args = cloud.installed
    assert {"--tasks=1", "--parallelism=1", "--max-retries=0", "--task-timeout=4m", "example-runtime",
            "--args=-m,scripts.start_portfolio,run"} <= set(args)
    assert args[args.index("--image") + 1].endswith("@sha256:" + "e" * 64)
    assert "PORTFOLIO_SETTINGS=" in args[-1] and "GCP_PROJECT_ID=123" in args[-1]
    cloud.calls.clear()
    cloud.run("keep")
    assert cloud.calls == BUILD + ["list", "pause"] + INSTALL + ["exists", "update", "resume"]
    cloud.calls.clear()
    cloud.state, cloud.seed = None, False
    cloud.run()
    assert cloud.calls == BUILD + ["list"] + INSTALL + SEED + ["create"]
    assert cloud.state == "ENABLED"


@pytest.mark.parametrize("state,mode", [("ENABLED", "probe"), ("PAUSED", "keep"), (None, "probe")])
def test_probe_only(cloud, state, mode):
    cloud.state = state
    cloud.run(mode)
    assert cloud.calls == BUILD + ["list"] + (["pause"] if state == "ENABLED" else []) + INSTALL
    assert cloud.state in ("PAUSED", None) and not cloud.seed


@pytest.mark.parametrize("index", range(len(STEPS)), ids=STEPS)
def test_failure_at_each_step_leaves_paused(cloud, index):
    cloud.fail = index + 1
    with pytest.raises(RuntimeError):
        cloud.run()
    assert cloud.calls[:index + 1] == STEPS[:index + 1]
    assert cloud.state == "PAUSED"


def test_lost_create_acknowledgement(cloud):
    cloud.state = None
    cloud.fail = len(BUILD + ["list"] + INSTALL + SEED + ["create"])
    with pytest.raises(RuntimeError):
        cloud.run()
    assert cloud.calls[-2:] == ["create", "pause"] and cloud.state == "PAUSED"


def test_incomplete_probe_never_provisions(cloud):
    cloud.fail = STEPS.index("probe") + 1
    with pytest.raises(RuntimeError):
        cloud.run()
    assert not cloud.seed and cloud.state == "PAUSED"


def test_running_execution_even_without_schedule(cloud):
    cloud.state = None
    cloud.executions = [{"status": {"completionTime": "then"}}, {"status": {}}]
    with pytest.raises(ValueError, match="running"):
        cloud.run()
    assert "deploy" not in cloud.calls


def test_bad_commit_or_mode(cloud):
    with pytest.raises(ValueError, match="input"):
        cloud.run("paper")
    cloud.env["SOURCE_COMMIT"] = "main"
    with pytest.raises(ValueError, match="input"):
        cloud.run()
    assert cloud.calls == ["pause", "pause"]


def test_reports_run_once_and_then_follow_the_schedule(cloud, monkeypatch, capsys):
    calls, failing = [], set()

    def command(*args, data=None):
        step = args[3] if args[1] in ("run", "scheduler") else args[1]
        name = args[args.index("execute") + 1] if step == "execute" else args[4] if step == "deploy" else None
        calls.append((step, name, args))
        if name in failing and step == "execute":
            raise RuntimeError("refused")
        return cloud.command(*args, data=data) if step in ("cat-file", "artifacts", "list") else b""

    items = [dict(cloud.item, job=name, scheduler=timer, cron="20 16 * * 1-5", settings={"account": name})
             for name, timer in (("first", "timer"), ("second", "other"))]
    cloud.env.update(MODE="report", PORTFOLIO_REPORTS=json.dumps(items))
    monkeypatch.setattr(deploy, "command", command)
    deploy.deploy_reports(cloud.env)
    assert [c[0] for c in calls][-10:] == ["deploy", "add-iam-policy-binding", "execute", "list", "update",
                                          "deploy", "add-iam-policy-binding", "execute", "list", "create"]
    installed = next(c[2] for c in calls if c[:2] == ("deploy", "first"))
    assert {"--args=-m,scripts.report_account", "--max-retries=2", "example-runtime"} <= set(installed)
    assert installed[-1].endswith('PORTFOLIO_REPORT={"account": "first"}') and "PORTFOLIO_SETTINGS" not in installed[-1]
    calls.clear()
    failing.add("first")
    with pytest.raises(ValueError, match="report"):
        deploy.deploy_reports(cloud.env)
    assert [c[0] for c in calls][-1] == "create" and "update" not in [c[0] for c in calls]
    assert capsys.readouterr().out.splitlines() == ["2 of 2 accounts reported", "1 of 2 accounts reported"]
