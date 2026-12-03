import copy
import json

import pytest

from app import tools
from app.tenants import registry, validate_catalog


@pytest.fixture
def budzko():
    t = registry().default
    saved = (copy.deepcopy(t.catalog), t.catalog_url)
    yield t
    t.catalog, t.catalog_url = saved


def test_bundled_catalog_is_consistent(budzko):
    validate_catalog(copy.deepcopy(budzko.catalog))


def test_status_and_price_rule_must_agree(budzko):
    bad = copy.deepcopy(budzko.catalog)
    bad["artworks"][0].update(available=True, price_rule="sold")
    with pytest.raises(ValueError, match="disagree"):
        validate_catalog(bad)


def test_live_catalog_marks_sale_without_redeploy(budzko, monkeypatch):
    fresh = copy.deepcopy(budzko.catalog)
    next(a for a in fresh["artworks"] if a["id"] == "venus").update(available=False, price_rule="sold")

    class Resp:
        def raise_for_status(self): pass
        def json(self): return fresh

    import httpx
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp())
    budzko.catalog_url = "https://example.com/catalog.json"
    assert budzko.refresh(force=True) is True
    assert tools.run_tool("get_price_rule", {"artwork_id": "venus"}, tenant=budzko)["price"] == "sold"


def test_broken_live_catalog_keeps_last_good(budzko, monkeypatch):
    before = json.dumps(budzko.catalog, sort_keys=True)

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"artworks": [{"id": "x"}]}

    import httpx
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp())
    budzko.catalog_url = "https://example.com/catalog.json"
    assert budzko.refresh(force=True) is False
    assert json.dumps(budzko.catalog, sort_keys=True) == before


def test_sold_work_cannot_be_requested(budzko):
    out = tools.run_tool("contact_artist", {"kind": "purchase", "artwork_id": "luna", "name": "Ann",
                                            "email": "ann@example.com", "details": "I want Luna"}, client="t1")
    assert out["ok"] is False and "sold" in out["error"]
    assert not tools.requests_file(budzko).exists()


def test_viewing_is_not_sent_as_purchase(budzko, monkeypatch):
    sent = {}

    class Resp:
        status_code = 200
        def json(self): return {"ok": True}

    import httpx
    monkeypatch.setattr(httpx, "post", lambda url, json, timeout: sent.update(json) or Resp())
    monkeypatch.setitem(budzko.profile, "contact_url", "https://example.com/api/contact")
    record = {"kind": "viewing", "artwork_id": "venus", "name": "Ann", "email": "ann@example.com",
              "other_contact": "", "details": "Can I see it?"}
    assert tools.send_to_artist(record, budzko) is True
    assert sent["subject"] == "general"
    assert sent["message"].startswith("VIEWING request (not a purchase)")
