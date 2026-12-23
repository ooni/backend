import random

import pytest
from datetime import datetime, timezone, timedelta
from freezegun import freeze_time
from clickhouse_driver import Client as Clickhouse
from oonimeasurements.common.anonymous_credentials import VerificationStatus
from oonimeasurements.common.clickhouse_utils import query_click_one_row
from oonimeasurements.routers.v1.measurements import (
    _get_measurement_outcome,
    format_msmt_meta,
)
import oonimeasurements.routers.v1.measurements as measurements
from sqlalchemy import sql
from urllib.parse import urlparse, parse_qs
from .utils import fake_get_bucket_url, getj, make_fastpath_row

route = "api/v1/measurements"


def normalize_probe_asn(probe_asn):
    if probe_asn.startswith("AS"):
        return probe_asn
    return f"AS{probe_asn}"


def get_time(row):
    return datetime.strptime(
        row["measurement_start_time"], "%Y-%m-%dT%H:%M:%S.%fZ"
    ).replace(tzinfo=timezone.utc)


# Use a fixed date from fixtures. Tests will freeze time to make this valid
# Freeze time to 2020-08-01 so that 2020-01-01 is within 6 months (actually 7 months, but close enough)
SINCE = datetime.strftime(datetime(2020, 1, 1), "%Y-%m-%dT%H:%M:%S.%fZ")
# Freeze datetime to this date in tests that use SINCE
FROZEN_TIME = "2025-07-09T00:00:00Z"


@freeze_time("2024-01-30T00:00:00Z")
def test_list_measurements(client):
    response = client.get(route)
    assert response.status_code == 200

    json = response.json()

    assert isinstance(json["results"], list), json
    assert len(json["results"]) == 100



@freeze_time("2024-01-30T00:00:00Z")
def test_list_measurements_verification_status(client, db):
    """List API verification_status must match fastpath.is_verified codes."""
    response = client.get(route, params={"limit": 50})
    assert response.status_code == 200

    results = response.json()["results"]
    assert results

    with Clickhouse.from_url(db) as ch:
        for result in results:
            uid = result["measurement_uid"]
            assert "verification_status" in result
            row = query_click_one_row(
                ch,
                sql.text(
                    "SELECT is_verified FROM fastpath "
                    "WHERE measurement_uid = :uid LIMIT 1"
                ),
                {"uid": uid},
            )
            assert row, f"no fastpath row for {uid}"
            is_verified = row["is_verified"]
            expected = VerificationStatus.from_code(is_verified).value
            assert result["verification_status"] == expected, (
                f"{uid}: is_verified={is_verified} expected {expected}, "
                f"got {result['verification_status']}"
            )

@freeze_time("2024-03-01T00:00:00Z")
def test_list_measurements_with_since_and_until(client):
    params = {
        "since": "2024-01-01",
        "until": "2024-01-02",
    }

    response = client.get(route, params=params)
    assert response.status_code == 200
    json = response.json()

    assert isinstance(json["results"], list), json
    assert len(json["results"]) == 100


@pytest.mark.parametrize(
    "filter_param, filter_value",
    [
        ("test_name", "web_connectivity"),
        ("probe_cc", "IT"),
        ("probe_asn", "AS30722"),
        ("probe_asn", "30722"),
    ],
)
@freeze_time("2024-02-01T00:00:00Z")
def test_list_measurements_with_one_value_to_filters(
    client, filter_param, filter_value
):
    params = {}
    params[filter_param] = filter_value
    params["since"] = datetime.now(timezone.utc) - timedelta(days=30 * 5.5)

    response = client.get(route, params=params)

    json = response.json()
    assert isinstance(json["results"], list), json
    assert len(json["results"]) > 0

    # we support filtering without the AS prefix, but it's always included in
    # the return value
    if filter_param == "probe_asn":
        filter_value = normalize_probe_asn(filter_value)
    for result in json["results"]:
        assert result[filter_param] == filter_value, result


@freeze_time("2024-02-01T00:00:00Z")
def test_list_measurements_with_one_value_to_filters_not_present_in_the_result(client):
    domain = "cloudflare-dns.com"
    params = {"domain": domain, "since": datetime.now(timezone.utc) - timedelta(days=30 * 5.5)}

    response = client.get(route, params=params)

    json = response.json()
    assert isinstance(json["results"], list), json
    assert len(json["results"]) > 0
    for result in json["results"]:
        assert domain in result["input"], result


@pytest.mark.parametrize(
    "filter_param, filter_value",
    [
        ("test_name", "web_connectivity,dnscheck,stunreachability,tor"),
        ("probe_cc", "IT,US,RU"),
        ("probe_asn", "AS30722,3269,7738,55430"),
    ],
)
@freeze_time("2024-02-01T00:00:00Z")
def test_list_measurements_with_multiple_values_to_filters(
    client, filter_param, filter_value
):
    params = {
        "since": datetime.now(timezone.utc) - timedelta(days=30 * 5.5)
    }

    params[filter_param] = filter_value
    filter_value_list = filter_value.split(",")
    if filter_param == "probe_asn":
        filter_value_list = list(map(normalize_probe_asn, filter_value_list))

    response = client.get(route, params=params)

    json = response.json()
    assert isinstance(json["results"], list), json
    assert len(json["results"]) > 0
    for result in json["results"]:
        assert result[filter_param] in filter_value_list, result


