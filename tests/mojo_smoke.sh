#!/usr/bin/env bash
# Start a built Mojo gateway against the mock upstream and check its chat paths.
# Usage: tests/mojo_smoke.sh <path-to-binary>. The binary listens on 127.0.0.1:8080.
set -uo pipefail

# Startup refuses short or well-known root keys.
export ROOT_KEY=sk-ci-smoke-throwaway-0123456789
export OPENAI_API_KEY=sk-mock-local
export OPENAI_BASE_URL=http://127.0.0.1:9100/v1
# The mock upstream is on loopback, which the outbound policy blocks by default.
export OUTBOUND_ALLOW_PRIVATE_NETWORKS=1
url=http://127.0.0.1:8080
log=$(mktemp)
out=$(mktemp)

python "$(dirname "$0")/mock_upstream.py" 9100 >/dev/null 2>&1 &
mock=$!
"$1" >"$log" 2>&1 &
pid=$!
trap 'kill "$pid" "$mock" 2>/dev/null; rm -f "$log" "$out"' EXIT

for _ in $(seq 1 60); do
    curl -sf "$url/health" >/dev/null && break
    sleep 0.5
done
echo "health -> $(curl -s "$url/health")"

failed=0
bad='request body must be a JSON object'
# check <name> <status> <pattern> [token], with the request body on stdin.
check() {
    local status
    status=$(curl -s -m 20 -o "$out" -w '%{http_code}' -X POST "$url/v1/chat/completions" \
        -H "Authorization: Bearer ${4-$ROOT_KEY}" -H 'Content-Type: application/json' \
        --data-binary @-)
    echo "$1 -> $status $(tr '\n' ' ' <"$out")"
    [[ $status == "$2" ]] && grep -q "$3" "$out"
}

# A bad token is 401 before the body is looked at.
bad_key='invalid virtual key'
printf '' | check auth-empty 401 "$bad_key" sk-nope || failed=1
printf '{"model":' | check auth-truncated 401 "$bad_key" sk-nope || failed=1
printf '{"model":"nope","messages":[]}' | check auth-unknown-model 401 "$bad_key" sk-nope || failed=1

# A well-formed request rejected inside the handler.
printf '{"messages":[]}' | check control 400 'missing or empty field: model' || failed=1
printf '{"model":' | check truncated 400 "$bad" || failed=1
printf '\377\376{' | check not-utf8 400 "$bad" || failed=1
printf '{"model":"gpt-4o-mini","messages":[{"role":"user","content":"\377"}]}' |
    check not-utf8-value 400 "$bad" || failed=1
head -c 200000 /dev/zero | tr '\0' '[' | check too-deep 400 "$bad" || failed=1

# Through the bridge to the mock upstream, unary and streaming.
chat='{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}]'
printf '%s}' "$chat" | check unary 200 'Hello, streaming world!' || failed=1
printf '%s,"stream":true}' "$chat" | check stream 200 'data: \[DONE\]' || failed=1
# A rejected stream is an error status, not an empty 200 stream.
rejected='{"model":"gpt-rejected","messages":[{"role":"user","content":"hi"}]'
printf '%s}' "$rejected" | check rejected 502 'upstream_auth_failed' || failed=1
printf '%s,"stream":true}' "$rejected" | check rejected-stream 502 'upstream_auth_failed' || failed=1
printf '%s}' "$chat" | check unary-after-stream 200 'Hello, streaming world!' || failed=1

metrics=$(curl -s "$url/metrics" | grep '^opengateway_tokens_total')
echo "metrics -> $metrics"
[[ -n $metrics ]] || failed=1

if ((failed)); then
    echo "--- server log ---"
    tail -20 "$log"
    exit 1
fi
