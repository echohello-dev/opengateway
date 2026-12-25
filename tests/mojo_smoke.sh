#!/usr/bin/env bash
# Start a built Mojo gateway and check how it rejects malformed chat bodies.
# Usage: tests/mojo_smoke.sh <path-to-binary>. The binary listens on 127.0.0.1:8080.
set -uo pipefail

export ROOT_KEY=sk-ci-smoke
url=http://127.0.0.1:8080
log=$(mktemp)
out=$(mktemp)

"$1" >"$log" 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null; rm -f "$log" "$out"' EXIT

for _ in $(seq 1 60); do
    curl -sf "$url/health" >/dev/null && break
    sleep 0.5
done
echo "health -> $(curl -s "$url/health")"

failed=0
check() {
    local name=$1 want=${2:-request body must be a JSON object} status
    status=$(curl -s -o "$out" -w '%{http_code}' -X POST "$url/v1/chat/completions" \
        -H "Authorization: Bearer $ROOT_KEY" -H 'Content-Type: application/json' \
        --data-binary @-)
    echo "$name -> $status $(cat "$out")"
    if [[ $status != 400 ]] || ! grep -q "$want" "$out"; then
        failed=1
    fi
}

# Control: well-formed JSON, so a failure below is down to the malformed body.
printf '{"messages":[]}' | check control 'missing field: model'
printf '{"model":' | check truncated
printf '\377\376{' | check not-utf8
printf '{"model":"\377"}' | check not-utf8-value
head -c 200000 /dev/zero | tr '\0' '[' | check too-deep

if [[ $failed != 0 ]]; then
    echo "--- server log ---"
    tail -20 "$log"
    exit 1
fi
