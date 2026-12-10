#!/usr/bin/env bash
# Each service's make docker-build, which dereferences the common/ symlink
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
E2E_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
OONIAPI_DIR="$(cd "${E2E_DIR}/../.." && pwd)"

SERVICES=(ooniauth oonifindings oonimeasurements ooniprobe oonirun testlists)
ENV_LABEL="${ENV_LABEL:-e2e}"

for svc in "${SERVICES[@]}"; do
    svc_dir="${OONIAPI_DIR}/services/${svc}"
    if [ ! -d "${svc_dir}" ]; then
        echo "error: expected service directory not found: ${svc_dir}" >&2
        exit 1
    fi
    echo "==> building ${svc} (image ooni-e2e/${svc}:${ENV_LABEL})"
    make -C "${svc_dir}" docker-build \
        IMAGE_NAME="ooni-e2e/${svc}" \
        ENV_LABEL="${ENV_LABEL}"
done

echo "==> all ooniapi service images built with tag :${ENV_LABEL}"
