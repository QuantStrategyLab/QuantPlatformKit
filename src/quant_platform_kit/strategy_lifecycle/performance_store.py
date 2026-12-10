"""Unified persistence layer for strategy lifecycle data.

Follows the same local+cloud pattern as alert_marker.py.
Data is organized under partitioned GCS paths:

    gs://{bucket}/daily/{domain}/{strategy}/{date}.json
    gs://{bucket}/backtest/{domain}/{strategy}/backtest_v{n}_{stamp}.json
    gs://{bucket}/backtest/{domain}/{strategy}/runs/{run_digest}/backtest_v{n}.json
    gs://{bucket}/research_trial/{identity_digest}/started.json
    gs://{bucket}/research_trial/{identity_digest}/terminal.json
    gs://{bucket}/research_trial/{identity_digest}/ledger.json
    gs://{bucket}/drift/{domain}/{strategy}/drift_{date}.json
    gs://{bucket}/optimization/{domain}/{strategy}/proposal_v{n}_{stamp}.json
    gs://{bucket}/dashboard/aggregated_health.json
    gs://{bucket}/audit/updates/{strategy}/{entry_id}.json

Research objects use one digest of the original domain, profile, and trial id.
When cloud_bucket is set, that bucket is the only research authority.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from quant_platform_kit.cloud import get_object_store
from quant_platform_kit.common.jsonio import utc_now_iso
from quant_platform_kit.strategy_lifecycle.contracts import (
    BacktestResult,
    BacktestValidationIdentity as BacktestValidationIdentity,
    DriftResult,
    OptimizationProposal,
    ResearchDailyLedger,
    ResearchLedgerEvent as ResearchLedgerEvent,
    ResearchLedgerDay as ResearchLedgerDay,
    ResearchPositionMark as ResearchPositionMark,
    ResearchTrialRecord,
    ResearchTrialStatus,
    StrategyHealthScore,
    StrategyPerformanceSnapshot,
    UpdateLogEntry,
)
from quant_platform_kit.strategy_lifecycle._performance_store_helpers import (
    SCHEMA_VERSION,
    _DAY_FIELDS as _DAY_FIELDS,
    _DAY_OPTIONAL_FIELDS as _DAY_OPTIONAL_FIELDS,
    _LEDGER_COLLATERAL_FIELDS as _LEDGER_COLLATERAL_FIELDS,
    _LEDGER_FIELDS as _LEDGER_FIELDS,
    _OPTION_POSITION_FIELDS as _OPTION_POSITION_FIELDS,
    _POSITION_FIELDS as _POSITION_FIELDS,
    _TRIAL_FIELDS as _TRIAL_FIELDS,
    _TRIAL_IDENTITY_FIELDS as _TRIAL_IDENTITY_FIELDS,
    _audit_from_dict as _audit_from_dict,
    _backtest_from_dict as _backtest_from_dict,
    _backtest_sort_key as _backtest_sort_key,
    _cost_inputs_from_payload as _cost_inputs_from_payload,
    _drift_from_dict as _drift_from_dict,
    _finite_nonnegative_number as _finite_nonnegative_number,
    _is_baseline_backtest as _is_baseline_backtest,
    _observation_date as _observation_date,
    _optional_int as _optional_int,
    _optional_stored_date as _optional_stored_date,
    _positive_int as _positive_int,
    _proposal_from_dict as _proposal_from_dict,
    _required_stored_date as _required_stored_date,
    _research_date as _research_date,
    _research_days as _research_days,
    _research_json_mapping_equal as _research_json_mapping_equal,
    _research_ledger_from_dict as _research_ledger_from_dict,
    _research_object as _research_object,
    _research_payload as _research_payload,
    _research_positions as _research_positions,
    _research_result_matches as _research_result_matches,
    _research_same_text as _research_same_text,
    _research_trial_continues as _research_trial_continues,
    _research_trial_from_dict as _research_trial_from_dict,
    _snapshot_from_dict as _snapshot_from_dict,
    _stored_text as _stored_text,
    _validation_identity_from_payload as _validation_identity_from_payload,
)

DEFAULT_BUCKET_ENV = "LIFECYCLE_PERFORMANCE_BUCKET"
DEFAULT_LOCAL_ROOT = Path(tempfile.gettempdir()) / "quant_platform_lifecycle"


_now_iso = utc_now_iso


class LiveRunHistoryReadError(RuntimeError):
    """The complete live history could not be read; no partial result is safe."""


def _clean_key(value: str) -> str:
    parts = []
    for raw_part in str(value or "").replace("\\", "/").split("/"):
        cleaned = "".join(
            char if char.isalnum() or char in {"-", "_", "."} else "-"
            for char in raw_part.strip()
        ).strip("-._")
        if cleaned:
            parts.append(cleaned[:100])
    return "/".join(parts) or "unknown"


@dataclass(frozen=True)
class PerformanceStore:
    """Read/write strategy lifecycle data to local filesystem and/or cloud storage."""

    cloud_bucket: str = ""
    cloud_prefix: str = ""
    local_root: Path | None = None
    project_id: str | None = None
    client_factory: Any = None

    # ── factory ──────────────────────────────────────────────────

    @classmethod
    def from_env(cls, *, bucket_env: str = DEFAULT_BUCKET_ENV) -> "PerformanceStore":
        import os

        raw_bucket = (os.environ.get(bucket_env) or "").strip()
        cloud_bucket = ""
        cloud_prefix = ""
        if raw_bucket:
            if raw_bucket.startswith("gs://"):
                remainder = raw_bucket[5:]
                cloud_bucket, _, cloud_prefix = remainder.partition("/")
            else:
                cloud_bucket = raw_bucket

        local_root = None
        local_env = os.environ.get("LIFECYCLE_LOCAL_ROOT")
        if local_env:
            local_root = Path(local_env)
        else:
            local_root = DEFAULT_LOCAL_ROOT

        return cls(
            cloud_bucket=cloud_bucket,
            cloud_prefix=cloud_prefix.strip("/"),
            local_root=local_root,
            project_id=os.environ.get("GOOGLE_CLOUD_PROJECT"),
        )

    # ── cloud helpers ────────────────────────────────────────────

    def _object_store(self):
        return get_object_store(project_id=self.project_id)

    def _cloud_path(self, key: str) -> str:
        prefix = self.cloud_prefix
        clean = _clean_key(key)
        return f"{prefix}/{clean}" if prefix else clean

    def _cloud_uri(self, key: str) -> str:
        return f"gs://{self.cloud_bucket}/{self._cloud_path(key)}"

    def _cloud_key(self, uri: str) -> str:
        bucket_prefix = f"gs://{self.cloud_bucket}/"
        path = uri[len(bucket_prefix) :] if uri.startswith(bucket_prefix) else uri
        prefix = self.cloud_prefix.strip("/")
        return path[len(prefix) + 1 :] if prefix and path.startswith(f"{prefix}/") else path

    def _read_cloud_json(self, key: str, *, strict: bool = False) -> dict[str, Any] | None:
        if not self.cloud_bucket:
            return None
        try:
            store = self._object_store()
            raw = store.read_bytes(self._cloud_uri(key))
        except Exception:
            if strict:
                raise LiveRunHistoryReadError("live_run_history_read_failed") from None
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, Mapping) else None
        except Exception:
            return None

    def _write_cloud_json(self, key: str, payload: Mapping[str, Any]) -> None:
        if not self.cloud_bucket:
            return
        store = self._object_store()
        store.write_bytes(
            self._cloud_uri(key),
            json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
        )

    def _list_cloud_keys(self, prefix: str, *, strict: bool = False) -> list[str]:
        if not self.cloud_bucket:
            return []
        try:
            store = self._object_store()
            return [self._cloud_key(uri) for uri in store.list(self._cloud_uri(prefix))]
        except Exception:
            if strict:
                raise LiveRunHistoryReadError("live_run_history_read_failed") from None
            return []

    # ── local helpers ────────────────────────────────────────────

    def _local_path(self, key: str) -> Path:
        root = self.local_root or DEFAULT_LOCAL_ROOT
        return root / _clean_key(key)

    def _read_local_json(self, key: str) -> dict[str, Any] | None:
        path = self._local_path(key)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, Mapping) else None
        except Exception:
            return None

    def _write_local_json(self, key: str, payload: Mapping[str, Any]) -> None:
        path = self._local_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # ── generic read/write ───────────────────────────────────────

    def _read(self, key: str) -> dict[str, Any] | None:
        return self._read_local_json(key) or self._read_cloud_json(key)

    def _write(self, key: str, payload: Mapping[str, Any]) -> None:
        self._write_local_json(key, payload)
        self._write_cloud_json(key, payload)

    def _list_local_json_keys(self, prefix: str) -> list[str]:
        base_root = (self.local_root or DEFAULT_LOCAL_ROOT).resolve()
        local_dir = self._local_path(prefix)
        keys: list[str] = []
        if local_dir.exists():
            paths = sorted(local_dir.rglob("*.json"))
        else:
            parent = local_dir.parent
            if not parent.exists():
                return []
            stem = local_dir.name
            paths = sorted(path for path in parent.glob(f"{stem}*.json") if path.is_file())
        for path in paths:
            try:
                keys.append(path.resolve().relative_to(base_root).as_posix())
            except ValueError:
                continue
        return keys

    # ── snapshots ────────────────────────────────────────────────

    def _snapshot_key(self, snapshot: StrategyPerformanceSnapshot) -> str:
        if snapshot.as_of is None:
            raise ValueError("observation_date_unavailable")
        return f"daily/{_clean_key(snapshot.domain)}/{_clean_key(snapshot.strategy_profile)}/{snapshot.as_of.isoformat()}.json"

    def save_snapshot(self, snapshot: StrategyPerformanceSnapshot) -> None:
        payload = snapshot.to_dict()
        payload.setdefault("schema_version", SCHEMA_VERSION)
        self._write(self._snapshot_key(snapshot), payload)

    def load_snapshot(self, domain: str, strategy_profile: str, as_of: date) -> StrategyPerformanceSnapshot | None:
        key = f"daily/{_clean_key(domain)}/{_clean_key(strategy_profile)}/{as_of.isoformat()}.json"
        data = self._read(key)
        if not data:
            return None
        return _snapshot_from_dict(data)

    def load_latest_snapshot(self, domain: str, strategy_profile: str) -> StrategyPerformanceSnapshot | None:
        prefix = f"daily/{_clean_key(domain)}/{_clean_key(strategy_profile)}/"
        keys = self._list_cloud_keys(prefix)
        if not keys:
            # fall back to local
            keys = self._list_local_json_keys(prefix)
        if not keys:
            return None
        latest_key = sorted(keys)[-1]
        data = self._read(latest_key)
        return _snapshot_from_dict(data) if data else None

    def load_snapshots_batch(
        self, domain: str, strategy_profiles: Sequence[str], as_of: date | None = None
    ) -> Mapping[str, StrategyPerformanceSnapshot]:
        result: dict[str, StrategyPerformanceSnapshot] = {}
        for profile in strategy_profiles:
            if as_of:
                snapshot = self.load_snapshot(domain, profile, as_of)
            else:
                snapshot = self.load_latest_snapshot(domain, profile)
            if snapshot:
                result[profile] = snapshot
        return result

    # ── drift ────────────────────────────────────────────────────

    def _drift_key(self, domain: str, strategy_profile: str, as_of: date) -> str:
        return f"drift/{_clean_key(domain)}/{_clean_key(strategy_profile)}/drift_{as_of.isoformat()}.json"

    def save_drift_result(self, result: DriftResult) -> None:
        if result.as_of is None:
            raise ValueError("observation_date_unavailable")
        self._write(
            self._drift_key(result.domain, result.strategy_profile, result.as_of),
            {**result.to_dict(), "schema_version": SCHEMA_VERSION},
        )

    def load_latest_drift(self, domain: str, strategy_profile: str) -> DriftResult | None:
        prefix = f"drift/{_clean_key(domain)}/{_clean_key(strategy_profile)}/"
        keys = self._list_cloud_keys(prefix)
        if not keys:
            keys = self._list_local_json_keys(prefix)
        if not keys:
            return None
        data = self._read(sorted(keys)[-1])
        return _drift_from_dict(data) if data else None

    # ── backtest ─────────────────────────────────────────────────

    def _backtest_key(self, result: BacktestResult) -> str:
        raw_run_id = result.run_id if isinstance(result.run_id, str) else ""
        directory = f"backtest/{_clean_key(result.domain)}/{_clean_key(result.strategy_profile)}"
        if raw_run_id.strip():
            digest = hashlib.sha256(raw_run_id.encode("utf-8")).hexdigest()
            return f"{directory}/runs/{digest}/backtest_v{result.param_version}.json"
        stamp = _clean_key(result.computed_at or result.run_id or result.param_set_id or _now_iso()).replace("/", "_")
        return f"{directory}/backtest_v{result.param_version}_{stamp}.json"

    def save_backtest_result(self, result: BacktestResult) -> None:
        self._write(
            self._backtest_key(result),
            {**result.to_dict(), "schema_version": SCHEMA_VERSION},
        )

    def load_backtest_by_run_id(
        self,
        domain: str,
        strategy_profile: str,
        run_id: str,
        *,
        param_version: int | None = None,
    ) -> BacktestResult | None:
        raw_run_id = run_id if isinstance(run_id, str) else ""
        if not raw_run_id.strip():
            return None
        prefix = f"backtest/{_clean_key(domain)}/{_clean_key(strategy_profile)}/"
        keys = list(dict.fromkeys([*self._list_cloud_keys(prefix), *self._list_local_json_keys(prefix)]))
        matches = self._exact_backtest_matches(
            keys,
            domain=domain,
            strategy_profile=strategy_profile,
            run_id=raw_run_id,
            param_version=param_version,
        )
        if not matches:
            return None
        matches.sort(key=lambda item: item[0])
        return matches[-1][1]

    def _exact_backtest_matches(
        self,
        keys: list[str],
        *,
        domain: str,
        strategy_profile: str,
        run_id: str,
        param_version: int | None,
    ) -> list[tuple[tuple[str, int, str], BacktestResult]]:
        matches: list[tuple[tuple[str, int, str], BacktestResult]] = []
        for key in keys:
            item = self._exact_backtest_match(
                key,
                domain=domain,
                strategy_profile=strategy_profile,
                run_id=run_id,
                param_version=param_version,
            )
            if item is not None:
                matches.append(item)
        return matches

    def _exact_backtest_match(
        self,
        key: str,
        *,
        domain: str,
        strategy_profile: str,
        run_id: str,
        param_version: int | None,
    ) -> tuple[tuple[str, int, str], BacktestResult] | None:
        data = self._read(key)
        if not isinstance(data, Mapping) or data.get("run_id") != run_id:
            return None
        result = _backtest_from_dict(data)
        if (
            result is None
            or result.run_id != run_id
            or result.domain != domain
            or result.strategy_profile != strategy_profile
        ):
            return None
        if param_version is not None and int(result.param_version) != int(param_version):
            return None
        return (_backtest_sort_key(result, key), result)

    def load_latest_backtest(self, domain: str, strategy_profile: str) -> BacktestResult | None:
        prefix = f"backtest/{_clean_key(domain)}/{_clean_key(strategy_profile)}/"
        keys = list(dict.fromkeys([*self._list_cloud_keys(prefix), *self._list_local_json_keys(prefix)]))
        if not keys:
            return None
        candidates: list[tuple[tuple[str, int, str], BacktestResult]] = []
        for key in keys:
            data = self._read(key)
            result = _backtest_from_dict(data) if data else None
            if result is None:
                continue
            candidates.append((_backtest_sort_key(result, key), result))
        if not candidates:
            return None
        baseline_candidates = [item for item in candidates if _is_baseline_backtest(item[1])]
        selected = baseline_candidates or candidates
        selected.sort(key=lambda item: item[0])
        return selected[-1][1]

    # ── research trials ──────────────────────────────────────────
    # One backend: cloud when cloud_bucket is set, otherwise local exclusive
    # create. A cloud or local readback is not proof of the other backend.

    def _research_key(self, domain: str, strategy_profile: str, trial_id: str, name: str) -> str:
        material = f"{domain}\0{strategy_profile}\0{trial_id}".encode()
        digest = hashlib.sha256(material).hexdigest()
        return f"research_trial/{digest}/{name}.json"

    def save_research_ledger(self, ledger: ResearchDailyLedger) -> None:
        """Create the one ledger for this trial. An existing identical object is kept."""

        if type(ledger) is not ResearchDailyLedger:
            raise ValueError("research_ledger_malformed")
        self._create_same(
            self._research_key(ledger.domain, ledger.strategy_profile, ledger.trial_id, "ledger"),
            _research_payload(ledger),
        )

    def load_research_ledger(
        self,
        domain: str,
        strategy_profile: str,
        trial_id: str,
        run_id: str,
        param_version: int,
    ) -> ResearchDailyLedger | None:
        if type(param_version) is not int or param_version <= 0:
            return None
        ledger = _research_ledger_from_dict(
            self._read_research_json(self._research_key(domain, strategy_profile, trial_id, "ledger"))
        )
        if (
            ledger is None
            or ledger.domain != domain
            or ledger.strategy_profile != strategy_profile
            or ledger.trial_id != trial_id
            or ledger.run_id != run_id
            or ledger.param_version != param_version
        ):
            return None
        return ledger

    def save_research_trial(self, trial: ResearchTrialRecord) -> None:
        """Create started or one terminal. Succeeded is stored only after result and ledger."""

        if type(trial) is not ResearchTrialRecord:
            raise ValueError("research_trial_malformed")
        name = "started" if trial.status is ResearchTrialStatus.STARTED else "terminal"
        other = "terminal" if name == "started" else "started"
        self._require_research_pair(trial, other)
        if trial.status is ResearchTrialStatus.SUCCEEDED:
            problem = self._research_success_problem(trial)
            if problem is not None:
                raise ValueError(problem)
        self._create_same(
            self._research_key(trial.domain, trial.strategy_profile, trial.trial_id, name),
            _research_payload(trial),
        )

    def load_research_trial(
        self,
        domain: str,
        strategy_profile: str,
        trial_id: str,
        *,
        run_id: str | None = None,
        param_version: int | None = None,
    ) -> ResearchTrialRecord | None:
        started_text = self._research_text(self._research_key(domain, strategy_profile, trial_id, "started"))
        terminal_text = self._research_text(self._research_key(domain, strategy_profile, trial_id, "terminal"))
        started = _research_trial_from_dict(_research_object(started_text)) if started_text is not None else None
        terminal = _research_trial_from_dict(_research_object(terminal_text)) if terminal_text is not None else None
        if terminal_text is not None:
            if (
                terminal is None
                or terminal.domain != domain
                or terminal.strategy_profile != strategy_profile
                or terminal.trial_id != trial_id
                or (
                    started_text is not None
                    and (started is None or not _research_trial_continues(started, terminal))
                )
            ):
                return None
            record = terminal
        else:
            record = started
        if record is None or record.domain != domain or record.strategy_profile != strategy_profile or record.trial_id != trial_id:
            return None
        if record.status is ResearchTrialStatus.SUCCEEDED and self._research_success_problem(record) is not None:
            return None
        if run_id is not None and record.run_id != run_id:
            return None
        if param_version is not None and (type(param_version) is not int or record.param_version != param_version):
            return None
        return record

    def _research_success_problem(self, trial: ResearchTrialRecord) -> str | None:
        if not isinstance(trial.run_id, str) or type(trial.param_version) is not int:
            return "research_trial_result_missing"
        result = self._read_saved_backtest(trial.domain, trial.strategy_profile, trial.run_id, trial.param_version)
        if result is None:
            return "research_trial_result_missing"
        ledger = self.load_research_ledger(
            trial.domain, trial.strategy_profile, trial.trial_id, trial.run_id, trial.param_version
        )
        if ledger is None:
            if self._research_text(self._research_key(trial.domain, trial.strategy_profile, trial.trial_id, "ledger")) is None:
                return "research_trial_ledger_missing"
            return "research_trial_result_mismatch"
        if not _research_result_matches(result, trial, ledger):
            return "research_trial_result_mismatch"
        return None

    def _require_research_pair(self, trial: ResearchTrialRecord, other_name: str) -> None:
        text = self._research_text(self._research_key(trial.domain, trial.strategy_profile, trial.trial_id, other_name))
        if text is None:
            return
        other = _research_trial_from_dict(_research_object(text))
        if other is None:
            raise ValueError("research_trial_malformed")
        started, terminal = (trial, other) if other_name == "terminal" else (other, trial)
        if not _research_trial_continues(started, terminal):
            raise ValueError("research_trial_conflict")

    def _read_saved_backtest(self, domain: str, strategy_profile: str, run_id: str, param_version: int) -> BacktestResult | None:
        key = self._backtest_key(
            BacktestResult(
                strategy_profile=strategy_profile,
                domain=domain,
                param_set_id="stored",
                params={},
                run_id=run_id,
                param_version=param_version,
            )
        )
        data = self._read_research_json(key)
        if data is None:
            return None
        return _backtest_from_dict(data)

    def _read_research_json(self, key: str) -> dict[str, Any] | None:
        return _research_object(self._research_text(key))

    def _research_text(self, key: str) -> str | None:
        if self.cloud_bucket:
            store = self._object_store()
            uri = self._cloud_uri(key)
            try:
                present = bool(store.exists(uri))
            except Exception as exc:
                raise ValueError("research_store_unavailable") from exc
            if not present:
                return None
            try:
                return str(store.read_text(uri))
            except Exception as exc:
                raise ValueError("research_store_unavailable") from exc
        path = self._local_path(key)
        if not path.exists():
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError("research_store_unavailable") from exc

    def _create_same(self, key: str, payload: Mapping[str, Any]) -> None:
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if self.cloud_bucket:
            self._cloud_create_same(self._cloud_uri(key), text)
            return
        path = self._local_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            self._require_same_local(path, text)
            return
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())

    def _cloud_create_same(self, uri: str, text: str) -> None:
        store = self._object_store()
        try:
            present = bool(store.exists(uri))
        except Exception as exc:
            raise ValueError("research_store_unavailable") from exc
        if not present:
            try:
                created = bool(store.create_text(uri, text, content_type="application/json"))
            except Exception as exc:
                raise ValueError("research_store_unavailable") from exc
            if created:
                return
        try:
            current = str(store.read_text(uri))
        except Exception as exc:
            raise ValueError("research_store_unavailable") from exc
        _research_same_text(current, text, ledger=uri.endswith("/ledger.json"))

    def _require_same_local(self, path: Path, text: str) -> None:
        try:
            current = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError("research_store_unavailable") from exc
        _research_same_text(current, text, ledger=path.name == "ledger.json")

    # ── optimization ─────────────────────────────────────────────

    def _proposal_key(self, proposal: OptimizationProposal) -> str:
        version = proposal.proposed_metrics.param_version if proposal.proposed_metrics else 1
        stamp = _clean_key(proposal.computed_at or _now_iso()).replace("/", "_")
        return (
            f"optimization/{_clean_key(proposal.domain)}/{_clean_key(proposal.strategy_profile)}/"
            f"proposal_v{version}_{stamp}.json"
        )

    def save_proposal(self, proposal: OptimizationProposal) -> None:
        self._write(
            self._proposal_key(proposal),
            {**proposal.to_dict(), "schema_version": SCHEMA_VERSION},
        )

    def load_proposal(self, domain: str, strategy_profile: str, version: int) -> OptimizationProposal | None:
        directory_prefix = f"optimization/{_clean_key(domain)}/{_clean_key(strategy_profile)}/"
        proposal_stem = f"proposal_v{version}"
        exact_key = f"{directory_prefix}{proposal_stem}.json"
        stamped_prefix = f"{proposal_stem}_"
        cloud_keys = [key for key in self._list_cloud_keys(directory_prefix) if Path(key).name.startswith(stamped_prefix)]
        local_keys = [key for key in self._list_local_json_keys(directory_prefix) if Path(key).name.startswith(stamped_prefix)]
        keys = list(
            dict.fromkeys(
                [exact_key, *cloud_keys, *local_keys]
            )
        )
        candidates: list[tuple[str, OptimizationProposal]] = []
        for key in keys:
            data = self._read(key)
            proposal = _proposal_from_dict(data) if data else None
            if proposal is not None:
                result_version = proposal.proposed_metrics.param_version if proposal.proposed_metrics else 1
                if int(result_version) != int(version):
                    continue
                candidates.append((str(proposal.computed_at or ""), proposal))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        return candidates[-1][1]

    # ── audit ────────────────────────────────────────────────────

    def _audit_key(self, strategy_profile: str, entry_id: str) -> str:
        return f"audit/updates/{_clean_key(strategy_profile)}/{_clean_key(entry_id)}.json"

    def save_audit_entry(self, entry: UpdateLogEntry) -> None:
        self._write(
            self._audit_key(entry.strategy_profile, entry.entry_id),
            {**entry.to_dict(), "schema_version": SCHEMA_VERSION},
        )

    def load_audit_entries(self, strategy_profile: str, limit: int = 20) -> tuple[UpdateLogEntry, ...]:
        prefix = f"audit/updates/{_clean_key(strategy_profile)}/"
        keys = self._list_cloud_keys(prefix)
        if not keys:
            keys = self._list_local_json_keys(prefix)
        entries: list[UpdateLogEntry] = []
        for key in sorted(keys, reverse=True)[:limit]:
            data = self._read(key)
            if data:
                entry = _audit_from_dict(data)
                if entry:
                    entries.append(entry)
        return tuple(entries)

    def list_snapshot_profiles(self, domain: str) -> tuple[str, ...]:
        prefix = f"daily/{_clean_key(domain)}/"
        profiles: set[str] = set()

        local_dir = self._local_path(prefix)
        if local_dir.exists():
            for path in local_dir.iterdir():
                if path.is_dir():
                    profiles.add(path.name)

        for key in self._list_cloud_keys(prefix):
            normalized = str(key).replace("\\", "/")
            cloud_prefix = self.cloud_prefix.strip("/")
            if cloud_prefix and normalized.startswith(f"{cloud_prefix}/"):
                normalized = normalized[len(cloud_prefix) + 1 :]
            if not normalized.startswith(prefix):
                idx = normalized.find(prefix)
                if idx < 0:
                    continue
                normalized = normalized[idx:]
            remainder = normalized[len(prefix) :]
            profile = remainder.split("/", 1)[0].strip()
            if profile:
                profiles.add(profile)
        return tuple(sorted(profiles))

    # ── live runs (per-evaluate / per-execution records) ─────────

    def _live_run_key(
        self,
        domain: str,
        strategy_profile: str,
        recorded_at: str,
        *,
        stream_id: str = "",
    ) -> str:
        safe_time = recorded_at.replace(":", "-")
        root = f"live_runs/{_clean_key(domain)}/{_clean_key(strategy_profile)}"
        stream = str(stream_id or "").strip()
        if stream:
            return f"{root}/streams/{_clean_key(stream)}/{safe_time}.json"
        return f"{root}/{safe_time}.json"

    def save_live_run_record(
        self,
        strategy_profile: str,
        domain: str,
        payload: Mapping[str, Any],
        *,
        stream_id: str = "",
    ) -> None:
        recorded_at = str(payload.get("recorded_at") or _now_iso())
        stream = str(stream_id or payload.get("lifecycle_stream_id") or "").strip()
        stored_payload = dict(payload)
        if stream:
            stored_payload["lifecycle_stream_id"] = stream
        self._write(
            self._live_run_key(domain, strategy_profile, recorded_at, stream_id=stream),
            {**stored_payload, "schema_version": SCHEMA_VERSION},
        )

    def list_live_run_records(
        self,
        domain: str,
        *,
        strategy_profile: str | None = None,
        stream_id: str | None = None,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """Load live records in original order with at most four cloud reads.

        Strict mode rejects storage I/O failure instead of using partial history.
        Non-record JSON objects retain their existing ignore semantics.
        """
        prefix = f"live_runs/{_clean_key(domain)}/"
        if strategy_profile:
            prefix = f"{prefix}{_clean_key(strategy_profile)}/"
        stream = str(stream_id or "").strip()
        if stream:
            if not strategy_profile:
                raise ValueError("strategy_profile is required when filtering live records by stream_id")
            prefix = f"{prefix}streams/{_clean_key(stream)}/"

        records: list[dict[str, Any]] = []

        local_dir = self._local_path(prefix)
        if local_dir.exists():
            for path in sorted(local_dir.rglob("*.json")):
                try:
                    raw = path.read_text(encoding="utf-8")
                except Exception as exc:
                    if strict and isinstance(exc, OSError):
                        raise LiveRunHistoryReadError("live_run_history_read_failed") from None
                    continue
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                if isinstance(data, Mapping):
                    records.append(dict(data))

        if self.cloud_bucket:
            keys = self._list_cloud_keys(prefix, strict=True) if strict else self._list_cloud_keys(prefix)
            if keys:
                executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="live-history")
                try:
                    def read(key: str) -> dict[str, Any] | None:
                        return self._read_cloud_json(key, strict=True) if strict else self._read_cloud_json(key)

                    # map yields in input order: completion order must not alter
                    # the existing local-then-cloud, last-record-wins contract.
                    for data in executor.map(read, keys):
                        if data:
                            records.append(dict(data))
                finally:
                    # A platform SIGALRM must not wait for active SDK requests.
                    # Running reads may finish; queued reads are cancelled.
                    executor.shutdown(wait=False, cancel_futures=True)

        deduped: dict[str, dict[str, Any]] = {}
        for record in records:
            if stream and str(record.get("lifecycle_stream_id") or "").strip() != stream:
                continue
            dedupe_key = "|".join(
                [
                    str(record.get("strategy_profile") or ""),
                    str(record.get("lifecycle_stream_id") or ""),
                    str(record.get("recorded_at") or ""),
                    str(record.get("record_kind") or ""),
                ]
            )
            deduped[dedupe_key] = record
        ordered = list(deduped.values())
        ordered.sort(key=lambda item: str(item.get("recorded_at") or ""))
        return ordered

    # ── dashboard ────────────────────────────────────────────────

    def _dashboard_key(self) -> str:
        return "dashboard/aggregated_health.json"

    def save_dashboard(self, scores: Sequence[StrategyHealthScore]) -> None:
        self._write(
            self._dashboard_key(),
            {
                "schema_version": SCHEMA_VERSION,
                "computed_at": _now_iso(),
                "strategies": [s.to_dict() for s in scores],
            },
        )

    def load_dashboard(self) -> dict[str, Any] | None:
        return self._read(self._dashboard_key())
