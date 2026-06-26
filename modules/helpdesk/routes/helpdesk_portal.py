"""Public helpdesk web page — no login required.

"Submit a request" form → creates a HelpdeskTicket (channel="Web"), matching/creating the
reporter's Contact by email so their reply threads onto the same conversation. A
self-contained styled page (the customer is pre-login), posting back as a plain HTML form so
it works without JavaScript. (The CSAT magic-link page lives in the helpdesk_csat add-on.)
"""

import html

from fastapi import Request
from fastapi.responses import HTMLResponse
from fullfinity.engine.base import env_ctx, elevate, get_model, UserError
from fullfinity.engine.controller import Controller, route


def _page(title: str, body: str) -> str:
    """A minimal, clean, theme-neutral shell for the public pages."""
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
  input, textarea, select {{ width:100%; padding:10px 12px; border:1px solid var(--border); border-radius:8px; font-size:14px; font-family:inherit; background:#fff; }}
  textarea {{ min-height:120px; resize:vertical; }}
  button {{ margin-top:22px; width:100%; padding:11px 16px; border:0; border-radius:8px; background:var(--primary); color:#fff; font-size:15px; font-weight:600; cursor:pointer; }}
  button:hover {{ filter:brightness(1.05); }}
  .stars {{ display:flex; gap:8px; margin-top:8px; }}
  .stars input {{ display:none; }}
  .stars label {{ width:auto; margin:0; font-size:34px; color:#d3d7de; cursor:pointer; line-height:1; }}
  .stars input:checked ~ label, .stars label:hover, .stars label:hover ~ label {{ color:#f5b50a; }}
  .stars {{ flex-direction:row-reverse; justify-content:flex-end; }}
  .ok {{ text-align:center; }}
  .ok .tick {{ font-size:46px; }}
</style></head>
<body><div class="wrap"><div class="card">{body}</div></div></body></html>"""


class HelpdeskPortalController(Controller):
    _name = "helpdesk_portal"

    # --------------------------------------------------------- submit a ticket
    @route("/support/new", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def submit_form(self, request: Request):
        body = """
          <h1>Submit a request</h1>
          <p class="sub">Tell us what's going on and we'll get back to you by email.</p>
          <form method="post" action="/support/new">
            <label>Your name</label>
            <input name="name" required>
            <label>Email</label>
            <input name="email" type="email" required>
            <label>Subject</label>
            <input name="subject" required>
            <label>How can we help?</label>
            <textarea name="description" required></textarea>
            <button type="submit">Submit request</button>
          </form>
        """
        return HTMLResponse(_page("Submit a request", body))

    @route("/support/new", methods=["POST"], auth="public", response_class=HTMLResponse)
    async def submit_create(self, request: Request):
        form = await request.form()
        name = (form.get("name") or "").strip()
        email = (form.get("email") or "").strip()
        subject = (form.get("subject") or "").strip()
        description = (form.get("description") or "").strip()
        if not (name and email and subject):
            raise UserError("Name, email and subject are required.")

        # Public visitor — create on the system's behalf.
        with elevate():
            Contact = get_model("Contact")
            contact = await Contact.filter(email=email).first()
            if not contact:
                contact = (await Contact.create(name=name, email=email))[0]

            Team = get_model("HelpdeskTeam")
            team = None
            team_id = await get_model("CompanyConfig").get_value("helpdesk_default_team")
            if team_id:
                team = await Team.filter(id=team_id).first()
            if not team:
                team = await Team.filter().order_by("id ASC").first()
            if not team:
                raise UserError("Support is not configured yet. Please email us instead.")

            await get_model("HelpdeskTicket").create(
                name=subject,
                description=description,
                contact=contact,
                email=email,
                team=team,
                channel="Web",
                company=team.company_id,
            )

        body = """
          <div class="ok">
            <div class="tick">✅</div>
            <h1>Request received</h1>
            <p class="sub">Thanks! We've logged your request and emailed you a confirmation.
            Reply to that email any time to add to the conversation.</p>
          </div>
        """
        return HTMLResponse(_page("Request received", body))
