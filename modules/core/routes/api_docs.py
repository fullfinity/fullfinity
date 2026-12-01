# SPDX-License-Identifier: Apache-2.0
"""Shareable, per-DB API reference — the replacement for FastAPI's disabled `/docs`/`/redoc`.

`/api-docs` renders a lightweight navigator (every model grouped by module, searchable) beside a
ReDoc pane. Selecting a model loads a **per-model** OpenAPI spec (`/api-docs/openapi.json?model=…`)
so the browser only ever renders one model's handful of operations — the full workspace can hold
thousands of models, which no single Swagger/ReDoc page can render at once. The unscoped
`/api-docs/openapi.json` (no `model`) is still available for tooling/export.

Access is private by default: an internal user always passes; anyone else needs the secret share
token an admin publishes from Configuration → Setup → API Documentation (`ApiDocsShare`)."""

import html
import secrets

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from fullfinity.engine.base import elevate, env_ctx, get_model
from fullfinity.engine.controller import Controller, route

_REDOC_JS = "/core/static/dist/redoc/redoc.standalone.js"


async def _is_internal() -> bool:
    """True when the current request is an authenticated internal (staff) user."""
    from fullfinity.engine.middleware import _get_user_group_identifiers, GROUP_INTERNAL

    env = env_ctx.get()
    user = env.user
    if not user or not user.id:
        return False
    return GROUP_INTERNAL in _get_user_group_identifiers(user.id)


async def _valid_share_token(token: str) -> bool:
    if not token:
        return False
    # A share-link visitor is a guest with no ACL rights on ApiDocsShare; the token IS the
    # authorization, so read the flag/secret elevated.
    with elevate():
        share = await get_model("ApiDocsShare").filter().order_by("id ASC").first()
    if not share or not share.enabled or not share.token:
        return False
    return secrets.compare_digest(str(share.token), str(token))


async def _authorized(request) -> bool:
    if await _is_internal():
        return True
    token = request.query_params.get("token") or request.cookies.get("api_docs_token") or ""
    return await _valid_share_token(token)


