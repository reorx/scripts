#!/usr/bin/env bash
set -euo pipefail

# Read-only, on-demand inspection of local session transcripts.
# Claude formula: https://code.claude.com/docs/en/statusline#context-window-fields
# Codex window: https://developers.openai.com/codex/config-reference

usage() {
    cat <<'HELP'
Usage: agent-inspect-session.sh [--json] [--agent codex|claude|agy]
                                [--context-window TOKENS]

Print agent, session_id, model, thinking_effort and context_used_percent.
Requires Bash and jq. Reads local JSONL transcripts only when invoked;
no statusline integration, persistent cache, background work or network requests.

Codex model and thinking_effort come from the latest turn_context record.
Claude model comes from the latest real response in the transcript.
Claude transcripts do not reliably record effort; report unknown.
agy (Antigravity CLI) records the model with its effort as a suffix
(gemini-4-neon-high); the suffix is reported as thinking_effort.
Missing model/effort is unknown (JSON null); global defaults are not inferred.

Session detection:
  Codex:  CODEX_SESSION_ID, then CODEX_THREAD_ID
  Claude: CLAUDE_CODE_SESSION_ID
  agy:    ANTIGRAVITY_CONVERSATION_ID
  If more than one agent is detected (an agent started from another agent's
  shell inherits its ID), select one with --agent.

Data directories: CODEX_HOME (default ~/.codex), CLAUDE_CONFIG_DIR
(default ~/.claude) and ANTIGRAVITY_APP_DATA_DIR (default
~/.gemini/antigravity-cli). Only the matching session transcript is inspected.

Codex matches its native status line: subtract the fixed 12000-token baseline
from usage and window, round remaining percent, then subtract it from 100.
JSON raw_context_used_percent preserves the unadjusted token/window ratio.
Source: github.com/openai/codex/blob/main/codex-rs/tui/src/token_usage.rs

Claude uses the latest input_tokens + cache_creation_input_tokens +
cache_read_input_tokens, excluding output tokens, as its status line does.
Claude window priority: --context-window, recorded session window, the model
catalog Claude Code caches in CLAUDE_CONFIG_DIR/cache/model-catalog
(runtime.max_input_tokens; account *-cc.json first, then published-*.json),
explicit [1m] model marker, 200k default for recognized older Claude models.
CLAUDE_CODE_DISABLE_1M_CONTEXT caps catalog and [1m] windows at 200k.
Catalog windows are model maximums: a model that needs the 1M beta may run
with 200k. Model defaults are estimates: provider overrides may differ.
Use --context-window to supply the effective window for those configurations
or for an unrecognized model. JSON includes context_source for this reason.

agy uses the latest PLANNER_RESPONSE input_tokens (uncached) + cache_read_tokens.
Its transcript records no window, so known models come from a built-in table
(gemini-4-neon: 1048576, as agy's /context reports); others are unknown unless
--context-window is given. A CHECKPOINT record is a compaction: usage restarts.

Percent is rounded to the nearest integer, clamped to 0..100. It reflects
the last recorded response, not pending tool results or the live /context
estimate. Raw JSON percent is not clamped; native percent is clamped to 0..100.
Missing usage/window is unknown (JSON null), never a fabricated zero.
If percent is unknown, assess the latest recorded tokens (threshold: 100000),
then approximate UTF-8 message/tool text bytes since compaction (400000 bytes).
These are conservative heuristics, not model limits or byte-to-token conversion.
Byte estimates exclude metadata, images and sidechains, but cannot reconstruct
the exact active branch, hidden prompts or tool-result pruning. They may differ
from live context. Known tokens always take precedence, including zero.
JSON includes context_bytes, assessment_basis, context_high, warning_threshold
and guidance. context_high is null when percent is known or evidence is absent;
false only means below the fallback threshold, not proven safe. Guidance advises
agents to treat high fallback readings as excessive context and consider a new
session. No usable evidence means unknown, not zero.
Missing session ID, ambiguous agents and invalid arguments exit nonzero.
HELP
}

find_transcript() {
    local root=$1 pattern=$2 file
    [[ -d "$root" ]] || return 0
    # Session IDs are validated before becoming a find pattern. Newer resumed
    # rollouts win if an installation has more than one file for the same ID.
    # -H: the root may be a symlink (e.g. projects synced via iCloud).
    while IFS= read -r -d '' file; do
        if [[ -z "$transcript" || "$file" -nt "$transcript" ]]; then
            transcript=$file
        fi
    done < <(find -H "$root" -type f -name "$pattern" -print0)
}

# Context windows from Claude Code's cached model catalog: {model id: tokens}.
# Account catalogs (*-cc.json) beat the published one, newer fetches beat older;
# only the published document's cc surface applies. Half-written files are skipped.
claude_catalog() {
    local dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/cache/model-catalog" file
    [[ -d "$dir" ]] || { echo '{}'; return 0; }
    # One jq per file: the cache files lack a trailing newline, so a multi-file
    # raw stream would glue the end of one file onto the start of the next.
    while IFS= read -r -d '' file; do
        jq -Rsc --arg file "$file" '
            fromjson? | select(type == "object") |
            {rank: [($file | endswith("-cc.json")), (.fetchedAt // 0)],
             models: [(.catalog // .document.surfaces.cc // empty) | .. | objects |
                 select((.id | type) == "string"
                        and (.runtime.max_input_tokens? | type == "number" and . > 0)) |
                 {(.id): .runtime.max_input_tokens}] | add}
        ' "$file"
    done < <(find -H "$dir" -maxdepth 1 -type f -name '*.json' -print0) |
        jq -sc 'sort_by(.rank) | map(.models // {}) | add // {}'
}

print_result() {
    if "$json"; then
        printf '%s\n' "$result"
    else
        jq -r '
            "agent: \(.agent)\nsession_id: \(.session_id)\nmodel: \(.model // "unknown")\nthinking_effort: \(.thinking_effort // "unknown")\ncontext_used_percent: \(if .context_used_percent == null then "unknown" elif .context_source == "model-default" then "~\(.context_used_percent)%" else "\(.context_used_percent)%" end)",
            "context_used_tokens: \(.context_used_tokens // "unknown")",
            "context_window: \(.context_window // "unknown")",
            (if .assessment_basis == "bytes" then "context_bytes (approximate UTF-8): \(.context_bytes)" else empty end),
            (if .guidance != null then "guidance: \(.guidance)" else empty end)
        ' <<< "$result"
    fi
}

main() {
    local agent='' session_id='' window='' json=false transcript='' catalog='{}' result
    local codex_id=${CODEX_SESSION_ID:-${CODEX_THREAD_ID:-}}
    local claude_id=${CLAUDE_CODE_SESSION_ID:-}
    local agy_id=${ANTIGRAVITY_CONVERSATION_ID:-} detected=()
    while (( $# )); do
        case "$1" in
            --help|-h) usage; return 0 ;;
            --json) json=true; shift ;;
            --agent|--context-window)
                if (( $# < 2 )); then
                    printf 'Missing value for %s\n' "$1" >&2; return 2
                fi
                if [[ "$1" == --agent ]]; then agent=$2; else window=$2; fi
                shift 2 ;;
            *) printf 'Unknown argument: %s\n' "$1" >&2; return 2 ;;
        esac
    done
    if [[ -n "$window" && ! "$window" =~ ^[1-9][0-9]*$ ]]; then
        echo '--context-window must be a positive integer.' >&2; return 2
    fi
    if ! command -v jq >/dev/null 2>&1; then
        echo 'jq is required (macOS: brew install jq).' >&2; return 1
    fi
    if [[ -z "$agent" ]]; then
        [[ -n "$codex_id" ]] && detected+=(codex)
        [[ -n "$claude_id" ]] && detected+=(claude)
        [[ -n "$agy_id" ]] && detected+=(agy)
        if (( ${#detected[@]} > 1 )); then
            printf 'Several agents detected (%s); use --agent.\n' "${detected[*]}" >&2; return 2
        elif (( ${#detected[@]} == 0 )); then
            echo 'No session ID: set CODEX_SESSION_ID, CLAUDE_CODE_SESSION_ID or ANTIGRAVITY_CONVERSATION_ID.' >&2
            return 1
        fi
        agent=${detected[0]}
    fi
    case "$agent" in
        codex) session_id=$codex_id ;;
        claude) session_id=$claude_id ;;
        agy) session_id=$agy_id ;;
        *) echo '--agent must be codex, claude or agy.' >&2; return 2 ;;
    esac
    if [[ ! "$session_id" =~ ^[a-zA-Z0-9_-]+$ ]]; then
        echo 'Session ID is missing or contains unsupported characters.' >&2; return 2
    fi
    if [[ "$agent" == codex ]]; then
        find_transcript "${CODEX_HOME:-$HOME/.codex}/sessions" "*-${session_id}.jsonl"
    elif [[ "$agent" == agy ]]; then
        # agy keeps one transcript per conversation at a fixed path.
        transcript="${ANTIGRAVITY_APP_DATA_DIR:-$HOME/.gemini/antigravity-cli}/brain/$session_id/.system_generated/logs/transcript.jsonl"
        [[ -f "$transcript" ]] || transcript=''
    else
        find_transcript "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects" "${session_id}.jsonl"
        catalog=$(claude_catalog)
    fi

    # Parse line-by-line: bounded memory, tolerate a concurrently written final
    # JSON fragment. A malformed line must not discard the last valid reading.
    result=$(jq -Rn --arg agent "$agent" --arg id "$session_id" --arg override "$window" \
        --argjson catalog "$catalog" --arg no1m "${CLAUDE_CODE_DISABLE_1M_CONTEXT:-}" '
        def positive: type == "number" and . > 0;
        def nonnegative: type == "number" and . >= 0;
        # Select text-bearing fields explicitly: never count base64 images or
        # recursive metadata strings. Tool arguments are serialized JSON text.
        def text_bytes:
            if type == "string" then utf8bytelength
            elif type == "array" then map(text_bytes) | add
            elif type == "object" then
                if .type == "text" or .type == "input_text" or .type == "output_text" then .text | text_bytes
                elif .type == "thinking" then .thinking | text_bytes
                elif .type == "tool_use" then
                    if .input == null then null else .input | tojson | utf8bytelength end
                elif .type == "tool_result" or .type == "message" then .content | text_bytes
                elif .type == "function_call" then .arguments | text_bytes
                elif .type == "custom_tool_call" then .input | text_bytes
                elif .type == "function_call_output" or .type == "custom_tool_call_output" then .output | text_bytes
                else null end
            else null end;
        reduce inputs as $line ({};
            ($line | fromjson? // {}) as $e |
            if $agent == "codex" then
                if $e.type == "compacted" then
                    .bytes = (if ($e.replacement_history | type) == "array"
                        then $e.replacement_history | text_bytes
                        else $e.message | text_bytes end)
                elif $e.type == "response_item" then .bytes += ($e.payload | text_bytes)
                else . end
            elif $agent == "agy" then
                # content (prompt, tool output, reply), thinking and tool calls; media is skipped.
                ([($e.content | strings | utf8bytelength), ($e.thinking | strings | utf8bytelength),
                  ($e.tool_calls | arrays | tojson | utf8bytelength)] | add) as $b |
                if $e.type == "CHECKPOINT" then .bytes = $b
                elif $b != null then .bytes += $b
                else . end
            else
                if $e.type == "system" and $e.subtype == "compact_boundary" then .bytes = null
                elif ($e.type == "user" or $e.type == "assistant")
                     and $e.isSidechain != true and $e.message.model != "<synthetic>"
                then .bytes += ($e.message.content | text_bytes)
                else . end
            end |
            if $agent == "codex" then
                if $e.type == "turn_context" then
                    .model = $e.payload.model | .thinking_effort = $e.payload.effort
                elif $e.type == "compacted" then .usage = null
                elif $e.type == "event_msg" and $e.payload.type == "token_count"
                     and $e.payload.info != null then
                    .usage = $e.payload.info.last_token_usage.total_tokens |
                    .window = $e.payload.info.model_context_window
                else . end
            elif $agent == "agy" then
                # A CHECKPOINT carries the summarizing call usage, not the new context.
                if $e.type == "CHECKPOINT" then .usage = null
                elif $e.type == "PLANNER_RESPONSE" then
                    if ($e.input_tokens | nonnegative) then
                        .usage = $e.input_tokens + ($e.cache_read_tokens // 0)
                    else . end |
                    if ($e.model | type) == "string" and $e.model != "" then .model = $e.model else . end
                else . end
            else
                if $e.type == "system" and $e.subtype == "compact_boundary" then
                    .usage = null
                elif $e.type == "assistant" and $e.isSidechain != true
                     and $e.message.model != "<synthetic>" then
                    if ($e.message.usage.input_tokens | nonnegative) then
                        .usage = ($e.message.usage |
                        .input_tokens + (.cache_creation_input_tokens // 0)
                        + (.cache_read_input_tokens // 0))
                    else . end |
                    if $e.message.model != null then .model = $e.message.model else . end
                elif $e.type == "cost-state" then .models = $e.modelUsage
                else . end
            end
        ) |
        if $override != "" then
            .window = ($override | tonumber) | .source = "override"
        elif $agent == "codex" then .source = "session"
        elif $agent == "agy" then
            # Windows agy reports in /context; the transcript records none.
            ({"gemini-4-neon": 1048576}[(.model // "") | sub("-(minimal|low|medium|high|xhigh|max)$"; "")]) as $w |
            if $w != null then .window = $w | .source = "model-default"
            else .window = null | .source = "unknown" end
        else
            (.model // "") as $model |
            [(.models // {} | to_entries[]) |
                select((.key | sub("\\[1m\\]$"; "")) == $model)] as $matches |
            if (.models[$model].contextWindow | positive) then
                .window = .models[$model].contextWindow | .source = "session"
            elif ($matches | length) == 1 and ($matches[0].value.contextWindow | positive) then
                .window = $matches[0].value.contextWindow | .source = "session"
            elif ($catalog[$model | sub("\\[1m\\]$"; "")] | positive) then
                .window = $catalog[$model | sub("\\[1m\\]$"; "")] | .source = "catalog"
            elif (($model // "") | endswith("[1m]")) or
                 (($matches | length) == 1 and ($matches[0].key | endswith("[1m]"))) then
                .window = 1000000 | .source = "model-1m"
            elif (($model // "") | test("^claude-(3([.-]|$)|sonnet-4(-[0-9]{8})?$|opus-4(-[0-9]{8})?$|opus-4-1(-[0-9]{8})?$|sonnet-4-5(-[0-9]{8})?$|opus-4-5(-[0-9]{8})?$|haiku-4-5(-[0-9]{8})?$)")) then
                .window = 200000 | .source = "model-default"
            else .window = null | .source = "unknown" end |
            if ($no1m | ascii_downcase | IN("1", "true", "yes", "on"))
               and (.source == "catalog" or .source == "model-1m") and .window > 200000
            then .window = 200000 else . end
        end |
        # agy names the model with its effort: gemini-4-neon-high.
        if $agent == "agy" and ((.model // "") | test("-(minimal|low|medium|high|xhigh|max)$")) then
            (.model | capture("^(?<m>.*)-(?<e>minimal|low|medium|high|xhigh|max)$")) as $c |
            .model = $c.m | .thinking_effort = $c.e
        else . end |
        {agent: $agent, session_id: $id, model: .model, thinking_effort: .thinking_effort,
         context_used_percent: (if (.usage | nonnegative) and (.window | positive)
             then if $agent == "codex" then
                 if .window <= 12000 then 100 else
                     (.window - 12000) as $effective |
                     ([0, (.usage - 12000)] | max) as $used |
                     100 - (([0, ($effective - $used)] | max) / $effective * 100 | round)
                 end
             else ([0, ([100, (.usage / .window * 100 | round)] | min)] | max) end
             else null end),
         raw_context_used_percent: (if (.usage | nonnegative) and (.window | positive)
             then (.usage / .window * 100 | round) else null end),
         context_used_tokens: (if (.usage | nonnegative) then .usage else null end),
         context_bytes: .bytes, context_window: .window,
         context_source: .source} |
        if .context_used_percent != null then
            . + {assessment_basis:"percent",context_high:null,warning_threshold:null,guidance:null}
        else
            (if .context_used_tokens != null then
                {basis:"tokens",value:.context_used_tokens,threshold:100000}
             elif .context_bytes != null then
                {basis:"bytes",value:.context_bytes,threshold:400000}
             else {basis:"unavailable",value:null,threshold:null} end) as $fallback |
            .assessment_basis = $fallback.basis |
            .warning_threshold = $fallback.threshold |
            .context_high = (if $fallback.value == null then null
                             else $fallback.value >= $fallback.threshold end) |
            .guidance = ("context is unknown; " +
                if $fallback.value == null then
                    "no usable token or text-byte data; cannot assess context pressure. Do not assume low usage; consider a new session if this conversation is long."
                else
                    (if $fallback.basis == "tokens" then "latest recorded usage: \($fallback.value) tokens"
                     else "approximately \($fallback.value) UTF-8 text bytes; token usage is unknown" end) +
                    "; heuristic threshold: \($fallback.threshold) \($fallback.basis). " +
                    (if .context_high then
                        "Treat this as potentially excessive context. Summarize the current work and consider starting a new session before continuing substantial work."
                     else "Below the heuristic threshold; this does not prove low context usage. Recheck before substantial work." end)
                end)
        end
    ' "${transcript:-/dev/null}")
    print_result
}

main "$@"
