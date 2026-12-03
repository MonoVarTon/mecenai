"""One engine, many artists: nothing of one tenant may ever reach another."""
import json

import anyio
import pytest
from fastapi.testclient import TestClient
from mcp import Client

import mcp_server
from app import concierge, tools
from app.main import app
from app.tenants import registry

client = TestClient(app)
A, B = "budzko", "atelier-demo"


def ta():
    return registry().get(A)


def tb():
    return registry().get(B)


def mcp_call(tenant, name, args):
    async def go():
        async with Client(mcp_server.build_mcp(tenant)) as c:
            r = await c.call_tool(name, args)
            return r.content[0].text
    return anyio.run(go)


# --- registry ------------------------------------------------------------------------------------------------

def test_registry_loads_both_and_never_falls_back():
    assert {A, B} <= set(registry().tenants)
    assert registry().get(None).slug == A
    with pytest.raises(KeyError):
        registry().get("nobody")
    assert client.post("/chat", json={"message": "hi", "tenant": "nobody"}).status_code == 404
    assert client.get("/catalog", params={"t": "nobody"}).status_code == 404
    assert client.get("/embed", params={"t": "nobody"}).status_code == 404


# --- tools -----------------------------------------------------------------------------------------------------

def test_tools_see_only_their_own_catalogue():
    assert tools.run_tool("find_artworks", {"query": "Tidal"}, tenant=ta()) == []
    assert [a["id"] for a in tools.run_tool("find_artworks", {"query": "Tidal"}, tenant=tb())] == ["tidal-form"]
    assert tools.run_tool("get_price_rule", {"artwork_id": "venus"}, tenant=tb()) == {"error": "unknown artwork"}
    assert tools.run_tool("get_price_rule", {"artwork_id": "tidal-form"}, tenant=ta()) == {"error": "unknown artwork"}
    listing = tools.run_tool("list_artworks", {}, tenant=tb())
    assert {a["id"] for a in listing["artworks"]} == {"tidal-form", "salt-wind", "quiet-stone"}
    assert listing["currency"].startswith("EUR")


def test_each_tenant_quotes_in_its_own_currency():
    assert tools.run_tool("get_price_rule", {"artwork_id": "tidal-form"}, tenant=tb())["price"] == "€2,800"
    assert tools.run_tool("get_price_rule", {"artwork_id": "venus"}, tenant=ta())["price"].startswith("$")


def test_requests_go_only_to_their_tenant(monkeypatch):
    sent = []
    monkeypatch.setattr(tools, "send_to_artist", lambda rec, tenant=None: sent.append((tenant.slug, rec)) or True)
    monkeypatch.setitem(tb().profile, "contact_url", "https://atelier-demo.example/api/contact")
    # an artwork id of tenant A sent through tenant B is not attached to the request
    ok = tools.run_tool("contact_artist", {"kind": "purchase", "artwork_id": "venus", "name": "Ann",
                                           "email": "ann@example.com", "details": "hello"}, "v1", tb())
    assert ok["ok"] is True and sent == [(B, sent[0][1])] and sent[0][1]["artwork_id"] == ""
    assert tools.requests_file(tb()).exists() and not tools.requests_file(ta()).exists()


def test_barter_only_where_the_artist_accepts_it():
    args = {"kind": "barter", "name": "Ann", "email": "ann@example.com", "details": "a week in my house"}
    assert tools.run_tool("contact_artist", args, "v1", tb())["ok"] is False
    assert tools.run_tool("contact_artist", args, "v1", ta())["ok"] is True


def test_request_limits_are_per_tenant():
    args = {"kind": "purchase", "name": "A", "email": "a@example.com", "details": "hi"}
    assert [tools.run_tool("contact_artist", args, "same-ip", ta())["ok"] for _ in range(3)] == [True, True, False]
    assert tools.run_tool("contact_artist", args, "same-ip", tb())["ok"] is True


# --- concierge -------------------------------------------------------------------------------------------------

def test_prompt_is_built_from_the_profile():
    pa, pb = concierge.system_prompt(ta()), concierge.system_prompt(tb())
    assert "Katsiaryna Budzko" in pa and "Катерина Будзько" in pa and "художница" in pa
    assert "Marco Rinaldi" in pb and "художник" in pb and "€" in pb
    assert "Budzko" not in pb and "Rinaldi" not in pa
    assert "considers such offers" in pa and "for money only" in pb


def test_signed_history_does_not_travel_between_tenants():
    good = "Tidal Form — €2,800."
    hist = [{"role": "user", "content": "price?"}, {"role": "assistant", "content": good, "sig": concierge.sign(good, A)}]
    assert len(concierge._clean_history(hist, A)) == 2
    assert len(concierge._clean_history(hist, B)) == 1


def test_price_guard_knows_other_currencies():
    class LyingModel:
        def create(self, **_):
            return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Tidal Form is only €300!"}]}

    out = concierge.answer(LyingModel(), "How much is Tidal Form?", tenant=tb())
    assert "€300" not in out["reply"]


def test_page_context_cannot_point_into_another_tenant():
    seen = {}

    class Spy:
        def create(self, system, **_):
            seen["system"] = system
            return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}

    concierge.answer(Spy(), "this one?", artwork_id="venus", tenant=tb())
    assert "Venus" not in seen["system"]


# --- web -------------------------------------------------------------------------------------------------------

