"""
OONI Probe Services API - reactive URL prioritization

/api/v1/test-list/urls provides dynamic URL tests lists for web_connectivity
based on the citizenlab URL list and the measurements count from the last
7 days.

The counters_asn_test_list materialized view counts the fastpath measurements
of citizenlab URLs per week, country and network as they are inserted

The ooni-update-citizenlab service updates the citizenlab table at intervals

```
blockdiag {
  Probes [color = "#ffeeee"];
  "API: test-list/urls" [color = "#eeeeff"];
  Probes -> "API: receive msmt" -> "Fastpath" -> "DB: fastpath table";
  "DB: fastpath table" -> "DB: counters_asn_test_list table";
  "DB: counters_asn_test_list table" -> "API: test-list/urls" -> Probes;
  "DB: citizenlab table" -> "API: test-list/urls";
}
```
"""

import random
from typing import Annotated, Dict, List, Tuple
import logging

import sqlalchemy as sa
from clickhouse_driver import Client as Clickhouse

from fastapi import Depends
from pydantic import BaseModel

from .clickhouse_utils import query_click
from .metrics import timer
from .dependencies import ClickhouseDep

log = logging.getLogger(__name__)

## Reactive algorithm


def match_prio_rule(cz, pr: dict) -> bool:
    """Match a priority rule to citizenlab entry"""
    for k in ["category_code", "domain", "url"]:
        if pr[k] not in ("", "*", cz[k]):
            return False

    if cz["cc"] != "ZZ" and pr["cc"].upper() not in ("", "*", cz["cc"].upper()):
        return False

    return True


def compute_priorities(entries: tuple, prio_rules: tuple) -> list:
    # Order based on (msmt_cnt / priority) to provide balancing
    test_list = []
    for e in entries:
        # Calculate priority for an URL
        priority = 0
        for pr in prio_rules:
            if match_prio_rule(e, pr):
                priority += pr["priority"]

        o = dict(e)
        o["priority"] = priority
        o["weight"] = priority / max(e["msmt_cnt"], 0.1)
        test_list.append(o)

    return sorted(test_list, key=lambda k: k["weight"], reverse=True)


@timer(name="fetch_reactive_url_list")
def fetch_reactive_url_list(
    clickhouse_db: Clickhouse, cc: str, probe_asn: int
) -> tuple:
    """Select all citizenlab URLs for the given probe_cc + ZZ
    Select measurements count from the current and previous week
    using a left outer join (without any info about priority)"""
    q = """
        SELECT category_code, domain, url, cc, COALESCE(msmt_cnt, 0) AS msmt_cnt
        FROM (
            SELECT domain, url, cc, category_code
            FROM citizenlab
            WHERE
            citizenlab.cc = :cc_low
            OR citizenlab.cc = :cc
            OR citizenlab.cc = 'ZZ'
        ) AS citiz
        LEFT OUTER JOIN (
            SELECT input, SUM(msmt_cnt) AS msmt_cnt
            FROM counters_asn_test_list
            WHERE probe_cc = :cc
            AND (week IN (toStartOfWeek(now()), toStartOfWeek(now() - interval 1 week)))
            --asn-filter--
            GROUP BY input
        ) AS cnt
        ON (citiz.url = cnt.input)
        """
    if probe_asn != 0:
        q = q.replace("--asn-filter--", "AND probe_asn = :asn")

    # support uppercase or lowercase match
    r = query_click(
        clickhouse_db,
        sa.text(q),
        dict(cc=cc, cc_low=cc.lower(), asn=probe_asn),
        query_prio=1,
    )
    return tuple(r)


@timer(name="fetch_prioritization_rules")
def fetch_prioritization_rules(clickhouse_db: Clickhouse, cc: str) -> tuple:
    sql = """SELECT category_code, cc, domain, url, priority
    FROM url_priorities WHERE cc = :cc OR cc = '*' OR cc = ''
    """
    q = query_click(clickhouse_db, sa.text(sql), dict(cc=cc), query_prio=1)
    return tuple(q)


@timer(name="generate_test_list")
def generate_test_list(
    clickhouse: Clickhouse,
    country_code: str,
    category_codes: List[str] | None,
    probe_asn: int,
    limit: int,
    debug: bool,
) -> Tuple[List, Tuple, Tuple]:
    """Generate test list based on the amount of measurements in the last
    N days"""
    entries = fetch_reactive_url_list(clickhouse, country_code, probe_asn)
    log.info("fetched %d url entries", len(entries))
    prio_rules = fetch_prioritization_rules(clickhouse, country_code)
    log.info("fetched %d priority rules", len(prio_rules))
    li = compute_priorities(entries, prio_rules)
    # Filter unwanted category codes, replace ZZ, trim priority <= 0
    out = []
    for entry in li:
        if category_codes and entry["category_code"] not in category_codes:
            continue
        if entry["priority"] <= 0:
            continue

        cc = "XX" if entry["cc"] == "ZZ" else entry["cc"].upper()
        i = {
            "category_code": entry["category_code"],
            "url": entry["url"],
            "country_code": cc,
        }
        if debug:
            i["msmt_cnt"] = entry["msmt_cnt"]
            i["priority"] = entry["priority"]
            i["weight"] = entry["weight"]
        out.append(i)
        if len(out) >= limit:
            break
    if debug:
        return out, entries, prio_rules
    return out, (), ()


class CTZ(BaseModel):
    url: str
    category_code: str


def failover_fetch_citizenlab_data(clickhouse: Clickhouse) -> Dict[str, List[CTZ]]:
    """
    Fetches the citizenlab table from the database.
    Used only once at startime for failover.
    """

    log.info("Started failover_fetch_citizenlab_data")

    sql = """SELECT category_code, url
    FROM citizenlab
    WHERE cc = 'ZZ'
    """

    out: Dict[str, List[CTZ]] = {}
    query = query_click(clickhouse, sql, {}, query_prio=1)
    for e in query:
        catcode = e["category_code"]
        c = CTZ(url=e["url"], category_code=catcode)
        out.setdefault(catcode, []).append(c)

    log.info("Fetch done: %d" % len(out))
    return out


_failover_test_lists: Dict[str, List[CTZ]] = {}


def failover_test_lists_cache(clickhouse: ClickhouseDep) -> Dict[str, List[CTZ]]:
    """The list failover_generate_test_list uses: fetched the first time ClickHouse
    answers, then kept, so that it's there when ClickHouse isn't"""
    if not _failover_test_lists:
        try:
            _failover_test_lists.update(failover_fetch_citizenlab_data(clickhouse))
        except Exception as e:
            log.error(f"Unable to fetch the failover test list: {e}")
    return _failover_test_lists


FailoverTestListDep = Annotated[
    Dict[str, List[CTZ]], Depends(failover_test_lists_cache)
]


def failover_generate_test_list(
    failover_test_items: Dict[str, List[CTZ]],
    category_codes: List[str] | None,
    limit: int,
):
    if not category_codes:
        category_codes = list(failover_test_items.keys())

    candidates: List[CTZ] = []
    for catcode in category_codes:
        if catcode not in failover_test_items:
            continue
        new = failover_test_items[catcode]
        candidates.extend(new)

    limit = min(limit, len(candidates))
    selected = random.sample(candidates, k=limit)
    out = [
        dict(category_code=entry.category_code, url=entry.url, country_code="XX")
        for entry in selected
    ]
    return out
