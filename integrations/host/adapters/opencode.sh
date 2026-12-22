#!/usr/bin/env bash
set -euo pipefail

# Public definitions are supplied separately and frozen by the matrix runner.
# This adapter never chooses a model, endpoint, or SDK on the user's behalf.
model_config() {
  local config_file="$1" selected="$2"
  jq -ce --arg selected "$selected" '
    ($selected | split("/") | .[0]) as $provider |
    ($selected | ltrimstr($provider + "/")) as $id |
    if .schema_version != 1 or ($selected | contains("/") | not) then
      error("invalid model configuration schema or non-qualified model ID")
    else . end |
    .providers[$provider] as $p | $p.models[$id] as $m |
    if $m == null or $m.id != $id or
       ($p.base_url | type) != "string" or
       ($p.base_url | startswith("https://") | not) or
       ($m.provider.npm | type) != "string" or
       ($m.provider.npm | length) == 0 or
       $m.tool_call != true or
       ($m.limit.context | type) != "number" or
       ($m.limit.output | type) != "number" then
      error("missing or invalid pinned model definition")
    else {
      enabled_providers: [$provider], model: $selected,
      autoupdate: false, share: "disabled",
      provider: {($provider): {
        options: {baseURL: $p.base_url},
        models: {($id): ($m | {
          id, name, family, attachment, reasoning, temperature, tool_call,
          limit, cost, modalities, interleaved,
          provider: {npm: .provider.npm}
        } | with_entries(select(.value != null)))}
      }}
    } end
  ' "$config_file"
}

if [[ "${1:-}" == "--print-config" ]]; then
  model_config "${2:?config file required}" "${3:?model required}"
  exit
fi
if [[ "${1:-}" == "--preflight" ]]; then
  config="$(model_config "${2:?config file required}" "${3:?model required}")"
  payload="$(realpath -e "${4:?OpenCode payload required}")"
  # No user config, credentials, network model refresh, or generation.
  root="$(mktemp -d)"
  trap 'rm -rf -- "$root"' EXIT
  config="$(jq -c '.provider |= with_entries(.value.options.apiKey = "preflight-no-credential" | .value.options.baseURL = "http://127.0.0.1:1")' <<<"$config")"
  resolved="$(cd "$root" && XDG_CONFIG_HOME="$root/config" XDG_DATA_HOME="$root/data" \
    XDG_CACHE_HOME="$root/cache" OPENCODE_CONFIG="" OPENCODE_CONFIG_DIR="" \
    OPENCODE_CONFIG_CONTENT="$config" OPENCODE_DISABLE_MODELS_FETCH=true \
    OPENCODE_DISABLE_AUTOUPDATE=true timeout 45 "$payload" models "${3%%/*}")"
  grep -Fxq -- "$3" <<<"$resolved" || { echo 'pinned model could not be resolved' >&2; exit 2; }
  echo "OpenCode pinned model preflight passed: $3 (no inference)"
  exit
fi

: "${REPLAYBOOK_AGENT_PAYLOAD:?OpenCode adapter requires --agent-payload}"
: "${REPLAYBOOK_INSTRUCTION_FILE:?missing instruction path}"
: "${REPLAYBOOK_MODEL:?missing model identifier}"
: "${REPLAYBOOK_RESULT_FILE:?missing result path}"
: "${REPLAYBOOK_TRANSCRIPT_FILE:?missing transcript path}"
: "${REPLAYBOOK_WORKSPACE:?missing workspace path}"

opencode="$REPLAYBOOK_AGENT_PAYLOAD"
eval_root="${REPLAYBOOK_EVAL_ROOT:-/root/replaybook-eval}"
config_home="${eval_root}/opencode-config"
data_home="${eval_root}/opencode-data"
cache_home="${eval_root}/opencode-cache"
events="${eval_root}/results/opencode-events.jsonl"
stderr_log="${eval_root}/results/opencode-stderr.log"
reasoning_effort="${REPLAYBOOK_REASONING_EFFORT:-}"
scheduled_model="$REPLAYBOOK_MODEL"
provider_model="$scheduled_model"
mkdir -m 0700 -p "$config_home" "$data_home/opencode" "$cache_home"
if [[ -n "${REPLAYBOOK_AGENT_CONFIG:-}" ]]; then
  OPENCODE_CONFIG_CONTENT="$(model_config "$REPLAYBOOK_AGENT_CONFIG" "$provider_model")"
  export OPENCODE_CONFIG_CONTENT
  export OPENCODE_DISABLE_MODELS_FETCH=true OPENCODE_DISABLE_AUTOUPDATE=true
  unset OPENCODE_CONFIG OPENCODE_CONFIG_DIR
fi
if [[ -n "${REPLAYBOOK_PROVIDER_BASE_URL:-}" ]]; then
  # Keep the configured SDK and model definition. Only the transport is local.
  if [[ -n "${REPLAYBOOK_AGENT_CONFIG:-}" ]]; then
    provider="${provider_model%%/*}"
  else
    provider="${REPLAYBOOK_AGENT_PROVIDER,,}"
    [[ "$provider_model" == "$provider/"* ]] || provider_model="$provider/$provider_model"
    OPENCODE_CONFIG_CONTENT='{}'
  fi
  OPENCODE_CONFIG_CONTENT="$(jq -ce --arg provider "$provider" --arg url "$REPLAYBOOK_PROVIDER_BASE_URL" '
    .provider[$provider].options.baseURL = $url |
    .provider[$provider].options.apiKey = "replaybook-proxy" |
    .enabled_providers = [$provider]
  ' <<<"$OPENCODE_CONFIG_CONTENT")"
  export OPENCODE_CONFIG_CONTENT OPENCODE_DISABLE_MODELS_FETCH=true OPENCODE_DISABLE_AUTOUPDATE=true
  unset OPENCODE_CONFIG OPENCODE_CONFIG_DIR
else
  : "${OPENCODE_AUTH_JSON_B64:?OpenCode adapter requires OPENCODE_AUTH_JSON_B64}"
  if [[ "$provider_model" != */* ]]; then
    provider_model="opencode-go/${provider_model}"
  fi
  printf '%s' "$OPENCODE_AUTH_JSON_B64" | base64 --decode >"$data_home/opencode/auth.json"
  chmod 0600 "$data_home/opencode/auth.json"
