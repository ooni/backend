#!/usr/bin/env bash
# Builds the images, starts the stack, runs the checks and tears it down.
#   SKIP_BUILD=1  reuse built images
#   KEEP_UP=1     leave the stack running
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
E2E_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${E2E_DIR}"

cleanup() {
    status=$?
    if [ "${status}" -ne 0 ] || [ "${DUMP_LOGS_ALWAYS:-0}" = "1" ]; then
        echo "=== docker compose logs (last 200 lines/service) ==="
        docker compose logs --tail=200 || true
    fi
    if [ "${KEEP_UP:-0}" != "1" ]; then
        echo "=== tearing down ==="
        docker compose down -v --remove-orphans || true
    fi
    exit "${status}"
}
trap cleanup EXIT

if [ "${SKIP_BUILD:-0}" != "1" ]; then
    echo "=== building ooniapi service images ==="
    ./scripts/build-images.sh
fi

echo "=== building miniooni (probe-cli ref: ${PROBE_CLI_REF:-master}) ==="
docker compose build miniooni

echo "=== fetching ClickHouse schema from ooni/devops ==="
./clickhouse/fetch_schema.sh clickhouse/schema.sql

echo "=== starting stack ==="
docker compose up -d --wait --wait-timeout 180

echo "=== running checks ==="
./scripts/run-checks.sh
