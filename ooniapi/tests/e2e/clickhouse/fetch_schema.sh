#!/bin/sh
# Download production's ClickHouse schema from ooni/devops, at a pinned commit,
# to the file given as the first argument.
# Override the commit with DEVOPS_SCHEMA_REF.
set -eu
ref=${DEVOPS_SCHEMA_REF:-baca0b86c8aaaab3fd0513ec38f9e31bdbb74d0d}
out=$1
curl -fsSL -o "$out.tmp" \
    "https://raw.githubusercontent.com/ooni/devops/$ref/scripts/cluster-migration/schema.sql"
mv "$out.tmp" "$out"
