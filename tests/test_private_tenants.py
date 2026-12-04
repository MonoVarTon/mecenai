"""A client in testing (works not public yet) is invisible without its preview code — on every door."""
import copy

import pytest
from fastapi.testclient import TestClient

from app import main
from app.tenants import TenantError, make_tenant, registry

CODE = "test-preview-code-0123456789"


@pytest.fixture
def secret_client(monkeypatch):
    demo = registry().get("atelier-demo")
    profile = {**copy.deepcopy(demo.profile), "slug": "secret-artist", "private": True, "preview_code": CODE}
    t = make_tenant("secret-artist", profile, copy.deepcopy(demo.catalog))
    monkeypatch.setitem(registry().tenants, "secret-artist", t)
    return t


def test_private_tenant_needs_a_long_code():
    demo = registry().get("atelier-demo")
    with pytest.raises(TenantError, match="preview_code"):
        make_tenant("x", {**demo.profile, "slug": "x", "private": True, "preview_code": "short"}, demo.catalog)


def test_without_the_code_it_does_not_exist(secret_client):
    c = TestClient(main.app)
    assert c.get("/catalog", params={"t": "secret-artist"}).status_code == 404
    assert c.get("/profile", params={"t": "secret-artist"}).status_code == 404
    assert c.get("/embed", params={"t": "secret-artist"}).status_code == 404
    assert c.post("/chat", json={"message": "hi", "tenant": "secret-artist"},
                  headers={"x-forwarded-for": "7.7.7.1"}).status_code == 404
    assert c.get("/catalog", params={"t": "secret-artist", "code": "wrong-code-wrong-code"}).status_code == 404


def test_with_the_code_everything_works(secret_client):
    c = TestClient(main.app)
    assert c.get("/catalog", params={"t": "secret-artist", "code": CODE}).status_code == 200
    assert c.get("/embed", params={"t": "secret-artist", "code": CODE}).status_code == 200
    assert c.post(f"/chat?code={CODE}", json={"message": "hi", "tenant": "secret-artist"},
                  headers={"x-forwarded-for": "7.7.7.2"}).status_code == 200


def test_private_mcp_endpoint_needs_the_code(secret_client):
    hdrs = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    with TestClient(main.app) as c:
        assert c.post("/mcp/secret-artist/", json=body, headers=hdrs).status_code == 404
        assert c.post(f"/mcp/secret-artist/?code={CODE}", json=body, headers=hdrs).status_code == 200


def test_private_tenants_are_not_counted_in_health(secret_client):
    assert TestClient(main.app).get("/health").json()["tenants"] == len(
        [t for t in registry() if not t.private])
