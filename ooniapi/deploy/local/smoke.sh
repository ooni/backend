#!/usr/bin/env bash
# Checks routing and caching of the local test stack. Run from the deploy
# directory after `docker compose up -d --wait` (see README, "Testing locally").
set -uo pipefail
HTTPS_PORT=${HTTPS_PORT:-$(sed -n 's/^HTTPS_PORT=//p' .env)}
HTTPS_PORT=${HTTPS_PORT:-443}
fails=0

tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT

# get <host> <path> [curl args...]: prints "<status> | <Cache-Status> | <first body line>"
get() {
  local host=$1 path=$2 status cs; shift 2
  status=$(curl -sk --max-time 70 --resolve "$host:$HTTPS_PORT:127.0.0.1" \
    -D "$tmp/h" -o "$tmp/b" -w '%{http_code}' "$@" "https://$host:$HTTPS_PORT$path")
  cs=$(tr -d '\r' < "$tmp/h" | sed -n 's/^[Cc]ache-[Ss]tatus: //p')
  echo "$status | ${cs:--} | $(head -1 "$tmp/b")"
}
check() {  # check <description> <expected regex> <actual>
  if [[ $3 =~ $2 ]]; then echo "ok    $1: $3"; else echo "FAIL  $1: got '$3', want /$2/"; fails=$((fails+1)); fi
}

echo "-- routing"
check "ooniauth"                 '^200 \| [^|]* \| ooniauth '         "$(get api.localhost /api/v2/ooniauth/x)"
check "oonirun"                  '^200 \| [^|]* \| oonirun '          "$(get api.localhost /api/v2/oonirun/x)"
check "ooniprobe"                '^200 \| [^|]* \| ooniprobe '        "$(get api.localhost /api/v1/check-in -X POST)"
check "anonc, no version"        '^200 \| [^|]* \| ooniprobe-legacy ' "$(get api.localhost /api/v1/manifest)"
check "anonc, version 0.1.0"     '^200 \| [^|]* \| ooniprobe-legacy ' "$(get api.localhost /api/v1/manifest -H 'X-Protocol-Version: 0.1.0')"
check "anonc, version 0.2.0"     '^200 \| [^|]* \| ooniprobe '        "$(get api.localhost /api/v1/manifest -H 'X-Protocol-Version: 0.2.0')"
check "oonifindings"             '^200 \| [^|]* \| oonifindings '     "$(get api.localhost /api/v1/incidents/search)"
check "oonimeasurements"         '^200 \| [^|]* \| oonimeasurements ' "$(get api.localhost /api/v1/aggregation)"
check "testlists"                '^200 \| [^|]* \| testlists '        "$(get api.localhost /api/_/url-priorities/list)"
check "fallback to legacy"       '^200 \| [^|]* \| legacy '           "$(get api.localhost /api/v1/something-else)"
check "bad method"               '^405 '                     "$(get api.localhost /api/v1/something-else -X PATCH)"
check "direct hostname"          '^200 \| [^|]* \| ooniprobe '        "$(get ooniprobe.localhost /anything)"
check "legacy hostname"          '^200 \| [^|]* \| legacy '           "$(get backend.localhost /anything)"

echo "-- caching (oonimeasurements, stored in valkey)"
k=$RANDOM$RANDOM
u="/api/v1/measurements?cc=max-age%3D60&k=$k"
check "max-age, first"           '^200 \| Souin; fwd=uri-miss; stored'  "$(get api.localhost "$u")"
check "max-age, second"          '^200 \| Souin; hit'           "$(get api.localhost "$u")"
check "with Authorization"       '^200 \| - \| oonimeasurements'                   "$(get api.localhost "$u" -H 'Authorization: Bearer oonitok_x')"
get api.localhost "/api/v1/measurements?k=$k-2" >/dev/null
check "no Cache-Control, second" '^200 \| Souin; fwd=uri-miss' "$(get api.localhost "/api/v1/measurements?k=$k-2")"
check "POST not cached"          '^200 \| Souin; fwd=bypass'                 "$(get api.localhost "$u" -X POST)"
check "slow response (15s)"      '^200 \| '                     "$(get api.localhost "/api/v1/measurements?sleep=15&k=$k-3")"
keys=$(docker compose exec -T valkey valkey-cli -n 1 dbsize | tr -d '\r')
check "keys in valkey db 1"      '^[1-9]'                    "$keys"

echo
if (( fails )); then echo "$fails check(s) failed"; exit 1; fi
echo "all checks passed"
