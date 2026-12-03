import copy
import json

import pytest

from app import tools


def test_bundled_catalog_is_consistent():
    tools.validate_catalog(copy.deepcopy(tools.CATALOG))


def test_status_and_price_rule_must_agree():
    bad = copy.deepcopy(tools.CATALOG)
    bad["artworks"][0].update(available=True, price_rule="sold")
    with pytest.raises(ValueError, match="disagree"):
        tools.validate_catalog(bad)


def test_live_catalog_marks_sale_without_redeploy(monkeypatch):
    original = copy.deepcopy(tools.CATALOG)
    fresh = copy.deepcopy(original)
    venus = next(a for a in fresh["artworks"] if a["id"] == "venus")
    venus.update(available=False, price_rule="sold")

    class Resp:
        def raise_for_status(self): pass
        def json(self): return fresh

    import httpx
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(tools, "CATALOG_URL", "https://example.com/catalog.json")
    try:
        assert tools.refresh_catalog(force=True) is True
        assert tools.run_tool("get_price_rule", {"artwork_id": "venus"})["price"] == "sold"
    finally:
        tools.CATALOG.clear()
        tools.CATALOG.update(original)


def test_broken_live_catalog_keeps_last_good(monkeypatch):
    before = json.dumps(tools.CATALOG, sort_keys=True)

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"artworks": [{"id": "x"}]}

    import httpx
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(tools, "CATALOG_URL", "https://example.com/catalog.json")
    assert tools.refresh_catalog(force=True) is False
    assert json.dumps(tools.CATALOG, sort_keys=True) == before


def test_sold_work_cannot_be_requested(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "REQUESTS_FILE", tmp_path / "r.jsonl")
    monkeypatch.setattr(tools, "CONTACT_URL", "")
    out = tools.run_tool("contact_artist", {"kind": "purchase", "artwork_id": "luna", "name": "Ann",
                                            "email": "ann@example.com", "details": "I want Luna"}, client="t1")
    assert out["ok"] is False and "sold" in out["error"]
    assert not (tmp_path / "r.jsonl").exists()


def test_viewing_is_not_sent_as_purchase(monkeypatch):
    sent = {}

    class Resp:
        status_code = 200
        def json(self): return {"ok": True}

    import httpx
    monkeypatch.setattr(httpx, "post", lambda url, json, timeout: sent.update(json) or Resp())
    monkeypatch.setattr(tools, "CONTACT_URL", "https://example.com/api/contact")
    record = {"kind": "viewing", "artwork_id": "venus", "name": "Ann", "email": "ann@example.com",
              "other_contact": "", "details": "Can I see it?"}
    assert tools.send_to_artist(record) is True
    assert sent["subject"] == "general"
    assert sent["message"].startswith("VIEWING request (not a purchase)")
