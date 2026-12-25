"""Which requests may change something on the server: forms from its own pages, and pushes."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import server_fixture as sf
from fastapi.testclient import TestClient

from ccreport.server import factory, ingest
from ccreport.server.factory import create_app
from ccreport.server.middleware import REFUSED_FORM

SAFE = {"GET", "HEAD", "OPTIONS"}


def _changing_routes(app) -> list[tuple[str, str]]:
    """Every (method, path) of the app that is not a read, its path parameters filled in."""
    found = [
        (method.upper(), re.sub(r"{[^}]*}", "x", path))
        for path, methods in app.openapi()["paths"].items()
        for method in methods if method.upper() not in SAFE
    ]
    assert found
    return found


@pytest.fixture
def app(tmp_path):
    return create_app(sf.config(tmp_path))


@pytest.fixture
def client(app):
    """A client that adds no Sec-Fetch-Site of its own."""
    client = TestClient(app, base_url="http://ccr.example:8787", follow_redirects=False)
    del client.headers["Sec-Fetch-Site"]
    return client


OTHER_SITES = [
    {},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Sec-Fetch-Site": ""},
    # The browser's own answer counts, whatever Origin says.
    {"Sec-Fetch-Site": "cross-site", "Origin": "http://ccr.example:8787"},
    {"Origin": "null"},
    {"Origin": "http://evil.example"},
    {"Origin": "http://ccr.example"},
    {"Origin": "http://ccr.example:9999"},
    {"Origin": "http://ccr.example:8787.evil.example"},
    {"Origin": "http://[bad"},
]
OWN_PAGES = [
    {"Sec-Fetch-Site": "same-origin"},
    {"Sec-Fetch-Site": "none"},
    {"Origin": "http://ccr.example:8787"},
    {"Origin": "https://CCR.example:8787"},
]


def test_the_walk_finds_every_route_in_the_source(app):
    """The walk reads the schema, which a route can be left out of."""
    declared = sum(
        len(re.findall(r"^@\w+\.(?:post|put|patch|delete)\(", path.read_text(), re.MULTILINE))
        for path in Path(factory.__file__).parent.glob("*.py")
    )
    routes = _changing_routes(app)
    assert len(routes) == declared
    assert ("POST", ingest.INGEST_PATH) in routes
    assert ("POST", "/settings/machines/x/delete") in routes


@pytest.mark.parametrize("headers", OTHER_SITES)
def test_every_change_from_another_site_is_refused(app, client, headers):
    for method, path in _changing_routes(app):
        if path == ingest.INGEST_PATH:
            continue
        reply = client.request(method, path, headers=headers)
        assert (path, reply.status_code, reply.text) == (path, 403, REFUSED_FORM)


@pytest.mark.parametrize("headers", OWN_PAGES)
def test_every_change_from_an_own_page_reaches_its_route(app, client, headers):
    for method, path in _changing_routes(app):
        reply = client.request(method, path, headers=headers)
        assert reply.text != REFUSED_FORM, path


def test_a_route_added_later_is_covered(app, client):
    app.add_api_route("/later", lambda: "changed", methods=["PUT"])
    app.router.routes.insert(0, app.router.routes.pop())
    assert client.put("/later").status_code == 403
    assert client.put("/later", headers=OWN_PAGES[0]).status_code == 200


def test_a_refused_form_changes_nothing(app, client):
    sf.mint_for(app, "laptop-1", "Laptop")
    form = {"label": "Other"}
    path = "/settings/machines/laptop-1/label"

    def label() -> str:
        return app.state.db.connect().execute("SELECT label FROM machines").fetchone()[0]

    assert client.post(path, data=form, headers={"Origin": "http://evil.example"}).status_code == 403
    assert label() == "Laptop"
    assert client.post(path, data=form, headers=OWN_PAGES[2]).status_code == 303
    assert label() == "Other"


@pytest.mark.parametrize("headers", OTHER_SITES)
def test_a_push_needs_its_token_and_no_page(app, client, headers):
    auth = sf.auth(sf.mint_for(app))
    assert client.post("/v1/ingest", json=sf.batch(), headers=headers | auth).status_code == 200
    assert client.post("/v1/ingest", json=sf.batch(), headers=headers).status_code == 401


def test_reading_needs_no_page(client):
    assert client.get("/", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200