@freeze_time("2024-02-01T00:00:00Z")
def test_list_measurements_with_multiple_values_to_filters_not_in_the_result(client, clickhouse_server):
    domainCollection = "cloudflare-dns.com, adblock.doh.mullvad.net, 1.1.1.1"
    params = {
        "domain": domainCollection,
        "since" : datetime.now(timezone.utc) - timedelta(days=30 * 5.5)
    }

    response = client.get(route, params=params)

    json = response.json()
    assert isinstance(json["results"], list), json
    assert len(json["results"]) > 0
    domain_list = domainCollection.split(", ")

    for result in json["results"]:
        assert any(domain in result["input"] for domain in domain_list), result

    # Make sure all domains show up
    for domain in map(str.strip, domainCollection.split(',')):
        assert any(domain in r['input'] for r in json['results'])


def test_failure_format(db):
    with Clickhouse.from_url(db) as ch:
        msm = (
            query_click_one_row(
                ch,
                "SELECT * FROM fastpath WHERE test_name = 'web_connectivity' LIMIT 1",
                {},
            )
            or {}
        )
        uid = msm["measurement_uid"]

        q = """
        SELECT * FROM fastpath
            LEFT OUTER JOIN citizenlab ON citizenlab.url = fastpath.input
            WHERE measurement_uid = :uid
            LIMIT 1
        """
        query_params = dict(uid=uid)
        row = query_click_one_row(ch, sql.text(q), query_params, query_prio=3) or {}

    # Validation shouldn't crash
    format_msmt_meta(row, _get_measurement_outcome(ch, row))


def test_raw_measurement_args_optional(client, monkeypatch, maybe_download_fixtures):
    """
    Test that all arguments in raw_measurements are optional
    """
    monkeypatch.setattr(measurements, "get_bucket_url", fake_get_bucket_url)

    # Taken from fixtures
    uid = "20250709075147.833477_US_webconnectivity_8f0e0b49950f2592"
    rid = "20250709T074913Z_webconnectivity_US_10796_n1_XDgk16bsGyJbx6Jl"

    resp = client.get("/api/v1/raw_measurement", params={"measurement_uid": uid})
    assert resp.status_code == 200, resp.status_code

    resp = client.get(
        "/api/v1/raw_measurement",
        params={"report_id": rid, "input": "https://freenetproject.org/"},
    )
    assert resp.status_code == 200, resp.status_code

    resp = client.get("/api/v1/raw_measurement", params={})
    assert resp.status_code == 400, resp.status_code


