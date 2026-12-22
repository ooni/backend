"""CORS responses vary by Origin, including responses to requests without one.

An allowed Origin gets Access-Control-Allow-Origin; a request without Origin does
not. Unless every response says Vary: Origin, a shared cache can serve the second
kind to the first, and the browser rejects it for lack of CORS headers. Before
Starlette 1.7.0 (https://github.com/Kludex/starlette/pull/3516) responses to
requests without Origin had no Vary header.
"""

ALLOWED_ORIGIN = "https://explorer.ooni.org"


def vary(response):
    return [v.strip().lower() for v in response.headers.get("vary", "").split(",")]


def test_allowed_origin_gets_cors_headers(client):
    r = client.get("/version", headers={"Origin": ALLOWED_ORIGIN})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
    assert "origin" in vary(r)


def test_response_without_origin_varies_by_origin(client):
    r = client.get("/version")
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers
    assert "origin" in vary(r), r.headers
