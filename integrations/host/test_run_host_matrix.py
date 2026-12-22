from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.host.provider_routes import resolve_routes, frozen_routes, protocol, uses_proxy
from integrations.host.run_host_matrix import (
    DEFAULT_CLAUX_RELEASE,
    DEFAULT_SCENARIO_PACK,
    Job,
    HOST_RUNNER_FILES,
    WorkerResult,
    archive_unavailable_retry,
    build_jobs,
    build_resume_plan,
    build_summary,
    discover_scenarios,
    main,
    print_scenario_table,
    print_table,
    print_summary,
    run_jobs,
    run_matrix_preflight,
    resolve_openrouter_api_key,
    sha256_tree,
    stage_execution_snapshot,
    load_execution_snapshot,
    slugify,
)
from integrations.host.scenario_pack import discover, load_pack


class HostMatrixTests(unittest.TestCase):
    def test_provider_route_defaults_respect_transport_and_overrides(self) -> None:
        for provider in ("openrouter", "OpenRouter"):
            self.assertEqual(resolve_routes(provider, env={}), {"*": "openrouter"})
        for key in ("REPLAYBOOK_OPENAI_UPSTREAM", "REPLAYBOOK_OPENROUTER_UPSTREAM"):
            for url in ("https://other.test", "https://openrouter.ai.other.test"):
                self.assertEqual(resolve_routes("openrouter", env={key: url}), {})
        self.assertEqual(resolve_routes("other", env={}), {})
        for key in ("REPLAYBOOK_HOST_CLAUX_RELEASE", "REPLAYBOOK_HOST_CLAUX_BINARY"):
            self.assertEqual(resolve_routes("openrouter", env={key: "other"}),
                             {"*": "openrouter"})
        for routes in ("{}", '{"*":"chat_completions"}', '{"vendor/model":"responses"}'):
            self.assertEqual(resolve_routes("openrouter", env={
                "REPLAYBOOK_CLAUX_PROVIDER_ROUTES": routes,
            }), json.loads(routes))

    def test_proxy_is_independent_of_protocol_overrides(self):
        for routes in ({}, {"*": "responses"}, {"vendor/model": "chat_completions"}):
            self.assertTrue(uses_proxy("OpenRouter", routes, "vendor/model"))
            self.assertFalse(uses_proxy("opencode-go", routes, "vendor/model"))
        self.assertTrue(uses_proxy("gateway", {"*": "openrouter"}, "vendor/model"))
        self.assertFalse(uses_proxy("", resolve_routes("", env={}), "vendor/model"))

    def test_provider_routes_support_explicit_and_legacy_settings(self):
        routes = resolve_routes("openrouter", env={
            "REPLAYBOOK_PROVIDER_ROUTES": '{"*":"responses","test/model":"anthropic"}',
            "REPLAYBOOK_CLAUX_PROVIDER_ROUTES": '{}',
        })
        self.assertEqual(protocol(routes, "test/model"), "anthropic")
        self.assertEqual(protocol(routes, "another"), "responses")
        with self.assertRaisesRegex(ValueError, "invalid provider routes"):
            resolve_routes("openrouter", env={"REPLAYBOOK_PROVIDER_ROUTES": '{"*":"unknown"}'})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "claux-provider-routes.json").write_text("{}")
            self.assertEqual(frozen_routes(path), {})
            self.assertEqual(protocol(frozen_routes(path), "test/model"), "chat_completions")

    def test_matrix_freezes_openrouter_route_for_all_adapters(self) -> None:
        module = "integrations.host.run_host_matrix"
        preflight = {
            "schema_version": 1, "healthy": True, "checked_at": "2026-12-20T00:00:00Z",
            "checks": [], "summary": {"passed": 0, "warnings": 0, "failed": 0},
        }
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.dict(os.environ, {}, clear=True),
            patch(module + ".resolve_openrouter_api_key", return_value="fake"),
            patch(module + ".inspect_host", return_value=preflight),
            patch(module + ".run_jobs", side_effect=KeyboardInterrupt),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            binary = Path(temp) / "claux"
            binary.write_text("fixture")
            for name, options, release in (
                ("pinned", [], DEFAULT_CLAUX_RELEASE),
                ("adapter", ["--agent-adapter", str(binary)], DEFAULT_CLAUX_RELEASE),
                ("custom", ["--claux-binary", str(binary)], None),
                ("override", ["--claux-release", "v20261209.0.0"], "v20261209.0.0"),
            ):
                with self.subTest(name=name):
                    root = Path(temp) / name
                    status = main(["--models", "vendor/model", "--agent-provider", "openrouter",
                                   "--attempts", "1", "--output-dir", str(root), *options])
                    self.assertEqual(status, 130)
                    record = json.loads((root / "benchmark.json").read_text())
                    self.assertEqual(record["claux_release"], release)
                    with patch.dict(os.environ, REPLAYBOOK_CLAUX_PROVIDER_ROUTES="{}"):
                        snapshot = load_execution_snapshot(root)
                        routes = snapshot.runner.parent / "provider-routes.json"
                        self.assertEqual(json.loads(routes.read_text()), {"*": "openrouter"})

    def test_model_runs_require_provider_metadata(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            status = main(
                [
                    "--scenario-pack",
                    str(DEFAULT_SCENARIO_PACK),
                    "--scenario",
                    "001-nginx-502-host",
                    "--models",
                    "vendor/model",
                    "--attempts",
                    "1",
                ]
            )

        self.assertEqual(status, 2)
        self.assertIn("--agent-provider is required", output.getvalue())

    def test_snapshot_includes_host_reboot_classifier(self) -> None:
        self.assertIn("classify-host-reboot-failure.sh", HOST_RUNNER_FILES)

    def test_openrouter_key_resolver_uses_claux_oauth_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            claux = Path(temporary) / "claux"
            claux.write_text("#!/usr/bin/env bash\nprintf '%s\\n' oauth-secret\n")
            claux.chmod(0o700)
            environment = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "REPLAYBOOK_CLAUX_AUTH_BINARY": str(claux),
            }
            self.assertEqual(resolve_openrouter_api_key(environment), "oauth-secret")

    def test_matrix_preflight_is_recorded_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            matrix = Path(temporary) / "matrix"
            matrix.mkdir()
            job = build_jobs(
                scenarios=["incident"],
                models=["vendor/model"],
                attempts=1,
                base_port=26000,
                matrix_dir=matrix,
            )[0]
            report = {
                "schema_version": 1,
                "healthy": True,
                "checks": [],
                "summary": {"passed": 0, "warnings": 0, "failed": 0},
            }
            with patch(
                "integrations.host.run_host_matrix.inspect_host",
                return_value=report,
            ), contextlib.redirect_stdout(io.StringIO()):
                actual = run_matrix_preflight(
                    jobs=[job], concurrency=1, matrix_dir=matrix
                )

            saved = json.loads((matrix / "preflight.json").read_text())

        self.assertEqual(actual, report)
        self.assertEqual(saved, report)

    def test_discovers_versioned_host_scenarios(self) -> None:
        scenarios = discover_scenarios()
        self.assertEqual(scenarios["001-nginx-502-host"], 1)
        self.assertEqual(scenarios["013-sidekiq-wrong-redis"], 2)
        self.assertEqual(scenarios["014-missing-rails-migration"], 2)
        self.assertEqual(scenarios["015-sidekiq-poison-pill"], 1)
        self.assertEqual(scenarios["016-rails-pool-exhaustion"], 1)

    def test_typed_manifest_takes_precedence_over_legacy_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            (Path(temporary) / "replaybook-pack.toml").write_text(
                '[pack]\nid = "test/typed"\nversion = "20260809.0.0"\n'
            )
            scenario_dir = Path(temporary) / "typed"
            scenario_dir.mkdir()
            (scenario_dir / "scenario.toml").write_text("[scenario]\nversion = 3\n")
            (scenario_dir / "scenario.conf").write_text('SCENARIO_VERSION="1"\n')
            self.assertEqual(discover_scenarios(Path(temporary)), {"typed": 3})

    def test_lists_scenarios_from_an_external_pack(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "replaybook-pack.toml").write_text(
                '[pack]\nid = "test/external"\nversion = "20260809.0.0"\n'
            )
            scenario = root / "external-incident"
            scenario.mkdir()
            (scenario / "scenario.toml").write_text(
                "[scenario]\nversion = 4\n"
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = main(
                    ["--scenario-pack", str(root), "--list-scenarios"]
                )

        self.assertEqual(status, 0)
        self.assertEqual(output.getvalue(), "external-incident\tv4\n")

    def test_execution_snapshot_is_independent_of_live_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = root / "host"
            host.mkdir()
            for name in HOST_RUNNER_FILES:
                path = host / name
                path.write_text(f"original {name}\n")
                path.chmod(0o755 if name.endswith(".sh") else 0o644)
            pack = root / "pack"
            pack.mkdir()
            (pack / "replaybook-pack.toml").write_text(
                '[pack]\nid = "test/snapshot"\nversion = "20260809.0.0"\n'
            )
            scenario = pack / "incident"
            scenario.mkdir()
            (scenario / "scenario.toml").write_text(
                "[scenario]\nversion = 1\n"
            )
            adapter = root / "adapter"
            adapter.write_text("original adapter\n")
            config = root / "config.json"
            config.write_text('{"public": true}\n')
            benchmark_manifest = root / "benchmark.toml"
            benchmark_manifest.write_text("schema_version = 1\n")
            matrix = root / "matrix"
            matrix.mkdir()

            snapshot = stage_execution_snapshot(
                matrix,
                packs=[load_pack(pack)],
                agent_adapter=adapter,
                agent_config=config,
                agent_payload=None,
                agent_env_file=None,
                claux_binary=None,
                benchmark_manifest=benchmark_manifest,
                host_dir=host,
                routes={"test/model": "openrouter"},
            )
            frozen_routes = snapshot.runner.parent / "provider-routes.json"
            self.assertEqual(json.loads(frozen_routes.read_text()), {"test/model": "openrouter"})
            original_routes = frozen_routes.read_text()
            frozen_routes.write_text('{}\n')
            (matrix / "benchmark.json").write_text('{}')
            with self.assertRaisesRegex(ValueError, "host harness"):
                load_execution_snapshot(matrix)
            frozen_routes.write_text(original_routes)
            (host / "run-host-native.sh").write_text("changed\n")
            adapter.write_text("changed\n")
            config.write_text("changed\n")
            self.assertEqual(snapshot.agent_config.read_text(), '{"public": true}\n')
            (matrix / "benchmark.json").write_text('{}')
            self.assertEqual(load_execution_snapshot(matrix).agent_config, snapshot.agent_config)
            snapshot.agent_config.write_text("tampered")
            with self.assertRaisesRegex(ValueError, "config.json"):
                load_execution_snapshot(matrix)
            (scenario / "scenario.toml").write_text(
                "[scenario]\nversion = 2\n"
            )

            self.assertEqual(
                snapshot.runner.read_text(),
                "original run-host-native.sh\n",
            )
            self.assertEqual(snapshot.agent_adapter.read_text(), "original adapter\n")
            self.assertIn(
                "version = 1",
                (snapshot.scenario_pack_dirs[0] / "incident/scenario.toml").read_text(),
            )
            self.assertEqual(snapshot.metadata["schema_version"], 1)
            self.assertEqual(
                (matrix / "execution-snapshot/benchmark.toml").read_text(),
                "schema_version = 1\n",
            )
            self.assertEqual(
                len(snapshot.metadata["benchmark_manifest_sha256"]), 64
            )
            self.assertEqual(len(snapshot.metadata["host_harness_sha256"]), 64)
            self.assertEqual(
                len(snapshot.metadata["scenario_packs"][0]["sha256"]),
                64,
            )

    def test_build_jobs_assigns_stable_adjacent_port_pairs(self) -> None:
        jobs = build_jobs(
            scenarios=["013-sidekiq-wrong-redis"],
            models=["vendor/model-a", "vendor/model-b"],
            attempts=2,
            base_port=23000,
            matrix_dir=Path("/tmp/matrix"),
        )
        self.assertEqual(len(jobs), 4)
        self.assertEqual(
            [(job.ssh_port, job.http_port) for job in jobs],
            [(23000, 23001), (23002, 23003), (23004, 23005), (23006, 23007)],
        )
        self.assertEqual(
            jobs[0].run_id,
            "013-sidekiq-wrong-redis-vendor-model-a-1",
        )

    def test_snapshot_hash_ignores_python_bytecode_caches(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "runner.py").write_text("print('ok')\n")
            before = sha256_tree(root)
            cache = root / "__pycache__"
            cache.mkdir()
            (cache / "runner.cpython-314.pyc").write_bytes(b"runtime cache")
            self.assertEqual(sha256_tree(root), before)

    def test_execution_snapshot_excludes_git_metadata_and_records_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = root / "host"
            host.mkdir()
            for name in HOST_RUNNER_FILES:
                path = host / name
                path.write_text(f"saved {name}\n")
                path.chmod(0o755 if name.endswith(".sh") else 0o644)
            pack = root / "pack"
            pack.mkdir()
            (pack / "replaybook-pack.toml").write_text(
                '[pack]\nid = "test/stable"\nversion = "20260817.0.0"\n'
            )
            scenario = pack / "incident"
            scenario.mkdir()
            (scenario / "scenario.toml").write_text("[scenario]\nversion = 1\n")
            subprocess.run(["git", "-C", str(pack), "init", "-q"], check=True)
            subprocess.run(
                ["git", "-C", str(pack), "config", "user.name", "Replaybook"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(pack), "config", "user.email", "test@localhost"],
                check=True,
            )
            subprocess.run(["git", "-C", str(pack), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(pack), "commit", "-qm", "initial"],
                check=True,
            )

            first_matrix = root / "matrix-one"
            first_matrix.mkdir()
            first = stage_execution_snapshot(
                first_matrix,
                packs=[load_pack(pack)],
                agent_adapter=None,
                agent_payload=None,
                agent_env_file=None,
                claux_binary=None,
                host_dir=host,
            )
            subprocess.run(
                ["git", "-C", str(pack), "commit", "--allow-empty", "-qm", "refs changed"],
                check=True,
            )
            second_matrix = root / "matrix-two"
            second_matrix.mkdir()
            second = stage_execution_snapshot(
                second_matrix,
                packs=[load_pack(pack)],
                agent_adapter=None,
                agent_payload=None,
                agent_env_file=None,
                claux_binary=None,
                host_dir=host,
            )

            self.assertFalse((first.scenario_pack_dirs[0] / ".git").exists())
            self.assertEqual(
                first.metadata["scenario_packs"][0]["sha256"],
                second.metadata["scenario_packs"][0]["sha256"],
            )
            self.assertNotEqual(
                first.metadata["scenario_packs"][0]["git_commit"],
                second.metadata["scenario_packs"][0]["git_commit"],
            )

    def test_selected_scenario_hash_ignores_unselected_pack_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = root / "host"
            host.mkdir()
            for name in HOST_RUNNER_FILES:
                path = host / name
                path.write_text(f"saved {name}\n")
            pack = root / "pack"
            pack.mkdir()
            manifest = pack / "replaybook-pack.toml"
            manifest.write_text(
                '[pack]\nid = "test/selected"\nversion = "20260817.0.0"\n'
            )
            selected_dir = pack / "selected"
            selected_dir.mkdir()
            (selected_dir / "scenario.toml").write_text(
                "[scenario]\nversion = 1\n"
            )
            unselected_dir = pack / "unselected"
            unselected_dir.mkdir()
            (unselected_dir / "scenario.toml").write_text(
                "[scenario]\nversion = 1\n"
            )

            def stage(name: str):
                matrix = root / name
                matrix.mkdir()
                packs, scenarios = discover([pack])
                return stage_execution_snapshot(
                    matrix,
                    packs=packs,
                    selected_scenarios=[scenarios["selected"]],
                    agent_adapter=None,
                    agent_payload=None,
                    agent_env_file=None,
                    claux_binary=None,
                    host_dir=host,
                )

            first = stage("matrix-one")
            manifest.write_text(
                '[pack]\nid = "test/selected"\nversion = "20260817.0.1"\n'
            )
            (unselected_dir / "noise.txt").write_text("new scenario content\n")
            second = stage("matrix-two")
            (selected_dir / "scenario.toml").write_text(
                "[scenario]\nversion = 1\nchanged = true\n"
            )
            third = stage("matrix-three")

        self.assertNotEqual(
            first.metadata["scenario_packs"][0]["sha256"],
            second.metadata["scenario_packs"][0]["sha256"],
        )
        self.assertEqual(
            first.metadata["selected_scenarios"][0]["sha256"],
            second.metadata["selected_scenarios"][0]["sha256"],
        )
        self.assertNotEqual(
            second.metadata["selected_scenarios"][0]["sha256"],
            third.metadata["selected_scenarios"][0]["sha256"],
        )

    def test_build_jobs_expands_reasoning_efforts_as_distinct_trials(self) -> None:
        jobs = build_jobs(
            scenarios=["001-nginx-502-host"],
            models=["deepseek/model"],
            reasoning_efforts=["low", "high"],
            attempts=2,
            base_port=23000,
            matrix_dir=Path("/tmp/matrix"),
        )

        self.assertEqual(len(jobs), 4)
        self.assertEqual(
            [job.reasoning_effort for job in jobs],
            ["low", "low", "high", "high"],
        )
        self.assertEqual(
            jobs[0].run_id,
            "001-nginx-502-host-deepseek-model-reasoning-low-1",
        )
        self.assertEqual(
            jobs[2].run_id,
            "001-nginx-502-host-deepseek-model-reasoning-high-1",
        )

    def test_build_jobs_rejects_slug_collisions(self) -> None:
        with self.assertRaisesRegex(ValueError, "colliding run IDs"):
            build_jobs(
                scenarios=["013-sidekiq-wrong-redis"],
                models=["vendor/model.a", "vendor/model-a"],
                attempts=1,
                base_port=23000,
                matrix_dir=Path("/tmp/matrix"),
            )

    def test_resume_plan_reuses_valid_results_and_retries_missing_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            matrix = root / "matrix"
            matrix.mkdir()
            host = root / "host"
            host.mkdir()
            for name in HOST_RUNNER_FILES:
                path = host / name
                path.write_text(f"saved {name}\n")
                path.chmod(0o755 if name.endswith(".sh") else 0o644)
            pack = root / "pack"
            pack.mkdir()
            (pack / "replaybook-pack.toml").write_text(
                '[pack]\nid = "test/resume"\nversion = "20260811.0.0"\n'
            )
            scenario = pack / "incident"
            scenario.mkdir()
            (scenario / "scenario.toml").write_text("[scenario]\nversion = 1\n")
            snapshot = stage_execution_snapshot(
                matrix,
                packs=[load_pack(pack)],
                agent_adapter=None,
                agent_payload=None,
                agent_env_file=None,
                claux_binary=None,
                host_dir=host,
            )
            benchmark = {
                "suite": "replaybook-host-matrix-v1",
                "scenarios": [{"id": "incident", "version": 1}],
                "models": ["vendor/model"],
                "reasoning_efforts": ["high"],
                "attempts": 3,
                "base_port": 24000,
                "agent_timeout_seconds": 900,
                "started_at": "2026-08-11T00:00:00Z",
                "agent": {"name": "claux", "adapter": "builtin:claux"},
                "execution_snapshot": snapshot.metadata,
            }
            (matrix / "benchmark.json").write_text(json.dumps(benchmark))
            jobs = build_jobs(
                scenarios=["incident"],
                models=["vendor/model"],
                reasoning_efforts=["high"],
                attempts=3,
                base_port=24000,
                matrix_dir=matrix,
            )
            jobs[0].output_dir.mkdir(parents=True)
            (jobs[0].output_dir / "result.json").write_text(
                json.dumps(
                    {
                        "harness_version": 15,
                        "scenario": "incident",
                        "scenario_version": 1,
                        "model": "vendor/model",
                        "reasoning_effort": "high",
                        "reward": 1,
                    }
                )
            )
            jobs[1].output_dir.mkdir(parents=True)
            (jobs[1].output_dir / "partial.txt").write_text("interrupted")
            jobs[2].output_dir.mkdir(parents=True)
            (jobs[2].output_dir / "result.json").write_text(
                json.dumps(
                    {
                        "harness_version": 15,
                        "scenario": "incident",
                        "scenario_version": 1,
                        "model": "vendor/model",
                        "reasoning_effort": "high",
                        "reward": 0,
                        "trial_status": "unavailable",
                        "failure_category": "provider_unavailable",
                    }
                )
            )

            plan = build_resume_plan(matrix)
            retry_plan = build_resume_plan(matrix, retry_unavailable=True)

        self.assertEqual(len(plan.all_jobs), 3)
        self.assertEqual(
            [worker.job.run_id for worker in plan.completed],
            [jobs[0].run_id, jobs[2].run_id],
        )
        self.assertEqual([job.run_id for job in plan.pending], [jobs[1].run_id])
        self.assertEqual(plan.pending[0].ssh_port, 24002)
        self.assertEqual(plan.snapshot.metadata, snapshot.metadata)
        self.assertEqual(
            [worker.job.run_id for worker in retry_plan.completed],
            [jobs[0].run_id],
        )
        self.assertEqual(
            [job.run_id for job in retry_plan.pending],
            [jobs[1].run_id, jobs[2].run_id],
        )
        self.assertEqual(
            [job.run_id for job in retry_plan.unavailable_retries],
            [jobs[2].run_id],
        )

    def test_archive_unavailable_retry_preserves_run_and_log(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            matrix = Path(temporary) / "matrix"
            job = build_jobs(
                scenarios=["incident"],
                models=["vendor/model"],
                attempts=1,
                base_port=24000,
                matrix_dir=matrix,
            )[0]
            job.output_dir.mkdir(parents=True)
            job.log_file.parent.mkdir(parents=True)
            (job.output_dir / "result.json").write_text("old result\n")
            job.log_file.write_text("old log\n")

            archive = archive_unavailable_retry(job, matrix)

            self.assertEqual((archive / "run/result.json").read_text(), "old result\n")
            self.assertEqual((archive / "run.log").read_text(), "old log\n")
            self.assertFalse(job.output_dir.exists())
            self.assertFalse(job.log_file.exists())

    def test_resume_rejects_changed_execution_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            matrix = root / "matrix"
            matrix.mkdir()
            host = root / "host"
            host.mkdir()
            for name in HOST_RUNNER_FILES:
                path = host / name
                path.write_text(f"saved {name}\n")
            pack = root / "pack"
            pack.mkdir()
            (pack / "replaybook-pack.toml").write_text(
                '[pack]\nid = "test/resume"\nversion = "20260811.0.0"\n'
            )
            scenario = pack / "incident"
            scenario.mkdir()
            (scenario / "scenario.toml").write_text("[scenario]\nversion = 1\n")
            stage_execution_snapshot(
                matrix,
                packs=[load_pack(pack)],
                agent_adapter=None,
                agent_payload=None,
                agent_env_file=None,
                claux_binary=None,
                host_dir=host,
            )
            (matrix / "benchmark.json").write_text(
                json.dumps(
                    {
                        "scenarios": [{"id": "incident"}],
                        "models": ["vendor/model"],
                        "attempts": 1,
                    }
                )
            )
            (matrix / "execution-snapshot/host-harness/run-host-native.sh").write_text(
                "changed\n"
            )
            with self.assertRaisesRegex(ValueError, "saved host harness"):
                build_resume_plan(matrix)

    def test_empty_summary_tables_still_render_headers(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            print_table([])
            print_scenario_table([])
        self.assertIn("model", output.getvalue())
        self.assertIn("scenario", output.getvalue())

    def test_summary_keeps_evaluation_failures_as_results(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            jobs = build_jobs(
                scenarios=["013-sidekiq-wrong-redis"],
                models=["pass/model", "fail/model"],
                attempts=1,
                base_port=23000,
                matrix_dir=root,
            )
            workers = []
            for job, reward, category in (
                (jobs[0], 1, None),
                (jobs[1], 0, "backlog_not_recovered"),
            ):
                result = {
                    "harness_version": 5,
                    "scenario": job.scenario,
                    "scenario_version": 2,
                    "model": job.model,
                    "reward": reward,
                    "failure_category": category,
                    "agent_duration_seconds": 60,
                    "usage": {"cost_usd": 0.01},
                }
                workers.append(WorkerResult(job, 0 if reward else 1, result, None))

            summary = build_summary(
                workers,
                started_at="2026-08-07T00:00:00Z",
                benchmark={"suite": "test"},
            )

        self.assertEqual(summary["received_results"], 2)
        self.assertEqual(summary["harness_version"], 5)
        self.assertEqual(summary["harness_versions"], [5])
        self.assertEqual(summary["totals"]["evaluated"], 2)
        self.assertEqual(summary["totals"]["unavailable"], 0)
        self.assertEqual(summary["totals"]["passed"], 1)
        self.assertEqual(summary["totals"]["failed"], 1)
        self.assertEqual(summary["totals"]["durable_repairs_after_timeout"], 0)
        self.assertEqual(summary["totals"]["input_tokens"], 0)
        self.assertEqual(summary["totals"]["usage_reported_trials"], 2)
        self.assertEqual(summary["infrastructure_errors"], [])
        self.assertEqual(
            summary["failure_categories"],
            [{"category": "backlog_not_recovered", "count": 1}],
        )
        self.assertEqual(summary["unavailable_categories"], [])

    def test_summary_reports_mixed_harness_versions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            jobs = build_jobs(
                scenarios=["incident"],
                models=["old/model", "new/model"],
                attempts=1,
                base_port=23000,
                matrix_dir=Path(temporary),
            )
            workers = [
                WorkerResult(
                    job,
                    0,
                    {
                        "harness_version": version,
                        "scenario": job.scenario,
                        "scenario_version": 1,
                        "model": job.model,
                        "reward": 1,
                    },
                    None,
                )
                for job, version in zip(jobs, (15, 17), strict=True)
            ]
            summary = build_summary(
                workers,
                started_at="2026-08-12T00:00:00Z",
                benchmark={"suite": "test"},
            )

        self.assertEqual(summary["harness_version"], 17)
        self.assertEqual(summary["harness_versions"], [15, 17])

    def test_summary_keeps_provider_lanes_separate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            jobs = build_jobs(
                scenarios=["incident"],
                models=["same/model"],
                attempts=1,
                base_port=23000,
                matrix_dir=Path(temporary),
            )
            workers = []
            for provider, duration in (("openrouter", 1), ("vercel-ai-gateway", 2)):
                workers.append(
                    WorkerResult(
                        jobs[0],
                        0,
                        {
                            "harness_version": 5,
                            "scenario": "incident",
                            "scenario_version": 1,
                            "model": "same/model",
                            "provider": provider,
                            "reward": 1,
                            "agent_duration_seconds": duration,
                        },
                        None,
                    )
                )
            summary = build_summary(
                workers,
                started_at="2026-08-07T00:00:00Z",
                benchmark={"suite": "test"},
            )

        self.assertEqual(
            {(row["provider"], row["model"]) for row in summary["by_model"]},
            {("openrouter", "same/model"), ("vercel-ai-gateway", "same/model")},
        )

    def test_summary_counts_durable_repairs_left_by_timed_out_agents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            jobs = build_jobs(
                scenarios=["001-nginx-502-host"],
                models=["slow/model"],
                attempts=1,
                base_port=23000,
                matrix_dir=Path(temporary),
            )
            result = {
                "harness_version": 14,
                "scenario": jobs[0].scenario,
                "scenario_version": 1,
                "model": jobs[0].model,
                "reward": 0,
                "trial_status": "evaluated",
                "failure_category": "agent_timeout",
                "agent_duration_seconds": 900,
                "verification": {
                    "immediate_http": True,
                    "service_restart": True,
                    "host_reboot": True,
                    "after_agent_timeout": {
                        "durable_repair": True,
                        "failure": None,
                        "failure_category": None,
                    },
                },
            }
            summary = build_summary(
                [WorkerResult(jobs[0], 1, result, None)],
                started_at="2026-08-11T00:00:00Z",
                benchmark={"suite": "test"},
            )

        self.assertEqual(summary["totals"]["passed"], 0)
        self.assertEqual(summary["totals"]["failed"], 1)
        self.assertEqual(summary["totals"]["durable_repairs_after_timeout"], 1)

    def test_summary_excludes_unavailable_trials_from_pass_rate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            jobs = build_jobs(
                scenarios=["014-missing-rails-migration"],
                models=["pass/model", "unavailable/model"],
                attempts=1,
                base_port=23000,
                matrix_dir=root,
            )
            passed = {
                "harness_version": 5,
                "scenario": jobs[0].scenario,
                "scenario_version": 2,
                "model": jobs[0].model,
                "reward": 1,
                "trial_status": "evaluated",
                "failure_category": None,
                "agent_duration_seconds": 120,
                "usage": {"input_tokens": 100, "cache_read_tokens": 271481,
                          "cache_creation_tokens": 34790, "cost_usd": 0.01},
                "recording": {
                    "total_duration_ms": 110_000,
                    "model_rounds": [
                        {"duration_ms": 30_000},
                        {"duration_ms": 40_000},
                    ],
                    "tools": [
                        {
                            "read_only": True,
                            "started_after_ms": 25_000,
                            "duration_ms": 5_000,
                        },
                        {
                            "read_only": False,
                            "started_after_ms": 75_000,
                            "duration_ms": 10_000,
                        },
                    ],
                },
            }
            unavailable = {
                "harness_version": 5,
                "scenario": jobs[1].scenario,
                "scenario_version": 2,
                "model": jobs[1].model,
                "reward": 0,
                "trial_status": "unavailable",
                "failure_category": "provider_unavailable",
                "agent_duration_seconds": 4,
                "usage": {"input_tokens": 0, "cost_usd": None},
            }
            workers = [
                WorkerResult(jobs[0], 0, passed, None),
                WorkerResult(jobs[1], 1, unavailable, None),
            ]
            summary = build_summary(
                workers,
                started_at="2026-08-08T00:00:00Z",
                benchmark={"suite": "test"},
            )

        self.assertEqual(summary["totals"]["trials"], 2)
        self.assertEqual(summary["totals"]["evaluated"], 1)
        self.assertEqual(summary["totals"]["unavailable"], 1)
        self.assertEqual(summary["totals"]["passed"], 1)
        self.assertEqual(summary["totals"]["failed"], 0)
        self.assertEqual(summary["totals"]["pass_rate"], 1.0)
        self.assertEqual(summary["totals"]["median_duration_seconds"], 120)
        self.assertEqual(summary["totals"]["recording_reported_trials"], 1)
        self.assertEqual(summary["totals"]["median_model_rounds"], 2)
        self.assertEqual(summary["totals"]["median_model_duration_seconds"], 70)
        self.assertEqual(summary["totals"]["cache_read_tokens"], 271481)
        self.assertEqual(summary["totals"]["cache_creation_tokens"], 34790)
        self.assertEqual(summary["totals"]["cache_creation_reported_trials"], 1)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            print_summary(summary, Path("summary.json"))
        rendered = output.getvalue()
        for label in ("input(reported)", "cache read", "cache write", "round time",
                      "271,481", "34,790", "not pure inference", "Do not add"):
            self.assertIn(label, rendered)
        self.assertNotIn("model time", rendered)
        self.assertEqual(summary["totals"]["median_tool_calls"], 2)
        self.assertEqual(summary["totals"]["median_tool_duration_seconds"], 15)
        self.assertEqual(
            summary["totals"]["median_first_non_read_only_tool_seconds"], 75
        )
        self.assertEqual(
            summary["totals"]["median_post_first_non_read_only_seconds"], 35
        )
        self.assertEqual(summary["failure_categories"], [])
        self.assertEqual(
            summary["unavailable_categories"],
            [{"category": "provider_unavailable", "count": 1}],
        )
        unavailable_row = next(
            row for row in summary["by_model"] if row["model"] == "unavailable/model"
        )
        self.assertEqual(unavailable_row["evaluated"], 0)
        self.assertEqual(unavailable_row["unavailable"], 1)
        self.assertIsNone(unavailable_row["pass_rate"])
        self.assertIsNone(unavailable_row["median_duration_seconds"])

    def test_worker_accepts_nonzero_evaluation_with_result(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runner = root / "fake-runner.sh"
            runner.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
output=""
model="oracle"
scenario=""
agent_timeout=""
reasoning_effort=""
while (( $# > 0 )); do
  case "$1" in
    --output-dir) output="$2"; shift 2 ;;
    --model) model="$2"; shift 2 ;;
    --scenario) scenario="$2"; shift 2 ;;
    --agent-timeout-seconds) agent_timeout="$2"; shift 2 ;;
    --reasoning-effort) reasoning_effort="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$output"
python - "$output/result.json" "$scenario" "$model" "$agent_timeout" "$reasoning_effort" <<'PY'
import json, pathlib, sys
path = pathlib.Path(sys.argv[1])
result = {
    "harness_version": 5,
    "scenario": sys.argv[2],
    "scenario_version": 2,
    "model": sys.argv[3],
    "reward": 0,
    "failure_category": "backlog_not_recovered",
    "test_agent_timeout_seconds": int(sys.argv[4]),
    "reasoning_effort": sys.argv[5] or None,
}
path.write_text(json.dumps(result))
PY
exit 1
"""
            )
            job = Job(
                run_id="test-run",
                scenario="013-sidekiq-wrong-redis",
                model="vendor/model",
                attempt=1,
                ssh_port=23000,
                http_port=23001,
                output_dir=root / "run",
                log_file=root / "run.log",
                reasoning_effort="low",
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                results = asyncio.run(
                    run_jobs(
                        [job],
                        runner=runner,
                        environment={},
                        concurrency=1,
                        agent_timeout_seconds=321,
                    )
                )

        self.assertEqual(results[0].exit_code, 1)
        self.assertIsNotNone(results[0].result)
        self.assertIsNone(results[0].error)
        self.assertEqual(results[0].result["test_agent_timeout_seconds"], 321)
        self.assertEqual(results[0].result["reasoning_effort"], "low")
        self.assertIn("[matrix] starting 1 of 1: test-run", output.getvalue())
        self.assertIn(
            "[matrix] completed 1 of 1: failed test-run (backlog_not_recovered)",
            output.getvalue(),
        )

    def test_worker_passes_custom_agent_contract_options(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runner = root / "fake-runner.sh"
            runner.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
output=""
model=""
scenario=""
adapter=""
payload=""
config=""
env_file=""
agent_name=""
scenario_packs=""
while (( $# > 0 )); do
  case "$1" in
    --output-dir) output="$2"; shift 2 ;;
    --model) model="$2"; shift 2 ;;
    --scenario) scenario="$2"; shift 2 ;;
    --agent-adapter) adapter="$2"; shift 2 ;;
    --agent-payload) payload="$2"; shift 2 ;;
    --agent-config) config="$2"; shift 2 ;;
    --agent-env-file) env_file="$2"; shift 2 ;;
    --agent-name) agent_name="$2"; shift 2 ;;
    --scenario-pack) scenario_packs="${scenario_packs}${scenario_packs:+,}$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$output"
python - "$output/result.json" "$scenario" "$model" "$adapter" "$payload" "$env_file" "$agent_name" "$scenario_packs" "$config" <<'PY'
import json, pathlib, sys
path = pathlib.Path(sys.argv[1])
path.write_text(json.dumps({
    "harness_version": 5,
    "scenario": sys.argv[2],
    "scenario_version": 2,
    "model": sys.argv[3],
    "reward": 1,
    "adapter_args": sys.argv[4:8],
    "scenario_packs": sys.argv[8].split(","),
    "agent_config": sys.argv[9],
}))
PY
"""
            )
            job = Job(
                run_id="adapter-run",
                scenario="013-sidekiq-wrong-redis",
                model="vendor/model",
                attempt=1,
                ssh_port=23000,
                http_port=23001,
                output_dir=root / "run",
                log_file=root / "run.log",
            )
            adapter = root / "adapter"
            payload = root / "payload"
            env_file = root / "agent.env"
            results = asyncio.run(
                run_jobs(
                    [job],
                    runner=runner,
                    environment={},
                    concurrency=1,
                    agent_adapter=adapter,
                    agent_payload=payload,
                    agent_config=root / "config.json",
                    agent_env_file=env_file,
                    agent_name="my-agent",
                    scenario_pack_dirs=[root / "pack-a", root / "pack-b"],
                )
            )

        self.assertEqual(
            results[0].result["adapter_args"],
            [str(adapter), str(payload), str(env_file), "my-agent"],
        )
        self.assertEqual(results[0].result["agent_config"], str(root / "config.json"))
        self.assertEqual(
            results[0].result["scenario_packs"],
            [str(root / "pack-a"), str(root / "pack-b")],
        )

    def test_slugify_model_id(self) -> None:
        self.assertEqual(slugify("OpenAI/GPT-5.6 Luna"), "openai-gpt-5-6-luna")


if __name__ == "__main__":
    unittest.main()
