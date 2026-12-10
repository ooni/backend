#!/usr/bin/env bash
# The checks, against a stack run.sh started. Needs curl, jq and docker compose.
# The check-in probe_cc check is added by #1145.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
E2E_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${E2E_DIR}"

ROUTER_URL="http://localhost:${ROUTER_PORT:-8080}"
FAILURES=0

pass() { echo "  PASS: $*"; }
fail() { echo "  FAIL: $*"; FAILURES=$((FAILURES + 1)); }

echo "=== [1/3] router reachable ==="
if curl -fsS "${ROUTER_URL}/health" >/dev/null; then
    pass "router /health responded"
else
    echo "router is not reachable at ${ROUTER_URL} - is the stack up? (docker compose up -d)" >&2
    exit 1
fi

echo "=== [2/3] real client: submit a measurement via containerized miniooni ==="
# example has no network targets: covers credential sign-up and submission,
# not check-in.
# The router's IP, not its name: probe-cli rejects names that resolve to
# private addresses
ROUTER_CONTAINER_ID="$(docker compose ps -q router || true)"
ROUTER_IP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "${ROUTER_CONTAINER_ID}" 2>/dev/null || true)"
if [ -z "${ROUTER_IP}" ]; then
    echo "could not resolve the router container's IP address (is it running? try: docker compose ps router)" >&2
    exit 1
fi
ROUTER_URL_FROM_CONTAINER="http://${ROUTER_IP}"

# --no-deps: else compose may recreate running services (docker/compose#9600)
MINIOONI_LOG="$(mktemp)"
echo "--- miniooni output begins (resolved to ${ROUTER_URL_FROM_CONTAINER}; some docker-compose container-state noise may be interleaved before it starts) ---"
if docker compose --profile client run --rm --no-deps miniooni example \
        --probe-services "${ROUTER_URL_FROM_CONTAINER}" \
        --software-name e2e-harness \
        --no-json \
        --verbose \
        --yes 2>&1 | tee "${MINIOONI_LOG}"; then
    :
else
    fail "miniooni exited non-zero running the 'example' experiment"
fi
echo "--- miniooni output ends ---"

measurement_uid="$(grep -oE 'explorer\.ooni\.org/m/[A-Za-z0-9_.]+' "${MINIOONI_LOG}" | tail -n1 | sed 's#.*/m/##' || true)"
if [ -z "${measurement_uid}" ]; then
    fail "could not find a measurement UID in miniooni's output (see ${MINIOONI_LOG}); submission likely failed"
else
    pass "miniooni submitted a measurement (uid=${measurement_uid})"
fi

# a failed registration is logged at debug level
if grep -q -E "userauth: credential submission failed, falling back to collector|credentials unavailable, submitting without credential" "${MINIOONI_LOG}"; then
    fail "miniooni fell back to uncredentialed submission (see ${MINIOONI_LOG} for why) - anonymous-credentials sign-in did not work"
elif grep -q "userauth: registering for a new anonymous credential" "${MINIOONI_LOG}"; then
    pass "miniooni attempted the anonymous-credentials sign-in path (no fallback logged)"
else
    fail "miniooni's output shows no sign of attempting the anonymous-credentials path at all (see ${MINIOONI_LOG})"
fi

echo "=== [3/3] retrieval + anonymous-credentials verification ==="
if [ -n "${measurement_uid}" ]; then
    found=0
    report_id="" verification_status=""
    # fastpath writes asynchronously
    for _ in $(seq 1 30); do
        meta="$(curl -sS "${ROUTER_URL}/api/v1/measurement_meta?measurement_uid=${measurement_uid}" || true)"
        report_id="$(echo "${meta}" | jq -r '.report_id // empty' 2>/dev/null || true)"
        if [ -n "${report_id}" ]; then
            verification_status="$(echo "${meta}" | jq -r '.verification_status // empty' 2>/dev/null || true)"
            found=1
            break
        fi
        sleep 2
    done
    if [ "${found}" = "1" ]; then
        pass "measurement_meta returned report_id=${report_id} for uid=${measurement_uid}"
    else
        fail "measurement ${measurement_uid} never became retrievable via /api/v1/measurement_meta after 60s"
    fi

    # the server's check of the credential
    if [ "${found}" = "1" ]; then
        if [ "${verification_status}" = "verified" ]; then
            pass "measurement ${measurement_uid} has verification_status=verified (anonymous-credentials proof checked out server-side)"
        else
            fail "measurement ${measurement_uid} has verification_status='${verification_status}', expected 'verified'"
        fi
    fi
else
    fail "skipped retrieval check: no measurement UID from step 2"
fi

echo
if [ "${FAILURES}" -eq 0 ]; then
    echo "all checks passed"
    exit 0
else
    echo "${FAILURES} check(s) failed"
    exit 1
fi
