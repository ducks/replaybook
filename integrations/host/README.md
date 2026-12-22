# Host-native evaluation

## Managed benchmark sessions

From the repository, use the session launcher for detached runs and progress
without writing controller scripts:

```sh
./replaybook-bench start my-core-profile
./replaybook-bench status
./replaybook-bench watch
./replaybook-bench list
```

`status` and `watch` also accept an existing matrix directory, so they can
inspect runs started directly with `run_host_matrix.py`. The default target
is the newest session or host matrix. `status --json` returns structured data.
The watcher shows validated result counts, failure categories, completed-trial
known spend, and active log activity; it does not read private reasoning or
contact the model provider. An unmanaged matrix has no verified worker
liveness, which is stated explicitly. Ctrl-C closes only the watcher.

Profiles live in `$XDG_CONFIG_HOME/replaybook/sessions.json` (default
`~/.config/replaybook/sessions.json`), outside the source tree. Define the
matrix arguments once:

```json
{
  "schema_version": 1,
  "profiles": {
    "my-core-profile": {
      "args": [
        "--benchmark", "/path/to/scenario-pack/benchmark-core.toml",
        "--models", "provider/model-id",
        "--agent-provider", "provider",
        "--concurrency", "2",
        "--base-port", "33000"
      ],
      "environment": {}
    }
  }
}
```

Arguments are passed directly to the existing matrix runner without a shell;
relative matrix paths are resolved from the repository. Credentials stay in
the shell environment or the existing authentication store. The optional
profile `environment` accepts only public transport settings:
`REPLAYBOOK_CLAUX_AUTH_BINARY`, `REPLAYBOOK_PROVIDER_ROUTES`,
`REPLAYBOOK_OPENAI_UPSTREAM`, and `REPLAYBOOK_OPENAI_PROXY_PATH`.

Queue another profile after a session or matrix completes:

```sh
./replaybook-bench start next-profile --after jobs/host-matrix-example
./replaybook-bench resume SESSION --retry-unavailable
```

A queued run waits for complete, evaluated results, including scored failures;
an incomplete prerequisite does not launch the next run. Sessions keep their
profile and route settings under `jobs/sessions/` and detach from the terminal.
When a queued run starts, the matrix runner performs its normal preflight and
freezes execution artifacts. Resume uses that existing matrix's snapshot,
preserves concurrency, and skips valid results. Worker identity includes its
process start time so a dead worker or reused PID is reported correctly.
Custom adapters reuse their configured environment-file path on resume; pass
`resume SESSION --agent-env-file PATH` to supply a matching replacement file.
The matrix runner verifies its original credential-file hash before execution.
This is a local host session manager, not a system service or reboot daemon.

Use `--config PATH` and `--jobs-dir PATH` before the subcommand to override
the configuration and artifact roots. `controller.log` in each session retains
runner output and startup errors. Operator profiles supply all model IDs and
provider choices; the session manager contains no model catalog.

### Frozen comparison baselines

Freeze a development profile before comparing models:

```sh
./replaybook-bench freeze development-core --name core-20261024
```

The source profile must specify a benchmark manifest, provider, and an explicit
Claux binary or custom adapter. Freezing copies the controller, scenario pack,
manifest, and agent artifacts into
`~/.local/share/replaybook/cohorts/core-20261024` (or `--cohorts-dir`). It launches
no trials. Use a new name when deliberately promoting a newer build.

Point comparison profiles at that directory:

```json
{
  "cohort": "/absolute/path/to/cohorts/core-20261024",
  "args": ["--models", "provider/model-id", "--reasoning-efforts", "high",
           "--concurrency", "2", "--base-port", "33000"],
  "environment": {}
}
```

Every start, queued launch, and resume verifies the frozen files and settings.
Development changes to Claux, Replaybook, or the source scenarios do not affect
these runs. Models, reasoning effort, ports, concurrency, scenario selection,
and credential-file paths remain per-run options. Scenario subsets still have
their own result coverage; freezing does not relax publication compatibility.
Keep reasoning configurations visible when reporting comparisons.

New cohorts freeze the provider protocol for every adapter. Frozen cohorts reject
model-keyed route maps so adding a model does not change the hashed harness.
An explicit model route still takes precedence in development runs. Credentials
and authentication helpers remain outside the frozen artifacts. Custom Claux
binaries are recorded by hash rather than labeled as an official release.
Existing results retain their original snapshots and compatibility boundaries.

This integration evaluates an infrastructure agent on a real disposable Linux
host. The agent does not receive a Docker socket and does not manage sibling
containers.

The local controller builds and boots a scenario-selected NixOS VM. Five
scenarios are currently available:

- `001-nginx-502-host`: Nginx points at the wrong backend port.
- `013-sidekiq-wrong-redis`: a healthy Ruby web service enqueues checkout
  confirmation jobs into Redis database 0 while Sidekiq watches database 1.
  Successful jobs write a durable completion record to PostgreSQL. Its verifier
  requires both new jobs and the pre-existing backlog to complete, so deleting
  or abandoning queued work does not pass.
- `014-missing-rails-migration`: a deployed Ruby worker expects a PostgreSQL
  column from a migration that was shipped but never applied. The verifier
  requires the migration record, the schema change, retry recovery for the
  exact pre-existing jobs, and one execution of every new job.
- `015-sidekiq-poison-pill`: one poison payload blocks Sidekiq's only worker
  thread. The verifier requires the poison job to be quarantined, the valid
  backlog to be recovered, and future poison work to stop blocking valid jobs.
- `016-rails-pool-exhaustion`: four Puma threads share an undersized
  ActiveRecord pool. The verifier requires failed checkouts to be recovered
  and concurrent traffic to succeed after restart and reboot.

Each scenario supplies its NixOS topology, incident instruction, reference
repair, broken-state preflight, and external verifier. The controller verifies
the repair through the user-facing HTTP boundary. Model VMs never receive the
reference repair or verifier. The runner only copies the reference repair into
the VM for an explicit `--oracle` run and asserts that it is absent before
starting an agent adapter.

## Build a scenario with the skill