fi
export XDG_CONFIG_HOME="$config_home"
export XDG_DATA_HOME="$data_home"
export XDG_CACHE_HOME="$cache_home"

args=(
  run
  --pure
  --print-logs
  --log-level ERROR
  --dir "$REPLAYBOOK_WORKSPACE"
  --model "$provider_model"
  --format json
  --auto
)
if [[ -n "${REPLAYBOOK_IMAGE_ARTIFACTS_FILE:-}" ]]; then
  jq -e 'type == "array" and all(.[]; type == "object" and (.path | type == "string"))' \
    "$REPLAYBOOK_IMAGE_ARTIFACTS_FILE" >/dev/null || {
    echo "invalid image artifact manifest" >&2
    exit 2
  }
  while IFS= read -r image_path; do
    [[ -f "$image_path" && ! -L "$image_path" ]] || {
      echo "image artifact is missing or unsafe: ${image_path}" >&2
      exit 2
    }
    args+=(--file "$image_path")
  done < <(jq -r '.[].path' \
    "$REPLAYBOOK_IMAGE_ARTIFACTS_FILE")
fi
if [[ -n "$reasoning_effort" ]]; then
  args+=(--variant "$reasoning_effort")
fi
args+=("$(< "$REPLAYBOOK_INSTRUCTION_FILE")")

child_pid=""
forward_termination() {
  if [[ -n "$child_pid" ]]; then
    kill -TERM "$child_pid" 2>/dev/null || true
  fi
}
trap forward_termination TERM INT

set +e
"$opencode" "${args[@]}" >"$events" 2>"$stderr_log" &
child_pid=$!
wait "$child_pid"
status=$?
set -e
cat "$stderr_log" >&2

if [[ -s "$events" ]]; then
  jq -s . "$events" >"${REPLAYBOOK_TRANSCRIPT_FILE}.partial"
else
  printf '%s\n' '[]' >"${REPLAYBOOK_TRANSCRIPT_FILE}.partial"
fi
mv "${REPLAYBOOK_TRANSCRIPT_FILE}.partial" "$REPLAYBOOK_TRANSCRIPT_FILE"

