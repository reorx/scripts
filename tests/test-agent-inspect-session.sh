#!/usr/bin/env bash
set -euo pipefail

# Runs agent-inspect-session.sh against fake config dirs; never reads the real ~/.claude.
script="$(cd "$(dirname "$0")/.." && pwd)/agent-inspect-session.sh"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
failures=0
session_id=11111111-2222-3333-4444-555555555555

# Latest response: 2 + 8000 + 14000 = 22002 context tokens.
write_transcript() {
    local dir=$1 model=${2:-claude-opus-4-5}
    mkdir -p "$dir/-Users-me-proj"
    cat > "$dir/-Users-me-proj/$session_id.jsonl" <<JSONL
{"type":"user","message":{"role":"user","content":"hi"}}
{"type":"assistant","message":{"role":"assistant","model":"$model","content":[{"type":"text","text":"hello"}],"usage":{"input_tokens":2,"cache_creation_input_tokens":8000,"cache_read_input_tokens":14000,"output_tokens":10}}}
JSONL
}

# Account catalog, as cached by Claude Code 2.1.311: one line, no trailing newline.
write_cc_catalog() {
    local config_dir=$1 name=$2 fetched_at=$3 model=$4 window=$5
    mkdir -p "$config_dir/cache/model-catalog"
    printf '%s' "{\"version\":2,\"fetchedAt\":$fetched_at,\"staleAt\":$fetched_at,\"catalog\":{\"surface\":\"cc\",\"config\":{\"id\":\"cc\",\"models\":[{\"id\":\"$model\",\"name\":\"Model\",\"runtime\":{\"max_input_tokens\":$window,\"max_output_tokens\":128000}}]}}}" \
        > "$config_dir/cache/model-catalog/$name-cc.json"
}

# Published catalog: models of every surface, only the cc surface applies.
write_published_catalog() {
    local config_dir=$1 fetched_at=$2 model=$3 window=$4
    mkdir -p "$config_dir/cache/model-catalog"
    printf '%s' "{\"version\":1,\"fetchedAt\":$fetched_at,\"source\":\"hosted\",\"document\":{\"surfaces\":{\"cc\":{\"model_selector_config\":[{\"models\":[{\"id\":\"$model\",\"runtime\":{\"max_input_tokens\":$window}}]}]},\"web\":{\"model_selector_config\":[{\"models\":[{\"id\":\"$model\",\"runtime\":{\"max_input_tokens\":1}}]}]}}}}" \
        > "$config_dir/cache/model-catalog/published-0123abcd.json"
    printf '%s' '{"version":1,"sources":{}}' > "$config_dir/cache/model-catalog/published-floor.json"
}