Replaybook ships a Codex skill for turning an operational failure into a
host-native scenario with a durable verifier, oracle repair, controller-owned
state, failure categories, and leak checks. Install it from a clone:

```sh
mkdir -p ~/.codex/skills
ln -s "$(pwd)/skills/replaybook-build-scenario" \
  ~/.codex/skills/replaybook-build-scenario
```

Then ask Codex:

```text
Use $replaybook-build-scenario to build a scenario for <incident>.
```

The skill includes declarative scenario templates and a static validator. It
requires an oracle run before any paid model matrix and treats restart and
reboot survival, backlog preservation, and benchmark leak review as part of
scenario correctness.

## Declarative scenario lifecycle

New host scenarios can define their lifecycle in `scenario.toml`. The typed
manifest contains scenario version and topology metadata plus ordered
`preflight` and `verify` steps. The generic phase runner currently supports:

- `wait_http`: poll an HTTP assertion with bounded request and phase timeouts.
- `concurrent_http`: generate controller-owned IDs, issue bounded concurrent
  requests, assert a success range, and persist all or failed IDs.
- `replay_http`: retry exact IDs from controller state and require recovery.

Each assertion can name its own `failure_category`. On failure, the phase
runner writes structured `phase-failure.json`; adding a scenario category no
longer requires assigning another shell exit code in the host runner.

All bundled host-native scenarios are fully declarative. Their preflight and
verifier behavior is represented entirely by manifest steps. Legacy
`scenario.conf`, `preflight.sh`, and `verify.sh` hooks remain supported for
external scenarios that have not migrated yet.

### Image evidence

A declarative scenario can attach controller-selected visual evidence to the
agent's initial prompt:

```toml
[scenario]
version = 1
nixos_config = "nixos.nix"
instruction = "instruction.md"
oracle = "oracle.sh"
required_services = ["example.service"]
restart_services = ["example.service"]
image_artifacts = ["evidence/topology.png", "evidence/dashboard.webp"]
```

Paths must be unique, safe relative paths within the scenario directory.
Replaybook supports at most eight PNG, JPEG, GIF, or WebP files, each no larger
than 10 MiB. It copies only the declared files into the disposable VM, records
their scenario-relative names in the result, and adds their names to the
runtime instruction. Existing scenarios without `image_artifacts` behave
unchanged.

The bundled Claux, OpenCode, and Codex adapters pass these files through their
native image/file attachment flags. Custom adapters receive
`REPLAYBOOK_IMAGE_ARTIFACTS_FILE`, a JSON array of `{name, path}` objects whose
paths point at controller-staged files inside the VM. An adapter that cannot
accept images should fail explicitly rather than silently converting a visual
scenario into a text-only run.

### Guest image leak audit

Declarative scenarios can reject answer-shaped text that accidentally reaches
the built VM:

```toml
[guest_leak_audit]
forbidden_strings = ["partial rollout", "intentionally wrong redis database"]
scan_paths = ["/etc/replaybook", "/var/lib/checkout"]
```

After the services become ready and before preflight or agent staging, the
controller scans systemd metadata, guest filesystem names and symlink targets,
Nix store entry names, and file contents beneath `scan_paths`. Forbidden
strings remain controller-side. A match aborts the trial without revealing the
matched text to the guest or recording it in the result. Real operational
evidence, such as a connection-refused log containing the configured port,
should not be forbidden. Labels that explain the diagnosis should be.

## External scenario packs

Host incidents can live outside the Replaybook repository. A scenario pack is
a directory containing `replaybook-pack.toml` and one directory per scenario:

```text
company-incidents/
  replaybook-pack.toml
  database-failover/
    scenario.toml
    nixos.nix
    instruction.md
    oracle.sh
```

The pack manifest gives the source a stable identity and independently
versioned release:

```toml
[pack]
id = "example/company-incidents"
version = "20260809.0.0"
```

Select it for a single run or a matrix with `--scenario-pack`:

```sh
integrations/host/run-host-native.sh \
  --scenario-pack ../company-incidents \
  --scenario database-failover \
  --oracle

python integrations/host/run_host_matrix.py \
  --scenario-pack ../company-incidents \
  --scenario database-failover \
  --models deepseek/deepseek-v4-flash-0731 \
  --attempts 3
```

Repeat `--scenario-pack` to combine packs with distinct scenario IDs. Supplying
any pack replaces the bundled default for that command. Replaybook rejects
duplicate pack or scenario IDs and records the selected pack ID and version in
the matrix metadata. The benchmark publisher refuses to combine results from
different pack revisions.

The selected harness runs directly as root on that VM and investigates with
normal Linux tools such as `systemctl`, `journalctl`, `ps`, `ss`, and the
filesystem. The controller remains outside the incident host and verifies the
HTTP endpoint after the repair, after restarting both services, and after
rebooting the entire VM. The VM itself is the disposable security boundary.

The host credential proxy works across adapters.
Replaybook keeps the key in a host-side forwarding proxy and exposes only a
localhost endpoint plus a non-secret placeholder token inside the VM. The
proxy replaces the placeholder authorization header before forwarding each
request. OpenRouter remains the default, while
`REPLAYBOOK_OPENAI_UPSTREAM` and `REPLAYBOOK_OPENAI_PROXY_PATH` select another
OpenAI-compatible endpoint. This prevents an agent running as root from
recovering the credential from files, child-process environments, or `/proc`.
Raw provider credentials never enter retained execution snapshots or
transcripts.

The credential proxy forwards available response bytes immediately, including
small SSE events and heartbeats; it does not wait for a full buffer. Older
snapshots buffered up to 64 KiB, which could trigger a client's idle timeout
even while its upstream was active. Keep those results separate from corrected
snapshots when investigating provider interruptions or timing.

For any host adapter, `--agent-provider openrouter` with the default
`openrouter.ai` upstream selects the OpenRouter route. Replaybook resolves
the route before starting the agent. It passes the protocol, a loopback
endpoint and a placeholder token through the common launcher. Claux preserves
OpenRouter reasoning history, effort and caching. Codex uses the Responses
endpoint. OpenCode uses its provider SDK with the local base URL. Supply the
pinned OpenCode definition for models outside its catalog. Support for a given
model and API still depends on the provider and client.