def _navigator_html(token: str) -> str:
    tok_js = html.escape(token, quote=True)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>API Reference</title>
  <link rel="icon" href="/favicon.png">
  <style>
    :root {{ --bg:#fff; --fg:#1f2937; --muted:#6b7280; --line:#e5e7eb; --accent:#111827; --hover:#f3f4f6; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; color:var(--fg); }}
    #layout {{ display:flex; height:100vh; }}
    #nav {{ width:300px; min-width:240px; border-right:1px solid var(--line); display:flex; flex-direction:column; background:var(--bg); }}
    #navhead {{ padding:14px 16px 10px; border-bottom:1px solid var(--line); }}
    #navhead h1 {{ font-size:15px; margin:0 0 3px; }}
    #navhead p {{ font-size:12px; color:var(--muted); margin:0; }}
    #search {{ width:100%; margin-top:10px; padding:8px 10px; font-size:13px; border:1px solid var(--line); border-radius:6px; }}
    #list {{ overflow-y:auto; flex:1; padding:6px 0; }}
    .mod {{ font-size:11px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); padding:10px 16px 4px; position:sticky; top:0; background:var(--bg); }}
    .item {{ padding:6px 16px; font-size:13px; cursor:pointer; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
    .item:hover {{ background:var(--hover); }}
    .item.active {{ background:var(--accent); color:#fff; }}
    #main {{ flex:1; overflow:hidden; position:relative; }}
    #welcome {{ padding:48px; max-width:640px; color:var(--muted); }}
    #welcome h2 {{ color:var(--fg); font-size:18px; }}
    #welcome code {{ background:var(--hover); padding:1px 5px; border-radius:4px; }}
    #redoc {{ height:100%; overflow:auto; }}
    @media (max-width:820px) {{ #nav {{ width:190px; min-width:150px; }} }}
  </style>
</head>
<body>
  <div id="layout">
    <aside id="nav">
      <div id="navhead">
        <h1>API Reference</h1>
        <p id="subtitle">Loading…</p>
        <input id="search" type="search" placeholder="Search models…" autocomplete="off">
      </div>
      <div id="list"></div>
    </aside>
    <main id="main">
      <div id="welcome">
        <h2>Select a model</h2>
        <p>Pick a model on the left to see its endpoints — create, read, update, delete, its actions,
        and any reports — with request/response schemas and examples.</p>
        <p>Programmatic clients can import the full spec from
        <code>/api-docs/openapi.json</code>, or one model at a time via
        <code>/api-docs/openapi.json?model=&lt;Name&gt;</code>.</p>
      </div>
      <div id="redoc"></div>
    </main>
  </div>
  <script src="{_REDOC_JS}"></script>
  <script>
    const TOKEN = "{tok_js}";
    const q = (u) => u + (TOKEN ? (u.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(TOKEN) : "");
    let allModels = [];

    function loadModel(name, el) {{
      document.querySelectorAll(".item.active").forEach(e => e.classList.remove("active"));
      if (el) el.classList.add("active");
      document.getElementById("welcome").style.display = "none";
      Redoc.init(
        q("/api-docs/openapi.json?model=" + encodeURIComponent(name)),
        {{ hideDownloadButton: false, expandResponses: "200,201", jsonSampleExpandLevel: 3,
           hideHostname: true, nativeScrollbars: true, requiredPropsFirst: true,
           theme: {{ colors: {{ primary: {{ main: "#111827" }} }},
                    typography: {{ fontFamily: "system-ui,-apple-system,Segoe UI,Roboto,sans-serif" }} }} }},
        document.getElementById("redoc")
      );
    }}

    function render(filter) {{
      const list = document.getElementById("list");
      const f = (filter || "").toLowerCase();
      list.innerHTML = "";
      allModels.forEach(group => {{
        const models = group.models.filter(m =>
          !f || m.label.toLowerCase().includes(f) || m.name.toLowerCase().includes(f) || group.module.toLowerCase().includes(f));
        if (!models.length) return;
        const h = document.createElement("div"); h.className = "mod"; h.textContent = group.module; list.appendChild(h);
        models.forEach(m => {{
          const d = document.createElement("div"); d.className = "item"; d.textContent = m.label; d.title = m.name;
          d.onclick = () => loadModel(m.name, d); list.appendChild(d);
        }});
      }});
    }}

    fetch(q("/api-docs/index.json"), {{ credentials: "same-origin" }})
      .then(r => r.json())
      .then(idx => {{
        allModels = idx.modules;
        document.getElementById("subtitle").textContent = idx.db + " · " + idx.model_count + " models";
        render("");
      }});
    document.getElementById("search").addEventListener("input", e => render(e.target.value));
  </script>
</body>
</html>"""


def _denied_html() -> str:
    return """<!doctype html><html><head><meta charset="utf-8"><title>API Reference</title>
<style>body{font-family:system-ui,sans-serif;max-width:32rem;margin:12vh auto;padding:0 1.5rem;color:#1f2937}
h1{font-size:1.25rem} p{color:#6b7280;line-height:1.5}</style></head>
<body><h1>API reference is private</h1>
<p>This workspace's API documentation isn't shared, or your link has been revoked. Ask an
administrator to enable it under <strong>Configuration → Setup → API Documentation</strong> and
send you the current share link.</p></body></html>"""


class ApiDocsController(Controller):
    _name = "api_docs"

    @route("/api-docs", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def docs_page(self, request: Request):
        if not await _authorized(request):
            return HTMLResponse(_denied_html(), status_code=403)
        token = request.query_params.get("token", "")
        # Token-gated private developer docs — keep them out of search indexes even
        # for anyone who follows a shared link.
        resp = HTMLResponse(_navigator_html(token), headers={"X-Robots-Tag": "noindex, nofollow"})
        if token:
            # Lets the browser reload /api-docs later without the token in the URL.
            resp.set_cookie("api_docs_token", token, httponly=True, samesite="lax", max_age=86400)
        return resp

    @route("/api-docs/index.json", methods=["GET"], auth="public")
    async def index_json(self, request: Request):
        if not await _authorized(request):
            return JSONResponse({"detail": "API reference is private."}, status_code=403)
        from ._api_openapi import build_api_index

        with elevate():
            return JSONResponse(build_api_index(env_ctx.get()))

    @route("/api-docs/openapi.json", methods=["GET"], auth="public")
    async def openapi_spec(self, request: Request):
        if not await _authorized(request):
            return JSONResponse({"detail": "API reference is private."}, status_code=403)
        from ._api_openapi import build_openapi_spec

        env = env_ctx.get()
        only_model = request.query_params.get("model") or None
        # The spec is structural metadata (models, fields, report actions). A validated share-link
        # visitor is a guest, so introspect elevated to avoid per-model read-ACL denials — no user
        # records are read, only the shape of the API.
        with elevate():
            spec = await build_openapi_spec(env, only_model=only_model)
        return JSONResponse(spec)
