# Caddy with:
# - the HTTP cache module (github.com/caddyserver/cache-handler), storing in
#   valkey through its Redis storage (valkey speaks the Redis protocol; the
#   dedicated valkey storage module has no usable release)
# - the Route 53 DNS provider, for the DNS-01 ACME challenge (see README)
ARG CADDY_TAG=2.11
FROM caddy:${CADDY_TAG}-builder AS builder
RUN xcaddy build \
    --with github.com/caddyserver/cache-handler@v0.17.0 \
    --with github.com/darkweak/storages/redis/caddy@v0.0.23 \
    --with github.com/caddy-dns/route53@v1.6.3
FROM caddy:${CADDY_TAG}
COPY --from=builder /usr/bin/caddy /usr/bin/caddy