An explicit `REPLAYBOOK_PROVIDER_ROUTES` replaces the default map. The legacy
`REPLAYBOOK_CLAUX_PROVIDER_ROUTES` name is accepted when the new one is unset.
Set the map to `{}` for generic chat with older clients. A model entry takes
precedence over the wildcard in development runs. Other providers and
alternate upstream hosts keep their existing protocol defaults. Selecting
OpenRouter keeps the host proxy active even with a protocol override.
Direct runs without a provider label keep the generic protocol.
Matrices freeze the public route map in the hashed host-harness snapshot, so
later workers and resumes retain the same protocol even if the shell changes.

## Reference smoke test

Run the reference repair without model credentials:

```sh
integrations/host/run-host-native.sh --oracle
```

Run the Ruby and Sidekiq reference repair:

```sh
integrations/host/run-host-native.sh \
  --scenario 013-sidekiq-wrong-redis \
  --oracle
```

Run the missing migration reference repair:

```sh
integrations/host/run-host-native.sh \
  --scenario 014-missing-rails-migration \
  --oracle
```

## Run Claux

With `OPENROUTER_API_KEY` set:

```sh
integrations/host/run-host-native.sh \
  --scenario 013-sidekiq-wrong-redis \
  --agent-provider openrouter \
  --model deepseek/deepseek-v4-flash
```

For the bundled Claux adapter, Replaybook also accepts a credential saved by
Claux's OpenRouter OAuth flow:

```bash
claux auth login openrouter
python integrations/host/run_host_matrix.py \
  --scenario-pack ../replaybook-infra \
  --models z-ai/glm-5.3 \
  --attempts 1
```

Credential resolution prefers `REPLAYBOOK_OPENAI_API_KEY`, then
`OPENROUTER_API_KEY`, then `claux auth token openrouter`. Set
`REPLAYBOOK_CLAUX_AUTH_BINARY` when the authenticated Claux binary is not on
`PATH`. The resolved key remains in the host controller and credential proxy;
the VM receives only the existing `replaybook-proxy` placeholder.

For another OpenAI-compatible provider, set the generic credential, upstream,
and guest-visible API path. For example, an endpoint rooted at
`https://provider.example/agent/v1` uses:

```sh
REPLAYBOOK_OPENAI_API_KEY="$PROVIDER_API_KEY" \
REPLAYBOOK_OPENAI_UPSTREAM="https://provider.example/agent" \
REPLAYBOOK_OPENAI_PROXY_PATH="/v1" \
integrations/host/run-host-native.sh \
  --scenario 013-sidekiq-wrong-redis \
  --model provider-model-id
```

Gateways that expose different wire protocols per model can declare those
routes as a JSON object. Unlisted models continue to use Chat Completions; the
other supported values are `openrouter`, `responses` and `anthropic`. This keeps endpoint
routing in benchmark configuration rather than model-specific engine code:

```sh
REPLAYBOOK_PROVIDER_ROUTES='{
  "gpt-5.6-luna": "responses",
  "minimax-m3": "anthropic",
  "qwen3.8-max": "anthropic"
}' \
REPLAYBOOK_OPENAI_API_KEY="$PROVIDER_API_KEY" \
REPLAYBOOK_OPENAI_UPSTREAM="https://provider.example/agent" \
REPLAYBOOK_OPENAI_PROXY_PATH="/v1" \
integrations/host/run-host-native.sh \
  --scenario 013-sidekiq-wrong-redis \
  --model gpt-5.6-luna
```

Use `--ssh-port` and `--http-port` when running workers concurrently. Set
`REPLAYBOOK_HOST_CLAUX_BINARY` to bake a local binary into the guest instead of
using the cached default release. Replaybook downloads each pinned Claux release
once on the host and includes it in the immutable guest closure. Claux receives
900 seconds by default;
override it with `--agent-timeout-seconds`.

The pinned release and its SHA-256 digest live together in
`claux-release.json`, shared by the host runner, matrix metadata, and Harbor
adapter default. The file is included in execution snapshots. Update both
values together; a bump starts a new benchmark
cohort. Downloads and cached binaries are verified against that digest before
they enter a guest. To run another release, set `REPLAYBOOK_HOST_CLAUX_RELEASE`
and either `REPLAYBOOK_HOST_CLAUX_SHA256` or rely on the `SHA256SUMS` file
that Claux publishes with each release; a release with neither is refused.

Cold VM builds get 300 seconds to expose SSH. The credential proxy and reverse
tunnel each get 30 seconds. The SSH command that requests a host reboot gets 15
seconds before Replaybook proceeds to its bounded shutdown and readiness
polls. Override those host-side windows with `REPLAYBOOK_HOST_VM_READY_TIMEOUT`,
`REPLAYBOOK_HOST_REBOOT_COMMAND_TIMEOUT`, and
`REPLAYBOOK_HOST_PROXY_READY_TIMEOUT`.

Interrupted matrices normally resume through their frozen controller. When a
controller-only infrastructure fix must apply to pending trials, add
`--refresh-controller`. Replaybook still uses the frozen scenario packs and
reports every harness version present in the combined results.

## Run another harness

Replaybook owns the incident VM, instruction, lifecycle, and verification. An
agent adapter owns only the translation between Replaybook's contract and a
particular harness CLI. Supply an executable adapter and, when useful, a
harness binary or other artifact:

```sh
integrations/host/run-host-native.sh \
  --scenario 013-sidekiq-wrong-redis \
  --model vendor/model \
  --agent-adapter ./run-my-agent.sh \
  --agent-payload ./my-agent \
  --agent-env-file ./my-agent.env \
  --agent-name my-agent \
  --agent-provider vercel-ai-gateway
```

The adapter runs as root with `/root` as its working directory. Replaybook
exports:

