import os
import time

import anyio
from collections import defaultdict, deque
from contextlib import asynccontextmanager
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


class MCPDispatch:
    """/mcp/<slug>/ -> that tenant's MCP server; bare /mcp/ -> the default tenant (keeps old directory listings).
    Servers start lazily inside the app's lifespan, so a client added to the studio repository gets its endpoint
    without a redeploy; a changed profile restarts only that tenant's server."""

    def __init__(self):
        self.apps: dict[str, tuple[object, object]] = {}   # key -> (tenant object, ASGI app)
        self.scopes: dict[str, anyio.CancelScope] = {}
        self.tg = None
        self.lock = anyio.Lock()

    async def _start(self, key: str, tenant: Tenant):
        app = _mcp_app(tenant)

        scope = anyio.CancelScope()

        async def run(*, task_status=anyio.TASK_STATUS_IGNORED):
            with scope:
                async with app.router.lifespan_context(app):
                    task_status.started()
                    await anyio.sleep_forever()

        old = self.scopes.get(key)
        await self.tg.start(run)
        self.apps[key], self.scopes[key] = (tenant, app), scope
        if old is not None:  # the tenant's profile or catalogue changed: retire its previous server
            old.cancel()
        return app

    async def app_for(self, key: str, tenant: Tenant):
        held = self.apps.get(key)
        if held and held[0] is tenant:
            return held[1]
        async with self.lock:
            held = self.apps.get(key)
            if held and held[0] is tenant:
                return held[1]
            return await self._start(key, tenant)

    async def __call__(self, scope, receive, send):
        path = scope["path"]
        rest = path[len("/mcp"):].lstrip("/")
        slug = rest.split("/", 1)[0] if rest else ""
        reg = registry()
        from urllib.parse import parse_qs

        code = (parse_qs(scope.get("query_string", b"").decode()).get("code") or [None])[0]
        if slug and slug in reg.tenants and reg.tenants[slug].can_open(code):
            key, tenant, prefix = slug, reg.tenants[slug], f"/mcp/{slug}"
        elif not slug:
            key, tenant, prefix = "", reg.default, "/mcp"
        else:
            await send({"type": "http.response.start", "status": 404,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"detail":"unknown tenant"}'})
            return
        app = await self.app_for(key, tenant)
        await app({**scope, "root_path": scope.get("root_path", "") + prefix}, receive, send)


mcp_dispatch = MCPDispatch()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async with anyio.create_task_group() as tg:
        mcp_dispatch.tg = tg
        yield
        tg.cancel_scope.cancel()
    mcp_dispatch.apps.clear()


app = FastAPI(title="Mecenai", version="0.9.2", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class _MCPFront:
    """Outermost ASGI layer: /mcp traffic goes straight to the tenant dispatcher, everything else to FastAPI."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (scope["path"] == "/mcp" or scope["path"].startswith("/mcp/")):
            if mcp_dispatch.tg is None:  # lifespan not running (e.g. a bare test client): start nothing, refuse
                await send({"type": "http.response.start", "status": 503, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
            await mcp_dispatch(scope, receive, send)
            return
        await self.inner(scope, receive, send)

    def __getattr__(self, name):  # app.version, app.routes, … stay reachable
        return getattr(self.inner, name)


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


def get_tenant(slug: str | None, code: str | None = None) -> Tenant:
    """The tenant for a request. A private tenant without its preview code looks exactly like an unknown one."""
    try:
        tenant = registry().get(slug)
    except KeyError:
        raise HTTPException(404, "unknown tenant") from None
    if not tenant.can_open(code):
        raise HTTPException(404, "unknown tenant")
    return tenant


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
def embed(t: str | None = Query(default=None, max_length=40),
          code: str | None = Query(default=None, max_length=100)) -> FileResponse:
    """Compact chat for the website widget; only the tenant's own sites may frame it."""
    tenant = get_tenant(t, code)
    ancestors = " ".join(tenant.site_origins)
    return FileResponse(Path(__file__).parent / "static" / "embed.html",
                        headers={"Content-Security-Policy": f"frame-ancestors 'self' {ancestors}".strip(),
                                 "Cache-Control": "no-cache"})


@app.get("/widget.js", include_in_schema=False)
def widget() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "widget.js", media_type="application/javascript")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": app.version, "tenants": sum(not t.private for t in registry())}


@app.get("/profile")
def profile(t: str | None = Query(default=None, max_length=40),
            code: str | None = Query(default=None, max_length=100)) -> dict:
    """Public facts the widget needs to greet visitors (name, languages, series); no endpoints or limits."""
    return get_tenant(t, code).public_profile()


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, request: Request) -> ChatResponse:
    tenant = get_tenant(req.tenant, request.query_params.get("code"))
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
def catalog(t: str | None = Query(default=None, max_length=40),
            code: str | None = Query(default=None, max_length=100)) -> dict:
    """Public catalogue of one tenant without prices (prices only through the concierge's rules)."""
    from .tools import public

    tenant = get_tenant(t, code)
    return {"artist": tenant.name, "about": tenant.catalog.get("about", ""), "website": tenant.website,
            "artworks": [public(a) for a in tenant.artworks()]}


# uvicorn app.main:app — MCP front door around the FastAPI app
app = _MCPFront(app)
