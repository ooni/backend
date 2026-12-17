#!/usr/bin/env bash
# deploy.sh <service> <tag>
#
# Sets the image tag of one service in .env, pulls it and recreates the
# service's containers. If they are not healthy within HEALTH_TIMEOUT seconds,
# the previous tag is put back and the script exits non-zero.
#
# Requests arriving while the containers restart are held by Caddy
# (lb_try_duration in the Caddyfile), so a restart shows up as a slow response
# rather than an error.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

HEALTH_TIMEOUT=${HEALTH_TIMEOUT:-180}

die() { echo "deploy: $*" >&2; exit 1; }

[[ $# -eq 2 ]] || die "usage: $0 <service> <tag>"
svc=$1
tag=$2
[[ $svc =~ ^(ooniauth|oonifindings|oonimeasurements|ooniprobe|ooniprobe-legacy|oonirun|testlists)$ ]] || die "unknown service: $svc"
[[ $tag =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || die "invalid tag: $tag"

var="$(echo "$svc" | tr 'a-z-' 'A-Z_')_TAG"
prev=$(sed -n "s/^${var}=//p" .env)
[[ -n $prev ]] || die "$var missing from .env"

# Each service has its own pipeline, so deploys can overlap: one at a time.
exec 9>.deploy.lock
flock -w 600 9 || die "another deploy is still running"

set_tag() { sed -i "s|^${var}=.*|${var}=$1|" .env; }

wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) states
  while (( SECONDS < deadline )); do
    sleep 3
    states=$(docker compose ps -aq "$svc" | xargs -r docker inspect \
      -f '{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{else}}healthy{{end}}' | sort -u)
    [[ $states == "running/healthy" ]] && return 0
    [[ $states == *unhealthy* ]] && return 1
  done
  echo "deploy: not healthy after ${HEALTH_TIMEOUT}s" >&2
  return 1
}

echo "deploy: $svc $prev -> $tag"
set_tag "$tag"
if docker compose pull -q "$svc" && docker compose up -d --no-deps "$svc" && wait_healthy; then
  echo "deploy: $svc:$tag is healthy"
  exit 0
fi

docker compose logs --tail 50 "$svc" >&2 || true
echo "deploy: rolling back $svc to $prev" >&2
set_tag "$prev"
docker compose up -d --no-deps "$svc"
die "deploy of $svc:$tag failed"
