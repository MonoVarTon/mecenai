# mecenai.app — the public site

Static site (no scripts, no cookies) served by the Cloudflare Worker `mecenai-site` (assets only).
- `public/` — what is deployed. `public/_headers` — security headers and CSP.
- `src/pages/*.html` — legal and small pages; `python3 src/build.py` wraps them into `public/<name>/index.html`.
- Access form posts to `https://api.mecenai.app/access` (engine), which stores the request and emails the admin.
- Deploy: upload `public/` as static assets of the Worker, custom domain `mecenai.app`.