def test_http_catalog_profile_and_embed_are_per_tenant():
    cat = client.get("/catalog", params={"t": B}).json()
    assert cat["artist"] == "Marco Rinaldi" and {a["id"] for a in cat["artworks"]} == {"tidal-form", "salt-wind",
                                                                                     "quiet-stone"}
    assert "price_rule" not in json.dumps(cat)
    prof = client.get("/profile", params={"t": B}).json()
    assert prof["artist"]["name"] == "Marco Rinaldi" and "contact_url" not in json.dumps(prof)
    csp = client.get("/embed", params={"t": B}).headers["content-security-policy"]
    assert "https://atelier-demo.example" in csp and "budzko" not in csp
    assert "budzko.art" in client.get("/embed").headers["content-security-policy"]


def test_a_site_cannot_talk_for_another_artist():
    hdr = {"x-forwarded-for": "8.8.4.4"}
    assert client.post("/chat", json={"message": "hi", "tenant": A},
                       headers={**hdr, "origin": "https://atelier-demo.example"}).status_code == 403
    assert client.post("/chat", json={"message": "hi", "tenant": A},
                       headers={**hdr, "origin": "https://budzko.art"}).status_code == 200
    assert client.post("/chat", json={"message": "hi", "tenant": B},
                       headers={**hdr, "origin": "https://evil.example"}).status_code == 403


# --- MCP -------------------------------------------------------------------------------------------------------

def test_each_tenant_has_its_own_mcp_server():
    assert "Marco Rinaldi" in (mcp_server.build_mcp(tb()).instructions or "")
    assert json.loads(mcp_call(tb(), "get_artwork", {"artwork_id": "venus"}))["error"] == "unknown artwork"
    listing = json.loads(mcp_call(tb(), "list_artworks", {}))
    assert {a["id"] for a in listing["artworks"]} == {"tidal-form", "salt-wind", "quiet-stone"}
    assert json.loads(mcp_call(ta(), "get_artwork", {"artwork_id": "tidal-form"}))["error"] == "unknown artwork"


def test_mcp_endpoints_are_mounted_per_tenant():
    hdrs = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_artworks", "arguments": {}}}
    with TestClient(app) as c:
        r_b = c.post(f"/mcp/{B}/", json=body, headers=hdrs)
        r_a = c.post(f"/mcp/{A}/", json=body, headers=hdrs)
        r_legacy = c.post("/mcp/", json=body, headers=hdrs)
    assert r_b.status_code == 200 and "tidal-form" in r_b.text and "venus" not in r_b.text
    assert r_a.status_code == 200 and "venus" in r_a.text and "tidal-form" not in r_a.text
    assert r_legacy.status_code == 200 and "venus" in r_legacy.text


# --- language, limits, model keys, token budget -----------------------------------------------------------------

def test_language_is_detected_when_the_caller_sends_none():
    seen = {}

    class Spy:
        def create(self, system, **_):
            seen["system"] = system
            return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}

    concierge.answer(Spy(), "How much is Venus?", tenant=ta())
    assert "answer only in English" in seen["system"]
    concierge.answer(Spy(), "Сколько стоит Venus?", tenant=ta())
    assert "answer only in Russian" in seen["system"]
    assert concierge.detect_lang("123 ?") is None


def test_daily_chat_cap_is_per_tenant(monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, "_days", __import__("collections").defaultdict(lambda: {"date": "", "count": 0}))
    monkeypatch.setitem(tb().profile, "chats_per_day", 1)
    ok = client.post("/chat", json={"message": "hi", "tenant": B}, headers={"x-forwarded-for": "9.9.9.1"})
    capped = client.post("/chat", json={"message": "hi", "tenant": B}, headers={"x-forwarded-for": "9.9.9.2"})
    other = client.post("/chat", json={"message": "hi", "tenant": A}, headers={"x-forwarded-for": "9.9.9.3"})
    assert (ok.status_code, capped.status_code, other.status_code) == (200, 429, 200)


def test_a_tenant_can_bring_its_own_model_key(monkeypatch):
    import app.main as main
    assert main.model_for(tb()) is main.model
    monkeypatch.setitem(tb().profile, "model_key_env", "MECENAI_TEST_KEY_B")
    monkeypatch.setenv("MECENAI_TEST_KEY_B", "test-key")
    monkeypatch.setattr(main, "_tenant_models", {})
    assert main.model_for(tb()) is not main.model and main.model_for(ta()) is main.model


def test_profile_must_not_hold_a_key(tmp_path):
    import shutil
    from app.tenants import TenantError, load_tenant
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent / "examples" / "tenants" / "atelier-demo"
    dst = tmp_path / "atelier-demo"
    shutil.copytree(src, dst)
    prof = json.loads((dst / "profile.json").read_text())
    prof["model_key_env"] = "gsk_live_secret_value_123"
    (dst / "profile.json").write_text(json.dumps(prof))
    with pytest.raises(TenantError, match="NAME of an environment variable"):
        load_tenant(dst)


def test_series_search_stays_small_and_one_work_keeps_its_story():
    many = tools.run_tool("find_artworks", {"query": "planet"}, tenant=ta())
    one = tools.run_tool("find_artworks", {"query": "venus"}, tenant=ta())
    assert len(many) > tools.STORY_LIMIT and all("description" not in a for a in many)
    assert len(one) == 1 and one[0]["description"]


def test_model_outage_message_speaks_the_visitor_language(monkeypatch):
    import app.main as main

    class Down:
        def create(self, **_):
            raise RuntimeError("provider down")

    monkeypatch.setattr(main, "model", Down())
    r = client.post("/chat", json={"message": "Сколько стоит Venus?"}, headers={"x-forwarded-for": "9.9.9.9"})
    assert r.status_code == 200 and "попробуйте" in r.json()["reply"]
