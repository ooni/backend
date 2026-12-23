from ..utils import getj, postj

import pytest

## Tests
@pytest.mark.asyncio
async def test_check_in_geoip(client):
    j = dict(
        on_wifi=True,
        charging=False,
    )
    headers = {
        "X-Forwarded-For":"192.33.4.12"  # The IP address of c.root-servers.net
    }

    c = postj(client, "/api/v1/check-in", json=j, headers=headers)

    assert c["probe_cc"] == "US"
    assert c["probe_asn"] == "AS2149"
    assert c["probe_network_name"] is not None


@pytest.mark.asyncio
async def test_check_in_basic(client, load_url_priorities):
    j = dict(
        probe_cc="US",
        probe_asn="AS1234",
        on_wifi=True,
        charging=False,
    )
    c = postj(client, "/api/v1/check-in", j)

    assert c["v"] == 1
    urls = c["tests"]["web_connectivity"]["urls"]
    assert len(urls) > 1, urls

    webc_rid = c["tests"]["web_connectivity"]["report_id"]
    ts, stn, cc, asn_i, _coll, _rand = webc_rid.split("_")
    assert int(asn_i) == 1234
    assert stn == "webconnectivity"
    assert cc == "US"

    assert sorted(c["conf"]) == ["features", "test_helpers", "versions"]


@pytest.mark.asyncio
async def test_check_in_webconnectivity_lte(client, load_url_priorities):
    j = dict(
        probe_cc="US",
        probe_asn="AS1234",
        software_name="ooniprobe-cli",
        software_version="3.28.0",
        on_wifi=True,
        charging=False,
    )
    c = postj(client, "/api/v1/check-in", j)

    assert c["conf"]["versions"]["web_connectivity"] == "v0.5"
    assert c["conf"]["features"]["webconnectivity_0.5"] is True


@pytest.mark.asyncio
async def test_check_in_url_category_news(client):
    j = dict(
        on_wifi=True,
        charging=True,
        web_connectivity=dict(category_codes=["NEWS"]),
    )
    c = postj(client, "/api/v1/check-in", j)
    assert c["v"] == 1
    urls = c["tests"]["web_connectivity"]["urls"]
    assert len(urls), urls
    for ui in urls:
        assert ui["category_code"] == "NEWS"

    webc_rid = c["tests"]["web_connectivity"]["report_id"]
    ts, stn, cc, asn_i, _coll, _rand = webc_rid.split("_")
    assert int(asn_i) == 0
    assert stn == "webconnectivity"
    assert cc == "ZZ"


@pytest.mark.asyncio
async def test_test_helpers(client):
    c = getj(client, "/api/v1/test-helpers")
    assert len(c) == 6


@pytest.mark.asyncio
async def test_check_in_geoip_uses_address_appended_by_proxy(client):
    """Behind the ALB (xff_header_processing.mode = append) or the gateway,
    the last X-Forwarded-For entry is the address the proxy saw; earlier
    entries come from the client"""
    j = dict(on_wifi=True, charging=False)
    headers = {
        # k.root-servers.net (NL) sent by the client, then the address the
        # proxy appended: c.root-servers.net (US)
        "X-Forwarded-For": "193.0.14.129, 192.33.4.12"
    }
    c = postj(client, "/api/v1/check-in", json=j, headers=headers)
    assert c["probe_cc"] == "US"
    assert c["probe_asn"] == "AS2149"


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_cc", ["ZZ", "XX", "xx"])
async def test_check_in_unknown_country_uses_geoip(client, probe_cc):
    # probe-multiplatform (since 6.1.0) sends XX and AS0 and leaves
    # geolocation to the backend, as older probes do with ZZ
    j = dict(
        run_type="timed",
        charging=True,
        probe_cc=probe_cc,
        probe_asn="AS0",
        on_wifi=True,
        software_name="ooniprobe-android-unattended",
        software_version="6.2.1",
        web_connectivity=dict(category_codes=[]),
    )
    headers = {"X-Forwarded-For": "192.33.4.12"}  # c.root-servers.net, US AS2149
    c = postj(client, "/api/v1/check-in", json=j, headers=headers)

    assert (c["probe_cc"], c["probe_asn"]) == ("US", "AS2149")
    # the test list and report ID are made for the looked up country and network
    webc_rid = c["tests"]["web_connectivity"]["report_id"]
    _ts, _stn, cc, asn_i, _coll, _rand = webc_rid.split("_")
    assert (cc, asn_i) == ("US", "2149")