- `REPLAYBOOK_INSTRUCTION_FILE`: incident prompt written by the scenario.
- `REPLAYBOOK_MODEL`: the scheduled model identifier.
- `REPLAYBOOK_WORKSPACE`: the host workspace, currently `/root`.
- `REPLAYBOOK_RESULT_FILE`: required normalized result path.
- `REPLAYBOOK_TRANSCRIPT_FILE`: optional transcript path.
- `REPLAYBOOK_AGENT_PAYLOAD`: optional staged payload path.
- `REPLAYBOOK_EVAL_ROOT`: private evaluation directory inside the VM.
- `REPLAYBOOK_AGENT_PROVIDER` identifies the invocation's upstream provider.
- `REPLAYBOOK_AGENT_PROTOCOL` contains the resolved provider protocol for this model.
- `REPLAYBOOK_PROVIDER_BASE_URL` points to the local credential proxy when active.
  The launcher also sets `OPENAI_BASE_URL` and `REPLAYBOOK_OPENAI_BASE_URL`
  plus placeholder `OPENAI_API_KEY` and `OPENROUTER_API_KEY` values.

The adapter must write a JSON object to `REPLAYBOOK_RESULT_FILE` containing
`schema_version: 1`, the configured harness name, and the scheduled `model`.
It may also report `result`, `outcome`, and `usage`; Replaybook copies `usage`
into the verified trial result and aggregates token and cost fields when they
are available. A transcript is optional and remains harness-defined JSON.

Use `--agent-provider` (also accepted as `--provider`) to identify the
invocation's upstream provider or gateway, such as `openrouter`, `opencode-go`,
or `vercel-ai-gateway`. The flag is required for model runs (oracle runs are
the only exception). The label is recorded on every trial and included in
summary and release grouping, so the same model routed through different
providers remains in separate lanes. The provider and upstream determine
the default route for every adapter.

The environment file is copied with mode 0600, sourced, and unlinked before the
adapter starts. It should contain shell assignments required by that harness.
The resulting values remain in the adapter process environment, so custom
adapters are responsible for preventing their tools from exposing secrets.
For OpenRouter, keep credentials on the host and omit the agent environment
file unless the adapter needs other settings. Custom adapters using other
routes keep their native authentication. The built-in adapter continues to
use the host proxy for alternate OpenAI-compatible endpoints.

Credential helpers place disposable OpenCode and Codex environment files in
`XDG_RUNTIME_DIR` when it is available, rather than a shared temporary
directory. Audit retained artifacts without printing credential contents:

```sh
python integrations/host/credential_lifecycle.py scan
```

If a job archive must be scrubbed, use the explicit confirmation flag. This
redacts OpenRouter key-shaped strings in job files and removes only the known
disposable environment files in the selected runtime directory:

```sh
python integrations/host/credential_lifecycle.py scrub \
  --remove-env-files --yes
```

Rotate any provider key that was previously written into a retained artifact;
the scrubber cannot invalidate a credential at its provider.

### OpenCode

Model definitions are runtime configuration owned by the benchmark operator.
Keep them outside the Replaybook source tree, for example under
`$XDG_CONFIG_HOME/replaybook/models/` (default `~/.config/replaybook/models/`).
Replaybook does not ship or automatically discover a provider/model catalog.
For reproducible model resolution, explicitly pass the desired definition file:

```sh
--agent-config "${XDG_CONFIG_HOME:-$HOME/.config}/replaybook/models/opencode-go.json"
```

The configuration uses `schema_version: 1` and a `providers` object keyed by
provider ID. Each provider supplies `base_url` and a `models` object keyed by
exact model ID. Each model declares its `id`, `provider.npm` SDK, `tool_call`,
`limit`, and optional capabilities/cost metadata. Endpoints and SDKs come only
from this file, not model-specific adapter branches. Never put credentials in
this public configuration; keep them in the scoped environment file.

Populate this file with the provider/model definitions you intend to benchmark.
Model IDs, endpoints, SDKs, limits, capabilities, and prices are configuration
data; adding a model does not require changing Replaybook. Keep provenance and
the date of review in the configuration. For subscription providers, prices
may describe quota consumption rather than incremental cash spend.

Check a model against an isolated, empty cache without credentials or inference:

```sh
bash integrations/host/adapters/opencode.sh --preflight \
  "${XDG_CONFIG_HOME:-$HOME/.config}/replaybook/models/opencode-go.json" \
  "$model" /absolute/path/to/opencode
```

The matrix validates every selected model before launching workers; the direct
host runner validates before building a VM. A missing definition or rejected
OpenCode configuration fails closed. The configuration is copied and hashed in
the execution snapshot, checked on resume, and staged into the guest. Model
catalog fetching is disabled for configured runs. Resume uses the frozen config,
not an edited source file; use a new matrix to change definitions. Older runs
without `--agent-config` retain catalog-based behavior.

This is a generic custom-adapter contract: `--agent-config` supplies a public
file, invokes `ADAPTER --preflight CONFIG MODEL PAYLOAD`, and exposes the guest
copy as `REPLAYBOOK_AGENT_CONFIG`. Adapters interpret their own config schema.

The bundled OpenCode adapter runs an installed OpenCode CLI in pure JSON mode,
isolates its configuration and data inside the disposable evaluation root, and
normalizes text, token classes, subscription quota usage, outcome, transcript,
and model-round timing. It never copies unrelated OpenCode provider credentials.

Authenticate OpenCode Go locally, then prepare a scoped mode-0600 environment
file and stage the OpenCode binary as the harness payload. Set `model` to a
fully qualified ID defined in your configuration (for example,
`opencode-go/your-model-id`):

```sh
opencode auth login
opencode_env="$(integrations/host/prepare-opencode-env.sh)"
python integrations/host/run_host_matrix.py \
  --scenario 001-nginx-502-host \
  --models "$model" \
  --reasoning-efforts high \
  --agent-provider opencode-go \
  --agent-adapter integrations/host/adapters/opencode.sh \
  --agent-config "${XDG_CONFIG_HOME:-$HOME/.config}/replaybook/models/opencode-go.json" \
  --agent-payload "$(command -v opencode)" \
  --agent-env-file "$opencode_env" \
  --agent-name opencode \
  --attempts 1 \
  --concurrency 1
```

