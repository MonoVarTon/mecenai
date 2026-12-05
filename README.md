# Mecenai

[![MonoVarTon/mecenai MCP server](https://glama.ai/mcp/servers/MonoVarTon/mecenai/badges/score.svg)](https://glama.ai/mcp/servers/MonoVarTon/mecenai)

**An AI sales concierge for artists and galleries.**
Mecenai answers collectors 24/7 in their own language, knows every artwork in the catalogue, books viewings and hands the conversation to a human at the right moment.

> *Mecenai* — from *mecenate*, a patron of the arts, + AI. It connects artists with the collectors who will support them.

**▶ Live:** shared MCP catalogue `https://api.mecenai.app/mcp` (search every artist on Mecenai at once), one artist's own endpoint `https://api.mecenai.app/mcp/<artist>` (e.g. `/mcp/budzko`), sandbox chat [api.mecenai.app/try/mira-test](https://api.mecenai.app/try/mira-test).

> **December 2026:** the production engine moved from Render to Cloudflare Workers (always on, quotas and usage in D1, MCP rate limits, a request form when the AI is off). This repository stays the open reference implementation in Python; the Workers engine follows the same rules and tools.

**▶ In production: [budzko.art](https://budzko.art)** — the concierge of painter Katsiaryna Budzko, on every page of her site (button *Ask about a painting*).

**Product milestone:** v0.4 (November 2026) — concierge on a real LLM (Groq), model evaluation, an MCP server for other AI agents, and a public demo. **Runtime versions:** web application `0.8.4` (`app.main:app`); MCP server `0.8.0` (`mcp_server.py`, also used in `server.json`). Product milestone numbers in the roadmap are separate from runtime software versions. This README describes where the product is going; each capability is marked with its current state.

## Why

An artist's or gallery's website is often a beautiful catalogue that cannot answer a question. Collectors write at night, in other languages, and wait days for a reply. Mecenai turns the website into a conversation that leads to a viewing and a sale — in the artist's own voice, under the artist's own rules.

## What it will do

| Capability | How | State |
|---|---|---|
| Knows every artwork: story, technique, size, series, intent | retrieval over the catalogue (RAG, vector search) | planned |
| Speaks in the artist's voice, in the visitor's language (English, Arabic, Russian, …) | LLM with artist-approved instructions | **v0.2** — gpt-oss-120b via Groq |
| Quotes prices **only** by rules the artist approved — never negotiates or invents | tool calls with hard rules + tests | **v0.1** — scripted model |
| Understands who is asking (collector, curator, press) and guides to a viewing | agent with state | planned |
| Hands off to a human in Telegram / WhatsApp | webhooks, n8n | planned |
| Exposes the catalogue to other AI agents | MCP server | **v0.3** — tools, resource, prompt |
| Optional certificate of authenticity on TON | TON, IPFS | planned |
| Insights for the artist: what collectors ask about | analytics | planned |
| Measured quality: no invented prices or facts | automated evaluations | **started** — [model comparison](docs/evals/2026-11-20-model-comparison.md) |
| One engine, many clients — each with its own catalogue and voice | tenants: one profile + catalogue per artist, isolated | **v0.9** |

## Run it (v0.1)

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

```bash
curl localhost:8000/health
curl -X POST localhost:8000/chat -H "content-type: application/json" \
     -d '{"message": "What do you have from the Quiet Harbors series?"}'
```

v0.1 runs offline on a scripted model that speaks the Messages API format, so it needs no API key. The catalogue belongs to a fictional artist.

```
app/
  main.py        FastAPI: GET /health, POST /chat
  concierge.py   agent loop: model asks for a tool -> code runs it -> model continues
  tools.py       find_artworks, get_price_rule (artist-approved wording only)
  models.py      scripted model for tests + any OpenAI-compatible LLM (Groq)
  tenants.py     tenants: profiles, catalogues, live refresh, isolation
tenants/<slug>/  profile.json + catalog.json of each artist served by this deployment
examples/        a fictional second tenant to copy
mcp_server.py    MCP server: one per tenant (build_mcp)
scripts/         model comparison
docs/evals/      evaluation results
tests/           API, price rules, hand-off, model adapter, MCP server
```

### MCP server

Any MCP client (Claude Desktop, IDEs, other agents) can use the catalogue:

| Kind | Name | What |
|---|---|---|
| tool | `find_artworks` | search by series or title, facts only |
| tool | `list_artworks` | browse or filter the catalogue, artist-approved price wording |
| tool | `get_artwork` | one artwork by id, full details, no price |
| tool | `get_price_rule` | the price of one artwork — artist-approved wording |
| tool | `request_viewing` | ask the artist for a viewing (validated, the artist replies personally) |
| resource | `catalog://artist` | the whole catalogue without prices |
| prompt | `recommend_artwork` | pick works for a collector's wishes |

Remote (any client that supports Streamable HTTP): `https://api.mecenai.app/mcp` is the shared catalogue of every artist who opted in (tools `list_artists`, `search_artworks`, `get_artwork`, `get_price_rule`, `request_viewing`); each artist also has their own endpoint, e.g. `/mcp/budzko`.

Local, Claude Desktop (`claude_desktop_config.json`):

```json
{"mcpServers": {"mecenai": {"command": "python", "args": ["/path/to/mecenai/mcp_server.py"], "env": {"MECENAI_TENANT": "budzko"}}}}
```

Real model: copy `.env.example` to `.env`, set `MECENAI_MODEL=groq` and `GROQ_API_KEY`.

Tests: `pytest -q` — they also run on every push (GitHub Actions).

## Many artists: tenants

One running service serves any number of artists and galleries. Each one is a **tenant** — a folder:

```
tenants/<slug>/profile.json   name, pronoun, role, website, site_origins, contact_url, currency, barter,
                              greeting, featured_series, catalog_url (optional live catalogue)
tenants/<slug>/catalog.json   artworks: id, title, series, available, price_rule, url, …
```

Add an artist: copy [`examples/tenants/atelier-demo`](examples/tenants/atelier-demo) to `tenants/<slug>/`, edit both files, deploy. Then put one line on every page of their site:

```html
<script src="https://api.mecenai.app/widget.js" data-tenant="<slug>" defer></script>
```

| Guarantee | How it is enforced (and tested in `tests/test_tenants.py`) |
|---|---|
| A tenant sees only its own works, prices and series | every tool, the MCP server and `/catalog` are built from one tenant object |
| A site cannot speak for another artist | `frame-ancestors` and the browser `Origin` must match the tenant's `site_origins` |
| Requests go to the right artist | per-tenant contact endpoint, request log and limits; foreign artwork ids are dropped |
| History cannot be replayed across artists | signed assistant turns are bound to the tenant |
| Prices stay exact in any currency | `price_rule` (`price:2800`, `from:500`, `sold`, `on_request`) + the tenant's currency; the output guard knows $, €, £ |
| A sale shows up without a redeploy | optional `catalog_url`, refreshed every 10 minutes; a broken feed keeps the last good catalogue |

Client data does not have to live in this public repository. Set `MECENAI_TENANTS_REPO=owner/repo` and `MECENAI_TENANTS_TOKEN` (a fine-grained token with read-only *Contents* on that one repository): the service reads `tenants/<slug>/profile.json` and `catalog.json` from it at start and every 10 minutes. A new client gets their chat and `/mcp/<slug>/` endpoint without a redeploy; a broken client folder is skipped, never taking the others down. `MECENAI_TENANTS_DIR` points to a local folder instead; `MECENAI_DEFAULT_TENANT` picks who answers on the old single-artist URLs.

`.github/workflows/deploy-guard.yml` checks after every push to main and every hour that production runs the version on main; if not, it asks Render to deploy (with the `RENDER_DEPLOY_HOOK` secret) and keeps a GitHub issue open until production catches up.

## Roadmap

| Version | What |
|---|---|
| v0.1 | service skeleton, tool calls, price rules, tests — **done** |
| v0.2 | real LLM backend behind the same interface; model comparison — **done** |
| v0.3 | MCP server: the catalogue for other AI agents — **done** |
| v0.4 | public demo and MCP over HTTP (Render), abuse limits — **done** |
| v0.9 | many artists in one service: tenants, per-tenant MCP and widget, isolation tests — **done** |
| v0.5 | retrieval over artwork stories (RAG) |
| v0.6 | collector profiles and hand-off to Telegram |

## Principles

1. **No invented facts or prices.** If the answer is not in the catalogue or the rules, Mecenai says it will check with the artist and hands off.
2. **Honest about being an AI** when asked.
3. **Collectors' data is minimal and private** — privacy policy (including GDPR) from day one.
4. **Every number in this README comes from a measurement.**

## In production: budzko.art

Mecenai runs on **[budzko.art](https://budzko.art)**, the website and shop of figurative painter Katsiaryna Budzko (29 works, two series).

| What | How it is wired |
|---|---|
| Embed | one line on every page: `<script src="/mecenai-widget.js" defer></script>` — a copy of [`app/static/widget.js`](app/static/widget.js); budzko is the default tenant, so it needs no `data-tenant` |
| Isolation | the chat lives in an iframe from `api.mecenai.app`; the site's CSP allows it with a single `frame-src`, nothing else is loosened |
| Context | on a painting page (`/gallery/<id>/`) the widget passes the artwork id, so the concierge knows what the visitor is looking at |
| Catalogue | [`tenants/budzko/catalog.json`](tenants/budzko/catalog.json) mirrors the site's public catalogue: titles, sizes, availability, price rules |
| Hand-off | “contact the artist” requests go to the artist's inbox; the visitor can also buy directly through the site's checkout |
| Protection | `frame-ancestors` lets only budzko.art embed the chat; per-visitor limits on messages and e-mails |

The site itself lives in a separate private repository (`MonoVarTon/budzko-art`).

## Open and closed

The engine, the MCP server, tests and evaluation results are open. Conversations are never published. The bundled catalogue is the public catalogue of budzko.art, used with the artist's consent; other clients' catalogues stay private.

## Built by

[Alexey](https://github.com/MonoVarTon) — architecture, backend, automation, TON — at **[369 Aether](https://369aether.net/)**, a studio building websites for artists and galleries worldwide.
