# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Public CSAT magic-link page (no login). Validates a PortalAccess token issued when a
ticket closes and records a HelpdeskRating. Enterprise add-on — the core 'Submit a request'
form stays in base helpdesk."""

import html

from fastapi import Request
from fastapi.responses import HTMLResponse
from fullfinity.engine.base import elevate, get_model, t, UserError, AccessError
from fullfinity.engine.controller import Controller, route


def _page(title: str, body: str) -> str:
    """A minimal, clean, theme-neutral shell for the public CSAT page."""
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{ --bg:#f6f8fb; --card:#fff; --border:#e6e9ef; --text:#1f2733; --muted:#69707d; --primary:#3b5bdb; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif; background:var(--bg); color:var(--text); }}
  .wrap {{ max-width:560px; margin:6vh auto; padding:0 16px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:14px; padding:28px 28px 32px; box-shadow:0 6px 24px rgba(20,30,60,.06); }}
  h1 {{ font-size:22px; margin:0 0 4px; }}
  p.sub {{ color:var(--muted); margin:0 0 22px; font-size:14px; }}
  label {{ display:block; font-size:13px; font-weight:600; margin:14px 0 6px; }}
  input, textarea {{ width:100%; padding:10px 12px; border:1px solid var(--border); border-radius:8px; font-size:14px; font-family:inherit; background:#fff; }}
  textarea {{ min-height:120px; resize:vertical; }}
  button {{ margin-top:22px; width:100%; padding:11px 16px; border:0; border-radius:8px; background:var(--primary); color:#fff; font-size:15px; font-weight:600; cursor:pointer; }}
  button:hover {{ filter:brightness(1.05); }}
  .stars {{ display:flex; gap:8px; margin-top:8px; flex-direction:row-reverse; justify-content:flex-end; }}
  .stars input {{ display:none; }}
  .stars label {{ width:auto; margin:0; font-size:34px; color:#d3d7de; cursor:pointer; line-height:1; }}
  .stars input:checked ~ label, .stars label:hover, .stars label:hover ~ label {{ color:#f5b50a; }}
  .ok {{ text-align:center; }}
  .ok .tick {{ font-size:46px; }}
</style></head>
<body><div class="wrap"><div class="card">{body}</div></div></body></html>"""


class HelpdeskCsatController(Controller):
    _name = "helpdesk_csat"

    async def _validated_ticket(self, token: str):
        access = await get_model("PortalAccess").validate_token(token)
        if not access or access.model != "HelpdeskTicket":
            raise AccessError("This rating link is invalid or has expired.")
        ticket = await get_model("HelpdeskTicket").filter(id=access.record_id).first()
        if not ticket:
            raise AccessError("This rating link is invalid or has expired.")
        return access, ticket

    @route("/support/rate/{token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def rate_page(self, request: Request, token: str):
        with elevate():
            _, ticket = await self._validated_ticket(token)
        # Every word through t(): this is the page a customer lands on from the closing email,
        # and it was English whatever their language.
        subject = html.escape(ticket.name or t("your ticket"))
        intro = t("Rate your support experience for {subject}.", subject=f"<b>{subject}</b>")
        body = f"""
          <h1>{html.escape(t("How did we do?"))}</h1>
          <p class="sub">{intro}</p>
          <form method="post" action="/support/rate/{html.escape(token)}">
            <div class="stars">
              <input type="radio" id="s5" name="score" value="5" required><label for="s5">★</label>
              <input type="radio" id="s4" name="score" value="4"><label for="s4">★</label>
              <input type="radio" id="s3" name="score" value="3"><label for="s3">★</label>
              <input type="radio" id="s2" name="score" value="2"><label for="s2">★</label>
              <input type="radio" id="s1" name="score" value="1"><label for="s1">★</label>
            </div>
            <label>{html.escape(t("Anything you'd like to add? (optional)"))}</label>
            <textarea name="comment"></textarea>
            <button type="submit">{html.escape(t("Submit rating"))}</button>
          </form>
        """
        return HTMLResponse(_page(t("Rate your support"), body))

    @route("/support/rate/{token}", methods=["POST"], auth="public", response_class=HTMLResponse)
    async def rate_submit(self, request: Request, token: str):
        form = await request.form()
        try:
            score = int(form.get("score") or 0)
        except (TypeError, ValueError):
            score = 0
        if score < 1 or score > 5:
            raise UserError("Please choose a rating between 1 and 5 stars.")
        comment = (form.get("comment") or "").strip() or None

        with elevate():
            access, ticket = await self._validated_ticket(token)
            await ticket.fetch_related("contact")
            await ticket.submit_rating(score=score, comment=comment, contact=ticket.contact)
            # One-time link: spent once it's used.
            await access.update(is_active=False)

        body = f"""
          <div class="ok">
            <div class="tick">🙏</div>
            <h1>{html.escape(t("Thank you!"))}</h1>
            <p class="sub">{html.escape(t("Your feedback has been recorded. We appreciate you taking the time."))}</p>
          </div>
        """
        return HTMLResponse(_page(t("Thank you"), body))