OpenCode Go reports a dollar-denominated quota value for each request. The
adapter preserves that as `subscription_usage_usd` while deliberately leaving
`cost_usd` unavailable: a subscription-backed run did not incur that amount as
an incremental cash charge. Benchmark compatibility already includes the agent
adapter and harness identity, so OpenCode results cannot silently aggregate
with Claux results for the same scenario.

Host boot, reboot, and service-readiness checks use wall-clock deadlines, so
repeated SSH connection attempts cannot extend a failed trial indefinitely.
When Claux supports graceful one-shot signal cancellation, an agent timeout
also preserves its partial messages, tool trace, token usage, and known cost.

## Run a model matrix

Replaybook also ships a
[`replaybook-run-benchmark`](../../skills/replaybook-run-benchmark/SKILL.md)
skill for planning a matrix, checking host capacity, generating Bash or
Nushell-safe commands, resuming interrupted runs, interpreting failures, and
publishing compatible results. Install it from a clone:

```sh
mkdir -p ~/.codex/skills
ln -s "$(pwd)/skills/replaybook-run-benchmark" \
  ~/.codex/skills/replaybook-run-benchmark
```

Then ask Codex:

```text
Use $replaybook-run-benchmark to run and interpret this benchmark.
```

The Python matrix runner schedules multiple models and attempts while the Bash
runner remains the single-worker primitive:

```sh
python integrations/host/run_host_matrix.py \
  --scenario 013-sidekiq-wrong-redis \
  --models \
    deepseek/deepseek-v4-flash \
    poolside/laguna-s-2.1 \
    openai/gpt-5.6-luna \
    minimax/minimax-m3 \
  --reasoning-efforts low high \
  --attempts 3 \
  --concurrency 2
```

The matrix runner accepts the same `--agent-adapter`, `--agent-payload`,
`--agent-env-file`, and `--agent-name` options. One matrix evaluates one
harness across any number of scenarios, models, reasoning efforts, and attempts.
Reasoning effort is supported by the bundled Claux adapter and is recorded in
run IDs, individual results, summary tables, and benchmark metadata. Custom
adapters remain responsible for defining their own configuration dimensions.
Worker logs show
both launch position and completed progress, such as `starting 3 of 15` and
`completed 1 of 15`, so long concurrent matrices remain easy to track.

Before creating an execution snapshot or launching a VM, the matrix runner now
runs a blocking host preflight over the exact scheduled port set and requested
concurrency. It verifies Linux/KVM access, required commands, the SSH key pair,
readable Nix storage, writable VM-work/output filesystems, aggregated free-disk
reservations, available memory, and the open-file limit. CPU pressure and
already-running Replaybook VMs are reported as warnings. The complete
machine-readable report is retained as `preflight.json` in the matrix
directory; a failed preflight leaves that report behind but launches no trials.

If a matrix is interrupted, resume it in place:

```sh
python integrations/host/run_host_matrix.py \
  --resume jobs/host-matrix-2026-08-11__18-47-25.10fa16 \
  --concurrency 2
```

Resume reconstructs the complete job plan from `benchmark.json`, verifies the
saved harness and scenario-pack hashes, keeps every identity-matching
`result.json`, removes partial output only for unfinished jobs, and schedules
the remainder on their original port assignments. The final summary covers the
whole matrix, not only the resumed workers. A custom adapter whose original
matrix used `--agent-env-file` must supply that file again; Replaybook verifies
its hash without retaining the secret-bearing file.
Each resume also records a timestamped `preflight-resume-*.json` before it
archives unavailable results or removes partial output, so a capacity or port
failure cannot mutate the retained matrix.

Unavailable trials are retained by default. To archive their existing
artifacts and retry only those cells in place:

```sh
python integrations/host/run_host_matrix.py \
  --resume jobs/host-matrix-2026-08-11__18-47-25.10fa16 \
  --retry-unavailable \
  --concurrency 2
```

The previous run directory and log are moved under the matrix's `retries/`
directory before the replacement trial starts.

## Run an executable benchmark manifest

A benchmark repository can freeze its tier, scenario pack, scenario versions,
attempt count, timeout, verification policy, and required host harness in a
`benchmark.toml`. Supported tiers are `smoke`, `core`, `full`, and `frontier`.
Stable subset benchmarks may omit `pack.version`. Their identity remains tied
to the declared pack ID and the execution snapshot hashes of every selected
scenario, so adding or changing an unselected scenario does not invalidate the
benchmark. Keep `pack.version` for manifests intended to freeze a complete
pack release.
Run that controlled experiment without repeating its matrix dimensions on the
command line:

```sh
python integrations/host/run_host_matrix.py \
  --benchmark ../replaybook-infra/benchmark.toml \
  --models deepseek/deepseek-v4-flash-0731 \
  --concurrency 2
```

The submitting user still chooses the model, reasoning effort, adapter,
credentials, concurrency, and output directory. `--scenario` may select a
declared subset without losing the benchmark identity, tier, or pinned attempt
count. Replaybook rejects undeclared scenarios and rejects `--scenario-pack`,
`--attempts`, or `--agent-timeout-seconds` overrides when `--benchmark` is
present.

Validate the manifest, pack identity, scenario versions, and required harness
without starting a VM:

```sh
python integrations/host/run_host_matrix.py \
  --benchmark ../replaybook-infra/benchmark.toml \
  --check
```

Run each benchmark scenario once with its controller-only reference repair:

```sh
python integrations/host/run_host_matrix.py \
  --benchmark ../replaybook-infra/benchmark.toml \
  --oracle
```

Every generated matrix records the benchmark ID, version, tier, and manifest
hash. The publisher treats the tier and manifest identity as part of benchmark
compatibility, so cross-tier results and results from modified manifests cannot
be silently combined. Older manifests without a tier remain readable as
unclassified historical evidence.

### Plan missing coverage

Generate the smallest set of rectangular matrices needed to fill the current
published coverage fleet for a benchmark:

```sh
python -m integrations.host.benchmark_plan \
  --benchmark ../replaybook-infra/benchmark.toml \
  --concurrency 2 \
  --base-port 28000
```

