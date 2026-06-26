"""Public help center + a deflection API.

- /help, /help/search, /help/article/<slug>  — public server-rendered pages.
- /help/article/<id>/helpful                  — public "was this helpful?" vote.
- /api/help/suggest                            — internal article suggestions (deflection
  while a customer/agent types a ticket).

Reads run under elevate() so anonymous visitors can see published articles and vote
without an account (votes only ever increment a counter — nothing sensitive is exposed).
"""

import html

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse
from typing import Dict, Any

from fullfinity.engine.base import elevate, get_model, MissingError
from fullfinity.engine.controller import Controller, route


def _page(title: str, body: str) -> str:
    return f"""<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{ --bg:#f6f8fb; --card:#fff; --border:#e6e9ef; --text:#1f2733; --muted:#69707d; --primary:#3b5bdb; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif; background:var(--bg); color:var(--text); }}
  .wrap {{ max-width:760px; margin:5vh auto; padding:0 18px; }}
  .search {{ display:flex; gap:8px; margin:18px 0 26px; }}
  .search input {{ flex:1; padding:12px 14px; border:1px solid var(--border); border-radius:10px; font-size:15px; }}
  .search button {{ border:0; background:var(--primary); color:#fff; padding:0 18px; border-radius:10px; font-weight:600; cursor:pointer; }}
  h1 {{ font-size:26px; }}
  a {{ color:var(--primary); text-decoration:none; }}
  .cat {{ margin:22px 0 8px; font-size:13px; text-transform:uppercase; letter-spacing:.5px; color:var(--muted); font-weight:700; }}
  .item {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px 16px; margin:8px 0; }}
  .item h3 {{ margin:0 0 4px; font-size:16px; }}
  .item p {{ margin:0; color:var(--muted); font-size:14px; }}
  .article {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:26px 28px; }}
  .article .body {{ line-height:1.6; font-size:15px; }}
  .helpful {{ margin-top:26px; padding-top:18px; border-top:1px solid var(--border); }}
  .helpful button {{ border:1px solid var(--border); background:#fff; border-radius:8px; padding:8px 14px; cursor:pointer; margin-right:8px; }}
  .crumb {{ font-size:13px; color:var(--muted); margin-bottom:10px; }}
</style></head><body><div class="wrap">{body}</div></body></html>"""


def _search_box(value=""):
    return (
        '<form class="search" method="get" action="/help/search">'
        f'<input name="q" placeholder="Search the help center..." value="{html.escape(value)}">'
        '<button type="submit">Search</button></form>'
    )


class KnowledgeController(Controller):
    _name = "helpdesk_knowledge"

    @route("/help", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def home(self, request: Request):
        with elevate():
            categories = await get_model("KbCategory").filter().order_by("sequence ASC").all()
            blocks = [f"<h1>Help Center</h1>{_search_box()}"]
            for cat in categories:
                arts = await get_model("KbArticle").filter(
                    category=cat.id, is_published=True
                ).order_by("sequence ASC").all()
                if not arts:
                    continue
                blocks.append(f'<div class="cat">{html.escape(cat.name)}</div>')
                for a in arts:
                    blocks.append(
                        f'<div class="item"><h3><a href="/help/article/{html.escape(a.slug)}">'
                        f"{html.escape(a.title)}</a></h3><p>{html.escape(a.summary or '')}</p></div>"
                    )
        return HTMLResponse(_page("Help Center", "".join(blocks)))

    @route("/help/search", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def search(self, request: Request, q: str = ""):
        with elevate():
            results = await get_model("KbArticle").search(q, limit=25)
            blocks = [f"<h1>Help Center</h1>{_search_box(q)}"]
            if not results:
                blocks.append('<p style="color:#69707d">No articles matched your search.</p>')
            for a in results:
                blocks.append(
                    f'<div class="item"><h3><a href="/help/article/{html.escape(a.slug)}">'
                    f"{html.escape(a.title)}</a></h3><p>{html.escape(a.summary or '')}</p></div>"
                )
        return HTMLResponse(_page("Search — Help Center", "".join(blocks)))

    @route("/help/article/{slug}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def article(self, request: Request, slug: str):
        with elevate():
            art = await get_model("KbArticle").filter(slug=slug, is_published=True).first()
            if not art:
                raise MissingError("Article not found.")
            await art.register_view()
            body = (
                '<div class="crumb"><a href="/help">← Help Center</a></div>'
                f'<div class="article"><h1>{html.escape(art.title)}</h1>'
                f'<div class="body">{art.content or ""}</div>'
                '<div class="helpful"><span>Was this helpful?</span><br>'
                f'<button onclick="vote({art.id},true,this)">👍 Yes</button>'
                f'<button onclick="vote({art.id},false,this)">👎 No</button></div></div>'
                "<script>function vote(id,helpful,btn){fetch('/help/article/'+id+'/helpful',"
                "{method:'POST',headers:{'Content-Type':'application/json'},credentials:'omit',"
                "body:JSON.stringify({helpful:helpful})}).then(function(){"
                "btn.parentNode.innerHTML='<span>Thanks for your feedback!</span>';});}</script>"
            )
        return HTMLResponse(_page(art.title, body))

    @route("/help/article/{article_id}/helpful", methods=["POST"], auth="public")
    async def helpful(self, request: Request, article_id: int, request_body: Dict[str, Any]):
        with elevate():
            art = await get_model("KbArticle").filter(id=article_id, is_published=True).first()
            if not art:
                raise MissingError("Article not found.")
            await art.register_helpful(bool(request_body.get("helpful")))
        return JSONResponse(content={"ok": True})

    @route("/api/help/suggest", methods=["GET"], auth="internal")
    async def suggest(self, request: Request, q: str = ""):
        """Article suggestions for deflection — show relevant articles while a ticket is
        being written, so a self-serve answer beats opening a ticket."""
        articles = await get_model("KbArticle").search(q, limit=5)
        return [
            {"id": a.id, "title": a.title, "slug": a.slug, "summary": a.summary, "url": f"/help/article/{a.slug}"}
            for a in articles
        ]
