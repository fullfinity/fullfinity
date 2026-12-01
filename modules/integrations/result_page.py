# SPDX-License-Identifier: Apache-2.0
"""The page a connector's sign-in tab ends on.

A provider's hosted sign-in (a bank, HMRC) opens in its own tab and returns to a public
callback route; that route answers with this small self-contained page — success or failure,
and a button to close the tab — while the user carries on in the app. Self-contained because
the returning tab may carry no session and the app shell is not loaded there.
"""

import html

from fastapi.responses import HTMLResponse


def close_tab_page(title: str, message: str, ok: bool) -> HTMLResponse:
    color = "#059669" if ok else "#dc2626"
    icon = "✓" if ok else "✕"
    body = f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  body {{ font-family: -apple-system, Segoe UI, Roboto, sans-serif; background:#f8f9fa;
         display:flex; align-items:center; justify-content:center; height:100vh; margin:0; }}
  .card {{ background:#fff; border:1px solid #e9ecef; border-radius:12px; padding:40px 48px;
          max-width:420px; text-align:center; box-shadow:0 1px 3px rgba(0,0,0,.06); }}
  .icon {{ width:56px; height:56px; border-radius:50%; background:{color}; color:#fff;
          font-size:28px; line-height:56px; margin:0 auto 20px; }}
  h1 {{ font-size:18px; margin:0 0 8px; color:#212529; }}
  p {{ font-size:14px; color:#868e96; margin:0 0 24px; line-height:1.5; }}
  button {{ font-size:14px; padding:9px 20px; border:none; border-radius:8px;
           background:#212529; color:#fff; cursor:pointer; }}
</style></head>
<body><div class="card">
  <div class="icon">{icon}</div>
  <h1>{html.escape(title)}</h1>
  <p>{html.escape(message)}</p>
  <button onclick="window.close()">Close this tab</button>
</div></body></html>"""
    return HTMLResponse(body)