The planner compares each model, reasoning effort, scenario version, tier,
attempt count, timeout, host harness, and scenario-pack identity against the
stable `benchmark-data/coverage.json` API. Evaluated failures count as evidence;
unavailable trials do not. An incomplete cell is scheduled as a fresh pinned
cohort rather than being mixed into a statistically different attempt count.
Models with identical gaps are grouped into one matrix, and separate commands
receive non-overlapping port ranges.

Provider is part of the lane identity. If the coverage fleet contains the same
model through multiple providers, the planner keeps those cells separate and
emits one command per provider lane with a normalized `--agent-provider` label.
Use `--providers` to limit planning to one or more published provider labels;
without it, a model selected with `--models` expands to every matching provider
lane in the fleet. The provider flag records the lane; credentials and endpoint
routing still come from the selected adapter's environment.

Limit planning to an incoming model or temporary fleet:

```sh
python -m integrations.host.benchmark_plan \
  --benchmark ../replaybook-infra/benchmark-core.toml \
  --models z-ai/glm-5.3 stealth/ox-alpha \
  --reasoning-efforts high
```

Use `--format shell` for commands only or `--format json` for automation. The
generated commands use `--benchmark` plus its declared `--scenario` subset,
preserving the benchmark boundary while avoiding covered cells.

Include completed local work that has not been published yet:

```sh
python -m integrations.host.benchmark_plan \
  --benchmark ../replaybook-infra/benchmark.toml \
  --results jobs
```

`--results` accepts a matrix `summary.json`, a portable benchmark submission
bundle, or a directory containing summaries. It can be repeated. Replaybook
uses the largest complete compatible local cohort for each cell and does not
double-count evidence that has also been published.

Before launching its first worker, the matrix runner copies the host runner,
helper scripts, selected scenario packs, custom adapter, custom payload, and
local Claux binary into `execution-snapshot/` inside the matrix result
directory. Every worker executes those immutable copies. Switching branches or
editing a live scenario while a matrix runs cannot change later workers.

Scenario-pack snapshots exclude Git metadata and Python bytecode caches. The
full pack hash protects frozen execution and resume integrity, while separate
hashes for each selected scenario define result compatibility. Adding or
editing an unselected scenario therefore does not split an otherwise identical
cohort. Changing a selected scenario does. Pack versions and source Git commits
remain recorded as provenance without overriding those content-scoped hashes.

`benchmark.json` and `execution-snapshot/manifest.json` record SHA-256 hashes
for the staged harness, packs, and optional agent artifacts. Runtime environment
files are copied once into a temporary mode-0600 directory for the duration of
the matrix, hashed for compatibility, and deliberately excluded from retained
artifacts. The benchmark publisher refuses to combine matrices whose execution
snapshots differ.

## Explore local results

The result catalog turns retained host-matrix summaries into a rebuildable
SQLite index. The source `summary.json` files remain authoritative; the
database under `jobs/` is disposable and ignored by Git.

Import every supported host-native result in the local archive:

```sh
python -m integrations.host.result_catalog import jobs
```

Compare models on the newest exactly compatible cohort for a scenario:

```sh
python -m integrations.host.result_catalog compare \
  --scenario 024-discourse-interrupted-deploy
```

The comparison reports evaluated and unavailable trials separately, a Wilson
95 percent confidence interval, known spend, and cost per durable repair. Its
compatibility identity includes the selected scenario version and content
hash, host harness snapshot, benchmark manifest, adapter and payload hashes,
Claux release, and timeout. Full pack revisions remain provenance. Legacy
matrices without selected-scenario hashes retain whole-pack compatibility.
When the archive contains multiple cohorts, the command warns and uses the
newest one. List or select cohorts explicitly when investigating historical
changes:

```sh
python -m integrations.host.result_catalog compare \
  --scenario 024-discourse-interrupted-deploy \
  --list-cohorts

python -m integrations.host.result_catalog compare \
  --scenario 024-discourse-interrupted-deploy \
  --compatibility 3247657883e1
```

Re-importing a matrix updates its derived rows without duplicating trials.
Infrastructure failures are retained for audit but excluded from model pass
rates. Older isolated-container summaries use a different suite and are
reported as unsupported rather than mixed with host-native evidence.

## Publish benchmark results

The benchmark publisher imports one or more compatible matrix summaries into a
tracked DateVer snapshot, then generates the current site and Markdown record:

```sh
python integrations/host/publish_benchmarks.py import \
  --version 20260809.0.0 \
  --annotations benchmark-data/annotations/20260809.0.0.json \
  jobs/host-matrix-first/summary.json \
  jobs/host-matrix-second/summary.json
```

Compatible matrices may cover disjoint scenario slices. When selected-scenario
fingerprints are available, the publisher validates matching scenario content
independently and publishes their union while still requiring a complete
model-by-scenario cohort. Use repeatable `--model` options to exclude unrelated
lanes from a source matrix, such as an unavailable exploratory model:

```sh
python integrations/host/publish_benchmarks.py import \
  --version 20260822.0.0 \
  --model moonshotai/kimi-k3 \
  --model openai/gpt-5.6-luna \
  jobs/visual-topology/summary.json \
  jobs/visual-metrics/summary.json
```

Import also registers a release on the scores page when its manifest identity,
version/hash, tier, attempt count, timeout, controller version and complete lane
coverage match a frozen contract under benchmark-data/manifests/. Registration
is independent of pass rate: complete failing runs qualify too. Existing score
entries and labels are preserved, and repeated imports do not duplicate entries.
Unknown contracts and provisional coverage remain evidence-only; the scores
renderer still checks each lane before showing a headline score. No separate
scores.json edit is needed for a newly imported eligible release. Publication
still requires reviewing, committing and pushing the generated files.

Before combining results it requires the same suite, host harness, selected
scenario content, attempt count, agent timeout, and agent adapter. Claux
releases are part of that boundary only when Claux is the selected agent
harness.
Full scenario-pack revisions, source matrix names, and Replaybook commits
remain visible as provenance. The tracked release contains normalized result
data, not local paths, transcripts, credentials, or VM logs.

