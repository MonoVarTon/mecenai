"""Client profiles live in the studio's private repository and reach the running service without a redeploy."""
import copy
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main, tenants
from app.tenants import Registry

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "tenants" / "atelier-demo"
PROFILE = json.loads((EXAMPLE / "profile.json").read_text())
CATALOG = json.loads((EXAMPLE / "catalog.json").read_text())


def fake_github(files: dict[str, dict], calls: list | None = None):
    """A GitHub contents API serving tenants/<slug>/<file> from `files` ({"slug/profile.json": {...}})."""
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        assert request.headers["authorization"] == "Bearer test-token"
        path = request.url.path.split("/contents/", 1)[1]
        if path == "tenants":
            slugs = sorted({k.split("/")[0] for k in files})
            return httpx.Response(200, json=[{"name": s, "type": "dir"} for s in slugs] + [{"name": "README.md",
                                                                                          "type": "file"}])
        key = path.removeprefix("tenants/")
        return httpx.Response(200, json=files[key]) if key in files else httpx.Response(404, json={})
    return handler


@pytest.fixture
def github(monkeypatch):
    files: dict[str, dict] = {}
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(fake_github(files)), **kw))
    monkeypatch.setenv("MECENAI_TENANTS_TOKEN", "test-token")
    return files


def make_registry(tmp_path):
    return Registry(folder=tmp_path / "none", repo="studio/clients", default="atelier-demo")


def test_clients_load_from_the_private_repository(github, tmp_path):
    github["atelier-demo/profile.json"] = PROFILE
    github["atelier-demo/catalog.json"] = CATALOG
    reg = make_registry(tmp_path)
    assert set(reg.tenants) == {"atelier-demo"} and reg.errors == []


def test_a_broken_client_is_skipped_not_fatal(github, tmp_path):
    github["atelier-demo/profile.json"] = PROFILE
    github["atelier-demo/catalog.json"] = CATALOG
    bad = copy.deepcopy(CATALOG)
    bad["artworks"][0]["price_rule"] = "cheap"
    github["broken/profile.json"] = {**PROFILE, "slug": "broken"}
    github["broken/catalog.json"] = bad
    reg = make_registry(tmp_path)
    assert set(reg.tenants) == {"atelier-demo"} and reg.errors and reg.errors[0].startswith("broken")


def test_new_client_and_changes_arrive_without_restart(github, tmp_path, monkeypatch):
    github["atelier-demo/profile.json"] = PROFILE
    github["atelier-demo/catalog.json"] = CATALOG
    reg = make_registry(tmp_path)
    github["second/profile.json"] = {**PROFILE, "slug": "second", "artist": {**PROFILE["artist"], "name": "Second"}}
    github["second/catalog.json"] = CATALOG
    assert reg.sync(force=True) is True and "second" in reg.tenants
    assert reg.sync(force=True) is False  # nothing changed


def test_without_token_or_repo_nothing_is_fetched(monkeypatch, tmp_path):
    calls = []
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(fake_github({}, calls)), **kw))
    monkeypatch.delenv("MECENAI_TENANTS_TOKEN", raising=False)
    reg = Registry(repo="studio/clients")
    assert calls == [] and "budzko" in reg.tenants


def test_mcp_endpoint_appears_for_a_client_added_at_runtime(github, tmp_path, monkeypatch):
    github["atelier-demo/profile.json"] = PROFILE
    github["atelier-demo/catalog.json"] = CATALOG
    reg = make_registry(tmp_path)
    monkeypatch.setattr(tenants, "_registry", reg)
    hdrs = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_artworks", "arguments": {}}}
    with TestClient(main.app) as c:
        assert c.post("/mcp/second/", json=body, headers=hdrs).status_code == 404
        github["second/profile.json"] = {**PROFILE, "slug": "second"}
        github["second/catalog.json"] = CATALOG
        reg.sync(force=True)
        r = c.post("/mcp/second/", json=body, headers=hdrs)
    assert r.status_code == 200 and "tidal-form" in r.text
