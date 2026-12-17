# OONI API: docker compose deployment

This directory replaces ECS for the services in `ooniapi/services`. The
services run under docker compose on the two Hetzner bare-metal hosts,
`backend-hel.ooni.org` and `backend-fsn.ooni.org`. Each host runs the same
stack, and DNS sends clients to both. Caddy replaces the ALB, the nginx
`reverseproxy` service, and the hosts' own nginx on ports 80/443.
CodePipeline still does the builds; the final step now deploys to both hosts
over SSH instead of to ECS.

```
GitHub ──▶ CodePipeline ──▶ CodeBuild (services/<svc>/buildspec.yml)
                              build ▶ smoke test ▶ push ooni/api-<svc>:<label>
                              ssh-deploy.sh ──SSH──▶ backend-hel, then backend-fsn
                                                          │ (forced command: deploy.sh)
             ┌──────── each host (backend-hel, backend-fsn) ▼ ───────────────┐
api.ooni.io  │ Caddy :443 ──▶ ooniprobe ×2  oonimeasurements ×2              │
(both IPs) ─▶│  TLS + path    ooniauth  oonifindings  oonirun  testlists     │
             │  routing       ooniprobe-legacy                               │
             │   ├─ cache ──▶ valkey (also the services' rate limiter)       │
             │   ├─ no match ─▶ LEGACY_BACKEND_URL (backend-fsn's nginx)     │
             │   ├─ LEGACY_HOSTS ─▶ this host's nginx :8080                  │
             │   └─ *.th ────▶ TH_UPSTREAMS (wcth hosts)                     │
             └───────────────────────────────────────────────────────────────┘
```

