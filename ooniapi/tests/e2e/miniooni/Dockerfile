# miniooni at PROBE_CLI_REF, with the userauth staticlib built from source
# (USERAUTH_MODE=source, the default) or downloaded (prebuilt)

ARG USERAUTH_MODE=source

FROM golang:1.27-bookworm AS base
# the Go version PROBE_CLI_REF's go.mod asks for
ENV GOTOOLCHAIN=auto

ARG PROBE_CLI_REPO=https://github.com/ooni/probe-cli.git
ARG PROBE_CLI_REF=master

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    git \
    make \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN git clone --depth 1 --branch "${PROBE_CLI_REF}" "${PROBE_CLI_REPO}" . \
    || (git clone "${PROBE_CLI_REPO}" . && git checkout "${PROBE_CLI_REF}")

# --- userauth staticlib: prebuilt bundle -------------------------------
FROM base AS builder-prebuilt

RUN make userauth

# --- userauth staticlib: built from source ------------------------------
FROM rust:1.88-bookworm AS ruststage

FROM base AS builder-source

COPY --from=ruststage /usr/local/cargo /usr/local/cargo
COPY --from=ruststage /usr/local/rustup /usr/local/rustup
ENV PATH="/usr/local/cargo/bin:${PATH}"
RUN rustup default stable
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    cmake \
    clang \
    libclang-dev \
    pkg-config \
    && rm -rf /var/lib/apt/lists/*

ENV USERAUTH_FROM_SOURCE=1
RUN make userauth

# --- pick the stage matching USERAUTH_MODE, build miniooni -------------
FROM builder-${USERAUTH_MODE} AS builder

RUN go build -trimpath -ldflags '-s -w' -o /out/miniooni ./internal/cmd/miniooni

# --- runtime image -----------------------------------------------------
FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /out/miniooni /usr/local/bin/miniooni

# miniooni writes state under $HOME/.miniooni; give it a writable home.
ENV HOME=/home/miniooni
RUN useradd -m -d /home/miniooni -s /usr/sbin/nologin miniooni
USER miniooni
WORKDIR /home/miniooni

ENTRYPOINT ["/usr/local/bin/miniooni"]