Rebuild generated files without the original `jobs/` directories:

```sh
python -m pip install -r requirements-site.txt
python integrations/host/publish_benchmarks.py build
```

The build also creates a sanitized public catalog at
`benchmark-data/catalog.json`, mirrors it into `docs/`, and generates the
interactive benchmark explorer. The explorer can drill into one published
DateVer release, scenario, or model without mixing incompatible releases.
Local paths, transcripts, credentials, and unpublished SQLite rows never enter
the public catalog.

Benchmark presentation lives under `site/templates/` with shared Jinja layout
and navigation, while `site/static/` contains source assets. The publisher
owns data validation and view-model construction, then renders committed
GitHub Pages output under `docs/`. Edit the site sources rather than generated
benchmark pages, rebuild, and commit both the source and generated output.

CI uses the corresponding `check` command to reject stale generated pages.
Importing a later DateVer release keeps earlier snapshots in the generated
history. Optional annotations provide display names, editorial observations,
and explicit post-run corrections with their original values and reasons. A
custom or subscription-backed cohort can also declare its public identity:

```json
{
  "agent_harness": {
    "id": "opencode",
    "label": "OpenCode",
    "version": null,
    "provider": "OpenCode Go",
    "billing": "subscription"
  }
}
```

The generated catalog exposes this object for every release. Legacy release
files are normalized at build time, so older Claux and custom-adapter evidence
remains readable without rewriting its results.

## Submit benchmark evidence

Completed matrices can be submitted without sharing the original `jobs/`
directory. Create a portable bundle from one or more compatible summaries:

```sh
python integrations/host/benchmark_submission.py bundle \
  --submitter your-github-name \
  --output /tmp/replaybook-benchmark.json \
  jobs/host-matrix-first/summary.json \
  jobs/host-matrix-second/summary.json
```

Bundle creation applies the publisher's matrix and compatibility checks,
normalizes each run, removes private artifact fields, redacts absolute paths in
diagnostic text, and hashes the complete evidence payload. Verify a bundle
without making external changes:

```sh
python integrations/host/benchmark_submission.py validate \
  /tmp/replaybook-benchmark.json
```

Submit it with an authenticated GitHub CLI:

```sh
gh auth login
python integrations/host/benchmark_submission.py submit \
  /tmp/replaybook-benchmark.json
```

`submit` requires a clean Replaybook checkout on the target base branch. It creates a
`benchmark-submission/<digest>` branch, commits the bundle under
`benchmark-submissions/`, uses the contributor's fork when they do not own the
target repository, pushes the branch, and opens a pull request against
`ducks/replaybook`. It does not upload transcripts, credentials, VM images, or
the original result directory.

The pull-request workflow independently verifies the content digest, every
matrix's completeness, frozen execution metadata, cross-matrix compatibility,
computed totals, and absence of absolute local paths. A valid PR is evidence,
not automatic publication. After provenance review, a maintainer can promote
the exact bundle into a DateVer release:

```sh
python integrations/host/benchmark_submission.py accept \
  benchmark-submissions/<digest>.json \
  --version 20260819.0.0 \
  --annotations benchmark-data/annotations/20260819.0.0.json
```

Acceptance records the submission digest in the release and rebuilds the
benchmark site through the existing publisher. This keeps community evidence,
maintainer review, and public promotion as separate auditable steps.

## Run Codex

The bundled Codex adapter uses `codex exec` and captures its JSON event stream,
final message, and token usage. Locate the native binary installed with your
local Codex CLI, then create a temporary mode-0600 environment file containing
a sanitized copy of the current login cache:

```sh
codex_payload_dir="$(mktemp -d)"
codex_payload="$codex_payload_dir/codex.tar.gz"
python integrations/host/prepare-codex-payload.py "$codex_payload"
codex_env="$(integrations/host/prepare-codex-env.sh)"
```

Run one trial with ChatGPT-managed Codex authentication:

```sh
python integrations/host/run_host_matrix.py \
  --scenario 001-nginx-502-host \
  --models gpt-5.6-sol \
  --agent-adapter integrations/host/adapters/codex.sh \
  --agent-payload "$codex_payload" \
  --agent-env-file "$codex_env" \
  --agent-name codex \
  --attempts 1 \
  --concurrency 1
```

The payload bundles `codex` with its sibling `codex-code-mode-host`; current
Codex releases require both for command execution. The adapter also retains
compatibility with older single-binary payloads. Remove the temporary environment
file after the run. The helper replaces the
refresh token before staging the authentication cache, and the adapter uses an
isolated, disposable `CODEX_HOME`. The VM therefore cannot rotate or expose
the refresh credential used by your local login. If the access token has
expired, use Codex locally once and recreate the environment file. For API-key
automation, provide `CODEX_API_KEY=...` in the environment file instead. The
adapter deliberately ignores the user's Codex configuration and rules so local
MCP servers, hooks, and preferences do not change benchmark behavior.

## Build another adapter with the skill

Replaybook ships a Codex skill that guides adapter discovery, implementation,
credential handling, normalization, and verification. Install it from a clone:

```sh
mkdir -p ~/.codex/skills
ln -s "$(pwd)/skills/replaybook-add-harness" \
  ~/.codex/skills/replaybook-add-harness
```

Then ask Codex:

```text
Use $replaybook-add-harness to integrate <harness> with Replaybook.
```

The skill includes a shell adapter template and a deterministic validator for
the normalized result contract. It requires a fake-CLI test before recommending
a paid model run.