def test_get_measurement_download_optional(client, monkeypatch, maybe_download_fixtures):
    """
    /api/v1/measurement/{uid} returns the measurement without download, and
    as an attachment with download=true
    """
    monkeypatch.setattr(measurements, "get_bucket_url", fake_get_bucket_url)

    # Taken from fixtures
    uid = "20250709075147.833477_US_webconnectivity_8f0e0b49950f2592"
    rid = "20250709T074913Z_webconnectivity_US_10796_n1_XDgk16bsGyJbx6Jl"
    resp = client.get(f"/api/v1/measurement/{uid}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["report_id"] == rid
    assert "content-disposition" not in resp.headers

    resp = client.get(f"/api/v1/measurement/{uid}", params={"download": "true"})
    assert resp.status_code == 200, resp.text
    assert uid in resp.headers["content-disposition"]


def test_raw_measurement_returns_json(client, monkeypatch, maybe_download_fixtures):
    """
    Test that raw_measurements returns json instead of a string
    """
    monkeypatch.setattr(measurements, "get_bucket_url", fake_get_bucket_url)

    uid = "20250709075147.833477_US_webconnectivity_8f0e0b49950f2592"
    resp = client.get("/api/v1/raw_measurement", params={"measurement_uid": uid})
    assert resp.status_code == 200, resp.status_code

    j = resp.json()
    assert isinstance(j, dict), type(j)

    # When not found should return empty dict
    uid = "20250709075147.833477_US_webconnectivity_baddbaddbaddbadd"
    resp = client.get("/api/v1/raw_measurement", params={"measurement_uid": uid})
    assert resp.status_code == 200, resp.status_code

    j = resp.json()
    assert j == {}, j


@freeze_time(FROZEN_TIME)
@pytest.mark.parametrize(
    "order_by", ["measurement_start_time", "test_start_time", "probe_cc", "nonexistent"]
)
def test_measurements_order_by_ignored(client, order_by):
    """
    order_by is accepted for compatibility but ignored, results are always
    sorted by measurement_start_time
    """
    j = getj(client, route, params={"order_by": order_by})
    assert len(j["results"]) > 1, "Not enough results"

    d = get_time(j["results"][0])
    for row in j["results"][1:]:
        next_d = get_time(row)
        assert next_d <= d, "Results should be sorted by measurement_start_time"
        d = next_d


def test_measurements_limit_hard_capped(client):
    """
    Tests that the `limit` field in oonimeasurements is hard capped to 1_000_000
    """

    valids = [50, 1_000_000]
    for valid in valids:
        resp = client.get("/api/v1/measurements", params={"limit": valid})
        assert resp.status_code == 200, f"Unexpected code: {resp.status_code}"

    resp = client.get("/api/v1/measurements", params={"limit": 1_000_001})
    assert resp.status_code != 200, f"Unexpected code: {resp.status_code}"


@freeze_time(FROZEN_TIME)
def test_measurements_desc_default(client):
    """
    Test that the default ordering is descending by default
    """

    resp = client.get(
        "/api/v1/measurements",
        params={"order_by": "measurement_start_time"},
    )
    assert (
        resp.status_code == 200
    ), f"Unexpected status code: {resp.status_code}. {resp.content}"
    j = resp.json()
    assert len(j["results"]) > 1, "Not enough results"

    d = get_time(j["results"][0])
    for row in j["results"][1:]:
        next_d = get_time(row)
        assert next_d <= d, "Results should be in descending order"
        d = next_d


def test_msm_meta_probe_asn_int(client, monkeypatch):
    """
    The monolith returns probe_asn as an int in /measurement_meta
    This test ensures the same functionality
    """
    monkeypatch.setattr(measurements, "get_bucket_url", fake_get_bucket_url)

    report_id = "20250709T074749Z_webconnectivity_US_10796_n1_oljUoi3ZVNHUzjdp"
    input = "https://www.quora.com/"
    resp = client.get(
        "/api/v1/measurement_meta",
        params={"report_id": report_id, "full": True, "input": input},
    )

    assert resp.status_code == 200, resp.content
    j = resp.json()
    assert isinstance(j["probe_asn"], int), "probe_asn should be int"


def test_no_report_id_msm_uid_400(client):
    """
    measurement_meta should return 400 if neither report_id nor measurement_uid are provided
    """
    resp = client.get("/api/v1/measurement_meta")
    assert resp.status_code == 400


def test_fix_msm_date_parsing(client):

    # This query was raising an error parsing the date:
    # /api/v1/measurements?probe_cc=SY&since=2025-09-29T00:00:00&until=2025-09-29T23:59:59&limit=2000&since_index=20250910T105502Z_tor_SY_29256_n1_C8NFgxmJpyaP5Bsd
    resp = client.get(
        "/api/v1/measurements",
        params={
            "since": "2025-09-29T00:00:00",
            "until": "2025-09-29T23:59:59",
            "limit": "2000",
        },
    )

    assert resp.status_code == 200, resp.content


def test_get_measurement_meta_basic(client):
    rid = "20210709T004340Z_webconnectivity_MY_4818_n1_YCM7J9mGcEHds2K3"
    inp = "https://www.backtrack-linux.org/"
    response = client.get(f"/api/v1/measurement_meta?report_id={rid}&input={inp}")
    assert response.status_code == 200, response.status_code
    j = response.json()
    assert j == {
        "anomaly": True,
        "confirmed": False,
        "failure": False,
        "input": inp,
        "measurement_start_time": "2025-07-09T00:55:13Z",
        "measurement_uid": "20210709005529.664022_MY_webconnectivity_68e5bea1060d1874",
        "probe_asn": 4818,
        "probe_cc": "MY",
        "report_id": rid,
        "scores": '{"blocking_general":1.0,"blocking_global":0.0,"blocking_country":0.0,"blocking_isp":0.0,"blocking_local":0.0,"analysis":{"blocking_type":"http-failure"}}',
        "test_name": "web_connectivity",
        "test_start_time": "2025-07-09T00:43:40Z",
        "category_code": "",
        "verification_status" : "unverified",
        "analysis": {
            "outcome": "anomaly",
            "fastpath_analysis": {
                "anomaly": True,
                "confirmed": False,
                "failure": False,
                "blocking_type": ["http-failure"],
            },
            "final_analysis": None,
            "analysis_ready": False,
            "analysis_supported": True,
        },
    }

    # You can also query by measurment uid
    uid = "20210709005529.664022_MY_webconnectivity_68e5bea1060d1874"
    response = client.get("/api/v1/measurement_meta", params={"measurement_uid": uid})
    assert response.status_code == 200, response.status_code


def test_get_measurement_meta_invalid_rid(client):
    response = client.get("/api/v1/measurement_meta?report_id=BOGUS")
    assert b"Invalid report_id" in response.content


def test_get_measurement_meta_not_found(client):
    url = "/api/v1/measurement_meta?report_id=20200712T100000Z_AS9999_BOGUSsYKWBS2S0hdzXf7rhUusKfYP5cQM9HwAdZRPmUfroVoCn"
    resp = client.get(url)
    # TODO: is this a bug?
    assert resp.status_code == 200
    assert resp.json() == {}


def test_get_measurement_meta_input_none_from_fp(client):
    rid = "20210709T000017Z_httpinvalidrequestline_CH_3303_n1_8mr2M3dzkoFmmjIU"
    # input is None
    response = client.get(f"/api/v1/measurement_meta?report_id={rid}")
    assert response.status_code == 200, response.status_code
    assert response.json() == {
        "anomaly": False,
        "category_code": None,
        "confirmed": False,
        "failure": False,
        "input": "",
        "measurement_start_time": "2021-07-09T00:00:18Z",
        "measurement_uid": "20210709000024.440526_CH_httpinvalidrequestline_3937f817503ed4ea",
        "probe_asn": 3303,
        "probe_cc": "CH",
        "report_id": rid,
        "scores": '{"blocking_general":0.0,"blocking_global":0.0,"blocking_country":0.0,"blocking_isp":0.0,"blocking_local":0.0}',
        "test_name": "http_invalid_request_line",
        "test_start_time": "2021-07-09T00:00:16Z",
        "verification_status" : "unverified",
        "analysis": {
            "outcome": "ok",
            "fastpath_analysis": {
                "anomaly": False,
                "confirmed": False,
                "failure": False,
                "blocking_type": [],
            },
            "final_analysis": None,
            # http_invalid_request_line has no delayed analysis
            "analysis_ready": True,
            "analysis_supported": False,
        },
    }


def test_get_measurement_meta_full(client, monkeypatch):
    monkeypatch.setattr(measurements, "get_bucket_url", fake_get_bucket_url)

    rid = "20210709T004340Z_webconnectivity_MY_4818_n1_YCM7J9mGcEHds2K3"
    inp = "https://www.backtrack-linux.org/"
    response = client.get(
        f"/api/v1/measurement_meta?report_id={rid}&input={inp}&full=True"
    )
    assert response.status_code == 200, response.status_code
    data = response.json()
    raw_msm = data.pop("raw_measurement")
    assert data == {
        "anomaly": True,
        "confirmed": False,
        "failure": False,
        "input": inp,
        "measurement_uid": "20210709005529.664022_MY_webconnectivity_68e5bea1060d1874",
        "measurement_start_time": "2025-07-09T00:55:13Z",
        "probe_asn": 4818,
        "probe_cc": "MY",
        "scores": '{"blocking_general":1.0,"blocking_global":0.0,"blocking_country":0.0,"blocking_isp":0.0,"blocking_local":0.0,"analysis":{"blocking_type":"http-failure"}}',
        "report_id": rid,
        "test_name": "web_connectivity",
        "test_start_time": "2025-07-09T00:43:40Z",
        "category_code": "",
        "verification_status" : "unverified",
        "analysis": {
            "outcome": "anomaly",
            "fastpath_analysis": {
                "anomaly": True,
                "confirmed": False,
                "failure": False,
                "blocking_type": ["http-failure"],
            },
            "final_analysis": None,
            "analysis_ready": False,
            "analysis_supported": True,
        },
    }
    assert raw_msm


def test_bad_report_id_wont_validate(client):

    resp = client.get(
        "/api/v1/measurement_meta",
        params={
            "report_id": "20210709T004340Z_webconnectivity_MY_4818_n1_YCM7J9mGcEHds#$%"  # bad suffix
        },
    )
    assert resp.status_code == 422, resp.json()


@freeze_time(FROZEN_TIME)
def test_no_measurements_before_30_days(client):
    """
    The default filtering should not retrieve measurements older than 30 days since tomorrow
    """

    resp = client.get("/api/v1/measurements")  # no since/until
    assert resp.status_code, resp.status_code
    json = resp.json()
    min_date = datetime.now(timezone.utc) - timedelta(29)
    for r in json["results"]:
        date = get_time(r)
        assert date >= min_date


def test_asn_to_int():
    assert measurements.asn_to_int("AS1234") == 1234
    assert measurements.asn_to_int("1234") == 1234


def test_measurements_date_range_6_months_limit(client):
    """
    Tests that the /measurements endpoint enforces a 6-month date range limit.
    """
    # Range exceeding 6 months should return 400
    resp = client.get("/api/v1/measurements", params={"since": "2024-01-01", "until": "2024-07-20"})
    assert resp.status_code == 400, f"Unexpected status code: {resp.status_code}. Response: {resp.json()}"
    error_detail = resp.json()["detail"]
    assert "time range must not exceed" in error_detail.lower(), f"Unexpected error message: {error_detail}"

    # Range within 6 months should return 200
    resp = client.get("/api/v1/measurements", params={"since": "2024-01-01", "until": "2024-04-01"})
    assert resp.status_code == 200, f"Unexpected status code: {resp.status_code}. Response: {resp.json()}"


@pytest.fixture
def torsf_fastpath_rows(db):
    """Inserts torsf rows, deleted on teardown. Not through insert_fastpath:
    it deletes by test_name, and the fixtures have torsf measurements too."""

    def row(i, cc, day, anomaly="f", failure="f"):
        return {
            "measurement_uid": f"201903{day:02d}120000.00000{i}_{cc}_torsf_torsfstats",
            "report_id": f"201903{day:02d}T120000Z_torsf_{cc}_64500_n1_torsfstats{i}",
            "probe_cc": cc,
            "probe_asn": 64500,
            "test_name": "torsf",
            "measurement_start_time": datetime(2019, 3, day, 12, i),
            "anomaly": anomaly,
            "confirmed": "f",
            "msm_failure": failure,
        }

    rows = [
        row(0, "IT", 1),
        row(1, "IT", 1, anomaly="t"),
        row(2, "IT", 1, failure="t"),
        row(3, "DE", 2),
    ]
    with Clickhouse.from_url(db) as click:
        click.execute(f"INSERT INTO fastpath ({','.join(rows[0])}) VALUES", rows)
        yield
        click.execute(
            "ALTER TABLE fastpath DELETE WHERE measurement_uid LIKE '%%_torsf_torsfstats' SETTINGS mutations_sync = 1"
        )


def test_torsf_stats_filter_by_probe_cc(client, torsf_fastpath_rows):
    params = {"probe_cc": "IT", "since": "2019-02-28", "until": "2019-03-03"}
    assert getj(client, "/api/v1/torsf_stats", params=params) == {
        "v": 0,
        "result": [
            {
                "anomaly_count": 1,
                "anomaly_rate": 1 / 3,
                "confirmed_count": 0,
                "failure_count": 1,
                "measurement_count": 3,
                "measurement_start_day": "2019-03-01",
                "probe_cc": "IT",
            }
        ],
    }


def test_torsf_stats_group_by_probe_cc(client, torsf_fastpath_rows):
    params = {"since": "2019-02-28", "until": "2019-03-03"}
    result = getj(client, "/api/v1/torsf_stats", params=params)["result"]
    assert [(r["measurement_start_day"], r["probe_cc"], r["measurement_count"]) for r in result] == [
        ("2019-03-01", "IT", 3),
        ("2019-03-02", "DE", 1),
    ]

def test_list_measurements_pagination_no_duplicates(client, insert_fastpath):
    """
    Inserting a new measurement between page requests should not cause
    measurements to be repeated in the next page.
    """
    test_name = "pagination_test"
    now = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)

    # 1. Add 20 measurements
    rows = [
        make_fastpath_row(test_name, f"{i:04d}", now - timedelta(minutes=i + 1))
        for i in range(20)
    ]
    insert_fastpath(rows)

    # 2. Request first page
    j = getj(client, route, params={"test_name": test_name, "limit": 10})
    first_page = [r["measurement_uid"] for r in j["results"]]
    assert len(first_page) == 10
    next_url = j["metadata"]["next_url"]
    assert next_url is not None
    assert 'cont' in next_url, 'Continuation token should be default option'

    # 3. Add a new measurement
    insert_fastpath([make_fastpath_row(test_name, "0020", now)])

    # 4. Request next page using next_url
    parsed = urlparse(next_url)
    j = getj(client, f"{parsed.path}?{parsed.query}")
    second_page = [r["measurement_uid"] for r in j["results"]]

    all_uids = first_page + second_page
    assert len(all_uids) == len(set(all_uids)), "Duplicated measurements across pages"


