"""Tools the concierge may call. The model only *asks* for a tool; this code executes it."""
import json
import os
import re
import time
from pathlib import Path

def validate_catalog(cat: dict) -> dict:
    """One rule for status: a work is sold exactly when its price rule is 'sold'. Anything else is refused."""
    works = cat.get("artworks")
    if not isinstance(works, list) or not works:
        raise ValueError("catalogue has no artworks")
    for a in works:
        for key in ("id", "title", "series", "available", "price_rule", "url"):
            if key not in a:
                raise ValueError(f"artwork {a.get('id', '?')}: missing '{key}'")
        if a["available"] == (a["price_rule"] == "sold"):
            raise ValueError(f"artwork {a['id']}: 'available' and price_rule '{a['price_rule']}' disagree")
    return cat


CATALOG = validate_catalog(json.loads((Path(__file__).parent / "catalog.json").read_text(encoding="utf-8")))

# Optional live catalogue (e.g. published by the artist's website): a sale marked there reaches the concierge
# within CATALOG_TTL seconds, without a redeploy. Any error keeps the last good catalogue.
CATALOG_URL = os.getenv("MECENAI_CATALOG_URL", "")
CATALOG_TTL = int(os.getenv("MECENAI_CATALOG_TTL", "600"))
_catalog_checked = {"at": 0.0}


def refresh_catalog(force: bool = False) -> bool:
    """Reload the live catalogue if it is configured and stale. Returns True when a new one was applied."""
    if not CATALOG_URL or (not force and time.time() - _catalog_checked["at"] < CATALOG_TTL):
        return False
    _catalog_checked["at"] = time.time()
    try:
        import httpx

        r = httpx.get(CATALOG_URL, timeout=10)
        r.raise_for_status()
        fresh = validate_catalog(r.json())
    except Exception:  # noqa: BLE001 - a broken live catalogue must never break the concierge
        return False
    CATALOG.clear()
    CATALOG.update(fresh)  # same object: every module that imported CATALOG sees the update
    return True

TOOLS = [
    {
        "name": "find_artworks",
        "description": "Find artworks by series name or artwork title (partial match). Returns facts, "
                       "description and page link, without prices.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "series name or artwork title"}},
            "required": ["query"],
        },
    },
    {
        "name": "list_artworks",
        "description": "List artworks in the catalogue (titles, series, sizes, availability, links and "
                       "artist-approved prices in US dollars, shipping included), optionally only available ones "
                       "or one series, optionally sorted by price. Use it for 'cheapest', 'under $X', 'what is "
                       "available' questions — one call is enough.",
        "input_schema": {
            "type": "object",
            "properties": {
                "series": {"type": "string", "description": "optional series name"},
                "available_only": {"type": "boolean"},
                "miniatures_only": {"type": "boolean", "description": "small works (miniatures); "
                                    "there is no series called 'miniatures'"},
                "sort": {"type": "string", "enum": ["price_asc", "price_desc"], "description": "optional"},
            },
        },
    },
    {
        "name": "get_price_rule",
        "description": "Artist-approved price for one artwork, in US dollars, shipping included. Never invent prices.",
        "input_schema": {
            "type": "object",
            "properties": {"artwork_id": {"type": "string"}},
            "required": ["artwork_id"],
        },
    },
]

TOOLS.append({
    "name": "contact_artist",
    "description": "Send the visitor's request to the artist's email through the website contact form: purchase, "
                   "viewing, barter offer or custom request. Call ONLY after you showed the visitor the exact "
                   "message and they explicitly confirmed sending it.",
    "input_schema": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["purchase", "viewing", "barter", "custom"]},
            "artwork_id": {"type": "string", "description": "optional"},
            "name": {"type": "string"},
            "email": {"type": "string", "description": "the visitor's email: the artist replies to it"},
            "other_contact": {"type": "string", "description": "optional Telegram or phone"},
            "details": {"type": "string", "description": "the confirmed message, in the visitor's words"},
        },
        "required": ["kind", "name", "email", "details"],
    },
})

REQUESTS_FILE = Path(__file__).resolve().parent.parent / "data" / "requests.jsonl"
CONTACT_URL = os.getenv("MECENAI_CONTACT_URL", "")          # e.g. https://budzko.art/api/contact
CONTACT_DAILY_CAP = int(os.getenv("MECENAI_CONTACT_PER_DAY", "20"))
CONTACT_PER_CLIENT = int(os.getenv("MECENAI_CONTACT_PER_CLIENT", "2"))
_sent = {"date": "", "count": 0, "per": {}}
SUBJECTS = {"purchase": "purchase", "viewing": "general", "barter": "general", "custom": "commission"}
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def send_to_artist(record: dict) -> bool:
    """Deliver through the artist's own website form (same inbox, reply goes straight to the visitor)."""
    if not CONTACT_URL:
        return False
    import httpx

    art = next((a for a in CATALOG["artworks"] if a["id"] == record["artwork_id"]), None)
    headers = {"purchase": "PURCHASE request", "viewing": "VIEWING request (not a purchase)",
               "barter": "BARTER offer", "custom": "CUSTOM request"}
    lines = [f"{headers.get(record['kind'], 'Request')} via Mecenai concierge"]
    if art:
        lines.append(f"Artwork: {art['title']} — {art['url']}")
    if record["other_contact"]:
        lines.append(f"Other contact: {record['other_contact']}")
    lines += ["", record["details"]]
    body = {"name": record["name"] or "Collector", "email": record["email"],
            "subject": SUBJECTS.get(record["kind"], "general"), "message": "\n".join(lines),
            "company": "", "elapsed": 10000}
    try:
        r = httpx.post(CONTACT_URL, json=body, timeout=15)
        return r.status_code == 200 and r.json().get("ok") is True
    except Exception:  # noqa: BLE001
        return False

