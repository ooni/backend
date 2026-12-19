import base64
import copy
from hashlib import sha512, sha256
from httpx import Client
from typing import Dict, Any
from fastapi import status
from typing import Tuple
import ujson
import ooniauth_py
from ooniauth_py import UserState

PROTOCOL_VERSION_HEADER = {"X-Protocol-Version": ooniauth_py.get_protocol_version()}

def getj(client : Client, url: str, params: Dict[str, Any] = {}) -> Dict[str, Any]:
    resp = client.get(url)
    assert resp.status_code == status.HTTP_200_OK, f"Unexpected status code: {resp.status_code} - {url}. {resp.content}"
    return resp.json()

def postj(
        client : Client,
        url: str,
        json: Dict[str, Any] | None = None,
        headers: Dict[str, Any] | None = None
        ) -> Dict[str, Any]:
    resp = client.post(url, json=json, headers=headers)
    assert resp.status_code == status.HTTP_200_OK, f"Unexpected status code: {resp.status_code} - {url}. {resp.content}"
    return resp.json()

def post(client : Client, url, data=None, headers=None):
    response = client.post(url, data=data, headers=headers)
    assert response.status_code == 200
    return response.json()

def setup_user(client) -> Tuple[UserState, str, int]: # user, manifest version, emission day
    manifest = getj(client, "/api/v1/manifest")
    user = UserState(manifest['manifest']['public_parameters'])
    req = user.make_registration_request()
    resp = postj(client, "/api/v1/sign_credential", json = {
        "credential_sign_request" : req,
        "manifest_version" : manifest['meta']['version']
    }, headers = PROTOCOL_VERSION_HEADER)
    user.handle_registration_response(resp['credential_sign_response'])

    return (user, manifest['meta']['version'], resp['emission_day'])


def make_submit_request(user: UserState, probe_cc: str, probe_asn: str, msm : str):
    return user.make_submit_request_with_hash(
        probe_cc,
        probe_asn,
        msm,
        (2461110, 2826140),
        0,
    )


def get_msmt_hash(msmt: Dict[str, Any], is_verified: str = "u") -> str:
    payload = copy.deepcopy(msmt)
    payload["is_verified"] = is_verified
    return sha512(ujson.dumps(payload).encode()).hexdigest()[:16]

def add_test_middleware(app, middleware_class, **kwargs):
    """
    Add a middleware for the duration of a test, even if the app does not
    normally register it (e.g. it's conditionally added based on settings).

    The app's middleware stack is reset so Starlette rebuilds it on the next
    request. Call `remove_test_middleware` during teardown to undo this.
    """
    app.middleware_stack = None
    app.add_middleware(middleware_class, **kwargs)


def remove_test_middleware(app, middleware_class):
    """Undo `add_test_middleware`."""
    app.user_middleware = [
        m for m in app.user_middleware if m.cls is not middleware_class
    ]
    app.middleware_stack = None