def test_list_measurements_cont_wins_over_offset(client, insert_fastpath):
    """
    When both offset and cont are provided, cursor-based pagination is used
    and offset is ignored.
    """
    test_name = "pagination_test"
    now = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)
    insert_fastpath([
        make_fastpath_row(test_name, f"{i:04d}", now - timedelta(minutes=i + 1))
        for i in range(20)
    ])

    params = {"test_name": test_name, "limit": 10}

    # Get a valid cont token from the first page
    next_url = getj(client, route, params=params)["metadata"]["next_url"]
    cont = parse_qs(urlparse(next_url).query)["cont"][0]

    # Expected result using only cont
    j = getj(client, route, params={**params, "cont": cont})
    expected = [r["measurement_uid"] for r in j["results"]]
    assert len(expected) == 10

    # Using both offset and cont should give the same result as cont only
    j = getj(client, route, params={**params, "offset": 5, "cont": cont})
    got = [r["measurement_uid"] for r in j["results"]]
    assert got == expected

    # next_url should keep using cont
    next_qs = parse_qs(urlparse(j["metadata"]["next_url"]).query)
    assert "cont" in next_qs
    assert "offset" not in next_qs


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_list_measurements_pagination_ordering(client, insert_fastpath, order):
    """
    Paginating with cont should return all measurements exactly once, sorted
    by (measurement_start_time, measurement_uid), including ties on
    measurement_start_time across page boundaries.
    """
    test_name = "pagination_test"
    now = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)

    # 4 timestamps with 3 measurements each, so pages of 2 split tie groups.
    # uid suffixes are not in insertion order so the uid tiebreaker matters
    rows = [
        make_fastpath_row(test_name, f"{t}_{suffix}", now - timedelta(minutes=t + 1))
        for t in range(4)
        for suffix in ["c3", "a1", "b2"]
    ]
    insert_fastpath(rows)

    expected = [
        r["measurement_uid"]
        for r in sorted(
            rows,
            key=lambda r: (r["measurement_start_time"], r["measurement_uid"]),
            reverse=order == "desc",
        )
    ]

    got = []
    j = getj(client, route, params={"test_name": test_name, "limit": 2, "order": order})
    got += [r["measurement_uid"] for r in j["results"]]
    while j["metadata"]["next_url"] is not None:
        assert len(got) <= len(rows), "Pagination is not terminating"
        parsed = urlparse(j["metadata"]["next_url"])
        j = getj(client, f"{parsed.path}?{parsed.query}")
        got += [r["measurement_uid"] for r in j["results"]]

    assert got == expected