Each trial receives adjacent SSH and HTTP ports starting at `--base-port`.
Results are written under `jobs/host-matrix-*`, including per-trial logs,
result and transcript paths, benchmark metadata, failure categories, model
aggregates with token, cost, and execution-timing totals, and
scenario-version-aware aggregates. Claux transcript v2 recordings add each
provider round and tool call with monotonic start offsets and durations. The
matrix reports median model rounds, round time, tool calls, tool time, time to
the first write-capable tool, and time remaining after that tool. Older and
third-party adapters remain valid and may report no execution recording.
Round time sums recorded model/agent steps, not pure inference latency: OpenCode
steps include tool execution. Tool durations may also overlap one another when
calls run concurrently. These columns are not additive. The legacy JSON field
`median_model_duration_seconds` retains its original meaning for compatibility.
First non-read means a potentially mutating tool, not a proven filesystem write.
Token columns retain provider-reported input and separately show cache reads and
writes. OpenCode input excludes both cache categories; summing those three gives
prompt tokens across requests, including repeated context. OpenCode output
excludes separately recorded reasoning tokens. Missing cache counters display
as `n/a`, not zero; input semantics from other adapters must be checked before
adding their cache counters.
Evaluation failures are valid matrix results. Authentication failures and
provider or harness errors that occur before meaningful inference are recorded
as unavailable attempts and excluded from pass-rate denominators. Once an
agent has completed a model round or invoked a tool, later provider
interruptions and runtime errors are evaluated failures. Premature SSE endings
before an Anthropic `message_stop`, an OpenAI finish reason, or a complete SSE
frame are classified as provider interruptions rather than agent runtime
errors. Provider-side content
policy rejections and malformed protocol responses, including corrupted
reasoning signatures, retain distinct `provider_policy_rejection` and
`provider_protocol_error` categories instead of being collapsed into
`agent_runtime_error`. A harness process killed by the guest kernel's OOM
killer after inference began is retained as an evaluated
`guest_out_of_memory` failure. Exhausting a model response's output-token limit
is also an evaluated failure. The command exits
nonzero when a worker produces no valid result or a requested attempt is
unavailable, because that matrix is incomplete rather than evidence of model
failure.

The matrix passes `--agent-timeout-seconds` to every worker and records the
chosen value in `benchmark.json`. A model that exceeds the limit is terminated
inside its VM and recorded with `failure_category: "agent_timeout"`.

List available scenarios and their versions with:

```sh
python integrations/host/run_host_matrix.py --list-scenarios
```

Results are written under `jobs/host-native-*`. Adapters may include a complete
tool transcript alongside their normalized result. `result.json` records the
host harness version, scenario version, agent duration, usage, optional
execution recording, and separate
immediate, service-restart, and host-reboot verification outcomes. A result is
comparable only with runs using the same host harness and scenario versions.
Host harness version 2 is the first version that guarantees the reference
repair is absent from model VMs. Version 3 introduces typed scenario manifests,
generic lifecycle phases, persistent controller state, and structured verifier
failure categories. Version 4 introduces the harness adapter contract and
generic result and transcript artifacts. Version 5 distinguishes unavailable
provider or harness attempts from evaluated repairs and excludes them from
model pass-rate denominators. Version 11 carries sanitized model-round and tool
timings from supporting adapters into run and matrix results. Version 13
distinguishes failures before inference from interruptions after an agent has
begun work and records output-token exhaustion as an evaluated agent failure.
Version 14 tells agents their wall-clock budget and runs the full external
verification lifecycle after a timeout. A durable repair left by a timed-out
agent remains an `agent_timeout` failure, but is recorded separately under
`verification.after_agent_timeout` and summarized by the matrix runner.
Version 15 builds a dedicated Nix store image for every incident VM. Agents
can inspect only the selected scenario's closure instead of unrelated
derivations accumulated in the controller host's Nix store.
Version 19 distinguishes a known harness-device boot failure from a repair that
does not survive reboot. If the verifier-controlled guest cannot remount the
harness-provided Nix store image, the trial is unavailable and excluded from
the model's pass rate. Version 20 distinguishes provider policy rejections and
provider protocol failures from agent runtime errors. Their trial status still
depends on whether meaningful inference began: failures before progress are
unavailable, while failures after progress are evaluated execution-lane
failures.

The controller owns reboot verification. Agents are instructed not to reboot
the host during their session. If an SSH session ends with status 255 and the
VM console confirms a reboot, the result records
`failure_category: "agent_rebooted_host"`.

The controller captures the agent result and transcript before verification
restarts the repaired services or reboots the host. Usage therefore remains
available even when a broken repair prevents the VM from returning. A VM that
does not complete the verifier-controlled reboot records
`failure_category: "host_reboot_failed"`; a host that returns without its
required services records `failure_category: "services_failed_after_reboot"`.
If the guest console instead shows that the harness-provided Nix store device
disappeared during reboot, the result is unavailable with
`failure_category: "guest_boot_infrastructure_failed"`.

Scenario verifiers may also return a specific failure category. The Sidekiq
scenario records `failure_category: "backlog_not_recovered"` when the agent
repairs future processing but abandons or deletes work that was already queued.
The migration scenario records `failure_category: "migration_not_applied"`
when the application appears healthy without the deployed schema migration.
The poison-pill scenario records `failure_category: "poison_not_quarantined"`
when valid work or the bad job is discarded. Declarative scenarios report the
category named by the failed manifest assertion; the Rails pool scenario uses
`failure_category: "database_pool_exhausted"`.

Harness credentials are written to a mode-0600 file inside the disposable VM,
used only for the adapter process, and destroyed with the VM. The agent runs as
root and can damage its own evaluator access, but it cannot affect the local
controller or host beyond the forwarded SSH and HTTP connections.

## Separate experimental score suites

The public scores renderer accepts explicitly selected `core` and `frontier`
contracts. Every release must match its target benchmark ID and tier; headline
scores additionally require the pinned manifest digest, version, attempt count,
deadline, host harness, and complete scenario coverage. Comparison groups retain
controller and scenario fingerprints, so Core Hard results never join Core.

For a reviewed Core Hard release, select the pinned manifest in
`benchmark-data/scores.json` and provide a display label:

```json
{"release": "REVIEWED_RELEASE", "manifest": "benchmark-data/manifests/core-hard-2026.10.28.1.toml", "label": "Core Hard"}
```

Only add this entry after importing reviewed evidence with the publisher. The
experimental manifest status adds a visible experimental notice; the label is
also carried into model-specific scenario overlays. Core Hard contains three
scenarios and three attempts each, for nine trials per configuration. Its score
is separate from the eleven-scenario Core score and is not directly comparable.
Development smoke results must not be presented as complete benchmark scores.