# Usage: inspect CONFIG_DIR [ENV=VALUE...] -- [SCRIPT ARGS...]; prints JSON.
inspect() {
    local config_dir=$1 envs=()
    shift
    while (( $# )) && [[ "$1" != -- ]]; do envs+=("$1"); shift; done
    (( $# )) && shift
    env -u CODEX_SESSION_ID -u CODEX_THREAD_ID -u CLAUDE_CODE_DISABLE_1M_CONTEXT \
        CLAUDE_CONFIG_DIR="$config_dir" CLAUDE_CODE_SESSION_ID="$session_id" \
        ${envs[@]+"${envs[@]}"} "$script" --json ${@+"$@"}
}

expect() {
    local name=$1 want=$2 got=$3
    if [[ "$got" == "$want" ]]; then
        echo "ok: $name"
    else
        echo "FAIL: $name: want '$want', got '$got'"
        failures=$((failures + 1))
    fi
}

fields='"\(.model) \(.context_used_tokens) \(.context_window) \(.context_used_percent) \(.context_source)"'

# --- transcript lookup ---

write_transcript "$work/plain/projects"
expect "projects is a directory" "claude-opus-4-5 22002 200000 11 model-default" \
    "$(inspect "$work/plain" | jq -r "$fields")"

# ~/.claude/projects synced elsewhere (e.g. iCloud) through a symlink.
write_transcript "$work/real-projects"
mkdir -p "$work/linked"
ln -s "$work/real-projects" "$work/linked/projects"
expect "projects is a symlink" "claude-opus-4-5 22002 200000 11 model-default" \
    "$(inspect "$work/linked" | jq -r "$fields")"

# The whole config dir is a symlink too.
ln -s "$work/linked" "$work/linked-config"
expect "config dir and projects are symlinks" "claude-opus-4-5 22002 200000 11 model-default" \
    "$(inspect "$work/linked-config" | jq -r "$fields")"

# --- context window from the model catalog ---

write_transcript "$work/no-catalog/projects" claude-opus-5-5
expect "unknown model without catalog" "claude-opus-5-5 22002 null null unknown" \
    "$(inspect "$work/no-catalog" | jq -r "$fields")"

write_transcript "$work/cc/projects" claude-opus-5-5
write_cc_catalog "$work/cc" acct 1793683186341 claude-opus-5-5 1000000
expect "window from account catalog" "claude-opus-5-5 22002 1000000 2 catalog" \
    "$(inspect "$work/cc" | jq -r "$fields")"

# Catalog beats the built-in 200k default for older models.
write_transcript "$work/cc-old/projects" claude-opus-4-5
write_cc_catalog "$work/cc-old" acct 1793683186341 claude-opus-4-5 400000
expect "catalog beats built-in default" "claude-opus-4-5 22002 400000 6 catalog" \
    "$(inspect "$work/cc-old" | jq -r "$fields")"

write_transcript "$work/published/projects" claude-opus-5-5
write_published_catalog "$work/published" 1793589047962 claude-opus-5-5 1000000
expect "window from published catalog, cc surface only" "claude-opus-5-5 22002 1000000 2 catalog" \
    "$(inspect "$work/published" | jq -r "$fields")"

# Account catalog wins over the published one, even when older.
write_transcript "$work/both/projects" claude-opus-5-5
write_published_catalog "$work/both" 1793683186341 claude-opus-5-5 1000000
write_cc_catalog "$work/both" acct 1793589047962 claude-opus-5-5 200000
expect "account catalog beats published" "claude-opus-5-5 22002 200000 11 catalog" \
    "$(inspect "$work/both" | jq -r "$fields")"

# Several account catalogs: the most recently fetched one wins.
write_transcript "$work/two-cc/projects" claude-opus-5-5
write_cc_catalog "$work/two-cc" old 1793589047962 claude-opus-5-5 200000
write_cc_catalog "$work/two-cc" new 1793683186341 claude-opus-5-5 1000000
expect "newest account catalog wins" "claude-opus-5-5 22002 1000000 2 catalog" \
    "$(inspect "$work/two-cc" | jq -r "$fields")"

# A half-written cache file must not hide the others.
write_transcript "$work/broken/projects" claude-opus-5-5
write_cc_catalog "$work/broken" good 1793589047962 claude-opus-5-5 1000000
printf '{"version":2,"fetchedAt":17936' > "$work/broken/cache/model-catalog/bad-cc.json"
expect "malformed catalog file is skipped" "claude-opus-5-5 22002 1000000 2 catalog" \
    "$(inspect "$work/broken" | jq -r "$fields")"

# Model missing from the catalog falls through to the built-in defaults.
write_transcript "$work/miss/projects" claude-opus-4-5
write_cc_catalog "$work/miss" acct 1793683186341 claude-opus-5-5 1000000
expect "model absent from catalog" "claude-opus-4-5 22002 200000 11 model-default" \
    "$(inspect "$work/miss" | jq -r "$fields")"

expect "CLAUDE_CODE_DISABLE_1M_CONTEXT caps the window" "claude-opus-5-5 22002 200000 11 catalog" \
    "$(inspect "$work/cc" CLAUDE_CODE_DISABLE_1M_CONTEXT=1 | jq -r "$fields")"

expect "--context-window beats catalog and the 1M switch" "claude-opus-5-5 22002 100000 22 override" \
    "$(inspect "$work/cc" CLAUDE_CODE_DISABLE_1M_CONTEXT=1 -- --context-window 100000 | jq -r "$fields")"

# --- output field names ---

expect "JSON percent fields say they are used, not remaining" "2 2" \
    "$(inspect "$work/cc" | jq -r '"\(.context_used_percent) \(.raw_context_used_percent)"')"

expect "text output labels used percent and tokens" "context_used_percent: 2%|context_used_tokens: 22002" \
    "$(env -u CODEX_SESSION_ID -u CODEX_THREAD_ID CLAUDE_CONFIG_DIR="$work/cc" \
        CLAUDE_CODE_SESSION_ID="$session_id" "$script" | grep '^context_used' | paste -sd'|' -)"

# --- Antigravity CLI (agy) ---

agy_id=24f0b32b-f5ad-4a5b-9331-e949034d2803

# Usage: write_agy DATA_DIR < JSONL; the transcript agy writes per conversation.
write_agy() {
    local logs="$1/brain/$agy_id/.system_generated/logs"
    mkdir -p "$logs"
    cat > "$logs/transcript.jsonl"
}

# Usage: inspect_agy DATA_DIR [ENV=VALUE...] -- [SCRIPT ARGS...]; prints JSON.
inspect_agy() {
    local data_dir=$1 envs=()
    shift
    while (( $# )) && [[ "$1" != -- ]]; do envs+=("$1"); shift; done
    (( $# )) && shift
    env -u CODEX_SESSION_ID -u CODEX_THREAD_ID -u CLAUDE_CODE_SESSION_ID \
        ANTIGRAVITY_APP_DATA_DIR="$data_dir" ANTIGRAVITY_CONVERSATION_ID="$agy_id" \
        ${envs[@]+"${envs[@]}"} "$script" --json ${@+"$@"}
}

# Context = input_tokens (uncached) + cache_read_tokens of the latest response: 2519 + 24047.
write_agy "$work/agy" <<'JSONL'
{"step_index":0,"source":"USER_EXPLICIT","type":"USER_INPUT","content":"hi"}
{"step_index":1,"source":"MODEL","type":"PLANNER_RESPONSE","model":"gemini-4-neon-high","input_tokens":21507,"cache_read_tokens":0,"output_tokens":352,"tool_calls":[{"name":"run_command","args":{"CommandLine":"ls"}}]}
{"step_index":2,"source":"MODEL","type":"GENERIC","content":"a.txt"}
{"step_index":3,"source":"MODEL","type":"PLANNER_RESPONSE","model":"gemini-4-neon-high","input_tokens":2519,"cache_read_tokens":24047,"output_tokens":685,"content":"done"}
JSONL
expect "agy is detected from ANTIGRAVITY_CONVERSATION_ID" "agy $agy_id" \
    "$(inspect_agy "$work/agy" | jq -r '"\(.agent) \(.session_id)"')"
# agy's /context showed 34.2k/1.0M as 3.3%: the window is 1048576, not 1000000.
expect "agy context from the latest response, gemini-4-neon window" "gemini-4-neon-high 26566 1048576 3 model-default" \
    "$(inspect_agy "$work/agy" | jq -r "$fields")"
# The model is reported exactly as recorded; the -high suffix is not split off into an effort.
expect "agy effort is not inferred from the model name" "gemini-4-neon-high null" \
    "$(inspect_agy "$work/agy" | jq -r '"\(.model) \(.thinking_effort)"')"
expect "agy --context-window overrides the built-in window" "gemini-4-neon-high 26566 100000 27 override" \
    "$(inspect_agy "$work/agy" -- --context-window 100000 | jq -r "$fields")"

write_agy "$work/agy-unknown" <<'JSONL'
{"step_index":0,"source":"MODEL","type":"PLANNER_RESPONSE","model":"gemini-3.8-flash-low","input_tokens":1000,"cache_read_tokens":2000,"output_tokens":5}
JSONL
expect "agy unknown model: no window, no guess" "gemini-3.8-flash-low 3000 null null unknown" \
    "$(inspect_agy "$work/agy-unknown" | jq -r "$fields")"

# A CHECKPOINT is a compaction; its usage is the summarizing call's, not the new context.
write_agy "$work/agy-compacted" <<'JSONL'
{"step_index":0,"source":"MODEL","type":"PLANNER_RESPONSE","model":"gemini-4-neon-high","input_tokens":37239,"cache_read_tokens":482826,"output_tokens":10}
{"step_index":1,"source":"SYSTEM","type":"CHECKPOINT","input_tokens":37239,"cache_read_tokens":482826,"output_tokens":9947,"content":"summary"}
{"step_index":2,"source":"MODEL","type":"GENERIC","content":"abc"}
JSONL
expect "agy CHECKPOINT resets usage; bytes restart from the summary" "null 10 bytes" \
    "$(inspect_agy "$work/agy-compacted" | jq -r '"\(.context_used_tokens) \(.context_bytes) \(.assessment_basis)"')"
# Every effort variant of gemini-4-neon shares its window.
printf '%s\n' '{"step_index":3,"source":"MODEL","type":"PLANNER_RESPONSE","model":"gemini-4-neon-xhigh","input_tokens":30424,"cache_read_tokens":0,"output_tokens":642}' \
    >> "$work/agy-compacted/brain/$agy_id/.system_generated/logs/transcript.jsonl"
expect "agy response after CHECKPOINT is the new context" "gemini-4-neon-xhigh 30424 1048576 3 model-default" \
    "$(inspect_agy "$work/agy-compacted" | jq -r "$fields")"

expect "agy without a transcript is unknown" "null null unavailable" \
    "$(inspect_agy "$work/agy-missing" | jq -r '"\(.context_used_tokens) \(.context_used_percent) \(.assessment_basis)"')"

# agy started from a Claude Code shell inherits CLAUDE_CODE_SESSION_ID.
set +e
env -u CODEX_SESSION_ID -u CODEX_THREAD_ID ANTIGRAVITY_CONVERSATION_ID="$agy_id" \
    CLAUDE_CODE_SESSION_ID="$session_id" "$script" --json >/dev/null 2>&1
status=$?
set -e
expect "agy and claude both detected need --agent" "2" "$status"
expect "--agent agy picks agy when both are detected" "agy" \
    "$(inspect_agy "$work/agy" CLAUDE_CODE_SESSION_ID="$session_id" -- --agent agy | jq -r '.agent')"

if (( failures )); then
    echo "$failures test(s) failed"
    exit 1
fi
echo "all tests passed"
