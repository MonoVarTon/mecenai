import os
import time
from collections import defaultdict, deque
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

import mcp_server

from . import concierge
from .models import build_model
from .tenants import Tenant, registry

model = build_model()
_tenant_models: dict[str, object] = {}


def model_for(tenant: Tenant):
    """A tenant may bring its own model key (profile "model_key_env": the NAME of an env var, never the key):
    provider limits apply per account, so each studio client on its own key never slows the others down."""
    env = tenant.profile.get("model_key_env")
    if not env or not os.getenv(env):
        return model
    if tenant.slug not in _tenant_models:
        _tenant_models[tenant.slug] = build_model(api_key=os.environ[env])
    return _tenant_models[tenant.slug]

# Public MCP endpoint (streamable HTTP) for any AI assistant or agent.
_public_host = os.getenv("RENDER_EXTERNAL_HOSTNAME") or os.getenv("MECENAI_PUBLIC_HOST", "")
_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=bool(_public_host),
    allowed_hosts=[h for h in [_public_host, "localhost:*", "127.0.0.1:*"] if h],
    allowed_origins=[o for o in [f"https://{_public_host}" if _public_host else "", "http://localhost:*"] if o],
)



def _mcp_app(tenant: Tenant):
    return mcp_server.build_mcp(tenant).streamable_http_app(streamable_http_path="/", stateless_http=True,
                                                            transport_security=_security)


# One MCP endpoint per tenant: /mcp/<slug>/. The bare /mcp/ stays with the default tenant, so directory listings
# (Glama, MCP Registry) made before tenants existed keep working.
mcp_apps = {t.slug: _mcp_app(t) for t in registry()}
mcp_default = _mcp_app(registry().default)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async with AsyncExitStack() as stack:
        for sub in [*mcp_apps.values(), mcp_default]:
            await stack.enter_async_context(sub.router.lifespan_context(sub))
        yield


app = FastAPI(title="Mecenai", version="0.9.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
for _slug, _sub in mcp_apps.items():
    app.mount(f"/mcp/{_slug}", _sub)
app.mount("/mcp", mcp_default)

# Simple abuse protection for the public demo: per-visitor and global daily caps.
PER_MINUTE = int(os.getenv("MECENAI_PER_MINUTE", "6"))
PER_DAY_TOTAL = int(os.getenv("MECENAI_PER_DAY", "250"))   # per tenant: one busy site cannot use up the others
_visits: dict[str, deque] = defaultdict(deque)
_days: dict[str, dict] = defaultdict(lambda: {"date": "", "count": 0})


def _check_limits(ip: str, tenant: Tenant | None = None) -> None:
    now = time.time()
    q = _visits[ip]
    while q and now - q[0] > 60:
        q.popleft()
    day = _days[tenant.slug if tenant else ""]
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    if day["date"] != today:
        day.update(date=today, count=0)
    limit = int(tenant.profile.get("chats_per_day", PER_DAY_TOTAL)) if tenant else PER_DAY_TOTAL
    if len(q) >= PER_MINUTE or day["count"] >= limit:
        raise HTTPException(429, "The concierge is busy — please try again in a minute.")
    q.append(now)
    day["count"] += 1


BUSY = {
    "en": "I can't reach the concierge's model right now — please try again in a minute.",
    "ru": "Сейчас не могу связаться с моделью консьержа — попробуйте, пожалуйста, через минуту.",
    "ar": "لا أستطيع الوصول إلى نموذج المساعد الآن — يرجى المحاولة بعد دقيقة.",
}


def client_ip(request: Request) -> str:
    """Render sits behind Cloudflare: CF-Connecting-IP / True-Client-IP are set by the edge and cannot be
    forged by the visitor. X-Forwarded-For is a fallback for local runs only (tests, uvicorn)."""
    for h in ("cf-connecting-ip", "true-client-ip"):
        v = request.headers.get(h)
        if v:
            return v.strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "?"


class Turn(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=3000)
    sig: str | None = Field(default=None, max_length=128)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=500)
    history: list[Turn] = Field(default_factory=list, max_length=20)
    lang: str | None = Field(default=None, pattern="^(en|ru|ar)$")
    artwork_id: str | None = Field(default=None, max_length=60, pattern="^[a-z0-9-]+$")
    tenant: str | None = Field(default=None, max_length=40, pattern="^[a-z0-9][a-z0-9-]*$")


class ChatResponse(BaseModel):
    reply: str
    tool_calls: list[str]
    sig: str = ""


@app.get("/", include_in_schema=False)
def home() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "index.html")


def get_tenant(slug: str | None) -> Tenant:
    try:
        return registry().get(slug)
    except KeyError:
        raise HTTPException(404, "unknown tenant") from None


def check_origin(request: Request, tenant: Tenant) -> None:
    """A browser call must come from this service's own pages or from one of the tenant's sites.
    Calls without an Origin header (servers, curl, tests) are allowed: rate limits still apply."""
    origin = request.headers.get("origin")
    if not origin:
        return
    if urlsplit(origin).netloc == request.headers.get("host", "") or origin in tenant.site_origins:
        return
    raise HTTPException(403, "this site is not allowed to use this concierge")


@app.get("/embed", include_in_schema=False)
def embed(t: str | None = Query(default=None, max_length=40)) -> FileResponse:
    """Compact chat for the website widget; only the tenant's own sites may frame it."""
    tenant = get_tenant(t)
    ancestors = " ".join(tenant.site_origins)
    return FileResponse(Path(__file__).parent / "static" / "embed.html",
                        headers={"Content-Security-Policy": f"frame-ancestors 'self' {ancestors}".strip(),
                                 "Cache-Control": "no-cache"})


@app.get("/widget.js", include_in_schema=False)
def widget() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "widget.js", media_type="application/javascript")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": app.version, "tenants": len(registry().tenants)}


@app.get("/profile")
def profile(t: str | None = Query(default=None, max_length=40)) -> dict:
    """Public facts the widget needs to greet visitors (name, languages, series); no endpoints or limits."""
    return get_tenant(t).public_profile()


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, request: Request) -> ChatResponse:
    tenant = get_tenant(req.tenant)
    check_origin(request, tenant)
    ip = client_ip(request)
    _check_limits(ip, tenant)
    try:
        return ChatResponse(**concierge.answer(model_for(tenant), req.message, [t.model_dump() for t in req.history], req.lang,
                                               f"{tenant.slug}:{ip}", req.artwork_id, tenant))
    except HTTPException:
        raise
    except Exception:  # model provider down or rate-limited: never leak details
        lang = req.lang or concierge.detect_lang(req.message) or "en"
        return ChatResponse(reply=BUSY.get(lang, BUSY["en"]), tool_calls=[], sig="")


@app.get("/catalog")
def catalog(t: str | None = Query(default=None, max_length=40)) -> dict:
    """Public catalogue of one tenant without prices (prices only through the concierge's rules)."""
    from .tools import public

    tenant = get_tenant(t)
    return {"artist": tenant.name, "about": tenant.catalog.get("about", ""), "website": tenant.website,
            "artworks": [public(a) for a in tenant.artworks()]}