SEARCH_TEST = "search_reference_test"
SEARCH_NOW = datetime(2026, 10, 1, 12, 0, 0)
SEARCH_WINDOW = {
    "since": (SEARCH_NOW - timedelta(days=1)).isoformat(),
    "until": SEARCH_NOW.isoformat(),
}
SEARCH_INPUTS = {
    "https://review1297-a.example/": "review1297-a.example",
    "https://review1297-b.example/": "review1297-b.example",
    "https://review1297-c.example/": "review1297-c.example",
}
# url -> categories, one citizenlab row each: a is listed twice under NEWS
SEARCH_CITIZENLAB = {
    "https://review1297-a.example/": ["NEWS", "NEWS"],
    "https://review1297-b.example/": ["NEWS"],
    "https://review1297-c.example/": ["HUMR"],
}


@pytest.fixture(scope="module")
def search_rows(db):
    """
    Measurements with many ties on measurement_start_time, uids in no
    particular order of time, and rows the default filters exclude (ZZ, AS0)
    """
    rng = random.Random(1297)
    rows = []
    for i in range(60):
        t = SEARCH_NOW - timedelta(seconds=rng.randrange(0, 12))
        input_ = rng.choice(list(SEARCH_INPUTS))
        row = make_fastpath_row(SEARCH_TEST, f"{i:03d}", t, uid_ts=t + timedelta(seconds=rng.randrange(-60, 60)))
        row.update(
            input=input_,
            domain=SEARCH_INPUTS[input_],
            probe_cc=rng.choice(["XY", "XY", "IR", "ZZ"]),
            probe_asn=rng.choice([1234, 1234, 5678, 0]),
            anomaly=rng.choice(["t", "f"]),
            confirmed=rng.choice(["t", "f", "f"]),
            msm_failure=rng.choice(["t", "f", "f"]),
        )
        rows.append(row)
    # the window's edges: since excludes its time, until includes it
    for i, t in enumerate([SEARCH_NOW - timedelta(days=1), SEARCH_NOW]):
        row = make_fastpath_row(SEARCH_TEST, f"edge{i}", t)
        row.update(domain="", anomaly="f", confirmed="f", msm_failure="f")
        rows.append(row)

    with Clickhouse.from_url(db) as ch:
        ch.execute(f"INSERT INTO fastpath ({', '.join(rows[0])}) VALUES", rows)
        ch.execute(
            "INSERT INTO citizenlab (domain, url, cc, category_code) VALUES",
            [
                {"domain": SEARCH_INPUTS[url], "url": url, "cc": f"C{n}", "category_code": cat}
                for url, cats in SEARCH_CITIZENLAB.items()
                for n, cat in enumerate(cats)
            ],
        )
        yield rows
        ch.execute(
            "ALTER TABLE fastpath DELETE WHERE test_name = %(tn)s SETTINGS mutations_sync = 1",
            {"tn": SEARCH_TEST},
        )
        ch.execute(
            "ALTER TABLE citizenlab DELETE WHERE domain LIKE 'review1297-%%' SETTINGS mutations_sync = 1"
        )


