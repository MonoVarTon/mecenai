"""Wraps the legal pages (src/pages/*.html bodies) in the site's header and footer and writes public/<name>/index.html."""
import pathlib, re
ROOT = pathlib.Path(__file__).resolve().parent.parent
HEAD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} — Mecenai</title><meta name="description" content="{desc}">
<link rel="canonical" href="https://mecenai.app/{slug}/"><link rel="icon" href="/favicon.svg" type="image/svg+xml"><link rel="stylesheet" href="/styles.css"></head>
<body><a class="skip" href="#main">Skip to content</a>
<header class="top"><div class="wrap"><a class="logo" href="/"><i aria-hidden="true"></i>Mecenai</a>
<nav aria-label="Main"><a href="/#how">How it works</a><a href="/#agents">For AI agents</a><a href="/#pricing">Pricing</a><a href="https://cabinet.mecenai.app/login">Sign in</a></nav>
<a class="btn sm" href="/#access">Request access</a></div></header>
<main id="main" class="page"><div class="wrap">
"""
FOOT = """</div></main>
<footer><div class="wrap"><div><a class="logo" href="/"><i aria-hidden="true"></i>Mecenai</a><p style="margin-top:14px">© 2026 Mecenai. An AI concierge for independent art.</p></div>
<nav aria-label="Footer"><a href="https://cabinet.mecenai.app/login">Sign in</a><a href="/#agents">MCP catalogue</a><a href="/privacy/">Privacy</a><a href="/terms/">Terms</a><a href="/dpa/">Data processing</a></nav></div></footer>
</body></html>
"""
for src in sorted((ROOT / "src" / "pages").glob("*.html")):
    body = src.read_text(encoding="utf-8")
    meta = dict(re.findall(r"<!--\s*(\w+):\s*(.*?)\s*-->", body))
    out = ROOT / "public" / src.stem / "index.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(HEAD.format(title=meta["title"], desc=meta["desc"], slug=src.stem) + body + FOOT, encoding="utf-8")
    print("built", out.relative_to(ROOT))
