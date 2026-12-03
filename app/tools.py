"""Tools the concierge may call. The model only *asks* for a tool; this code executes it."""
import json
import os
import re
import time
from pathlib import Path

from .tenants import Tenant, registry


def _t(tenant: Tenant | None) -> Tenant:
    return tenant or registry().default


TOOLS = [
    {
        "name": "find_artworks",
        "description": "Find artworks by series name or artwork title (partial match). Returns facts and page "
                       "link, without prices; the full description (story) comes when at most 3 works match, so ask "
                       "with the exact title to tell the story of one work.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "series name or artwork title"}},
            "required": ["query"],
        },
    },
    {
        "name": "list_artworks",
        "description": "List artworks in the catalogue (titles, series, sizes, availability, links and "
                       "artist-approved prices in the artist's currency), optionally only available ones "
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
        "description": "Artist-approved price for one artwork, in the artist's currency. Never invent prices.",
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

REQUESTS_DIR = Path(os.getenv("MECENAI_DATA_DIR", str(Path(__file__).resolve().parent.parent / "data")))
CONTACT_DAILY_CAP = int(os.getenv("MECENAI_CONTACT_PER_DAY", "20"))      # per tenant
CONTACT_PER_CLIENT = int(os.getenv("MECENAI_CONTACT_PER_CLIENT", "2"))   # per tenant and visitor
_sent: dict[str, dict] = {}


def requests_file(tenant: Tenant) -> Path:
    return REQUESTS_DIR / tenant.slug / "requests.jsonl"
SUBJECTS = {"purchase": "purchase", "viewing": "general", "barter": "general", "custom": "commission"}
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def send_to_artist(record: dict, tenant: Tenant | None = None) -> bool:
    """Deliver through the artist's own website form (same inbox, reply goes straight to the visitor)."""
    tenant = _t(tenant)
    if not tenant.contact_url:
        return False
    import httpx

    art = tenant.artwork(record["artwork_id"]) if record["artwork_id"] else None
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
        r = httpx.post(tenant.contact_url, json=body, timeout=15)
        return r.status_code == 200 and r.json().get("ok") is True
    except Exception:  # noqa: BLE001
        return False

PRIVATE = ("price_rule", "price_framed_usd", "price_note")


STORY_LIMIT = 3  # artworks per answer that come with their full description


def public(a: dict, short: bool = False) -> dict:
    keep = {k: v for k, v in a.items() if k not in PRIVATE}
    if short:
        keep.pop("description", None)
        keep.pop("image", None)
    return keep


def series_names(tenant: Tenant | None = None) -> list[str]:
    return sorted({a["series"] for a in _t(tenant).artworks()})


SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£"}
PRICED = ("price:", "from:", "usd:", "from_usd:")  # usd:/from_usd: are the original USD-only rules


def money(amount: int, currency: str = "USD") -> str:
    sym = SYMBOLS.get(currency)
    return f"{sym}{amount:,}" if sym else f"{amount:,} {currency}"


def describe_price(rule: str, currency: str = "USD") -> str:
    """Turn a stored rule into the only wording the concierge is allowed to use."""
    if rule == "on_request":
        return "price on request"
    if rule == "sold":
        return "sold"
    kind, _, value = rule.partition(":")
    if kind in ("usd", "from_usd"):
        currency = "USD"
    if kind in ("price", "usd") and value.isdigit():
        return money(int(value), currency)
    if kind in ("from", "from_usd") and value.isdigit():
        return f"from {money(int(value), currency)}"
    return "price on request"  # unknown rule: never guess


def price_value(a: dict) -> int:
    return int(a["price_rule"].split(":", 1)[1])


def run_tool(name: str, args: dict, client: str = "anon", tenant: Tenant | None = None):
    """Run one tool for one tenant. Every read and write below goes through `tenant` only."""
    tenant = _t(tenant)
    works = tenant.artworks()
    if name == "find_artworks":
        q = str(args.get("query") or args.get("series") or "").strip().lower().rstrip("s")
        if not q:
            return []
        found = [a for a in works if q in a["series"].lower() or q in a["title"].lower()]
        # prices are never exposed here: only get_price_rule returns approved wording.
        # Stories only for a few matches: a whole series with every description costs thousands of tokens
        # per turn (provider limits are per minute); ask again with a title to get one work's story.
        return [public(a, short=len(found) > STORY_LIMIT) for a in found]
    if name == "list_artworks":
        series = str(args.get("series") or "").strip().lower()
        in_series = [a for a in works if not series or series in a["series"].lower()]
        if series and not in_series:
            return {"error": f"no series '{args.get('series')}'", "series": series_names(tenant),
                    "hint": "for small works use miniatures_only=true"}
        if args.get("miniatures_only"):
            in_series = [a for a in in_series if a.get("miniature")]
        items = [a for a in in_series if not args.get("available_only") or a["available"]]
        if args.get("sort") in ("price_asc", "price_desc"):
            priced = [a for a in items if a["price_rule"].startswith(PRICED)]
            rest = [a for a in items if a not in priced]
            priced.sort(key=price_value, reverse=args["sort"] == "price_desc")
            items = priced + rest
        return {"total_in_selection": len(in_series),
                "available": sum(a["available"] for a in in_series),
                "sold": sum(not a["available"] for a in in_series),
                "currency": f"{tenant.currency}, shipping included",
                "artworks": [{**public(a, short=True), "price": describe_price(a["price_rule"], tenant.currency)} for a in items]}
    if name == "get_price_rule":
        art = tenant.artwork(args.get("artwork_id"))
        if art is None:
            return {"error": "unknown artwork"}
        out = {"artwork_id": art["id"], "title": art["title"], "price": describe_price(art["price_rule"], tenant.currency),
               "currency": tenant.currency, "note": art.get("price_note") or tenant.catalog.get("price_policy", "")}
        if art.get("price_framed_usd") and art["available"]:
            out["price_framed"] = money(art["price_framed_usd"], "USD")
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
        if kind == "barter" and not tenant.barter:
            return {"ok": False, "error": "this artist does not consider barter offers"}
        art = tenant.artwork(args.get("artwork_id")) if args.get("artwork_id") else None
        if kind in ("purchase", "viewing") and art is not None and not art["available"]:
            return {"ok": False, "error": f"'{art['title']}' is already sold — offer similar available works "
                                          "or a commission instead"}
        today = time.strftime("%Y-%m-%d", time.gmtime())
        sent = _sent.setdefault(tenant.slug, {"date": "", "count": 0, "per": {}})
        if sent["date"] != today:
            sent.update(date=today, count=0, per={})
        per = sent["per"]
        if sent["count"] >= CONTACT_DAILY_CAP or per.get(client, 0) >= CONTACT_PER_CLIENT:
            return {"ok": False, "error": "request limit reached — please write to the artist via the website form"}
        record = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "kind": kind, "artwork_id": art["id"] if art else "",
                  "name": str(args.get("name") or "")[:100], "email": email[:200],
                  "other_contact": str(args.get("other_contact") or "")[:200], "details": details[:3000]}
        path = requests_file(tenant)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        if tenant.contact_url and not send_to_artist(record, tenant):
            return {"ok": False, "error": "sending failed — please use the contact form on the artist's website"}
        sent["count"] += 1
        per[client] = per.get(client, 0) + 1
        return {"ok": True, "status": "sent to the artist by email; the artist will reply personally to the visitor's email"}
    return {"error": f"unknown tool {name}"}
