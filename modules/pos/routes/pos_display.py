# SPDX-License-Identifier: Apache-2.0
"""Customer-facing display routes (PUBLIC, token-scoped, no login).

The display is any browser pointed at `/pos/display?token=<t>&db=<db>` — a second-monitor
window on the till PC, the terminal's built-in customer screen, or a separate paired tablet.
It connects to `/pos/display/ws` with the register's `display_token` and receives the live
sale over the shared `ws:fanout` relay (register → `PosRegister.push_display` → here). Because
it's network-relayed, *how* the screen is attached is irrelevant; the same URL serves them all.

Cookieless + cross-origin: auth is the `token` (query param, the register's `display_token`)
under the tenant `db`. Validation runs under `elevate()` since the screen is anonymous. The
page itself is a self-contained vanilla island (no login, no app bundle) so it runs on the
cheapest customer panel.
"""

import json

from fastapi import Request, WebSocket, WebSocketDisconnect, Query
from fastapi.responses import Response

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.router import router
from fullfinity.engine.module_registry import framework_script_tags


def _ck(token):
    """Namespaced socket key so a display token never collides with access/session tokens
    in the shared `clients` registry."""
    return f"posdisp:{token}"


@router.websocket("/pos/display/ws")
async def pos_display_ws(websocket: WebSocket, token: str = Query(...), db: str = Query(...)):
    """A paired customer display's live channel. Validates the register's `display_token`
    under the tenant DB, then registers the socket under `posdisp:<token>` so
    `publish_to_token('posdisp:<token>', …)` (from PosRegister.push_display) reaches it
    cross-worker. On connect we replay the last cached sale state so a screen opened mid-sale
    catches up. The display only receives; it sends `heartbeat` frames to hold the socket open."""
    from fullfinity.engine.db import DatabaseManager
    from fullfinity.engine.websocket import attach_socket, detach_socket
    from fullfinity.engine.valkey import get_async_valkey

    dbm = DatabaseManager()

    valid = False
    try:
        async with dbm.transaction(db, None):
            with elevate():
                register = await get_model("PosRegister").filter(display_token=token).first()
                valid = bool(register and register.active)
    except Exception:
        valid = False
    if not valid:
        await websocket.close(code=1008)  # Policy Violation
        return

    await websocket.accept()
    key = _ck(token)
    attach_socket(key, websocket)
    try:
        # Replay the last-known sale state (if any) so a freshly-opened screen isn't blank
        # mid-sale. Cached by push_display; absent → the page shows its idle Welcome.
        try:
            aws = get_async_valkey("websockets_valkey")
            cached = await aws.get(f"posdisp:state:{token}")
            if cached:
                await websocket.send_text(cached if isinstance(cached, str) else cached.decode())
        except Exception:
            pass
        while True:
            # We ignore inbound content (heartbeats only) — the display is receive-only.
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        detach_socket(key, websocket)


class PosDisplayController(Controller):
    _name = "pos_display"

    @route("/pos/display", methods=["GET"], auth="public")
    async def display_page(self, request: Request):
        """The self-contained customer-display page. Token + db come from the query string
        (baked in by the paired URL); the page connects to /pos/display/ws and renders whatever
        the register broadcasts. No login, no app bundle — runs on any second screen."""
        return Response(content=_DISPLAY_HTML.replace("__FRAMEWORK_SCRIPTS__", framework_script_tags()),
                        media_type="text/html")


