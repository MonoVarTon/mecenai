"""Mecenai MCP server: an artist's catalogue for any AI assistant or agent.

One MCP server per tenant (build_mcp), mounted at /mcp/<tenant>/ by the web app; tools reuse app/tools.py, so the
concierge and MCP clients follow the same price rules and see only their own tenant.
Run (stdio, e.g. for Claude Desktop):  MECENAI_TENANT=<slug> python mcp_server.py
"""
import json
import os
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from app.tenants import Tenant, registry
from app.tools import public, run_tool

ArtworkId = Annotated[str, Field(
    description="Artwork id: the lowercase slug from find_artworks / list_artworks results, usually the same as the "
                "last part of the artwork page URL (.../gallery/venus/ -> 'venus').",
    examples=["venus", "a-moment-in-silence"],
)]

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

VERSION = "0.9.0"


def build_mcp(tenant: Tenant) -> MCPServer:
    """The MCP server of one tenant: every tool, resource and prompt sees only this tenant's catalogue."""
    role = tenant.artist.get("role", "artist")
    site = tenant.website.removeprefix("https://").removeprefix("http://").rstrip("/")

    mcp = MCPServer(
        name="mecenai",
        version=VERSION,
        instructions=(
            f"Catalogue of the {role} {tenant.name}" + (f" ({site})" if site else "") + ". Prices are available only "
            "through get_price_rule and must be quoted with the exact wording it returns. Never negotiate."
        ),
    )

    @mcp.tool(title="Find artworks", annotations=READ_ONLY)
    def find_artworks(
        query: Annotated[str, Field(description="Part of a series name or of an artwork title, "
                                                "case-insensitive.", examples=["planet", "Venus"])],
    ) -> list[dict]:
        """Search the catalogue by series name or artwork title (partial, case-insensitive match).

        Use it when the user names a painting or a series. To browse or filter the whole catalogue use list_artworks;
        for one artwork whose id you already know use get_artwork.
        Returns a list (possibly empty) of artworks, each with: id, title, series, technique, size_cm, year,
        available (bool), url (artwork page); image and description only when at most 3 works match (use get_artwork
        for one work's full details). Never contains prices.
        Example: query="venus" -> [{"id": "venus", "title": "Venus", "series": "I am a Planet", "size_cm": "60×80", ...}]
        """
        return run_tool("find_artworks", {"query": query}, "mcp", tenant)

    @mcp.tool(title="List artworks with prices", annotations=READ_ONLY)
    def list_artworks(
        series: Annotated[str, Field(description="Optional series filter (partial match), e.g. 'I am a Planet'. "
                                                 "Empty string = all series.")] = "",
        available_only: Annotated[bool, Field(description="True = only works that can still be bought.")] = False,
    ) -> dict:
        """Browse the whole catalogue or one series, optionally only available works.

        Use it for 'what is available', 'cheapest', 'under $X' or 'show the series' questions: one call is enough.
        For a single named work use find_artworks or get_artwork.
        Returns: total_in_selection, available, sold, currency ('USD, shipping included') and artworks — each with
        id, title, series, technique, size_cm, year, available, image, url and price, the artist-approved wording
        ('$1,050', 'from $500', 'sold' or 'price on request') that must be quoted exactly. Descriptions are omitted.
        An unknown series returns {"error": ..., "series": [valid names]}.
        """
        return run_tool("list_artworks", {"series": series, "available_only": available_only}, "mcp", tenant)

    @mcp.tool(title="Get one artwork", annotations=READ_ONLY)
    def get_artwork(artwork_id: ArtworkId) -> dict:
        """Full details of one artwork by its id: the fastest way when you already have the id or the artwork URL.

        Returns: id, title, series, technique, size_cm, year, available (bool), image, url and the full description.
        No price: call get_price_rule for it. Unknown id returns {"error": "unknown artwork"}.
        Example: artwork_id="luna" -> {"id": "luna", "title": "Luna", "series": "I am a Planet", "available": false, ...}
        """
        art = tenant.artwork(artwork_id)
        if art is None:
            return {"error": "unknown artwork", "hint": "use find_artworks or list_artworks to get valid ids"}
        return public(art)

    @mcp.tool(title="Get the approved price", annotations=READ_ONLY)
    def get_price_rule(artwork_id: ArtworkId) -> dict:
        """The artist-approved price of one artwork, in the artist's currency and under the artist's price policy.

        Call it before quoting any price, and quote the returned wording exactly: never round, discount or negotiate.
        Returns: artwork_id, title, price ('$1,050', 'from $500', 'sold' or 'price on request'), currency ('USD'),
        note (shipping and custom-request policy) and, for some available works, price_framed (price with a frame).
        Unknown id returns {"error": "unknown artwork"}.
        Example: artwork_id="venus" -> {"artwork_id": "venus", "title": "Venus", "price": "$1,050", "currency": "USD", ...}
        """
        return run_tool("get_price_rule", {"artwork_id": artwork_id}, "mcp", tenant)

    @mcp.tool(
        title="Send a viewing or purchase request to the artist",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                                    open_world_hint=True),
    )
    def request_viewing(
        artwork_id: ArtworkId,
        name: Annotated[str, Field(description="The collector's name, as they want the artist to address them.")],
        email: Annotated[str, Field(description="The collector's real email address: the artist replies to it "
                                                "personally.", examples=["ann@example.com"])],
        message: Annotated[str, Field(description="Optional message to the artist: viewing, purchase, delivery "
                                                  "country, questions. Empty = a short default viewing request.")] = "",
    ) -> dict:
        """Send the artist a real email with the collector's viewing or purchase request for one available artwork.

        This has a real-world effect: show the user the exact name, email and message and get their explicit
        confirmation before calling. Call it once per request; repeated calls send repeated emails.
        Returns {"ok": true, ...} when sent, or {"ok": false, "error": ...} for an unknown artwork, a sold artwork
        ('this artwork is not available') or an invalid email. The artist then answers by email.
        """
        art = tenant.artwork(artwork_id)
        if art is None:
            return {"ok": False, "error": "unknown artwork"}
        if not art["available"]:
            return {"ok": False, "error": "this artwork is not available"}
        return run_tool("contact_artist", {"kind": "viewing", "artwork_id": artwork_id, "name": name, "email": email,
                                           "details": message or f"I'd like to see {art['title']}."}, "mcp", tenant)

    @mcp.resource("catalog://artist")
    def catalog() -> str:
        """The whole catalogue without prices."""
        works = [public(a) for a in tenant.artworks()]
        return json.dumps({"artist": tenant.name, "about": tenant.catalog.get("about", ""),
                           "website": tenant.website, "artworks": works}, ensure_ascii=False, indent=2)

    @mcp.prompt()
    def recommend_artwork(wishes: str) -> str:
        """Pick artworks for a collector's wishes (room, colours, size, budget)."""
        return (f"A collector wants: {wishes}\n"
                "Use find_artworks and the catalog://artist resource to suggest up to 3 available works. "
                "For each, call get_price_rule and quote its wording exactly. Do not invent anything.")

    return mcp


mcp = build_mcp(registry().get(os.getenv("MECENAI_TENANT") or None))


if __name__ == "__main__":
    mcp.run()