def page_order(r):
    return (r["measurement_start_time"], r["measurement_uid"])


def wanted(value, listed, default_excluded):
    """A listed filter keeps the values listed; without one, the API leaves out a default (ZZ, AS0)"""
    return value in listed if listed is not None else value != default_excluded


def search_reference(rows, params):
    """
    The rows a search returns, in order, as /api/v1/measurements defines
    them: a category_code returns a measurement once per matching citizenlab
    row, as the join does
    """
    def listed(key):
        return params[key].split(",") if key in params else None

    ccs, domains = listed("probe_cc"), listed("domain")
    asns = [int(a.removeprefix("AS")) for a in listed("probe_asn") or []] or None
    since = datetime.fromisoformat(params["since"])
    until = datetime.fromisoformat(params["until"])
    flag_columns = {"anomaly": "anomaly", "confirmed": "confirmed", "failure": "msm_failure"}
    # the column each given flag checks, and the value it must have
    flags = {col: "t" if params[p] == "true" else "f" for p, col in flag_columns.items() if p in params}
    out = []
    for r in rows:
        if not since < r["measurement_start_time"] <= until:
            continue
        if not wanted(r.get("probe_cc"), ccs, "ZZ") or not wanted(r.get("probe_asn"), asns, 0):
            continue
        if any(r.get(col) != value for col, value in flags.items()):
            continue
        if "input" in params:
            if r["input"] != params["input"]:
                continue
        else:
            if domains is not None and r.get("domain") not in domains:
                continue
            if "category_code" in params:
                n = SEARCH_CITIZENLAB.get(r["input"], []).count(params["category_code"])
                out += [r] * n
                continue
        out.append(r)
    return sorted(out, key=page_order, reverse=params.get("order", "desc") == "desc")


SEARCH_FILTERS = [
    {},
    {"probe_cc": "XY"},
    {"probe_cc": "XY,IR"},
    {"probe_cc": "ZZ"},
    {"probe_asn": "AS1234"},
    {"probe_asn": "5678,0"},
    {"anomaly": "true"},
    {"confirmed": "false", "failure": "true"},
    {"domain": "review1297-a.example", "probe_cc": "IR"},
    {"input": "https://review1297-b.example/"},
    {"category_code": "NEWS"},
    {"category_code": "NEWS", "domain": "review1297-a.example"},
    {"category_code": "HUMR", "input": "https://review1297-a.example/"},
    # the window cuts through a tie group at each end
    {
        "since": (SEARCH_NOW - timedelta(seconds=9)).isoformat(),
        "until": (SEARCH_NOW - timedelta(seconds=3)).isoformat(),
    },
]


@pytest.mark.parametrize("order", ["asc", "desc"])
@pytest.mark.parametrize("limit", [2, 7, 500])
@pytest.mark.parametrize("filters", SEARCH_FILTERS, ids=lambda f: ",".join(f"{k}={v}" for k, v in f.items()) or "none")
def test_list_measurements_search_reference(client, search_rows, filters, limit, order):
    """
    Every page of a search, by offset and by cont, is the reference's: the
    matches ordered by (measurement_start_time, measurement_uid), cut into
    pages; a cont page starts after the previous page's last row
    """
    params = {**SEARCH_WINDOW, **filters, "test_name": SEARCH_TEST, "limit": limit, "order": order}
    rows = search_reference(search_rows, params)
    assert rows, "every filter matches something"

    def uids(rows):
        return [r["measurement_uid"] for r in rows]

    # offset pages
    for offset in range(0, len(rows) + limit, limit):
        j = getj(client, route, params={**params, "offset": offset})
        assert uids(j["results"]) == uids(rows[offset : offset + limit]), f"offset {offset}"

    # cont pages: each starts after the previous page's last (time, uid), so
    # a page that ends inside the copies a category join makes skips the rest
    j = getj(client, route, params=params)
    while True:
        assert uids(j["results"]) == uids(rows[:limit])
        if len(rows) < limit:
            assert j["metadata"]["next_url"] is None
            break
        last = page_order(rows[limit - 1])
        rows = [r for r in rows if (page_order(r) < last if order == "desc" else page_order(r) > last)]
        next_url = j["metadata"]["next_url"]
        assert next_url is not None
        parsed = urlparse(next_url)
        j = getj(client, f"{parsed.path}?{parsed.query}")


LARGE_PAGE_TEST = "large_page_test"