# A single self-contained page: monochrome (near-black) to match the app theme, full-screen,
# vanilla JS. Reads token+db from its own URL, connects to the relay WS, renders idle / cart /
# done. Reconnects on drop and shows a subtle offline dot so a wall-mounted screen self-heals.
_DISPLAY_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Customer Display</title>
<style>
  :root{
    --bg:#0a0a0a; --surface:#171717; --line:#2d2d2d;
    --text:#f8f9fa; --dim:#868e96; --accent:#f8f9fa;
  }
  *{box-sizing:border-box;margin:0;padding:0;}
  html,body{height:100%;}
  body{
    background:var(--bg); color:var(--text);
    font-family:Geist,Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
    -webkit-font-smoothing:antialiased; overflow:hidden;
  }
  #app{position:fixed;inset:0;display:flex;flex-direction:column;}
  .head{display:flex;flex-direction:column;align-items:center;gap:8px;padding:28px 24px 20px;}
  .head img{height:64px;width:auto;object-fit:contain;}
  .head .co{font-weight:700;font-size:clamp(20px,3.2vw,30px);letter-spacing:-.01em;}
  .rule{height:1px;background:var(--line);margin:0 24px;}
  .body{flex:1;min-height:0;display:flex;flex-direction:column;}
  /* idle / done centered states */
  .center{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:20px;padding:24px;text-align:center;}
  .badge{width:120px;height:120px;border-radius:999px;display:flex;align-items:center;justify-content:center;background:var(--surface);border:1px solid var(--line);}
  .badge svg{width:60px;height:60px;stroke:var(--text);}
  .center .big{font-size:clamp(28px,5vw,52px);font-weight:800;letter-spacing:-.02em;}
  .center .sub{font-size:clamp(18px,2.6vw,26px);color:var(--dim);}
  /* cart */
  .lines{flex:1;min-height:0;overflow-y:auto;padding:12px 32px;}
  .line{display:flex;align-items:baseline;gap:16px;padding:14px 0;border-bottom:1px solid var(--line);}
  .line .qty{font-weight:700;color:var(--dim);font-variant-numeric:tabular-nums;min-width:2.5ch;}
  .line .nm{flex:1;font-size:clamp(18px,2.4vw,26px);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
  .line .amt{font-size:clamp(18px,2.4vw,26px);font-weight:600;font-variant-numeric:tabular-nums;}
  .foot{background:var(--surface);border-top:1px solid var(--line);padding:20px 32px calc(20px + env(safe-area-inset-bottom));}
  .foot .taxes{color:var(--dim);font-size:clamp(13px,1.6vw,16px);margin-bottom:10px;}
  .foot .total{display:flex;align-items:baseline;justify-content:space-between;}
  .foot .total .l{font-size:clamp(24px,3.4vw,34px);font-weight:800;}
  .foot .total .v{font-size:clamp(30px,4.6vw,52px);font-weight:900;letter-spacing:-.02em;font-variant-numeric:tabular-nums;}
  .lines::-webkit-scrollbar{width:8px;}
  .lines::-webkit-scrollbar-thumb{background:#333;border-radius:8px;}
  /* connection dot */
  #dot{position:fixed;top:14px;right:16px;width:9px;height:9px;border-radius:50%;background:#f59f00;opacity:.9;transition:opacity .3s;}
  #dot.ok{opacity:0;}
</style>
__FRAMEWORK_SCRIPTS__
</head>
<body>
<div id="dot"></div>
<div id="app"></div>
<script>
(function(){
  var qs = new URLSearchParams(location.search);
  var token = qs.get('token'), db = qs.get('db');
  var app = document.getElementById('app'), dot = document.getElementById('dot');
  var state = { type: 'idle' };
  var ws = null, hb = null;

  function esc(s){ var d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }
  // The shared island formatter (window.fullfinity.formatMoney, the twin of the server's
  // `|money`): the register sends the currency's half (symbol, side, rounding) and the
  // operator's punctuation, so the customer reads the figure the cashier reads.
  function money(n){
    var c = state.currency || {};
    if (window.fullfinity && window.fullfinity.formatMoney) {
      return window.fullfinity.formatMoney(n, c, { locale: state.locale || null });
    }
    var dp = c.dp != null ? c.dp : 2;
    return (c.symbol || '') + (Number(n) || 0).toFixed(dp);
  }
  var CHECK = '<svg viewBox="0 0 24 24" fill="none" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>';
  var CART  = '<svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="21" r="1"/><circle cx="20" cy="21" r="1"/><path d="M1 1h4l2.68 13.39a2 2 0 0 0 2 1.61h9.72a2 2 0 0 0 2-1.61L23 6H6"/></svg>';

  function header(){
    var c = state.company || {};
    if(!c.name && !c.logo) return '';
    return '<div class="head">'
      + (c.logo ? '<img src="' + esc(c.logo) + '" alt="">' : '')
      + (c.name ? '<div class="co">' + esc(c.name) + '</div>' : '')
      + '</div><div class="rule"></div>';
  }

  function render(){
    var body = '';
    if(state.type === 'done'){
      body = '<div class="center"><div class="badge">' + CHECK + '</div>'
        + '<div class="big">' + (state.refund ? 'Refund complete' : 'Thank you!') + '</div>'
        + (state.change ? '<div class="sub">Change ' + money(state.change) + '</div>' : '')
        + '</div>';
    } else if(state.type === 'cart' && (state.lines || []).length){
      var rows = state.lines.map(function(l){
        return '<div class="line"><span class="qty">' + esc(l.qty) + '×</span>'
          + '<span class="nm">' + esc(l.name) + '</span>'
          + '<span class="amt">' + money(l.total) + '</span></div>';
      }).join('');
      var tb = (state.tax_breakdown && state.tax_breakdown.length)
        ? state.tax_breakdown
        : (state.tax ? [{ name: 'Tax', amount: state.tax }] : []);
      var taxes = 'Subtotal ' + money(state.subtotal)
        + tb.map(function(t){ return ' · ' + esc(t.name) + ' ' + money(t.amount); }).join('');
      body = '<div class="lines">' + rows + '</div>'
        + '<div class="foot"><div class="taxes">' + taxes + '</div>'
        + '<div class="total"><span class="l">Total</span><span class="v">' + money(state.total) + '</span></div></div>';
    } else {
      body = '<div class="center"><div class="badge">' + CART + '</div><div class="big">Welcome</div></div>';
    }
    app.innerHTML = header() + '<div class="body">' + body + '</div>';
  }

  function connect(){
    if(!token || !db) return;
    try{ if(ws){ ws.onclose = null; ws.close(); } }catch(e){}
    var url = location.origin.replace(/^http/, 'ws') + '/pos/display/ws?token=' + encodeURIComponent(token) + '&db=' + encodeURIComponent(db);
    ws = new WebSocket(url);
    ws.onopen = function(){ dot.classList.add('ok'); };
    ws.onmessage = function(e){
      var d; try{ d = JSON.parse(e.data); }catch(x){ return; }
      if(d && d.type){ state = d; render(); }
    };
    ws.onclose = function(){ dot.classList.remove('ok'); ws = null; setTimeout(connect, 3000); };
    ws.onerror = function(){ try{ ws.close(); }catch(e){} };
    if(hb) clearInterval(hb);
    hb = setInterval(function(){ if(ws && ws.readyState === 1) ws.send('{"type":"heartbeat"}'); }, 25000);
  }

  render();
  connect();
})();
</script>
</body>
</html>
"""
