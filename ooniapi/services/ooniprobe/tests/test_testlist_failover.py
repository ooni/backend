"""
/api/v1/test-list/urls answers from its fallback list when ClickHouse is down
"""

from ooniprobe.common.dependencies import get_settings
from ooniprobe.main import app

# Nothing listens there: connections are refused, as when ClickHouse is stopped
CLICKHOUSE_DOWN = "clickhouse://localhost:1/default"
URL = "/api/v1/test-list/urls?probe_cc=IT&limit=5"


def test_test_list_urls_falls_back_when_clickhouse_is_down(client, client_with_clickhouse_down, test_settings):
    # With ClickHouse up, the fallback list can be loaded
    r = client.get(URL)
    assert r.status_code == 200, r.text

    # With Clickhouse down, the cached fallback list is served
    r = client_with_clickhouse_down.get(URL)
    assert r.status_code == 200, r.text
    assert r.json()["results"], r.json()