usage="$(
  jq -sc '
    [.[] | select(.type == "step_finish") | .part] as $steps |
    if ($steps | length) == 0 then null else {
      input_tokens: ([$steps[].tokens.input // 0] | add),
      output_tokens: ([$steps[].tokens.output // 0] | add),
      reasoning_tokens: ([$steps[].tokens.reasoning // 0] | add),
      cache_read_tokens: ([$steps[].tokens.cache.read // 0] | add),
      cache_creation_tokens: ([$steps[].tokens.cache.write // 0] | add),
      cost_usd: null,
      subscription_usage_usd: (if env.REPLAYBOOK_PROVIDER_BASE_URL then null else ([$steps[].cost // 0] | add) end)
    } end
  ' "$events" 2>/dev/null || printf 'null'
)"
[[ -n "$usage" ]] || usage=null

result="$(
  jq -sc '[.[] | select(.type == "text") | .part.text] | last // null' \
    "$events" 2>/dev/null || printf 'null'
)"
[[ -n "$result" ]] || result=null

if ! recording="$(
  jq '
    def elapsed($start; $end):
      (($end - $start) | if . < 0 then 0 else . end);
    def read_only_tool($name):
      ($name | ascii_downcase) as $normalized |
      ["read", "grep", "glob", "list", "webfetch", "web_fetch"] |
      index($normalized) != null;

    if length == 0 then null else
      . as $events |
      ([$events[].timestamp? // empty] | min // 0) as $origin |
      (reduce $events[] as $event (
        {started_at: null, rounds: []};
        if $event.type == "step_start" then
          .started_at = ($event.timestamp // $origin)
        elif $event.type == "step_finish" then
          ($event.timestamp // $origin) as $finished_at |
          (.started_at // $finished_at) as $started_at |
          .rounds += [{
            index: ((.rounds | length) + 1),
            started_after_ms: elapsed($origin; $started_at),
            duration_ms: elapsed($started_at; $finished_at),
            status: "completed",
            finish_reason: ($event.part.reason // null),
            usage: {
              input_tokens: ($event.part.tokens.input // 0),
              output_tokens: ($event.part.tokens.output // 0),
              reasoning_tokens: ($event.part.tokens.reasoning // 0),
              cache_read_tokens: ($event.part.tokens.cache.read // 0),
              cache_creation_tokens: ($event.part.tokens.cache.write // 0),
              cost_usd: null,
              subscription_usage_usd: (if env.REPLAYBOOK_PROVIDER_BASE_URL then null else ($event.part.cost // 0) end)
            }
          }] |
          .started_at = null
        else . end
      )) as $recording |
      ([
        $events[] |
        select(.type == "tool_use") |
        . as $event |
        .part as $part |
        ($part.state.time.start // $event.timestamp // $origin) as $started_at |
        ($part.state.time.end // $event.timestamp // $started_at) as $finished_at |
        {
          name: ($part.tool // "unknown"),
          is_error: (
            ($part.state.status // "completed") != "completed" or
            (($part.state.metadata.exit? // 0) != 0)
          ),
          read_only: read_only_tool($part.tool // "unknown"),
          started_after_ms: elapsed($origin; $started_at),
          duration_ms: elapsed($started_at; $finished_at)
        }
      ]) as $tools |
      ([
        ($events[] | .timestamp? // empty),
        ($events[] | select(.type == "tool_use") | .part.state.time.end? // empty)
      ] | max // $origin) as $finished_at |
      {
        transcript_schema_version: 1,
        total_duration_ms: elapsed($origin; $finished_at),
        model_rounds: $recording.rounds,
        tools: $tools
      }
    end
  ' "$REPLAYBOOK_TRANSCRIPT_FILE"
)"; then
  printf '%s\n' 'warning: failed to normalize OpenCode execution recording' >&2
  recording=null
fi
[[ -n "$recording" ]] || recording=null

outcome_status="error"
(( status == 0 )) && outcome_status="success"
outcome_message="$(
  jq -sr '
    [.[] | select(.type == "error") |
      (.error.data.message // .error.message // "")] |
    last // ""
  ' "$events" 2>/dev/null || true
)"
provider_model_error="$(
  grep -aoE 'ProviderModelNotFoundError: Model not found: [^\"]+' \
    "$stderr_log" 2>/dev/null | tail -n 1 || true
)"
if [[ -n "$provider_model_error" ]]; then
  outcome_message="$provider_model_error"
fi
jq -n \
  --arg model "$scheduled_model" \
  --arg reasoning_effort "$reasoning_effort" \
  --arg outcome_status "$outcome_status" \
  --arg outcome_message "$outcome_message" \
  --argjson result "$result" \
  --argjson usage "$usage" \
  --argjson recording "$recording" \
  '{
    schema_version: 1,
    harness: "opencode",
    model: $model,
    reasoning_effort: (if $reasoning_effort == "" then null else $reasoning_effort end),
    result: $result,
    usage: $usage,
    recording: $recording,
    outcome: {
      status: $outcome_status,
      message: (if $outcome_message == "" then null else $outcome_message end)
    }
  }' >"${REPLAYBOOK_RESULT_FILE}.partial"
mv "${REPLAYBOOK_RESULT_FILE}.partial" "$REPLAYBOOK_RESULT_FILE"
rm -f -- "$events"
cat "$REPLAYBOOK_RESULT_FILE"
exit "$status"
