"""Tenants: one Mecenai engine, many artists and galleries.

A tenant is a folder `<MECENAI_TENANTS_DIR>/<slug>/` with
  profile.json  who the artist is, which sites may embed the concierge, where requests go, house rules
  catalog.json  the artworks (or a live `catalog_url` the studio keeps up to date)

Everything a visitor or an AI agent can reach is resolved through a Tenant object, so one tenant's
catalogue, prices, requests and limits are never visible to another.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
PRICE_RULE_RE = re.compile(r"sold|on_request|(price|from|usd|from_usd):\d+")
ROOT = Path(__file__).resolve().parent.parent
TENANTS_DIR = Path(os.getenv("MECENAI_TENANTS_DIR", str(ROOT / "tenants")))
CATALOG_TTL = int(os.getenv("MECENAI_CATALOG_TTL", "600"))
# The studio's private client repository (owner/repo). Read with a read-only token; refreshed every CATALOG_TTL.
TENANTS_REPO = os.getenv("MECENAI_TENANTS_REPO", "")
TENANTS_REF = os.getenv("MECENAI_TENANTS_REF", "main")
GITHUB_API = os.getenv("MECENAI_GITHUB_API", "https://api.github.com")


class TenantError(ValueError):
    pass


def validate_catalog(cat: dict) -> dict:
    """One rule for status: a work is sold exactly when its price rule is 'sold'. Anything else is refused."""
    works = cat.get("artworks")
    if not isinstance(works, list) or not works:
        raise ValueError("catalogue has no artworks")
    seen = set()
    for a in works:
        for key in ("id", "title", "series", "available", "price_rule", "url"):
            if key not in a:
                raise ValueError(f"artwork {a.get('id', '?')}: missing '{key}'")
        if a["id"] in seen:
            raise ValueError(f"artwork {a['id']}: duplicate id")
        seen.add(a["id"])
        if not PRICE_RULE_RE.fullmatch(str(a["price_rule"])):
            raise ValueError(f"artwork {a['id']}: unknown price_rule '{a['price_rule']}'")
        if a["available"] == (a["price_rule"] == "sold"):
            raise ValueError(f"artwork {a['id']}: 'available' and price_rule '{a['price_rule']}' disagree")
    return cat


@dataclass
class Tenant:
    slug: str
    profile: dict
    catalog: dict
    catalog_url: str = ""
    _checked: float = field(default=0.0, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # --- profile -------------------------------------------------------------------------------------------
    @property
    def artist(self) -> dict:
        return self.profile["artist"]

    @property
    def name(self) -> str:
        return self.artist["name"]

    @property
    def pronoun(self) -> str:
        return self.artist.get("pronoun", "they")

    @property
    def website(self) -> str:
        return self.profile.get("website", "")

    @property
    def site_origins(self) -> list[str]:
        return list(self.profile.get("site_origins", []))

    @property
    def contact_url(self) -> str:
        return self.profile.get("contact_url", "")

    @property
    def currency(self) -> str:
        return self.profile.get("currency", "USD")

    @property
    def private(self) -> bool:
        """A private tenant (a client in testing, works not public yet) answers only with its preview code."""
        return bool(self.profile.get("private", False))

    def can_open(self, code: str | None) -> bool:
        if not self.private:
            return True
        want = str(self.profile.get("preview_code", ""))
        import hmac
        return bool(want) and bool(code) and hmac.compare_digest(want, str(code))

    @property
    def barter(self) -> bool:
        return bool(self.profile.get("barter", False))

    def public_profile(self) -> dict:
        """What the widget may know: no contact endpoint, no limits."""
        a = self.artist
        return {"slug": self.slug, "artist": {k: a[k] for k in ("name", "name_ru", "name_ar", "pronoun", "role")
                                              if k in a},
                "website": self.website, "currency": self.currency, "barter": self.barter,
                "greeting": self.profile.get("greeting", {}),
                "featured_series": self.profile.get("featured_series", ""),
                "series": sorted({w["series"] for w in self.catalog["artworks"]})}

    # --- catalogue -----------------------------------------------------------------------------------------
    def refresh(self, force: bool = False) -> bool:
        """Reload the live catalogue if configured and stale. Any error keeps the last good catalogue."""
        if not self.catalog_url or (not force and time.time() - self._checked < CATALOG_TTL):
            return False
        with self._lock:
            self._checked = time.time()
            try:
                import httpx

                r = httpx.get(self.catalog_url, timeout=10)
                r.raise_for_status()
                fresh = validate_catalog(r.json())
            except Exception:  # noqa: BLE001 - a broken feed must never break the concierge
                return False
            self.catalog = fresh
            return True

    def artworks(self) -> list[dict]:
        self.refresh()
        return self.catalog["artworks"]

    def artwork(self, artwork_id: str) -> dict | None:
        artwork_id = str(artwork_id or "").strip().lower()
        return next((a for a in self.artworks() if a["id"] == artwork_id), None)


def load_tenant(folder: Path) -> Tenant:
    profile = json.loads((folder / "profile.json").read_text(encoding="utf-8"))
    catalog_file = folder / "catalog.json"
    catalog = json.loads(catalog_file.read_text(encoding="utf-8")) if catalog_file.exists() else None
    return make_tenant(folder.name, profile, catalog)


def make_tenant(slug: str, profile: dict, catalog: dict | None) -> Tenant:
    if not SLUG_RE.fullmatch(slug):
        raise TenantError(f"bad tenant folder name '{slug}'")
    if profile.get("slug", slug) != slug:
        raise TenantError(f"{slug}: profile slug '{profile.get('slug')}' does not match its folder")
    if profile.get("private") and len(str(profile.get("preview_code", ""))) < 16:
        raise TenantError(f"{slug}: a private tenant needs a preview_code of at least 16 characters")
    if not profile.get("artist", {}).get("name"):
        raise TenantError(f"{slug}: artist.name is required")
    key_env = profile.get("model_key_env", "")
    if key_env and not re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", key_env):
        raise TenantError(f"{slug}: model_key_env must be the NAME of an environment variable, not a key")
    for origin in profile.get("site_origins", []):
        if not re.fullmatch(r"https://[a-z0-9.-]+(:\d+)?", origin):
            raise TenantError(f"{slug}: site origin '{origin}' must look like https://example.com")
    if catalog is not None:
        catalog = validate_catalog(catalog)
    elif profile.get("catalog_url"):
        catalog = {"artworks": []}
    else:
        raise TenantError(f"{slug}: needs catalog.json or catalog_url")
    tenant = Tenant(slug=slug, profile=profile, catalog=catalog, catalog_url=profile.get("catalog_url", ""))
    if not catalog["artworks"]:
        tenant.refresh(force=True)
        if not tenant.catalog["artworks"]:
            raise TenantError(f"{slug}: live catalogue is unreachable and there is no catalog.json")
    return tenant


def _apply_legacy_env(t: Tenant) -> None:
    """Single-artist deployments configured before tenants existed keep working (default tenant only)."""
    if os.getenv("MECENAI_CONTACT_URL"):
        t.profile["contact_url"] = os.environ["MECENAI_CONTACT_URL"]
    if os.getenv("MECENAI_EMBED_ANCESTORS"):
        t.profile["site_origins"] = os.environ["MECENAI_EMBED_ANCESTORS"].split()
    if os.getenv("MECENAI_CATALOG_URL"):
        t.catalog_url = os.environ["MECENAI_CATALOG_URL"]


def fetch_repo_tenants(repo: str, token: str, ref: str = "main", errors: list | None = None) -> dict[str, Tenant]:
    """Tenants from the studio's private GitHub repository: tenants/<slug>/profile.json + catalog.json.
    A broken client folder is skipped (and reported in `errors`), never taking the others down."""
    import httpx

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    raw = {**headers, "Accept": "application/vnd.github.raw+json"}
    base = f"{GITHUB_API}/repos/{repo}/contents/tenants"
    with httpx.Client(timeout=15) as http:
        listing = http.get(base, params={"ref": ref}, headers=headers)
        listing.raise_for_status()
        out: dict[str, Tenant] = {}
        for item in listing.json():
            slug = item.get("name", "")
            if item.get("type") != "dir" or slug.startswith((".", "_")):
                continue
            try:
                p = http.get(f"{base}/{slug}/profile.json", params={"ref": ref}, headers=raw)
                p.raise_for_status()
                c = http.get(f"{base}/{slug}/catalog.json", params={"ref": ref}, headers=raw)
                catalog = c.json() if c.status_code == 200 else None
                out[slug] = make_tenant(slug, p.json(), catalog)
            except Exception as e:  # noqa: BLE001 - one bad client must not break the rest
                if errors is not None:
                    errors.append(f"{slug}: {e}")
    return out


class Registry:
    def __init__(self, folder: Path = TENANTS_DIR, default: str | None = None,
                 repo: str = TENANTS_REPO, ref: str = TENANTS_REF):
        self.folder = folder
        self.repo = repo
        self.ref = ref
        self.errors: list[str] = []
        self.tenants: dict[str, Tenant] = {}
        self._synced = time.time()
        if folder.is_dir():
            for sub in sorted(p for p in folder.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))):
                t = load_tenant(sub)
                self.tenants[t.slug] = t
        self.sync(force=True)
        if not self.tenants:
            raise TenantError(f"no tenants in {folder} or {repo or 'no repository'}")
        self.default_slug = default or os.getenv("MECENAI_DEFAULT_TENANT") or next(iter(self.tenants))
        if self.default_slug not in self.tenants:
            raise TenantError(f"default tenant '{self.default_slug}' is not configured")
        _apply_legacy_env(self.tenants[self.default_slug])

    def sync(self, force: bool = False) -> bool:
        """Pull client profiles from the private repository (if configured). Repository tenants replace local
        ones with the same slug; on any error the current set stays. Returns True when something changed."""
        token = os.getenv("MECENAI_TENANTS_TOKEN", "")
        if not self.repo or not token or (not force and time.time() - self._synced < CATALOG_TTL):
            return False
        self._synced = time.time()
        errors: list[str] = []
        try:
            fresh = fetch_repo_tenants(self.repo, token, self.ref, errors)
        except Exception as e:  # noqa: BLE001
            self.errors = [f"repository: {e}"]
            return False
        self.errors = errors
        changed = False
        for slug, t in fresh.items():
            old = self.tenants.get(slug)
            if old is None or old.profile != t.profile or old.catalog != t.catalog:
                self.tenants[slug] = t
                changed = True
        if changed and getattr(self, "default_slug", None) in fresh:
            _apply_legacy_env(self.tenants[self.default_slug])
        return changed

    def get(self, slug: str | None) -> Tenant:
        """The tenant for a slug; no slug = the default tenant. Unknown slugs raise KeyError, never fall back."""
        if not slug:
            return self.tenants[self.default_slug]
        if slug not in self.tenants:
            raise KeyError(slug)
        return self.tenants[slug]

    @property
    def default(self) -> Tenant:
        return self.tenants[self.default_slug]

    def __iter__(self):
        return iter(self.tenants.values())


_registry: Registry | None = None


def registry() -> Registry:
    global _registry
    if _registry is None:
        _registry = Registry()
    else:
        _registry.sync()  # cheap: only every CATALOG_TTL seconds, and only with a repository configured
    return _registry


def set_registry(reg: Registry) -> None:
    """For tests and tools: swap the tenant set (the app reads it on every request)."""
    global _registry
    _registry = reg
