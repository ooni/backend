"""
Production's ClickHouse schema: ooni/devops scripts/cluster-migration/schema.sql,
at a pinned commit. Override the commit with DEVOPS_SCHEMA_REF.
"""

import os
import re
from pathlib import Path

import requests

REF = os.environ.get("DEVOPS_SCHEMA_REF", "4376e4e4a017b257425be354d492df9e1fc09f5a")
URL = f"https://raw.githubusercontent.com/ooni/devops/{REF}/scripts/cluster-migration/schema.sql"
CACHE = Path(__file__).parent / "fixtures" / f"devops-schema-{REF}.sql"


def schema_sql() -> str:
    if not CACHE.exists():
        r = requests.get(URL, timeout=60)
        r.raise_for_status()
        CACHE.write_text(r.text)
    return CACHE.read_text()


def unreplicated(sql: str) -> str:
    """The same tables on a server without the cluster: no ON CLUSTER, and
    each Replicated*MergeTree as its plain *MergeTree"""
    sql = sql.replace(" ON CLUSTER oonidata_cluster", "")
    return re.sub(r"Replicated(\w*MergeTree)\('[^']*', '\{replica\}'(?:, )?", r"\1(", sql)


def statements(sql: str):
    lines = [l for l in sql.split("\n") if not l.startswith("--")]
    for stmt in "\n".join(lines).split(";"):
        if stmt.strip():
            yield stmt.strip()
