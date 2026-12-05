#!/usr/bin/env bash
set -euo pipefail
PIM="$(cd "$(dirname "$0")/.." && pwd)/pim"
export PIM_DRY_RUN=1
fail=0
check() { # expected, args...
    local want="$1"; shift
    local got; got="$("$PIM" "$@" 2>&1 | sed 's/ $//')" || true
    if [[ "$got" == "$want" ]]; then echo "ok   pim $*"; else echo "FAIL pim $*: got '$got' want '$want'"; fail=1; fi
}
check "pi --model anthropic/claude-sonnet-5-5 --thinking xhigh" sonnet
check "pi --model anthropic/claude-opus-5-5 --thinking xhigh" opus xhigh
check "pi --model openai/gpt-6.2-sol --thinking high" sol high
check "pi --model openai/gpt-6.2-astra --thinking medium" astra
check "pi --model openai/gpt-6.2-astra --thinking low -c" astra low -c
check "pi --model openai/gpt-6.2-astra --thinking medium -c" astra -c
if "$PIM" nope >/dev/null 2>&1; then echo "FAIL unknown alias accepted"; fail=1; else echo "ok   unknown alias rejected"; fi
for flag in -l --list; do
    out="$("$PIM" "$flag" 2>/dev/null)" && rc=0 || rc=$?
    if [[ $rc -eq 0 && "$out" == *sonnet*anthropic/claude-sonnet-5-5*xhigh* && "$out" == *astra*openai/gpt-6.2-astra*medium* && $(grep -c . <<<"$out") -ge 4 ]]; then
        echo "ok   pim $flag lists aliases on stdout"
    else echo "FAIL pim $flag: rc=$rc out='$out'"; fail=1; fi
done
exit $fail