| File | Purpose |
|---|---|
| `docker-compose.yml` | Caddy, valkey and every API service |
| `Caddyfile` | TLS, routing and caching. The routing is a 1:1 port of the ALB rules and the nginx `reverseproxy` |
| `caddy.Dockerfile` | Caddy with the HTTP cache and Route 53 modules, built on the host |
| `deploy.sh` | Runs on a host: sets a service's tag, recreates it, and rolls back if it isn't healthy |
| `ssh-deploy.sh` | Runs in CodeBuild: runs `deploy.sh` on each host over SSH and fails the build if any deploy fails |
| `known_hosts` | SSH host keys of the two hosts, checked by `ssh-deploy.sh` |
| `.env.example` | Image tags, replica counts, hostnames and per-host settings |
| `env/*.env.example` | Per-service secrets and settings (the same variables as the ECS task definitions), plus `caddy.env` |
| `local/` | Local test stack: stub services, a stand-in deploy host and a smoke test ([Testing locally](#5-testing-locally)) |

## How a deploy works

1. A push to `master` touching `ooniapi/services/<svc>/**` or
   `ooniapi/common/**` triggers that service's pipeline. This part is
   unchanged.
2. CodeBuild runs the service's `buildspec.yml`:
   - It builds the image, runs the smoke test, and pushes
     `ooni/api-<svc>:<YYYYMMDD>-<sha8>` (plus the `latest` and `v<version>`
     tags) to Docker Hub.
   - If the project has a `DEPLOY_HOSTS` environment variable, it then runs
     `ssh-deploy.sh <svc> <label>`.
3. `ssh-deploy.sh` fetches the deploy key from Secrets Manager and connects
   to each host in `DEPLOY_HOSTS` in turn as `ooniapi-deploy`, checking the
   host key against `known_hosts`. The key can only run
   `sudo /opt/ooniapi/deploy.sh <svc> <label>` (see [Deploy user](#deploy-user)).
   If the deploy fails on a host, the build fails and the hosts after it are
   left alone. List backend-hel first: it gets less traffic.
4. `deploy.sh` on the host does the following:
   - Writes the tag to `.env`.
   - Runs `docker compose pull` and `docker compose up -d` for that service.
   - Waits up to 180s for every container to pass its `/health` check.
   - If they don't pass, it writes the previous tag back, starts the previous
     version again, and exits non-zero. The build then fails.

A failed deploy on backend-fsn leaves backend-hel on the new version. Rerun
the pipeline once fixed, or roll backend-hel back by hand
([Operations](#4-operations)).

**Downtime.** A deploy restarts the service's containers on one host at a
time. While they are down, Caddy holds incoming requests and retries for up to
30s (`lb_try_duration`), so a normal deploy shows up as a few slow responses
rather than errors. Two cases still fail:
- POSTs that are in flight when the old container stops.
- Requests during a broken release, once they have waited the full 30s and
  before the rollback finishes.

Tested locally with stub services that take 5s to start, under constant POST
load:
- A normal deploy: no errors, and the slowest request took 5.6s.
- A release that crashed on start: it was rolled back, and requests were held
  for up to 27s with a 20s health timeout. With the default 180s timeout,
  requests would start failing after 30s.

`ooniprobe-legacy` stays on a pinned tag and is only deployed by hand.

## 1. Host setup

Do this on both hosts. They already run the legacy API (nginx, gunicorn,
fastpath) from the `ooni-backend` Ansible role, which keeps running.

**Sizing.** The ECS memory reservations add up to about 6.4 GB at the default
replica counts, and oonimeasurements can use up to 3 GB per replica. Add
valkey's `VALKEY_MAXMEMORY` (default 1 GB). Check that this fits next to the
legacy services on each host.

### Software and files

As root:

```sh
# Docker Engine with the compose plugin, v2.20 or newer
git clone https://github.com/ooni/backend /opt/ooniapi-src
ln -s /opt/ooniapi-src/ooniapi/deploy /opt/ooniapi
cd /opt/ooniapi
cp .env.example .env
for f in env/*.example; do cp "$f" "${f%.example}"; done
chmod 600 .env env/*.env
```

`deploy.sh` needs Linux (GNU `sed`, `flock`).

### Configuration

- **`env/*.env`.** Fill these in from the secrets under
  `/oonidevops/secrets/ooni_services/` in Parameter Store and the values in
  `tf/environments/prod/main.tf`. Each file lists exactly what the matching
  ECS task definition set.
- **`.env`.** Set the `*_TAG` values to the tags running on ECS today. Set
  the values marked *per host*:

  | Variable | backend-fsn | backend-hel |
  |---|---|---|
  | `LEGACY_HOSTS` | `backend-fsn.ooni.org, deb.ooni.org` | `backend-hel.ooni.org` |
  | `LEGACY_BACKEND_URL` | `http://host.docker.internal:8080` (its own nginx) | `https://backend-fsn.ooni.org` |

  `LEGACY_HOSTS` lists every name the host's nginx serves. Check
  `/etc/nginx/sites-enabled` for the full list.

`.env` and `env/*.env` are git-ignored. If you manage them with Ansible, edit
`.env` with `lineinfile` rather than a template, because `deploy.sh` rewrites
the `*_TAG` lines.

### Network access

On ECS the services reached everything inside the AWS VPC. From Hetzner:

- **Postgres (RDS)** is publicly accessible. Allow both hosts' IPs on 5432 in
  its security group.
- **ClickHouse** is on Hetzner already. Allow both hosts in its firewall if
  needed.
- **Fastpath.** `FASTPATH_URLS` (ooniprobe, port 8472) and `OTHER_COLLECTORS`
  (oonimeasurements, port 8475) used the fastpath instances' private IPs. Use
  addresses the hosts can reach instead, and open those ports to the two
  hosts.
- **S3.** ooniprobe got S3 access from its ECS task role. Create an IAM user
  with the same policy (`local.ooniprobe_s3_policy`) and put its keys in
  `env/ooniprobe.env`.
- **Valkey.** Replaced by the `valkey` container
  ([Valkey and caching](#valkey-and-caching)). ElastiCache isn't used from the
  hosts.

### Coexisting with nginx

Caddy needs ports 80 and 443, which the hosts' nginx uses today. Change the
`ooni-backend` role's nginx config (`nginx-api.conf`,
`deb_ooni_org.nginx.conf`) so that nginx stops serving on them:

- Replace every `listen 80`, `listen 443 ssl http2` and `listen [::]:443 ...`
  with `listen 8080` (no TLS). Caddy now terminates TLS and passes the
  original `Host`, so nginx's `server_name` matching still works.
- Drop the `ssl_*` lines. dehydrated is no longer needed for these names.
- Move the `127.0.0.1:80` stub_status server to another port, e.g.
  `127.0.0.1:8081`, and update Netdata to match.
- Keep `listen 127.0.0.1:17744`. It's for Tor.
- Caddy is now nginx's direct client. The client address arrives in
  `X-Forwarded-For`.

**Firewall.** Port 8080 must be reachable from the containers but not from
outside. Containers reach the host through the `br-ooniapi` bridge. The
compose file fixes that name. Add to `/etc/ooni/nftables/`:

```
add rule inet filter input iifname "br-ooniapi" tcp dport 8080 counter accept comment "nginx from ooniapi containers"
```

Remove `/etc/ooni/nftables/tcp/443.nft` from the role. Docker publishes
80/443 itself.

**`flush ruleset` deletes Docker's rules.** The `nftables` role's
`nftables.conf` starts with `flush ruleset`, which deletes Docker's NAT and
filter rules. After any nftables reload, published ports and container egress
stop working until `systemctl restart docker`. Before installing Docker,
replace `flush ruleset` with commands that only reset OONI's own table:

```
table inet filter
delete table inet filter
```

### Deploy user

The CodeBuild deploy key can only run `deploy.sh`.

```sh
useradd --create-home --shell /bin/sh ooniapi-deploy
echo 'ooniapi-deploy ALL=(root) NOPASSWD: /opt/ooniapi/deploy.sh' > /etc/sudoers.d/ooniapi-deploy
install -d -m 700 -o ooniapi-deploy /home/ooniapi-deploy/.ssh
# One line; the key is the public half of the Secrets Manager key (section 2)
cat > /home/ooniapi-deploy/.ssh/authorized_keys <<'EOF'
restrict,command="set -f; exec sudo -n /opt/ooniapi/deploy.sh $SSH_ORIGINAL_COMMAND" ssh-ed25519 AAAA... ooniapi-deploy
EOF
```

- **`restrict`** turns off PTYs and port, agent and X11 forwarding.
- **The forced command** always runs `deploy.sh`. The requested command
  becomes its arguments. It is word-split only (`set -f` turns off globbing)
  and never interpreted by a shell.
- **`deploy.sh` checks its arguments.** The service must be on its allowlist
  and the tag must match `^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$`.

The local test checks that `id`, `;`, `$(...)` and backticks all end at the
usage error. It also checks that a login without a command and port
forwarding are refused.

If `ssh_users` or `sshd_config` restricts logins (`AllowUsers`,
`AllowGroups`), add `ooniapi-deploy`. Add both hosts' keys to `known_hosts`
in this directory and commit it:

```sh
awk -v h="$(hostname -f)" '{print h, $1, $2}' /etc/ssh/ssh_host_ed25519_key.pub
```

### First start

```sh
cd /opt/ooniapi
docker compose up -d       # builds Caddy the first time
docker compose ps          # every service should become (healthy)
```

## 2. Pipeline changes (ooni/devops terraform)

The buildspecs in this repo are already updated. Without `DEPLOY_HOSTS`, they
behave exactly as before: they still write `imagedefinitions.json`, so the ECS
deploy stage keeps working. Both can run in parallel until cutover.

**a. The deploy key.** Generate it and store the private half in Secrets
Manager:

```sh
ssh-keygen -t ed25519 -N '' -C ooniapi-deploy -f ooniapi-deploy
aws secretsmanager create-secret --name oonidevops/ooniapi/deploy_ssh_key \
  --secret-string file://ooniapi-deploy
```

Put `ooniapi-deploy.pub` in both hosts' `authorized_keys` (above), then delete
the local copies.

**b. Let CodeBuild deploy.** In `modules/ooniapi_service_deployer` and
`modules/ooni_docker_build` (used by testlists), add a variable and pass it to
the CodeBuild project:

```hcl
variable "deploy_hosts" {
  description = "Hosts ssh-deploy.sh deploys to, in order. Empty disables the deploy."
  type        = list(string)
  default     = []
}

# in aws_codebuild_project.ooniapi, environment { ... }
dynamic "environment_variable" {
  for_each = length(var.deploy_hosts) == 0 ? [] : [join(" ", var.deploy_hosts)]
  content {
    name  = "DEPLOY_HOSTS"
    value = environment_variable.value
  }
}
```

Add this statement to `aws_iam_policy.codebuild`:

```json
{
  "Effect": "Allow",
  "Action": "secretsmanager:GetSecretValue",
  "Resource": "arn:aws:secretsmanager:${var.aws_region}:${local.account_id}:secret:oonidevops/ooniapi/deploy_ssh_key-*"
}
```

Then set `deploy_hosts = ["backend-hel.ooni.org", "backend-fsn.ooni.org"]` on
each `ooniapi_<svc>_deployer` module and on `testlists_builder`. CodeBuild
reaches the hosts over the internet on port 22. Its addresses aren't fixed
unless the project runs in a VPC with a NAT gateway. If port 22 is limited to
known addresses, either do that and allow the NAT's address, or allow AWS's
published CodeBuild ranges for the region.

**c. After cutover, drop ECS.**
- Remove the `Deploy` stage and the Build action's `output_artifacts` from
  `aws_codepipeline`.
- Remove the `ecs_*` variables.
- Remove the `make imagedefinitions.json`, `cat imagedefinitions.json` and
  `artifacts:` lines from the buildspecs.
- Remove the ECS services, the ALB, `ooniapi_reverseproxy` and the ElastiCache
  cache.
- Remove the testlists EC2 instance and its Ansible role.

## 3. Caddy, DNS and TLS

### Routing

| Matcher | Service |
|---|---|
| `/api/v2/ooniauth/*`, `/api/v1/user_{register,login,refresh_token}`, `/api/_/account_metadata` | ooniauth |
| `/api/v2/oonirun/*` | oonirun |
| `/api/v2/ooniprobe/*`, `/api/v1/{login,register,update/*,check-in*,test-helpers*,geolookup*,collectors*}`, `/api/v1/test-list/{urls,tor-targets,psiphon-config}`, `/report*`, `/bouncer/net-tests*`, `/api/_/{show_countries,debug}_prioritization` | ooniprobe |
| `/api/v1/{manifest,submit_measurement,sign_credential}*` with `X-Protocol-Version: 0.1.0` or with no such header | ooniprobe-legacy |
| the same paths with any other `X-Protocol-Version` | ooniprobe |
| `/api/v1/incidents/*` | oonifindings |
| `/api/v1/{measurements,raw_measurement,measurement_meta,torsf_stats,aggregation,observations,analysis,detector/changepoints}` | oonimeasurements |
| `/api/_/url-submission/test-list/*`, `/api/_/url-priorities/{list,update}`, `/api/v1/url-submission/{submit,update-url}` | testlists |
| anything else (methods other than GET/POST/HEAD/OPTIONS/PUT/DELETE get 405) | `LEGACY_BACKEND_URL` |
| `<service>.$DIRECT_DOMAIN_SUFFIX` (whole host) | that service |
| `$LEGACY_HOSTS` (whole host) | `LOCAL_NGINX_URL`, this host's nginx |
| `$TH_HOSTS` | `$TH_UPSTREAMS`, load-balanced |

When a service takes over a route from the legacy backend, update the matching
`@matcher`. Then apply the change on each host:

```sh
cd /opt/ooniapi && git -C /opt/ooniapi-src pull
docker compose exec caddy caddy validate --config /etc/caddy/Caddyfile
docker compose exec caddy caddy reload   --config /etc/caddy/Caddyfile   # no downtime
```

Changes to the hostnames in `.env` need `docker compose up -d caddy` instead,
because they are passed in as environment variables.

### DNS

Point every name in `API_HOSTS`, `TH_HOSTS` and `<service>.prod.ooni.io` at
both hosts: A records for 162.55.247.208 (fsn) and 65.108.192.151 (hel), and
AAAA records if both hosts have IPv6. To take a host out automatically when
it fails, use Route 53 multivalue answer records with a health check per host
on `https://<host>/health`. Plain round-robin records keep sending part of the
clients to a dead host until someone edits DNS.

### Certificates

Both hosts serve the same names, so a Let's Encrypt HTTP-01 or TLS-ALPN
challenge can be answered by the wrong host. Caddy therefore uses DNS-01
through Route 53 (`acme_dns route53`). This works on either host and before
DNS points at them. Each host gets and renews its own certificates.

Create an IAM user and put its keys in `env/caddy.env`, with this policy:

```json
[
  {"Effect": "Allow", "Action": ["route53:ListHostedZonesByName", "route53:ListHostedZones", "route53:GetChange"], "Resource": "*"},
  {"Effect": "Allow", "Action": "route53:ListResourceRecordSets",
   "Resource": ["arn:aws:route53:::hostedzone/<ooni.io zone>", "arn:aws:route53:::hostedzone/<ooni.org zone>"]},
  {"Effect": "Allow", "Action": "route53:ChangeResourceRecordSets",
   "Resource": ["arn:aws:route53:::hostedzone/<ooni.io zone>", "arn:aws:route53:::hostedzone/<ooni.org zone>"],
   "Condition": {
     "ForAllValues:StringLike": {"route53:ChangeResourceRecordSetsNormalizedRecordNames": ["_acme-challenge.*"]},
     "ForAllValues:StringEquals": {"route53:ChangeResourceRecordSetsRecordTypes": ["TXT"]}}}
]
```

Wiping the `caddy_data` volume makes Caddy request every certificate again.
Let's Encrypt allows 5 certificates for the same set of names per week, so
don't do it repeatedly.

### Client IPs

Caddy sets `X-Forwarded-For` to the real client address. It discards any
`X-Forwarded-For` the client sends, unless the client is listed in
`trusted_proxies`. The rate limiter (`common/rate_limit_quotas.py`) takes the
first `X-Forwarded-For` entry, so clients can no longer spoof it. If you put a
CDN in front of Caddy, add its ranges under `servers { trusted_proxies ... }`
in the global block. Otherwise every request appears to come from the CDN.

### Valkey and caching

Each host runs one `valkey` container (valkey 8, the engine the ElastiCache
cache ran). It has two uses:

- **Database 0:** the services' rate limiter (`VALKEY_URL` in
  `env/oonimeasurements.env`), as ElastiCache was on AWS.
- **Database 1:** Caddy's HTTP cache.

It isn't persisted, and it evicts the least recently used keys past
`VALKEY_MAXMEMORY` (default 1 GB). It isn't published: only the containers on
the `ooniapi` network can reach it.

Rate limits are counted per host. With DNS splitting clients across both
hosts, a client spread over both can get up to twice its limit. To share the
counters, point one host's `VALKEY_URL` at the other host's valkey over a
private link (it has no password, so not over the internet).

**The cache.** Caddy uses
[cache-handler](https://github.com/caddyserver/cache-handler) with its Redis
storage (valkey speaks the same protocol; the dedicated valkey storage module
has no usable release), pinned in `caddy.Dockerfile`. The cache is
deliberately narrow:

- **Where:** only the oonimeasurements routes, and only for requests without
  an `Authorization` header. Requests with an API token always reach the
  service, so token usage and quotas stay exact. The fallback to the legacy
  backend isn't cached here, because that backend's own nginx caches it.
- **What:** only GET/HEAD responses with an explicit `max-age` set by the
  service (`setcacheresponse()`; from 1 minute to 1 day). Responses without
  `Cache-Control` are not cached (`default_cache_control no-store`). Without
  that setting, the module would cache them as public, including the
  placeholder `/api/v1/measurements` returns to `okhttp` clients.
- **Size:** bodies up to 1 MB, bounded overall by valkey's memory limit. The
  entries survive Caddy restarts and deploys.
- **Timeout:** the module returns 504 for upstream requests slower than its
  backend timeout. The default is 10s, which is too short for some ClickHouse
  queries, so the config sets it to 60s, as on the ALB.
- **Valkey down:** cached routes pass requests straight to the service in
  about 30ms. With the client's default settings they hung for over 60s and
  then returned 503, so the config sets short timeouts and no retries. Caddy
  itself won't start while valkey is down, so the compose file starts it
  after valkey is healthy.

Each response has a `Cache-Status` header, e.g.
`Souin; hit; ttl=59; ...; detail=REDIS` or `Souin; fwd=uri-miss; stored`.
A client can bypass the cache with `Cache-Control: no-cache`. To cache another
service, add `@anonymous not header Authorization *` and `cache @anonymous` to
its `handle` block.

### Cutover

1. Lower the TTL of every hostname in `API_HOSTS`, `TH_HOSTS`, `LEGACY_HOSTS`
   and `<service>.prod.ooni.io` to 60s, a day ahead.
2. Set up both hosts and the nginx/firewall changes above.
   - Moving nginx off 443 and starting Caddy is the one step that interrupts
     traffic on the host, for a few seconds.
   - Do backend-hel first. On backend-fsn, `LEGACY_HOSTS` includes the names
     the ALB's `TARGET_URL` uses.
3. Turn on `deploy_hosts`, so that every merge deploys to both ECS and the
   hosts.
4. Test each host without touching DNS:
   `curl --resolve api.ooni.io:443:<host IP> https://api.ooni.io/api/v1/check-in ...`.
5. Switch the records from the ALB alias to the two hosts.
6. Watch `docker compose logs -f caddy ooniprobe` and the Prometheus
   dashboards. To roll back, point DNS at the ALB again.
7. After a few days, do step 2c.

## 4. Operations

On a host:

```sh
cd /opt/ooniapi

docker compose ps                     # state of every container
grep _TAG= .env                       # what is deployed

./deploy.sh ooniprobe 20261210-1a2b3c4d   # deploy or roll back by hand
docker compose logs -f --tail 100 ooniprobe

# Change the replica count: edit OONIPROBE_REPLICAS in .env, then
docker compose up -d --no-deps ooniprobe

# Rebuild Caddy after changing caddy.Dockerfile or CADDY_TAG.
# Restarting Caddy briefly drops connections; the cache is kept in valkey.
docker compose build caddy && docker compose up -d caddy

# Empty the HTTP cache
docker compose exec valkey valkey-cli -n 1 flushdb
```

`deploy.sh` reads `HEALTH_TIMEOUT` (default 180s) from the environment.
`ssh-deploy.sh` reads `DEPLOY_TIMEOUT` (default 600s per host), `DEPLOY_USER`,
`DEPLOY_SSH_PORT` and `DEPLOY_SSH_KEY_SECRET_ID`. Deploys on one host run one
at a time; a second one waits for the first.

Use the same docker compose version for deploys and manual commands. A
different version computes container config hashes differently, and `up -d`
would recreate every container.

**Monitoring.** Prometheus can keep scraping
`https://<service>.prod.ooni.io/metrics` with the existing basic auth, but
each scrape reaches only one of the two hosts. To see both, add a target per
host. Container logs stay on the host (json-file, 5 × 50 MB per container).

## 5. Testing locally

The `local/` directory runs the whole stack on your machine. Every API
service and the legacy backend are replaced by `local/stub.py`, a tiny server
that answers with its name, tag and container. This tests the parts this
directory owns, without any databases or secrets:

- the compose file
- Caddy's routing, TLS and cache, with valkey
- `deploy.sh`, including its rollback
- `ssh-deploy.sh` and the deploy user's restrictions

You need Docker with compose v2.20+. `*.localhost` names resolve to
127.0.0.1 and get certificates from Caddy's internal CA, so no DNS or Route 53
is involved.

```sh
cd ooniapi/deploy
cp local/local.env .env       # COMPOSE_FILE in it adds local/docker-compose.local.yml
for f in env/*.example; do cp "$f" "${f%.example}"; done
docker compose up -d --build --wait
./local/smoke.sh
```

`smoke.sh` checks the following:
- every route in the table above
- the 405 for unknown methods
- the direct and legacy hostnames
- the cache: stored, hit, the bypass with `Authorization`, no caching
  without `Cache-Control` or for POST, a 15s response, and entries in valkey
  database 1

Ports 80 and 443 must be free; otherwise set `HTTP_PORT`/`HTTPS_PORT` in
`.env`. The test helper hosts answer 502 locally, since there are no helpers.

**Deploys.** In the local stack the `*_TAG` values select the `python` image
the stub runs in. A deploy therefore switches, e.g., `3.12-alpine` to
`3.11-alpine`. `STUB_FAIL_TAG` (`3.13-alpine`) marks a tag whose containers
refuse to start, to exercise the rollback. `deploy.sh` needs Linux, so on
macOS test it through the stand-in deploy host. This is a container set up
like the real hosts' [deploy user](#deploy-user): it has sshd, the forced
command and the sudo rule, and it drives your Docker:

```sh
mkdir -p local/.ssh && ssh-keygen -q -t ed25519 -N '' -f local/.ssh/id_ed25519
docker compose --profile ssh up -d --build deployhost
ssh-keyscan -p 2222 127.0.0.1 > local/.ssh/known_hosts

export DEPLOY_HOSTS=127.0.0.1 DEPLOY_SSH_PORT=2222 \
  KNOWN_HOSTS=local/.ssh/known_hosts DEPLOY_SSH_KEY="$(cat local/.ssh/id_ed25519)"
./ssh-deploy.sh ooniprobe 3.11-alpine                    # deploys; .env now says 3.11-alpine
HEALTH_TIMEOUT=30 ./ssh-deploy.sh ooniprobe 3.13-alpine  # fails, rolls back, exits 1

# The deploy key can't do anything else; this ends at deploy.sh's usage error
ssh -n -i local/.ssh/id_ed25519 -p 2222 -o UserKnownHostsFile=local/.ssh/known_hosts \
  ooniapi-deploy@127.0.0.1 'id'
```

To see requests held during a deploy, run this in another terminal:
`while :; do curl -sk -o /dev/null -w '%{http_code} %{time_total}\n' -X POST https://api.localhost/api/v1/check-in; done`

**Real images.** Remove `COMPOSE_FILE` from `.env`, set real tags, and fill
`env/*.env` with dev databases the machine can reach. The services' `/health`
needs ClickHouse (and Postgres and fastpath for some), so containers stay
unhealthy without them.

**Clean up.**

```sh
docker compose --profile ssh down -v
rm -rf .env env/*.env local/.ssh
```

## Differences from ECS to be aware of

- **Two hosts, no load balancer.** DNS spreads clients over the hosts. Without
  Route 53 health checks, a dead host keeps getting its share of clients.
- **Deploys pause traffic to the service.** Each one causes a few seconds of
  pause for that service on one host at a time, and all its replicas on that
  host restart together.
- **No automatic restart of unhealthy containers.** Crashed containers are
  restarted (`restart: unless-stopped`). One that keeps running while failing
  `/health` is not; Caddy only skips it once it refuses connections.
- **Rate limits and the cache are per host.**
- **The test helper proxy does not verify TLS.** It skips verification of the
  test helper certificates, as nginx did.
