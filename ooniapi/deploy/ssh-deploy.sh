#!/usr/bin/env bash
# ssh-deploy.sh <service> <tag>
#
# Called from the services' buildspec.yml after the image is pushed. Runs
# deploy.sh on every host in DEPLOY_HOSTS over SSH, one host at a time, and
# stops (failing the build) at the first host where the deploy fails.
#
# The deploy key is only allowed to run deploy.sh: the hosts' authorized_keys
# entry forces the command, and the requested "<service> <tag>" arrives as its
# arguments (see README).
#
# Environment:
#   DEPLOY_HOSTS              space separated, e.g. "backend-hel.ooni.org backend-fsn.ooni.org"
#   DEPLOY_SSH_KEY_SECRET_ID  Secrets Manager secret holding the private key
#                             (default oonidevops/ooniapi/deploy_ssh_key)
#   DEPLOY_SSH_KEY            the private key itself, instead of the secret (local testing)
#   DEPLOY_USER               default ooniapi-deploy
#   DEPLOY_SSH_PORT           default 22
#   DEPLOY_TIMEOUT            seconds per host, default 600
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)

die() { echo "ssh-deploy: $*" >&2; exit 1; }

[[ $# -eq 2 ]] || die "usage: $0 <service> <tag>"
svc=$1
tag=$2
[[ $svc =~ ^[a-z-]+$ ]] || die "invalid service: $svc"
[[ $tag =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || die "invalid tag: $tag"
: "${DEPLOY_HOSTS:?DEPLOY_HOSTS is not set}"
DEPLOY_USER=${DEPLOY_USER:-ooniapi-deploy}
DEPLOY_SSH_PORT=${DEPLOY_SSH_PORT:-22}
DEPLOY_TIMEOUT=${DEPLOY_TIMEOUT:-600}
KNOWN_HOSTS=${KNOWN_HOSTS:-$here/known_hosts}

grep -q '^[^#]' "$KNOWN_HOSTS" 2>/dev/null || die "no host keys in $KNOWN_HOSTS"

keyfile=$(mktemp)
trap 'rm -f "$keyfile"' EXIT
if [[ -n ${DEPLOY_SSH_KEY:-} ]]; then
  printf '%s\n' "$DEPLOY_SSH_KEY" > "$keyfile"
else
  aws secretsmanager get-secret-value \
    --secret-id "${DEPLOY_SSH_KEY_SECRET_ID:-oonidevops/ooniapi/deploy_ssh_key}" \
    --query SecretString --output text > "$keyfile"
fi

for host in $DEPLOY_HOSTS; do
  echo "ssh-deploy: $svc:$tag -> $host"
  # The remote side always runs deploy.sh; "$svc $tag" become its arguments.
  if ! timeout "$DEPLOY_TIMEOUT" ssh \
      -n -i "$keyfile" -p "$DEPLOY_SSH_PORT" \
      -o BatchMode=yes -o IdentitiesOnly=yes \
      -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$KNOWN_HOSTS" \
      -o ConnectTimeout=15 -o ServerAliveInterval=30 \
      "$DEPLOY_USER@$host" "$svc $tag"; then
    die "deploy of $svc:$tag failed on $host; hosts after it were not deployed"
  fi
done
echo "ssh-deploy: deployed $svc:$tag to $DEPLOY_HOSTS"