@pytest.fixture(scope="module")
def large_page_rows(db):
    """15k measurements a second apart, newest first"""
    now = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)
    rows = [make_fastpath_row(LARGE_PAGE_TEST, f"{i:05d}", now - timedelta(seconds=i + 1)) for i in range(15000)]
    with Clickhouse.from_url(db) as ch:
        ch.execute(f"INSERT INTO fastpath ({', '.join(rows[0])}) VALUES", rows)
        yield rows
        ch.execute(
            "ALTER TABLE fastpath DELETE WHERE test_name = %(tn)s SETTINGS mutations_sync = 1",
            {"tn": LARGE_PAGE_TEST},
        )


@pytest.mark.parametrize("limit,offset", [(15000, 0), (100, 14900), (20000, 0)])
def test_list_measurements_large_page(client, large_page_rows, limit, offset):
    """
    Pages with more distinct times than fit in a query's text: limit and
    offset reach 1M, and ClickHouse's max_query_size is 256 KiB
    """
    j = getj(client, route, params={"test_name": LARGE_PAGE_TEST, "limit": limit, "offset": offset})
    expected = [r["measurement_uid"] for r in large_page_rows][offset : offset + limit]
    assert [r["measurement_uid"] for r in j["results"]] == expected
    assert (j["metadata"]["next_url"] is None) == (len(expected) < limit)


def test_list_measurements_limit_zero(client):
    """
    limit=0 is NOT a valid value, it should return 422
    """
    getj(client, route, params={"limit": 0}, expected_status=422)


@pytest.mark.parametrize(
    "cont",
    [
        "",
        "nodash",
        "notadate-20260101000000.000000_XY_webconnectivity_0000",
        "2026-01-01-20260101000000.000000_XY_webconnectivity_0000",
        "20260101000000-20260101000000.000000_XY_webconnectivity_0000-extra",
    ],
)
def test_list_measurements_invalid_cont(client, cont):
    resp = client.get(route, params={"cont": cont})
    assert resp.status_code == 400, resp.json()


def test_cont_token_roundtrip():
    msm = measurements.Measurement(
        measurement_url="",
        measurement_start_time=datetime(2026, 9, 24, 10, 37, 49),
        measurement_uid="20260924103750.562725_VE_webconnectivity_239aa1cf9dda27a7",
    )
    start_time, uid = measurements._parse_cont(measurements._make_cont(msm))
    assert start_time == msm.measurement_start_time
    assert uid == msm.measurement_uid



@pytest.mark.parametrize(
    "n_rows, limit, expected_pages",
    [
        # Exact multiple of limit: the last full page still has a next_url,
        # following it returns an empty page
        (10, 5, [5, 5, 0]),
        # Less rows than limit: no next_url
        (3, 5, [3]),
    ],
)
def test_list_measurements_pagination_end(client, insert_fastpath, n_rows, limit, expected_pages):
    test_name = "pagination_test"
    now = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)
    insert_fastpath([
        make_fastpath_row(test_name, f"{i:04d}", now - timedelta(minutes=i + 1))
        for i in range(n_rows)
    ])

    pages = []
    j = getj(client, route, params={"test_name": test_name, "limit": limit})
    pages.append(len(j["results"]))
    while j["metadata"]["next_url"] is not None:
        assert len(pages) <= len(expected_pages), "Pagination is not terminating"
        parsed = urlparse(j["metadata"]["next_url"])
        j = getj(client, f"{parsed.path}?{parsed.query}")
        pages.append(len(j["results"]))

    assert pages == expected_pages


def test_list_measurements_pagination_late_arrivals(client, insert_fastpath):
    """
    This test documents a limitation of cursor based pagination:

    Measurements inserted after a page was read are only returned if they sort
    after the cursor

    Measurements that sort before the cursor are never returned.
    """
    test_name = "pagination_test"
    now = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)

    rows = [
        make_fastpath_row(test_name, f"{i:04d}", now - timedelta(minutes=i + 1))
        for i in range(20)
    ]
    insert_fastpath(rows)

    # First page (desc): the 10 newest measurements, the cursor points to
    # the measurement started 10 minutes ago
    j = getj(client, route, params={"test_name": test_name, "limit": 10})
    got = [r["measurement_uid"] for r in j["results"]]
    assert got == [r["measurement_uid"] for r in rows[:10]]

    # Late arrivals: received now, but started in the past.
    # - behind: sorts before the cursor, within the already-read page
    # - ahead: sorts after the cursor, within the pages not read yet
    behind = make_fastpath_row(test_name, "behind", now - timedelta(minutes=5, seconds=30), now)
    ahead = make_fastpath_row(test_name, "ahead", now - timedelta(minutes=15, seconds=30), now)
    insert_fastpath([behind, ahead])

    while j["metadata"]["next_url"] is not None:
        assert len(got) <= len(rows) + 2, "Pagination is not terminating"
        parsed = urlparse(j["metadata"]["next_url"])
        j = getj(client, f"{parsed.path}?{parsed.query}")
        got += [r["measurement_uid"] for r in j["results"]]

    assert len(got) == len(set(got)), "Duplicated measurements across pages"
    assert ahead["measurement_uid"] in got
    assert behind["measurement_uid"] not in got
    assert set(r["measurement_uid"] for r in rows) <= set(got)


