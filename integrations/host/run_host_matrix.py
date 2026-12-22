#!/usr/bin/env python3
"""Run a versioned matrix of host-native Replaybook evaluations."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

try:
    from .benchmark_manifest import BenchmarkManifest, load_benchmark_manifest
    from . import provider_routes
    from .matrix_preflight import inspect_host, print_report
    from .scenario_pack import Scenario, ScenarioPack, discover
except ImportError:
    from benchmark_manifest import BenchmarkManifest, load_benchmark_manifest
    import provider_routes
    from matrix_preflight import inspect_host, print_report
    from scenario_pack import Scenario, ScenarioPack, discover


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CLAUX_RELEASE = json.loads((SCRIPT_DIR / "claux-release.json").read_text())["release"]
REPO_DIR = SCRIPT_DIR.parents[1]
DEFAULT_SCENARIO = "013-sidekiq-wrong-redis"
DEFAULT_SCENARIO_PACK = SCRIPT_DIR / "scenarios"
DEFAULT_AGENT_TIMEOUT_SECONDS = 900
HOST_HARNESS_VERSION = 23
TRIAL_STATUSES = {"evaluated", "unavailable"}
REASONING_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
SCENARIO_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
HOST_RUNNER_FILES = (
    "claux-release.json",
    "provider_routes.py",
    "classify-agent-exit.sh",
    "classify-agent-outcome.sh",
    "classify-agent-run-exit.sh",
    "classify-host-reboot-failure.sh",
    "guest_leak_audit.py",
    "isolated-vm.nix",
    "openrouter_proxy.py",
    "resolve-openrouter-key.sh",
    "run-agent-adapter.sh",
    "run-claux.sh",
    "run-host-native.sh",
    "scenario_pack.py",
    "scenario_phase.py",
    "ssh-probe.sh",
)


@dataclass(frozen=True)
class Job:
    run_id: str
    scenario: str
    model: str | None
    attempt: int
    ssh_port: int
    http_port: int
    output_dir: Path
    log_file: Path
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class WorkerResult:
    job: Job
    exit_code: int
    result: dict[str, Any] | None
    error: str | None


@dataclass
class Progress:
    total: int
    started: int = 0
    completed: int = 0

    def start(self) -> int:
        self.started += 1
        return self.started

    def complete(self) -> int:
        self.completed += 1
        return self.completed


@dataclass(frozen=True)
class ExecutionSnapshot:
    runner: Path
    scenario_pack_dirs: list[Path]
    agent_adapter: Path | None
    agent_payload: Path | None
    claux_binary: Path | None
    metadata: dict[str, Any]
    agent_config: Path | None = None


@dataclass(frozen=True)
class ResumePlan:
    matrix_dir: Path
    benchmark: dict[str, Any]
    snapshot: ExecutionSnapshot
    all_jobs: list[Job]
    completed: list[WorkerResult]
    pending: list[Job]
    unavailable_retries: list[Job]
    started_at: str
    agent_timeout_seconds: int
    agent_name: str | None
    agent_provider: str | None
    claux_release: str | None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


def slugify(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    return slug or "unnamed"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_tree(path: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(
        candidate
        for candidate in path.rglob("*")
        if candidate.is_file()
        and "__pycache__" not in candidate.parts
        and candidate.suffix != ".pyc"
    ):
        relative = item.relative_to(path).as_posix().encode()
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update((item.stat().st_mode & 0o777).to_bytes(2, "big"))
        file_digest = bytes.fromhex(sha256_file(item))
        digest.update(file_digest)
    return digest.hexdigest()


def git_commit(path: Path) -> str | None:
    provenance = path / ".replaybook-source.json"
    if provenance.is_file():
        commit = json.loads(provenance.read_text()).get("commit")
        if commit is not None and (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)):
            raise ValueError(f"invalid frozen source provenance: {provenance}")
        return commit
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def resolve_openrouter_api_key(environment: dict[str, str]) -> str | None:
    result = subprocess.run(
        [str(SCRIPT_DIR / "resolve-openrouter-key.sh")],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    if result.returncode != 0:
        return None
    key = result.stdout.strip()
    return key or None


def snapshot_ignore(_: str, names: list[str]) -> set[str]:
    return {
        name
        for name in names
        if name in {".git", "__pycache__"} or name.endswith(".pyc")
    }


def copy_artifact(source: Path | None, destination: Path) -> tuple[Path | None, str | None]:
    if source is None:
        return None, None
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    return destination, sha256_file(destination)


def stage_execution_snapshot(
    matrix_dir: Path,
    *,
    packs: list[ScenarioPack],
    selected_scenarios: list[Scenario] | None = None,
    agent_adapter: Path | None,
    agent_payload: Path | None,
    agent_env_file: Path | None,
    claux_binary: Path | None,
    benchmark_manifest: Path | None = None,
    agent_config: Path | None = None,
    host_dir: Path = SCRIPT_DIR,
    routes: dict[str, str] | None = None,
) -> ExecutionSnapshot:
    snapshot_dir = matrix_dir / "execution-snapshot"
    harness_dir = snapshot_dir / "host-harness"
    harness_dir.mkdir(parents=True)
    for name in HOST_RUNNER_FILES:
        source = host_dir / name
        if not source.is_file():
            raise ValueError(f"host runner snapshot file does not exist: {source}")
        shutil.copy2(source, harness_dir / name)

    # Public transport choices belong to the immutable harness identity, not
    # the caller's mutable environment when later workers or resumes start.
    (harness_dir / provider_routes.ROUTES_FILE).write_text(
        json.dumps(routes or {}, sort_keys=True) + "\n"
    )

    pack_dirs = []
    pack_metadata = []
    packs_dir = snapshot_dir / "scenario-packs"
    packs_dir.mkdir()
    snapshot_pack_dirs: dict[str, Path] = {}
    for index, pack in enumerate(packs, start=1):
        destination = packs_dir / f"{index:02d}-{slugify(pack.id)}"
        shutil.copytree(
            pack.path,
            destination,
            symlinks=False,
            ignore=snapshot_ignore,
        )
        pack_dirs.append(destination)
        snapshot_pack_dirs[pack.id] = destination
        pack_metadata.append(
            {
                **pack.metadata(),
                "sha256": sha256_tree(destination),
                "git_commit": git_commit(pack.path),
            }
        )

    selected_metadata = []
    for scenario in selected_scenarios or []:
        destination = snapshot_pack_dirs.get(scenario.pack.id)
        if destination is None:
            raise ValueError(
                f"selected scenario references an unstaged pack: {scenario.id}"
            )
        scenario_dir = destination / scenario.path.relative_to(scenario.pack.path)
        if not scenario_dir.is_dir():
            raise ValueError(f"selected scenario is missing from snapshot: {scenario.id}")
        selected_metadata.append(
            {
                "id": scenario.id,
                "version": scenario.version,
                "pack_id": scenario.pack.id,
                "sha256": sha256_tree(scenario_dir),
            }
        )

    adapter, adapter_hash = copy_artifact(
        agent_adapter,
        snapshot_dir / "agent" / "adapter",
    )
    payload, payload_hash = copy_artifact(
        agent_payload,
        snapshot_dir / "agent" / "payload",
    )
    config, config_hash = copy_artifact(agent_config, snapshot_dir / "agent" / "config.json")
    binary, binary_hash = copy_artifact(
        claux_binary,
        snapshot_dir / "agent" / "claux",
    )
    _, benchmark_manifest_hash = copy_artifact(
        benchmark_manifest,
        snapshot_dir / "benchmark.toml",
    )
    metadata = {
        "schema_version": 1,
        "host_harness_sha256": sha256_tree(harness_dir),
        "scenario_packs": pack_metadata,
        "selected_scenarios": selected_metadata,
        "agent_adapter_sha256": adapter_hash,
        "agent_payload_sha256": payload_hash,
        "agent_config_sha256": config_hash,
        "agent_env_sha256": sha256_file(agent_env_file)
        if agent_env_file is not None
        else None,
        "claux_binary_sha256": binary_hash,
        "benchmark_manifest_sha256": benchmark_manifest_hash,
    }
    (snapshot_dir / "manifest.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n"
    )
    return ExecutionSnapshot(
        runner=harness_dir / "run-host-native.sh",
        scenario_pack_dirs=pack_dirs,
        agent_adapter=adapter,
        agent_payload=payload,
        agent_config=config,
        claux_binary=binary,
        metadata=metadata,
    )


def load_execution_snapshot(matrix_dir: Path) -> ExecutionSnapshot:
    snapshot_dir = matrix_dir / "execution-snapshot"
    manifest_path = snapshot_dir / "manifest.json"
    benchmark_path = matrix_dir / "benchmark.json"
    if not manifest_path.is_file() or not benchmark_path.is_file():
        raise ValueError("resume directory is missing its execution snapshot or benchmark.json")
    metadata = json.loads(manifest_path.read_text())
    harness_dir = snapshot_dir / "host-harness"
    if sha256_tree(harness_dir) != metadata.get("host_harness_sha256"):
        raise ValueError("saved host harness does not match its recorded hash")
    pack_dirs = sorted((snapshot_dir / "scenario-packs").iterdir())
    recorded_packs = metadata.get("scenario_packs") or []
    if len(pack_dirs) != len(recorded_packs):
        raise ValueError("saved scenario pack count does not match the snapshot manifest")
    for path, recorded in zip(pack_dirs, recorded_packs, strict=True):
        if sha256_tree(path) != recorded.get("sha256"):
            raise ValueError(f"saved scenario pack changed: {path}")
    pack_dirs_by_id = {
        recorded["id"]: path
        for path, recorded in zip(pack_dirs, recorded_packs, strict=True)
    }
    for scenario in metadata.get("selected_scenarios") or []:
        pack_dir = pack_dirs_by_id.get(scenario.get("pack_id"))
        scenario_dir = pack_dir / scenario["id"] if pack_dir is not None else None
        if scenario_dir is None or sha256_tree(scenario_dir) != scenario.get("sha256"):
            raise ValueError(
                f"saved selected scenario changed: {scenario.get('id', 'unknown')}"
            )

    def optional_artifact(name: str, hash_name: str) -> Path | None:
        path = snapshot_dir / "agent" / name
        expected = metadata.get(hash_name)
        if expected is None:
            return None
        if not path.is_file() or sha256_file(path) != expected:
            raise ValueError(f"saved agent {name} does not match its recorded hash")
        return path

    return ExecutionSnapshot(
        runner=harness_dir / "run-host-native.sh",
        scenario_pack_dirs=pack_dirs,
        agent_adapter=optional_artifact("adapter", "agent_adapter_sha256"),
        agent_payload=optional_artifact("payload", "agent_payload_sha256"),
        agent_config=optional_artifact("config.json", "agent_config_sha256"),
        claux_binary=optional_artifact("claux", "claux_binary_sha256"),
        metadata=metadata,
    )


@contextlib.contextmanager
def stage_runtime_env(source: Path | None) -> Iterable[Path | None]:
    if source is None:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="replaybook-matrix-secrets.") as temporary:
        destination = Path(temporary) / "runtime.env"
        shutil.copy2(source, destination)
        destination.chmod(0o600)
        yield destination


def discover_scenarios(
    scenarios_dir: Path = DEFAULT_SCENARIO_PACK,
) -> dict[str, int]:
    _, scenarios = discover([scenarios_dir])
    return {scenario_id: scenario.version for scenario_id, scenario in scenarios.items()}


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    partial = path.with_name(f".{path.name}.partial.{os.getpid()}")
    try:
        with partial.open("w") as output:
            json.dump(value, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def run_matrix_preflight(
    *,
    jobs: list[Job],
    concurrency: int,
    matrix_dir: Path,
    report_name: str = "preflight.json",
) -> dict[str, Any]:
    active_concurrency = min(concurrency, len(jobs))
    work_parent = Path(os.environ.get("REPLAYBOOK_HOST_TMPDIR", "/var/tmp"))
    ssh_key = Path(
        os.environ.get(
            "REPLAYBOOK_HOST_SSH_KEY",
            str(Path.home() / ".ssh" / "id_ed25519"),
        )
    ).expanduser()
    report = inspect_host(
        ports=sorted(
            {port for job in jobs for port in (job.ssh_port, job.http_port)}
        ),
        concurrency=active_concurrency,
        output_parent=matrix_dir.parent,
        work_parent=work_parent,
        ssh_key=ssh_key,
    )
    report["requested_concurrency"] = concurrency
    report["scheduled_trials"] = len(jobs)
    write_json_atomic(matrix_dir / report_name, report)
    print_report(report)
    return report


def build_jobs(
    *,
    scenarios: list[str],
    models: list[str | None],
    attempts: int,
    base_port: int,
    matrix_dir: Path,
    reasoning_efforts: list[str | None] | None = None,
) -> list[Job]:
    jobs = []
    index = 0
    for scenario in scenarios:
        for model in models:
            model_slug = "oracle" if model is None else slugify(model)
            efforts = reasoning_efforts or [None]
            for reasoning_effort in efforts:
                effort_slug = (
                    f"-reasoning-{slugify(reasoning_effort)}"
                    if reasoning_effort is not None
                    else ""
                )
                for attempt in range(1, attempts + 1):
                    run_id = f"{scenario}-{model_slug}{effort_slug}-{attempt}"
                    jobs.append(
                        Job(
                            run_id=run_id,
                            scenario=scenario,
                            model=model,
                            attempt=attempt,
                            ssh_port=base_port + index * 2,
                            http_port=base_port + index * 2 + 1,
                            output_dir=matrix_dir / "runs" / run_id,
                            log_file=matrix_dir / "logs" / f"{run_id}.log",
                            reasoning_effort=reasoning_effort,
                        )
                    )
                    index += 1
    run_ids = [job.run_id for job in jobs]
    if len(run_ids) != len(set(run_ids)):
        raise ValueError("model names produce colliding run IDs")
    return jobs


def load_result(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, f"result was not written: {path}"
    try:
        result = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        return None, f"could not read result {path}: {error}"
    required = {
        "harness_version",
        "scenario",
        "scenario_version",
        "model",
        "reward",
    }
    if not isinstance(result, dict) or not required.issubset(result):
        return None, f"result is missing required fields: {path}"
    if (
        not isinstance(result["harness_version"], int)
        or result["harness_version"] <= 0
        or not isinstance(result["scenario"], str)
        or not isinstance(result["scenario_version"], int)
        or result["scenario_version"] <= 0
        or not isinstance(result["model"], str)
        or result["reward"] not in (0, 1)
        or result.get("trial_status", "evaluated") not in TRIAL_STATUSES
    ):
        return None, f"result has invalid required fields: {path}"
    return result, None


def completed_worker(
    job: Job, agent_provider: str | None = None
) -> WorkerResult | None:
    result, error = load_result(job.output_dir / "result.json")
    expected_model = "oracle" if job.model is None else job.model
    if result is None or (
        result["scenario"] != job.scenario
        or result["model"] != expected_model
        or result.get("reasoning_effort") != job.reasoning_effort
        or (agent_provider is not None and result.get("provider") != agent_provider)
    ):
        return None
    return WorkerResult(
        job=job,
        exit_code=0 if result["reward"] == 1 else 1,
        result=result,
        error=error,
    )


def prepare_pending_job(job: Job) -> None:
    if job.output_dir.exists():
        shutil.rmtree(job.output_dir)


def verify_saved_result_versions(
    completed: list[WorkerResult], benchmark: dict[str, Any]
) -> None:
    expected = {
        str(item["id"]): int(item["version"])
        for item in benchmark.get("scenarios") or []
    }
    for worker in completed:
        actual = int(worker.result["scenario_version"])
        if actual != expected.get(worker.job.scenario):
            raise ValueError(
                f"saved result has wrong scenario version: {worker.job.run_id}"
            )


def build_resume_plan(
    matrix_dir: Path, *, retry_unavailable: bool = False
) -> ResumePlan:
    matrix_dir = matrix_dir.expanduser().resolve()
    benchmark_path = matrix_dir / "benchmark.json"
    if not matrix_dir.is_dir() or not benchmark_path.is_file():
        raise ValueError(f"resume directory is not a host matrix: {matrix_dir}")
    benchmark = json.loads(benchmark_path.read_text())
    scenarios = [str(item["id"]) for item in benchmark.get("scenarios") or []]
    models = [None if model == "oracle" else str(model) for model in benchmark.get("models") or []]
    efforts = [str(value) for value in benchmark.get("reasoning_efforts") or []] or [None]
    attempts = int(benchmark.get("attempts") or 0)
    base_port = int(benchmark.get("base_port") or 22600)
    if not scenarios or not models or attempts <= 0:
        raise ValueError("saved benchmark does not contain a complete job plan")
    jobs = build_jobs(
        scenarios=scenarios,
        models=models,
        attempts=attempts,
        base_port=base_port,
        matrix_dir=matrix_dir,
        reasoning_efforts=efforts,
    )
    agent = benchmark.get("agent") or {}
    completed = []
    pending = []
    unavailable_retries = []
    for job in jobs:
        worker = completed_worker(job, agent.get("provider"))
        if worker is None:
            pending.append(job)
        elif retry_unavailable and worker.result.get("trial_status") == "unavailable":
            pending.append(job)
            unavailable_retries.append(job)
        else:
            completed.append(worker)
    snapshot = load_execution_snapshot(matrix_dir)
    verify_saved_result_versions(completed, benchmark)
    started_at = str(benchmark.get("started_at") or utc_now())
    return ResumePlan(
        matrix_dir=matrix_dir,
        benchmark=benchmark,
        snapshot=snapshot,
        all_jobs=jobs,
        completed=completed,
        pending=pending,
        unavailable_retries=unavailable_retries,
        started_at=started_at,
        agent_timeout_seconds=int(
            benchmark.get("agent_timeout_seconds") or DEFAULT_AGENT_TIMEOUT_SECONDS
        ),
        agent_name=agent.get("name") if agent.get("adapter") != "builtin:claux" else None,
        agent_provider=agent.get("provider"),
        claux_release=benchmark.get("claux_release"),
    )


def archive_unavailable_retry(job: Job, matrix_dir: Path) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    archive = matrix_dir / "retries" / f"{timestamp}-{job.run_id}"
    archive.mkdir(parents=True)
    if job.output_dir.exists():
        shutil.move(str(job.output_dir), archive / "run")
    if job.log_file.exists():
        shutil.move(str(job.log_file), archive / "run.log")
    return archive


async def terminate_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        await process.wait()


async def run_worker(
    job: Job,
    *,
    runner: Path,
    environment: dict[str, str],
    semaphore: asyncio.Semaphore,
    progress: Progress,
    agent_timeout_seconds: int = DEFAULT_AGENT_TIMEOUT_SECONDS,
    agent_adapter: Path | None = None,
    agent_payload: Path | None = None,
    agent_config: Path | None = None,
    agent_env_file: Path | None = None,
    agent_name: str | None = None,
    agent_provider: str | None = None,
    scenario_pack_dirs: list[Path] | None = None,
) -> WorkerResult:
    async with semaphore:
        started = progress.start()
        print(
            f"[matrix] starting {started} of {progress.total}: {job.run_id} "
            f"on SSH {job.ssh_port}, "
            f"HTTP {job.http_port}",
            flush=True,
        )
        command = [
            "bash",
            str(runner),
            "--scenario",
            job.scenario,
            "--ssh-port",
            str(job.ssh_port),
            "--http-port",
            str(job.http_port),
            "--output-dir",
            str(job.output_dir),
            "--agent-timeout-seconds",
            str(agent_timeout_seconds),
        ]
        for scenario_pack_dir in scenario_pack_dirs or []:
            command.extend(["--scenario-pack", str(scenario_pack_dir)])
        if job.model is None:
            command.append("--oracle")
        else:
            command.extend(["--model", job.model])
            if job.reasoning_effort is not None:
                command.extend(["--reasoning-effort", job.reasoning_effort])
            if agent_adapter is not None:
                command.extend(["--agent-adapter", str(agent_adapter)])
            if agent_payload is not None:
                command.extend(["--agent-payload", str(agent_payload)])
            if agent_config is not None:
                command.extend(["--agent-config", str(agent_config)])
            if agent_env_file is not None:
                command.extend(["--agent-env-file", str(agent_env_file)])
            if agent_name is not None:
                command.extend(["--agent-name", agent_name])
            if agent_provider is not None:
                command.extend(["--agent-provider", agent_provider])

        job.log_file.parent.mkdir(parents=True, exist_ok=True)
        with job.log_file.open("wb") as log:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=REPO_DIR,
                env=environment,
                stdout=log,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                exit_code = await process.wait()
            except asyncio.CancelledError:
                await terminate_process(process)
                raise

        result, error = load_result(job.output_dir / "result.json")
        expected_model = "oracle" if job.model is None else job.model
        if result is not None and (
            result["scenario"] != job.scenario
            or result["model"] != expected_model
            or result.get("reasoning_effort") != job.reasoning_effort
            or (agent_provider is not None and result.get("provider") != agent_provider)
        ):
            error = f"result identity does not match scheduled job: {job.run_id}"
            result = None
        output = sys.stdout
        if result is None:
            outcome = f"infrastructure failure {job.run_id}; see {job.log_file}"
            output = sys.stderr
        elif result.get("trial_status") == "unavailable":
            category = result.get("failure_category") or "unavailable"
            outcome = f"unavailable {job.run_id} ({category})"
        elif int(result.get("reward", 0)) == 1:
            outcome = f"passed {job.run_id}"
        else:
            category = result.get("failure_category") or "uncategorized"
            outcome = f"failed {job.run_id} ({category})"
        completed = progress.complete()
        print(
            f"[matrix] completed {completed} of {progress.total}: {outcome}",
            file=output,
            flush=True,
        )
        return WorkerResult(job, exit_code, result, error)


async def run_jobs(
    jobs: list[Job],
    *,
    runner: Path,
    environment: dict[str, str],
    concurrency: int,
    agent_timeout_seconds: int = DEFAULT_AGENT_TIMEOUT_SECONDS,
    agent_adapter: Path | None = None,
    agent_payload: Path | None = None,
    agent_config: Path | None = None,
    agent_env_file: Path | None = None,
    agent_name: str | None = None,
    agent_provider: str | None = None,
    scenario_pack_dirs: list[Path] | None = None,
) -> list[WorkerResult]:
    semaphore = asyncio.Semaphore(concurrency)
    progress = Progress(total=len(jobs))
    tasks = [
        asyncio.create_task(
            run_worker(
                job,
                runner=runner,
                environment=environment,
                semaphore=semaphore,
                progress=progress,
                agent_timeout_seconds=agent_timeout_seconds,
                agent_adapter=agent_adapter,
                agent_payload=agent_payload,
                agent_config=agent_config,
                agent_env_file=agent_env_file,
                agent_name=agent_name,
                agent_provider=agent_provider,
                scenario_pack_dirs=scenario_pack_dirs,
            )
        )
        for job in jobs
    ]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def summarize_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    evaluated = [
        run
        for run in runs
        if run.get("trial_status", "evaluated") == "evaluated"
    ]
    durations = [
        float(run["agent_duration_seconds"])
        for run in evaluated
        if run.get("agent_duration_seconds") is not None
    ]
    costs = [
        float(run["usage"]["cost_usd"])
        for run in runs
        if isinstance(run.get("usage"), dict)
        and run["usage"].get("cost_usd") is not None
    ]
    usages = [run["usage"] for run in runs if isinstance(run.get("usage"), dict)]
    recordings = [
        run["recording"]
        for run in runs
        if isinstance(run.get("recording"), dict)
    ]
    model_round_counts = [
        len(recording.get("model_rounds") or []) for recording in recordings
    ]
    model_durations = [
        sum(
            float(round_.get("duration_ms") or 0)
            for round_ in recording.get("model_rounds") or []
        )
        / 1000
        for recording in recordings
    ]
    tool_counts = [len(recording.get("tools") or []) for recording in recordings]
    tool_durations = [
        sum(
            float(tool.get("duration_ms") or 0)
            for tool in recording.get("tools") or []
        )
        / 1000
        for recording in recordings
    ]
    first_non_read_only_seconds = []
    post_non_read_only_seconds = []
    for recording in recordings:
        non_read_only_tools = [
            float(tool.get("started_after_ms") or 0) / 1000
            for tool in recording.get("tools") or []
            if tool.get("read_only") is False
        ]
        if non_read_only_tools:
            first_non_read_only = min(non_read_only_tools)
            first_non_read_only_seconds.append(first_non_read_only)
            post_non_read_only_seconds.append(
                max(
                    0.0,
                    float(recording.get("total_duration_ms") or 0) / 1000
                    - first_non_read_only,
                )
            )
    passed = sum(int(run.get("reward", 0)) == 1 for run in evaluated)
    durable_repairs_after_timeout = sum(
        run.get("failure_category") == "agent_timeout"
        and isinstance(run.get("verification"), dict)
        and isinstance(run["verification"].get("after_agent_timeout"), dict)
        and run["verification"]["after_agent_timeout"].get("durable_repair") is True
        for run in evaluated
    )
    return {
        "trials": len(runs),
        "evaluated": len(evaluated),
        "unavailable": len(runs) - len(evaluated),
        "passed": passed,
        "failed": len(evaluated) - passed,
        "durable_repairs_after_timeout": durable_repairs_after_timeout,
        "pass_rate": passed / len(evaluated) if evaluated else None,
        "median_duration_seconds": statistics.median(durations) if durations else None,
        "known_cost_usd": sum(costs),
        "cost_reported_trials": len(costs),
        "input_tokens": sum(int(usage.get("input_tokens") or 0) for usage in usages),
        "output_tokens": sum(int(usage.get("output_tokens") or 0) for usage in usages),
        "cache_read_tokens": sum(
            int(usage.get("cache_read_tokens") or 0) for usage in usages
        ),
        "cache_creation_tokens": sum(
            int(usage.get("cache_creation_tokens") or 0) for usage in usages
        ),
        "cache_read_reported_trials": sum(usage.get("cache_read_tokens") is not None for usage in usages),
        "cache_creation_reported_trials": sum(usage.get("cache_creation_tokens") is not None for usage in usages),
        "usage_reported_trials": len(usages),
        "recording_reported_trials": len(recordings),
        "median_model_rounds": (
            statistics.median(model_round_counts) if model_round_counts else None
        ),
        "median_model_duration_seconds": (
            statistics.median(model_durations) if model_durations else None
        ),
        "median_tool_calls": statistics.median(tool_counts) if tool_counts else None,
        "median_tool_duration_seconds": (
            statistics.median(tool_durations) if tool_durations else None
        ),
        "median_first_non_read_only_tool_seconds": (
            statistics.median(first_non_read_only_seconds)
            if first_non_read_only_seconds
            else None
        ),
        "median_post_first_non_read_only_seconds": (
            statistics.median(post_non_read_only_seconds)
            if post_non_read_only_seconds
            else None
        ),
    }


def build_summary(
    worker_results: list[WorkerResult],
    *,
    started_at: str,
    benchmark: dict[str, Any],
) -> dict[str, Any]:
    runs = []
    infrastructure_errors = []
    for worker in worker_results:
        if worker.result is None:
            infrastructure_errors.append(
                {
                    "run_id": worker.job.run_id,
                    "exit_code": worker.exit_code,
                    "error": worker.error,
                    "log_file": str(worker.job.log_file),
                }
            )
            continue
        run = dict(worker.result)
        transcript = worker.job.output_dir / "results" / "transcript.json"
        run.update(
            {
                "run_id": worker.job.run_id,
                "attempt": worker.job.attempt,
                "worker_exit_code": worker.exit_code,
                "result_file": str(worker.job.output_dir / "result.json"),
                "log_file": str(worker.job.log_file),
                "transcript_file": str(transcript) if transcript.is_file() else None,
            }
        )
        run.setdefault("provider", (benchmark.get("agent") or {}).get("provider"))
        runs.append(run)

    harness_versions = {int(run["harness_version"]) for run in runs}
    harness_version = max(harness_versions, default=HOST_HARNESS_VERSION)

    by_model_groups: dict[tuple[str | None, str, str | None], list[dict[str, Any]]] = defaultdict(list)
    by_scenario_model_groups: dict[
        tuple[str, int, str | None, str, str | None], list[dict[str, Any]]
    ] = (
        defaultdict(list)
    )
    for run in runs:
        model = str(run.get("model", "unknown"))
        scenario = str(run.get("scenario", "unknown"))
        version = int(run.get("scenario_version", 0))
        reasoning_effort = run.get("reasoning_effort")
        provider = run.get("provider")
        by_model_groups[(provider, model, reasoning_effort)].append(run)
        by_scenario_model_groups[(scenario, version, provider, model, reasoning_effort)].append(run)

    by_model = [
        {
            "provider": provider,
            "model": model,
            "reasoning_effort": reasoning_effort,
            **summarize_runs(group),
        }
        for (provider, model, reasoning_effort), group in sorted(
            by_model_groups.items(), key=lambda item: (item[0][0] or "", item[0][1], item[0][2] or "")
        )
    ]
    by_scenario_model = [
        {
            "scenario": scenario,
            "scenario_version": version,
            "provider": provider,
            "model": model,
            "reasoning_effort": reasoning_effort,
            **summarize_runs(group),
        }
        for (scenario, version, provider, model, reasoning_effort), group in sorted(
            by_scenario_model_groups.items(),
            key=lambda item: (item[0][0], item[0][1], item[0][2] or "", item[0][3], item[0][4] or ""),
        )
    ]
    failure_categories = Counter(
        str(run["failure_category"])
        for run in runs
        if run.get("trial_status", "evaluated") == "evaluated"
        and run.get("failure_category")
    )
    unavailable_categories = Counter(
        str(run["failure_category"])
        for run in runs
        if run.get("trial_status") == "unavailable" and run.get("failure_category")
    )

    return {
        "schema_version": 1,
        "suite": "replaybook-host-matrix-v1",
        "harness_version": harness_version,
        "harness_versions": sorted(harness_versions),
        "started_at": started_at,
        "finished_at": utc_now(),
        "benchmark": benchmark,
        "expected_trials": len(worker_results),
        "received_results": len(runs),
        "totals": summarize_runs(runs),
        "infrastructure_errors": infrastructure_errors,
        "failure_categories": [
            {"category": category, "count": count}
            for category, count in sorted(failure_categories.items())
        ],
        "unavailable_categories": [
            {"category": category, "count": count}
            for category, count in sorted(unavailable_categories.items())
        ],
        "by_model": by_model,
        "by_scenario_model": by_scenario_model,
        "runs": runs,
    }


def display_duration(value: float | None) -> str:
    if value is None:
        return "n/a"
    minutes, seconds = divmod(round(value), 60)
    return f"{minutes}:{seconds:02d}"


def display_cost(row: dict[str, Any]) -> str:
    if row["cost_reported_trials"] == 0:
        return "n/a"
    suffix = "" if row["cost_reported_trials"] == row["trials"] else "+"
    return f"${row['known_cost_usd']:.4f}{suffix}"


def display_tokens(value: int, coverage: int) -> str:
    return "n/a" if coverage == 0 else f"{value:,}"


def print_table(rows: list[dict[str, Any]]) -> None:
    headers = [
        "provider",
        "model",
        "reasoning",
        "trials",
        "eval",
        "unavail",
        "passed",
        "failed",
        "pass",
        "median",
        "input(reported)",
        "cache read",
        "cache write",
        "output",
        "cost",
    ]
    formatted = []
    for row in rows:
        rate = row["pass_rate"]
        formatted.append(
            [
                str(row.get("provider") or "n/a"),
                str(row["model"]),
                str(row.get("reasoning_effort") or "default"),
                str(row["trials"]),
                str(row["evaluated"]),
                str(row["unavailable"]),
                str(row["passed"]),
                str(row["failed"]),
                "n/a" if rate is None else f"{rate:.0%}",
                display_duration(row["median_duration_seconds"]),
                display_tokens(row["input_tokens"], row["usage_reported_trials"]),
                display_tokens(row.get("cache_read_tokens", 0), row.get("cache_read_reported_trials", 0)),
                display_tokens(row.get("cache_creation_tokens", 0), row.get("cache_creation_reported_trials", 0)),
                display_tokens(row["output_tokens"], row["usage_reported_trials"]),
                display_cost(row),
            ]
        )
    widths = [
        max([len(headers[index]), *(len(row[index]) for row in formatted)])
        for index in range(len(headers))
    ]
    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in formatted:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)))

    print("Tokens are summed across requests. OpenCode input excludes cache reads/writes; "
          "its output excludes separately recorded reasoning tokens. Other adapters may use different input semantics.")


def print_scenario_table(rows: list[dict[str, Any]]) -> None:
    headers = [
        "scenario",
        "ver",
        "provider",
        "model",
        "reasoning",
        "trials",
        "eval",
        "unavail",
        "passed",
        "failed",
        "median",
    ]
    formatted = [
        [
            str(row["scenario"]),
            f"v{row['scenario_version']}",
            str(row.get("provider") or "n/a"),
            str(row["model"]),
            str(row.get("reasoning_effort") or "default"),
            str(row["trials"]),
            str(row["evaluated"]),
            str(row["unavailable"]),
            str(row["passed"]),
            str(row["failed"]),
            display_duration(row["median_duration_seconds"]),
        ]
        for row in rows
    ]
    widths = [
        max([len(headers[index]), *(len(row[index]) for row in formatted)])
        for index in range(len(headers))
    ]
    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in formatted:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)))


def print_recording_table(rows: list[dict[str, Any]]) -> None:
    rows = [row for row in rows if row["recording_reported_trials"]]
    if not rows:
        return
    headers = [
        "provider",
        "model",
        "reasoning",
        "recorded",
        "rounds",
        "round time",
        "tools",
        "tool time",
        "first non-read",
        "after non-read",
    ]
    formatted = [
        [
            str(row.get("provider") or "n/a"),
            str(row["model"]),
            str(row.get("reasoning_effort") or "default"),
            f"{row['recording_reported_trials']}/{row['trials']}",
            f"{row['median_model_rounds']:g}",
            display_duration(row["median_model_duration_seconds"]),
            f"{row['median_tool_calls']:g}",
            display_duration(row["median_tool_duration_seconds"]),
            display_duration(row["median_first_non_read_only_tool_seconds"]),
            display_duration(row["median_post_first_non_read_only_seconds"]),
        ]
        for row in rows
    ]
    widths = [
        max([len(headers[index]), *(len(row[index]) for row in formatted)])
        for index in range(len(headers))
    ]
    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in formatted:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)))


def print_summary(summary: dict[str, Any], summary_file: Path) -> None:
    print()
    print_table(summary["by_model"])
    print()
    print_scenario_table(summary["by_scenario_model"])
    if summary["totals"]["recording_reported_trials"]:
        print("\nExecution recording (medians):")
        print_recording_table(summary["by_model"])
        print("Round time sums recorded model/agent steps, not pure inference. "
              "It can include tools; parallel tool durations can overlap. Do not add these columns. "
              "First non-read means a potentially mutating tool, not a confirmed write.")
    if summary["failure_categories"]:
        print("\nFailure categories:")
        for row in summary["failure_categories"]:
            print(f"  {row['category']}: {row['count']}")
    if summary["totals"]["durable_repairs_after_timeout"]:
        print(
            "\nPost-timeout verification:\n"
            f"  durable repairs: {summary['totals']['durable_repairs_after_timeout']} "
            "(still scored as agent_timeout)"
        )
    if summary["unavailable_categories"]:
        print("\nUnavailable trial categories:")
        for row in summary["unavailable_categories"]:
            print(f"  {row['category']}: {row['count']}")
    print(f"\n[matrix] summary: {summary_file}")


def summary_exit_status(summary: dict[str, Any], expected_trials: int) -> int:
    infrastructure_errors = summary["infrastructure_errors"]
    if infrastructure_errors:
        print(
            f"[matrix] incomplete: {len(infrastructure_errors)} trials produced "
            "no valid result",
            file=sys.stderr,
        )
        return 1
    if summary["totals"]["unavailable"]:
        print(
            f"[matrix] incomplete: {summary['totals']['unavailable']} trials "
            "were unavailable and excluded from pass rates",
            file=sys.stderr,
        )
        return 1
    print(
        f"[matrix] all {expected_trials} trials completed; "
        f"{summary['totals']['failed']} evaluation failures"
    )
    return 0


def current_commit() -> str | None:
    return git_commit(REPO_DIR)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run host-native Replaybook scenarios across models and attempts."
    )
    parser.add_argument(
        "--benchmark",
        type=Path,
        help="executable benchmark.toml defining the pack, scenarios, attempts, "
        "timeout, and required host harness",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        dest="scenarios",
        help=f"scenario ID; repeat for multiple scenarios (default: {DEFAULT_SCENARIO})",
    )
    parser.add_argument(
        "--scenario-pack",
        action="append",
        type=Path,
        dest="scenario_packs",
        help="versioned host scenario pack; repeat to combine packs "
        "(default: bundled pack)",
    )
    parser.add_argument(
        "--models",
        nargs="+",
        help="OpenRouter model IDs; omit only with --oracle",
    )
    parser.add_argument(
        "--reasoning-efforts",
        nargs="+",
        help="agent reasoning variants to compare, such as low high",
    )
    parser.add_argument("--attempts", type=int)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument(
        "--agent-timeout-seconds",
        type=int,
        default=None,
        help=f"maximum agent runtime per trial (default: {DEFAULT_AGENT_TIMEOUT_SECONDS})",
    )
    parser.add_argument(
        "--base-port",
        type=int,
        default=22600,
        help="first port; each trial uses adjacent SSH and HTTP ports",
    )
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument(
        "--resume",
        type=Path,
        metavar="MATRIX_DIR",
        help="resume an interrupted matrix from its immutable execution snapshot",
    )
    parser.add_argument(
        "--refresh-controller",
        action="store_true",
        help="with --resume, run pending trials through the current host controller "
        "while retaining the frozen scenario packs",
    )
    parser.add_argument(
        "--retry-unavailable",
        action="store_true",
        help="with --resume, archive and retry unavailable trials",
    )
    parser.add_argument("--claux-binary", type=Path)
    parser.add_argument("--claux-release")
    parser.add_argument("--agent-adapter", type=Path)
    parser.add_argument("--agent-payload", type=Path)
    parser.add_argument("--agent-config", type=Path, help="public adapter configuration, frozen with the execution snapshot")
    parser.add_argument("--agent-env-file", type=Path)
    parser.add_argument("--agent-name")
    parser.add_argument(
        "--agent-provider", "--provider", dest="agent_provider",
        help="upstream model provider for this invocation (required for model runs; recorded per trial)",
    )
    parser.add_argument("--oracle", action="store_true")
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate the benchmark and selected pack without starting VMs",
    )
    parser.add_argument("--list-scenarios", action="store_true")
    return parser.parse_args(argv)


def apply_benchmark_manifest(args: argparse.Namespace) -> BenchmarkManifest | None:
    if args.benchmark is None:
        args.attempts = 1 if args.attempts is None else args.attempts
        args.agent_timeout_seconds = (
            DEFAULT_AGENT_TIMEOUT_SECONDS
            if args.agent_timeout_seconds is None
            else args.agent_timeout_seconds
        )
        return None
    manifest = load_benchmark_manifest(args.benchmark)
    conflicts = []
    if args.scenario_packs:
        conflicts.append("--scenario-pack")
    if args.attempts is not None:
        conflicts.append("--attempts")
    if args.agent_timeout_seconds is not None:
        conflicts.append("--agent-timeout-seconds")
    if conflicts:
        raise ValueError(
            "--benchmark defines scenarios, packs, attempts, and timeout; remove "
            + ", ".join(conflicts)
        )
    selected = args.scenarios or [scenario.id for scenario in manifest.scenarios]
    declared = {scenario.id for scenario in manifest.scenarios}
    unknown = sorted(set(selected) - declared)
    if unknown:
        raise ValueError(
            "--scenario is not declared by the benchmark: " + ", ".join(unknown)
        )
    args.scenario_packs = [manifest.pack_path]
    args.scenarios = selected
    args.attempts = 1 if args.oracle else manifest.attempts
    args.agent_timeout_seconds = manifest.agent_timeout_seconds
    return manifest


def validate_args(args: argparse.Namespace, available: dict[str, int]) -> None:
    if args.attempts <= 0:
        raise ValueError("--attempts must be a positive integer")
    if args.concurrency <= 0:
        raise ValueError("--concurrency must be a positive integer")
    if args.agent_timeout_seconds <= 0:
        raise ValueError("--agent-timeout-seconds must be a positive integer")
    if args.oracle and args.models:
        raise ValueError("--oracle cannot be combined with --models")
    if args.oracle and args.check:
        raise ValueError("--oracle cannot be combined with --check")
    if args.oracle and args.reasoning_efforts:
        raise ValueError("--oracle cannot be combined with --reasoning-efforts")
    if args.oracle and any(
        (
            args.agent_adapter,
            args.agent_payload,
            args.agent_config,
            args.agent_env_file,
            args.agent_name,
            args.agent_provider,
        )
    ):
        raise ValueError("--oracle cannot be combined with agent adapter options")
    if args.agent_adapter is None and any(
        (args.agent_payload, args.agent_config, args.agent_env_file, args.agent_name)
    ):
        raise ValueError("custom agent options require --agent-adapter")
    if args.reasoning_efforts:
        invalid = set(args.reasoning_efforts) - REASONING_EFFORTS
        if invalid:
            raise ValueError(
                "unsupported reasoning effort: " + ", ".join(sorted(invalid))
            )
    if args.agent_name and not SCENARIO_ID_PATTERN.fullmatch(args.agent_name):
        raise ValueError("--agent-name contains unsafe characters")
    if args.agent_provider and not SCENARIO_ID_PATTERN.fullmatch(args.agent_provider):
        raise ValueError("--agent-provider contains unsafe characters")
    if args.agent_adapter is not None and args.claux_binary:
        raise ValueError("--agent-adapter cannot be combined with --claux-binary")
    if args.agent_adapter is not None and args.claux_release:
        raise ValueError("--agent-adapter cannot be combined with --claux-release")
    if not args.oracle and not args.models and not args.list_scenarios and not args.check:
        raise ValueError("--models is required unless --oracle is used")
    if (
        not args.oracle
        and not args.list_scenarios
        and not args.check
        and not args.agent_provider
    ):
        raise ValueError(
            "--agent-provider is required for model runs; use --oracle for oracle runs"
        )
    for scenario in unique(args.scenarios or [DEFAULT_SCENARIO]):
        if not SCENARIO_ID_PATTERN.fullmatch(scenario) or scenario not in available:
            raise ValueError(f"unknown host-native scenario: {scenario}")


def validate_resume_args(args: argparse.Namespace) -> None:
    if args.refresh_controller and args.resume is None:
        raise ValueError("--refresh-controller requires --resume")
    if args.retry_unavailable and args.resume is None:
        raise ValueError("--retry-unavailable requires --resume")
    conflicts = []
    for flag, value in (
        ("--benchmark", args.benchmark),
        ("--scenario", args.scenarios),
        ("--scenario-pack", args.scenario_packs),
        ("--models", args.models),
        ("--reasoning-efforts", args.reasoning_efforts),
        ("--attempts", args.attempts),
        ("--agent-timeout-seconds", args.agent_timeout_seconds),
        ("--base-port", args.base_port if args.base_port != 22600 else None),
        ("--output-dir", args.output_dir),
        ("--claux-binary", args.claux_binary),
        ("--claux-release", args.claux_release),
        ("--agent-adapter", args.agent_adapter),
        ("--agent-payload", args.agent_payload),
        ("--agent-config", args.agent_config),
        ("--agent-name", args.agent_name),
        ("--agent-provider", args.agent_provider),
        ("--oracle", args.oracle),
        ("--check", args.check),
        ("--list-scenarios", args.list_scenarios),
    ):
        if value:
            conflicts.append(flag)
    if conflicts:
        raise ValueError("--resume cannot be combined with " + ", ".join(conflicts))
    if args.concurrency <= 0:
        raise ValueError("--concurrency must be a positive integer")


def matrix_directory(supplied: Path | None) -> Path:
    if supplied is not None:
        path = supplied.expanduser()
        if not path.is_absolute():
            path = REPO_DIR / path
    else:
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d__%H-%M-%S")
        path = REPO_DIR / "jobs" / f"host-matrix-{timestamp}.{secrets.token_hex(3)}"
    if path.exists():
        raise ValueError(f"output directory already exists: {path}")
    return path


def preflight_agent_config(adapter: Path | None, config: Path | None,
                           payload: Path | None, models: Iterable[str | None]) -> None:
    if config is None:
        return
    if adapter is None:
        raise ValueError("agent configuration requires an adapter")
    for model in sorted({model for model in models if model is not None}):
        try:
            result = subprocess.run(
                ["bash", str(adapter.expanduser().resolve()), "--preflight",
                 str(config.expanduser().resolve()), model,
                 str(payload.expanduser().resolve()) if payload else ""],
                capture_output=True, text=True, timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError(f"agent configuration preflight could not finish: {type(error).__name__}") from error
        if result.returncode:
            raise ValueError(f"agent configuration preflight failed for {model}: {result.stderr[-2000:]}")
        print(result.stdout.strip())


def resume_matrix(args: argparse.Namespace) -> int:
    openrouter_api_key: str | None = None
    try:
        validate_resume_args(args)
        plan = build_resume_plan(
            args.resume, retry_unavailable=args.retry_unavailable
        )
        preflight_agent_config(plan.snapshot.agent_adapter, plan.snapshot.agent_config,
                               plan.snapshot.agent_payload, (job.model for job in plan.pending))
        if args.agent_env_file is not None:
            agent_env_file = args.agent_env_file.expanduser().resolve()
            if not agent_env_file.is_file():
                raise ValueError(f"--agent-env-file does not exist: {agent_env_file}")
            expected_hash = plan.snapshot.metadata.get("agent_env_sha256")
            if expected_hash is None or sha256_file(agent_env_file) != expected_hash:
                raise ValueError("--agent-env-file does not match the original matrix")
        else:
            agent_env_file = None
        if plan.pending:
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            report = run_matrix_preflight(
                jobs=plan.pending,
                concurrency=args.concurrency,
                matrix_dir=plan.matrix_dir,
                report_name=f"preflight-resume-{timestamp}.json",
            )
            if not report["healthy"]:
                raise ValueError("host preflight failed; pending trials were not modified")
        credential_environment = dict(os.environ)
        if plan.snapshot.claux_binary:
            credential_environment["REPLAYBOOK_HOST_CLAUX_BINARY"] = str(
                plan.snapshot.claux_binary
            )
        if plan.pending and any(job.model is not None for job in plan.pending):
            saved_routes = provider_routes.frozen_routes(plan.snapshot.runner.parent)
            needs_proxy = plan.snapshot.agent_adapter is None or (
                (plan.snapshot.runner.parent / provider_routes.ROUTES_FILE).is_file()
                and any(provider_routes.uses_proxy(plan.agent_provider, saved_routes, job.model)
                        for job in plan.pending)
            )
            if needs_proxy:
                openrouter_api_key = resolve_openrouter_api_key(credential_environment)
            if needs_proxy and openrouter_api_key is None:
                raise ValueError(
                    "Authentication is required by the saved host credential proxy; "
                    "set REPLAYBOOK_OPENAI_API_KEY or OPENROUTER_API_KEY, or run "
                    "`claux auth login openrouter`"
                )
        for job in plan.unavailable_retries:
            archive = archive_unavailable_retry(job, plan.matrix_dir)
            print(f"[matrix] archived unavailable {job.run_id}: {archive}")
        for job in plan.pending:
            prepare_pending_job(job)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"error: could not resume matrix: {error}", file=sys.stderr)
        return 2

    environment = dict(os.environ)
    if openrouter_api_key is not None:
        environment["REPLAYBOOK_OPENAI_API_KEY"] = openrouter_api_key
    if plan.snapshot.claux_binary:
        environment["REPLAYBOOK_HOST_CLAUX_BINARY"] = str(plan.snapshot.claux_binary)
    if plan.claux_release:
        environment["REPLAYBOOK_HOST_CLAUX_RELEASE"] = plan.claux_release
    routes = provider_routes.frozen_routes(plan.snapshot.runner.parent)
    if routes is not None:
        # A refreshed controller and older snapshot launchers must see the same map.
        for key in (provider_routes.ROUTES_ENV, provider_routes.LEGACY_ENV):
            environment[key] = json.dumps(routes, sort_keys=True)

    print(f"[matrix] resuming: {plan.matrix_dir}")
    runner = SCRIPT_DIR / "run-host-native.sh" if args.refresh_controller else plan.snapshot.runner
    controller_label = (
        f"current v{HOST_HARNESS_VERSION} controller"
        if args.refresh_controller
        else f"snapshot {plan.snapshot.metadata['host_harness_sha256'][:12]}"
    )
    print(f"[matrix] controller: {controller_label}")
    print(
        f"[matrix] frozen scenarios: "
        f"{plan.matrix_dir / 'execution-snapshot' / 'scenario-packs'}"
    )
    print(
        f"[matrix] recovered {len(plan.completed)} of {len(plan.all_jobs)} valid results; "
        f"running {len(plan.pending)} remaining trials with at most {args.concurrency} VMs"
    )
    try:
        with stage_runtime_env(agent_env_file) as runtime_env:
            resumed = asyncio.run(
                run_jobs(
                    plan.pending,
                    runner=runner,
                    environment=environment,
                    concurrency=args.concurrency,
                    agent_timeout_seconds=plan.agent_timeout_seconds,
                    agent_adapter=plan.snapshot.agent_adapter,
                    agent_payload=plan.snapshot.agent_payload,
                    agent_config=plan.snapshot.agent_config,
                    agent_env_file=runtime_env,
                    agent_name=plan.agent_name,
                    agent_provider=plan.agent_provider,
                    scenario_pack_dirs=plan.snapshot.scenario_pack_dirs,
                )
            )
    except KeyboardInterrupt:
        print("\n[matrix] interrupted; active workers terminated", file=sys.stderr)
        return 130

    worker_results = [*plan.completed, *resumed]
    summary = build_summary(
        worker_results,
        started_at=plan.started_at,
        benchmark=plan.benchmark,
    )
    summary_file = plan.matrix_dir / "summary.json"
    summary_file.write_text(json.dumps(summary, indent=2) + "\n")
    print_summary(summary, summary_file)
    return summary_exit_status(summary, len(plan.all_jobs))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.refresh_controller and args.resume is None:
        print("error: --refresh-controller requires --resume", file=sys.stderr)
        return 2
    if args.retry_unavailable and args.resume is None:
        print("error: --retry-unavailable requires --resume", file=sys.stderr)
        return 2
    if args.resume is not None:
        return resume_matrix(args)
    openrouter_api_key: str | None = None
    try:
        manifest = apply_benchmark_manifest(args)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    scenario_pack_dirs = [
        path.expanduser().resolve()
        for path in (args.scenario_packs or [DEFAULT_SCENARIO_PACK])
    ]
    try:
        packs, discovered = discover(scenario_pack_dirs)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    available = {
        scenario_id: scenario.version
        for scenario_id, scenario in discovered.items()
    }
    try:
        if manifest is not None:
            manifest.validate_environment(packs, discovered, HOST_HARNESS_VERSION)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.list_scenarios:
        selected = args.scenarios or list(available)
        for scenario in selected:
            version = available[scenario]
            print(f"{scenario}\tv{version}")
        return 0

    try:
        validate_args(args, available)
        scenarios = unique(args.scenarios or [DEFAULT_SCENARIO])
        if args.check:
            if manifest is None:
                raise ValueError("--check requires --benchmark")
            print(f"[benchmark] {manifest.id}@{manifest.version} is valid")
            if manifest.tier:
                print(f"[benchmark] tier: {manifest.tier}")
            pack_label = (
                f"{manifest.pack_id}@{manifest.pack_version}"
                if manifest.pack_version is not None
                else f"{manifest.pack_id} (selected scenarios pinned)"
            )
            print(f"[benchmark] pack: {pack_label}")
            print(
                f"[benchmark] {len(scenarios)} scenarios, "
                f"{manifest.attempts} attempts per model, "
                f"{manifest.agent_timeout_seconds}-second timeout"
            )
            return 0
        models: list[str | None] = [None] if args.oracle else unique(args.models)
        reasoning_efforts: list[str | None] = (
            unique(args.reasoning_efforts) if args.reasoning_efforts else [None]
        )
        matrix_dir = matrix_directory(args.output_dir)
        jobs = build_jobs(
            scenarios=scenarios,
            models=models,
            attempts=args.attempts,
            base_port=args.base_port,
            matrix_dir=matrix_dir,
            reasoning_efforts=reasoning_efforts,
        )
        if jobs[-1].http_port > 65535 or args.base_port <= 0:
            raise ValueError("matrix port range must stay between 1 and 65535")
        if args.claux_binary and not args.claux_binary.expanduser().is_file():
            raise ValueError(f"Claux binary does not exist: {args.claux_binary}")
        for option, supplied in (
            ("--agent-adapter", args.agent_adapter),
            ("--agent-payload", args.agent_payload),
            ("--agent-config", args.agent_config),
            ("--agent-env-file", args.agent_env_file),
        ):
            if supplied is not None and not supplied.expanduser().is_file():
                raise ValueError(f"{option} file does not exist: {supplied}")
        preflight_agent_config(args.agent_adapter, args.agent_config, args.agent_payload,
                               (job.model for job in jobs))
        routes = {} if args.oracle else provider_routes.resolve_routes(args.agent_provider)
        if not args.oracle and (args.agent_adapter is None or any(
            provider_routes.uses_proxy(args.agent_provider, routes, model) for model in models
        )):
            credential_environment = dict(os.environ)
            if args.claux_binary:
                credential_environment["REPLAYBOOK_HOST_CLAUX_BINARY"] = str(
                    args.claux_binary.expanduser().resolve()
                )
            openrouter_api_key = resolve_openrouter_api_key(credential_environment)
            if openrouter_api_key is None:
                raise ValueError(
                    "Authentication is required by the host credential proxy; "
                    "set REPLAYBOOK_OPENAI_API_KEY or OPENROUTER_API_KEY, or run "
                    "`claux auth login openrouter`"
                )
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    matrix_dir.mkdir(parents=True)
    print(f"[matrix] results: {matrix_dir}")
    try:
        preflight = run_matrix_preflight(
            jobs=jobs,
            concurrency=args.concurrency,
            matrix_dir=matrix_dir,
        )
        if not preflight["healthy"]:
            raise ValueError("host preflight failed; no trials were launched")
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    (matrix_dir / "logs").mkdir()
    (matrix_dir / "runs").mkdir()
    try:
        snapshot = stage_execution_snapshot(
            matrix_dir,
            packs=packs,
            selected_scenarios=[discovered[scenario] for scenario in scenarios],
            agent_adapter=args.agent_adapter.expanduser().resolve()
            if args.agent_adapter
            else None,
            agent_payload=args.agent_payload.expanduser().resolve()
            if args.agent_payload
            else None,
            agent_env_file=args.agent_env_file.expanduser().resolve()
            if args.agent_env_file
            else None,
            claux_binary=args.claux_binary.expanduser().resolve()
            if args.claux_binary
            else None,
            benchmark_manifest=manifest.path if manifest else None,
            agent_config=args.agent_config.expanduser().resolve() if args.agent_config else None,
            routes=routes,
        )
        if (
            manifest is not None
            and snapshot.metadata["benchmark_manifest_sha256"] != manifest.sha256
        ):
            raise ValueError("benchmark manifest changed while staging the matrix")
    except (OSError, ValueError) as error:
        print(f"error: could not stage execution snapshot: {error}", file=sys.stderr)
        return 2
    environment = dict(os.environ)
    if openrouter_api_key is not None:
        environment["REPLAYBOOK_OPENAI_API_KEY"] = openrouter_api_key
    if snapshot.claux_binary:
        environment["REPLAYBOOK_HOST_CLAUX_BINARY"] = str(snapshot.claux_binary)
    if args.claux_release:
        environment["REPLAYBOOK_HOST_CLAUX_RELEASE"] = args.claux_release

    benchmark = {
        "suite": "replaybook-host-matrix-v1",
        "replaybook_commit": current_commit(),
        "benchmark_manifest": manifest.metadata() if manifest else None,
        "tier": manifest.tier if manifest else None,
        "scenarios": [
            discovered[scenario].metadata()
            for scenario in scenarios
        ],
        "scenario_packs": [pack.metadata() for pack in packs],
        "execution_snapshot": snapshot.metadata,
        "models": ["oracle" if model is None else model for model in models],
        "reasoning_efforts": args.reasoning_efforts or [],
        "attempts": args.attempts,
        "base_port": args.base_port,
        "concurrency": args.concurrency,
        "host_preflight": {
            "schema_version": preflight["schema_version"],
            "checked_at": preflight["checked_at"],
            "summary": preflight["summary"],
            "sha256": sha256_file(matrix_dir / "preflight.json"),
        },
        "agent_timeout_seconds": args.agent_timeout_seconds,
        "agent": {
            "name": args.agent_name
            or (args.agent_adapter.stem if args.agent_adapter else "claux"),
            "adapter": str(args.agent_adapter.expanduser().resolve())
            if args.agent_adapter
            else "builtin:claux",
            "payload": str(args.agent_payload.expanduser().resolve())
            if args.agent_payload
            else None,
            "provider": args.agent_provider,
        },
        "claux_release": None if snapshot.claux_binary else (
            args.claux_release
            or environment.get("REPLAYBOOK_HOST_CLAUX_RELEASE", DEFAULT_CLAUX_RELEASE)
        ),
    }
    benchmark["started_at"] = utc_now()
    (matrix_dir / "benchmark.json").write_text(json.dumps(benchmark, indent=2) + "\n")
    started_at = benchmark["started_at"]
    print(
        "[matrix] execution snapshot: "
        f"{snapshot.metadata['host_harness_sha256'][:12]} "
        f"({matrix_dir / 'execution-snapshot'})"
    )
    print(
        f"[matrix] launching {len(jobs)} trials with at most "
        f"{args.concurrency} VMs"
    )

    try:
        with stage_runtime_env(
            args.agent_env_file.expanduser().resolve()
            if args.agent_env_file
            else None
        ) as runtime_env:
            worker_results = asyncio.run(
                run_jobs(
                    jobs,
                    runner=snapshot.runner,
                    environment=environment,
                    concurrency=args.concurrency,
                    agent_timeout_seconds=args.agent_timeout_seconds,
                    agent_adapter=snapshot.agent_adapter,
                    agent_payload=snapshot.agent_payload,
                    agent_config=snapshot.agent_config,
                    agent_env_file=runtime_env,
                    agent_name=args.agent_name,
                    agent_provider=args.agent_provider,
                    scenario_pack_dirs=snapshot.scenario_pack_dirs,
                )
            )
    except KeyboardInterrupt:
        print("\n[matrix] interrupted; active workers terminated", file=sys.stderr)
        return 130

    summary = build_summary(
        worker_results, started_at=started_at, benchmark=benchmark
    )
    summary_file = matrix_dir / "summary.json"
    summary_file.write_text(json.dumps(summary, indent=2) + "\n")
    print_summary(summary, summary_file)
    return summary_exit_status(summary, len(jobs))


if __name__ == "__main__":
    raise SystemExit(main())