PRIVATE = ("price_rule", "price_framed_usd", "price_note")


def public(a: dict, short: bool = False) -> dict:
    keep = {k: v for k, v in a.items() if k not in PRIVATE}
    if short:
        keep.pop("description", None)
    return keep


def series_names() -> list[str]:
    return sorted({a["series"] for a in CATALOG["artworks"]})


def describe_price(rule: str) -> str:
    """Turn a stored rule into the only wording the concierge is allowed to use."""
    if rule == "on_request":
        return "price on request"
    if rule == "sold":
        return "sold"
    if rule.startswith("from_usd:"):
        return f"from ${int(rule.split(':', 1)[1]):,}"
    if rule.startswith("usd:"):
        return f"${int(rule.split(':', 1)[1]):,}"
    return "price on request"  # unknown rule: never guess


def price_value(a: dict) -> int:
    return int(a["price_rule"].split(":", 1)[1])


def run_tool(name: str, args: dict, client: str = "anon"):
    refresh_catalog()
    if name == "find_artworks":
        q = str(args.get("query") or args.get("series") or "").strip().lower().rstrip("s")
        if not q:
            return []
        found = [a for a in CATALOG["artworks"] if q in a["series"].lower() or q in a["title"].lower()]
        # prices are never exposed here: only get_price_rule returns approved wording
        return [public(a) for a in found]
    if name == "list_artworks":
        series = str(args.get("series") or "").strip().lower()
        in_series = [a for a in CATALOG["artworks"] if not series or series in a["series"].lower()]
        if series and not in_series:
            return {"error": f"no series '{args.get('series')}'", "series": series_names(),
                    "hint": "for small works use miniatures_only=true"}
        if args.get("miniatures_only"):
            in_series = [a for a in in_series if a.get("miniature")]
        items = [a for a in in_series if not args.get("available_only") or a["available"]]
        if args.get("sort") in ("price_asc", "price_desc"):
            priced = [a for a in items if a["price_rule"].startswith(("usd:", "from_usd:"))]
            rest = [a for a in items if a not in priced]
            priced.sort(key=price_value, reverse=args["sort"] == "price_desc")
            items = priced + rest
        return {"total_in_selection": len(in_series),
                "available": sum(a["available"] for a in in_series),
                "sold": sum(not a["available"] for a in in_series),
                "currency": "USD, shipping included",
                "artworks": [{**public(a, short=True), "price": describe_price(a["price_rule"])} for a in items]}
    if name == "get_price_rule":
        art = next((a for a in CATALOG["artworks"] if a["id"] == args["artwork_id"]), None)
        if art is None:
            return {"error": "unknown artwork"}
        out = {"artwork_id": art["id"], "title": art["title"], "price": describe_price(art["price_rule"]),
               "currency": "USD", "note": art.get("price_note") or CATALOG.get("price_policy", "")}
        if art.get("price_framed_usd") and art["available"]:
            out["price_framed"] = f"${art['price_framed_usd']:,}"
        return out
    if name == "contact_artist":
        email = str(args.get("email") or args.get("contact") or "").strip()
        email = email.translate({0x2011: "-", 0x2010: "-", 0x2013: "-", 0x00A0: None, 0x200B: None})
        if not EMAIL_RE.fullmatch(email):
            return {"ok": False, "error": "a valid email is required — the artist replies by email"}
        details = str(args.get("details") or "").strip()
        if not details:
            return {"ok": False, "error": "the message is empty"}
        kind = str(args.get("kind", "custom"))[:20]
        art = next((a for a in CATALOG["artworks"] if a["id"] == str(args.get("artwork_id") or "")), None)
        if kind in ("purchase", "viewing") and art is not None and not art["available"]:
            return {"ok": False, "error": f"'{art['title']}' is already sold — offer similar available works "
                                          "or a commission instead"}
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if _sent["date"] != today:
            _sent.update(date=today, count=0, per={})
        per = _sent.setdefault("per", {})
        if _sent["count"] >= CONTACT_DAILY_CAP or per.get(client, 0) >= CONTACT_PER_CLIENT:
            return {"ok": False, "error": "request limit reached — please write to the artist via the website form"}
        record = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "kind": kind, "artwork_id": str(args.get("artwork_id") or "")[:60],
                  "name": str(args.get("name") or "")[:100], "email": email[:200],
                  "other_contact": str(args.get("other_contact") or "")[:200], "details": details[:3000]}
        REQUESTS_FILE.parent.mkdir(exist_ok=True)
        with REQUESTS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        if CONTACT_URL and not send_to_artist(record):
            return {"ok": False, "error": "sending failed — please use the contact form on the artist's website"}
        _sent["count"] += 1
        per[client] = per.get(client, 0) + 1
        return {"ok": True, "status": "sent to the artist by email; she will reply personally to the visitor's email"}
    return {"error": f"unknown tool {name}"}