def test_list_measurements_pagination_pins_default_window(client, insert_fastpath):
    """
    When since/until are not provided, the default window is computed at
    request time. next_url should pin it so that it doesn't shift between
    pages, eg. when paginating across midnight UTC.
    """
    test_name = "pagination_test"
    # Default window at 2026-01-10T23:59 is (2025-12-12, 2026-01-11]
    newest = [
        make_fastpath_row(test_name, f"new_{i}", datetime(2026, 1, 10, 12, i))
        for i in range(5)
    ]
    # In the oldest day of the window, would be dropped if the window shifts
    oldest = [
        make_fastpath_row(test_name, f"old_{i}", datetime(2025, 12, 12, 12, i))
        for i in range(5)
    ]
    insert_fastpath(newest + oldest)

    with freeze_time("2026-01-10T23:59:00Z"):
        j = getj(client, route, params={"test_name": test_name, "limit": 5})
    got = [r["measurement_uid"] for r in j["results"]]
    next_qs = parse_qs(urlparse(j["metadata"]["next_url"]).query)
    assert "since" in next_qs and "until" in next_qs

    # Next page after midnight: the default window would now start on 2025-12-13
    with freeze_time("2026-01-11T00:01:00Z"):
        parsed = urlparse(j["metadata"]["next_url"])
        j = getj(client, f"{parsed.path}?{parsed.query}")
    got += [r["measurement_uid"] for r in j["results"]]

    assert set(got) == set(r["measurement_uid"] for r in newest + oldest)


def test_get_measurement_meta_outcome_from_analysis(client):
    # From fixtures: fastpath has no anomaly, the analysis says the website was down
    uid = "20261102235954.625052_IT_webconnectivity_8f3c70c1d4c17f8e"
    j = getj(client, "/api/v1/measurement_meta", params={"measurement_uid": uid})

    assert j["anomaly"] is False
    assert j["analysis"]["outcome"] == "down"
    assert j["analysis"]["analysis_ready"] is True

    details = j["analysis"]["final_analysis"]
    # dns blocked is 0.1, below the blocked threshold
    assert details["blocking_type"] == []
    assert details["dns"] == {
        "blocked": pytest.approx(0.1),
        "down": pytest.approx(0.9),
        "ok": 0.0,
        "top_failure": "android_dns_cache_no_data",
        "top_rule_id": "dns_system_failure_ctrl_also_failing",
    }
    assert details["tls"] == {
        "blocked": 0.0,
        "down": 0.0,
        "ok": 0.0,
        "top_failure": None,
        "top_rule_id": "no_tls_data",
    }


@pytest.mark.parametrize(
    "uid, outcome",
    [
        ("20261102235959.421505_IT_webconnectivity_ffc43f72327e9e92", "ok"),
        ("20261102230525.945442_IT_webconnectivity_304a9635f7c75acc", "anomaly"),
        # fastpath confirmed wins over the final analysis anomaly
        ("20261102235959.049245_IT_webconnectivity_f56830cb94c52473", "confirmed"),
        # fastpath says failed, the final analysis says ok
        ("20261102230555.630901_IT_webconnectivity_6f4be9d2e144d85b", "ok"),
        ("20261102235954.625052_IT_webconnectivity_8f3c70c1d4c17f8e", "down"),
        # dns blocked 0.5 is not above the threshold, down wins
        ("20261102230217.292736_VE_webconnectivity_44e6f996ae10a97d", "down"),
    ],
)
def test_get_measurement_meta_outcomes(client, uid, outcome):
    j = getj(client, "/api/v1/measurement_meta", params={"measurement_uid": uid})
    assert j["analysis"]["outcome"] == outcome
    assert j["analysis"]["analysis_ready"] is True
    assert j["analysis"]["final_analysis"] is not None


@pytest.mark.parametrize(
    "anomaly, confirmed, msm_failure, outcome",
    [
        ("f", "f", "f", "ok"),
        ("t", "f", "f", "anomaly"),
        ("t", "t", "f", "confirmed"),
        ("t", "f", "t", "failed"),
        ("t", "t", "t", "confirmed"),
    ],
)
def test_get_measurement_outcome_fastpath_only(db, anomaly, confirmed, msm_failure, outcome):
    # An analysed test with no analysis row yet: the outcome comes from fastpath
    row = make_fastpath_row("web_connectivity", "noanalysis", datetime(2026, 11, 2))
    row.update(anomaly=anomaly, confirmed=confirmed, msm_failure=msm_failure, blocking_type="")

    res = _get_measurement_outcome(Clickhouse.from_url(db), row)

    assert res.outcome == outcome
    assert res.fastpath_analysis.anomaly == (anomaly == "t")
    assert res.fastpath_analysis.confirmed == (confirmed == "t")
    assert res.fastpath_analysis.failure == (msm_failure == "t")
    assert res.final_analysis is None
    assert res.analysis_ready is False


@pytest.mark.parametrize("include_outcome", [False, True])
def test_format_msmt_meta_outcome(db, include_outcome):
    # The outcome requires an extra query, it's only included when given
    ch = Clickhouse.from_url(db)
    uid = "20210709005529.664022_MY_webconnectivity_68e5bea1060d1874"
    row = measurements._get_fastpath_row(ch, measurement_uid=uid)
    outcome = _get_measurement_outcome(ch, row) if include_outcome else None

    meta = format_msmt_meta(row, outcome)

    assert meta.measurement_uid == uid
    assert (meta.analysis is not None) == include_outcome


def test_get_measurement_observations(client):
    uid = "20241101233410.169530_DE_webconnectivity_2eb2a331c9ce0630"
    results = getj(client, f"/api/v1/observations/{uid}")["results"]
    assert len(results) > 0
    assert all(row["measurement_uid"] == uid for row in results)

def test_get_measurement_observations_not_found(client):
    getj(
        client,
        "/api/v1/observations/20241101233410.169530_XX_nonexistent",
        expected_status=404,
    )
