"""Deploy the SHADOW job of a platform. Run with python -m. Never echo cloud responses."""

import json
import os
import re
import subprocess
import sys

from quant_platform_kit.cloud.gcp_provider import GcpObjectStore

from .job import Config, _require

START = "--args=-m,scripts.start_portfolio,"


def command(*args, data=None):
    return subprocess.run(args, input=data, capture_output=True, check=True).stdout


def _image(env, sha):
    host = env["GCP_ARTIFACT_REGISTRY_HOSTNAME"]
    repo = f'{host}/{env["GCP_PROJECT_ID"]}/{env["PORTFOLIO_IMAGE"]}'
    tag = f'{repo}:{sha}-{env["GITHUB_RUN_ID"]}'
    command("gcloud", "auth", "configure-docker", host, "--quiet")
    command("docker", "build", "--pull", "-t", tag, "-", data=command("git", "archive", sha))
    command("docker", "push", tag)
    digest = command("gcloud", "artifacts", "docker", "images", "describe", tag,
                     "--format=value(image_summary.digest)").decode().strip()
    _require(re.fullmatch("sha256:[0-9a-f]{64}", digest), "digest")
    return repo + "@" + digest


def _install(env, item, digest):
    job, region = item["job"], "--region=" + env["CLOUD_RUN_REGION"]
    # The project number matches the names of the secret versions.
    values = dict(GCP_PROJECT_ID=env["GCP_PROJECT_NUMBER"],
                  **{key: env[key] for key in ("PORTFOLIO_SETTINGS", "PORTFOLIO_LOGIN", "PORTFOLIO_ACCOUNT")})
    command("gcloud", "run", "jobs", "deploy", job, region, "--quiet", "--image", digest,
            "--service-account", item["runtime"], "--tasks=1", "--parallelism=1", "--max-retries=0",
            "--task-timeout=4m", "--command=python", START + "run",
            "--set-env-vars=^|^" + "|".join(f"{k}={v}" for k, v in values.items()))
    command("gcloud", "run", "jobs", "add-iam-policy-binding", job, region, "--quiet",
            "--member=serviceAccount:" + item["invoker"], "--role=roles/run.invoker")


def _schedule(env, item, action):
    args = ["gcloud", "scheduler", "jobs", action]
    if action in ("create", "update"):
        job = f'projects/{env["GCP_PROJECT_ID"]}/locations/{env["CLOUD_RUN_REGION"]}/jobs/{item["job"]}'
        args += ["http", item["scheduler"], "--schedule", item["cron"], "--time-zone", item["zone"],
                 "--uri", f"https://run.googleapis.com/v2/{job}:run", "--http-method=POST",
                 "--oauth-service-account-email", item["invoker"], "--max-retry-attempts=0",
                 "--max-retry-duration=0s", "--message-body={}"]
    else:
        args += [item["scheduler"]]
    command(*args, "--location", env["CLOUD_SCHEDULER_LOCATION"], "--quiet")


def _stopped(env, item):
    """Pause the schedule. Return whether it exists and whether it was active."""
    rows = json.loads(command("gcloud", "scheduler", "jobs", "list", "--format=json",
                              "--location", env["CLOUD_SCHEDULER_LOCATION"]))
    state = {r["name"].split("/")[-1]: r["state"] for r in rows}.get(item["scheduler"])
    if state == "ENABLED":
        _schedule(env, item, "pause")
    else:
        _require(state in (None, "PAUSED"), "scheduler")
    executions = json.loads(command("gcloud", "run", "jobs", "executions", "list", "--job", item["job"],
                                    "--region", env["CLOUD_RUN_REGION"], "--format=json"))
    _require(all(row["status"].get("completionTime") for row in executions), "running")
    return state is not None, state == "ENABLED"


def deploy(env):
    item = json.loads(env["PORTFOLIO_DEPLOY"])
    try:
        sha, mode = env["SOURCE_COMMIT"], env["MODE"]
        _require(mode in ("keep", "shadow", "probe") and re.fullmatch("[0-9a-f]{40}", sha), "input")
        _require(command("git", "cat-file", "-t", sha).strip() == b"commit", "commit")
        command("git", "merge-base", "--is-ancestor", sha, "HEAD")
        cfg = Config(**json.loads(env["PORTFOLIO_SETTINGS"]))
        digest = _image(env, sha)
        exists, active = _stopped(env, item)
        _install(env, item, digest)

        def execute(role):
            command("gcloud", "run", "jobs", "execute", item["job"], "--region", env["CLOUD_RUN_REGION"], "--wait",
                    START + role)

        execute("probe")
        if mode == "probe" or mode == "keep" and not active:
            return
        journal = cfg.journal(GcpObjectStore(env["GCP_PROJECT_ID"]))
        if not journal.store.exists(journal.path(0)):
            execute("provision")
            _require(journal.store.exists(journal.path(0)), "seed")
        _schedule(env, item, "update" if exists else "create")
        if exists:
            _schedule(env, item, "resume")
    except Exception:
        # Covers build failures and lost acknowledgements of create and resume.
        _schedule(env, item, "pause")
        raise


if __name__ == "__main__":
    try:
        deploy(os.environ)
    except Exception:
        sys.exit("Portfolio deployment failed")
