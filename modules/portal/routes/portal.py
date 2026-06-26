"""
Portal Controller

Provides routes for the customer/vendor self-service portal.

Portal document types are defined via PortalAction records which link to
UiView instances with types PortalList and PortalDetail. This allows
portal views to use the same UiView architecture as the main app, including
inheritance support.

PortalAction fields:
- name: Display name in navigation
- model: Target model (ManyToOne to ModelRegistry)
- icon: Bootstrap icon class
- sequence: Order in navigation
- contact_field: Field used to filter by logged-in contact
- global_filter: Q expression to filter records
- list_view: UiView with type=PortalList
- detail_view: UiView with type=PortalDetail
- groups: Access groups
"""

from datetime import datetime
from typing import Dict, Any

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from jinja2 import Environment

from fullfinity.engine.base import env_ctx, elevate, get_config, get_model, Q
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.exceptions import AccessError, MissingError, UserError
from fullfinity.engine.module_registry import get_installed_modules, get_module_frontend_js
from fullfinity.engine.reports import generate_pdf_bytes
from fullfinity.engine.jinja_filters import (
    create_translate_function,
    load_translations_for_language,
    auto_translate,
)
from fullfinity.modules.portal.utils.view_renderer import (
    render_portal_list_view,
    render_portal_detail_view,
    collect_relation_prefixes,
)


class PortalController(Controller):
    """
    Portal controller - extends 'web' to inherit theme support.

    Uses PortalAction records to define available document types and their views.
    Templates are stored in WebBlocks:
    - portal_styles: CSS styles
    - portal_macros: Jinja macros
    - portal_layout: Page layout with sidebar
    - portal_home: Home page content
    - portal_list: Document list content
    - portal_detail: Document detail content
    """

    _name = "portal"
    __inherit__ = "web"

    # =========================================================================
    # Portal Document Discovery
    # =========================================================================

    async def _get_portal_documents(self) -> dict:
        """
        Get all portal document types from PortalAction records.

        Returns dict of {identifier: config} for active portal actions.
        """
        env = env_ctx.get()
        PortalAction = get_model("PortalAction")

        # Get all active portal actions
        actions = (
            await PortalAction.filter(active=True)
            .prefetch_related("model", "list_view", "detail_view")
            .order_by("sequence ASC")
            .all()
        )

        documents = {}
        for action in actions:
            # Use identifier as slug (remove 'portal_' prefix if present)
            slug = action.identifier
            if slug.startswith("portal_"):
                slug = slug[7:]

            model_name = action.model.name if action.model else None
            if not model_name:
                continue

            documents[slug] = {
                "action": action,
                "identifier": slug,
                "name": action.name,
                "model": model_name,
                "global_filter": action.global_filter,
                "icon": action.icon or "bi-file-text",
                "sequence": action.sequence or 100,
                "contact_field": action.contact_field or "contact",
                "list_view": action.list_view,
                "detail_view": action.detail_view,
                "allowed_actions": action.allowed_actions or [],
            }

        return documents

    async def _get_portal_block(self, identifier: str):
        """Get a specific WebBlock by identifier."""
        env = env_ctx.get()
        WebBlock = get_model("WebBlock")
        return await WebBlock.filter(identifier=identifier).first()

    def _get_block_content(self, block) -> str:
        """Get content from a WebBlock (content is stored in DB during import)."""
        if not block or not block.content:
            return ""
        return block.content

    def _get_filter_q(self, filter_expr: str):
        """Parse and return Q filter from expression."""
        if not filter_expr:
            return None
        return eval(filter_expr)

    # =========================================================================
    # Portal Home
    # =========================================================================

    # =========================================================================
    # Authentication pages (public: login / logout / password recovery)
    # =========================================================================

    def _auth_page(self, title: str, inner_html: str) -> str:
        """Render a minimal, self-contained themed auth page.

        These pages are shown pre-login (no contact/session), so they don't use
        the portal layout (which needs a contact). They post to the /auth/*
        endpoints with a small inline script.
        """
        return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>{title}</title>
  <style>
    :root {{ --bg:#f6f7f9; --card:#fff; --text:#1f2933; --muted:#6b7280;
             --primary:#2563eb; --border:#e5e7eb; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
            background:var(--bg); color:var(--text);
            display:flex; min-height:100vh; align-items:center; justify-content:center; }}
    .auth-card {{ background:var(--card); width:100%; max-width:380px; padding:32px;
                  border:1px solid var(--border); border-radius:12px;
                  box-shadow:0 1px 3px rgba(0,0,0,.06); }}
    h1 {{ font-size:20px; margin:0 0 4px; }}
    p.sub {{ color:var(--muted); margin:0 0 20px; font-size:14px; }}
    label {{ display:block; font-size:13px; margin:12px 0 4px; }}
    input {{ width:100%; padding:10px 12px; border:1px solid var(--border);
             border-radius:8px; font-size:14px; }}
    button {{ width:100%; margin-top:18px; padding:10px 12px; border:0; border-radius:8px;
              background:var(--primary); color:#fff; font-size:14px; cursor:pointer; }}
    button:disabled {{ opacity:.6; cursor:default; }}
    .links {{ margin-top:16px; font-size:13px; text-align:center; }}
    .links a {{ color:var(--primary); text-decoration:none; }}
    .msg {{ margin-top:14px; font-size:13px; padding:10px 12px; border-radius:8px; display:none; }}
    .msg.error {{ background:#fef2f2; color:#b91c1c; display:block; }}
    .msg.ok {{ background:#ecfdf5; color:#047857; display:block; }}
  </style>
</head>
<body>
  <div class="auth-card">{inner_html}</div>
</body>
</html>"""

    @route("/portal/logout", methods=["GET"], auth="public")
    async def portal_logout(self, request: Request):
        """Log the portal user out and return to the login page."""
        response = RedirectResponse(url="/portal/login", status_code=303)
        response.delete_cookie("access_token", path="/")
        response.delete_cookie("refresh_token", path="/")
        return response

    @route("/portal/login", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def portal_login_page(self, request: Request):
        """Server-rendered portal login page."""
        inner = """
  <h1>Sign in</h1>
  <p class="sub">Access your documents and orders.</p>
  <form id="f">
    <label for="email">Email</label>
    <input id="email" type="email" autocomplete="username" required/>
    <label for="password">Password</label>
    <input id="password" type="password" autocomplete="current-password" required/>
    <div id="msg" class="msg"></div>
    <button type="submit">Sign in</button>
  </form>
  <div class="links"><a href="/forgot-password">Forgot your password?</a></div>
  <script>
    const f = document.getElementById('f'), msg = document.getElementById('msg');
    f.addEventListener('submit', async (e) => {
      e.preventDefault();
      msg.className = 'msg'; msg.textContent = '';
      const btn = f.querySelector('button'); btn.disabled = true;
      try {
        const r = await fetch('/auth/authenticate', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({email: email.value, password: password.value}),
        });
        if (r.ok) { window.location.href = '/portal'; return; }
        const d = await r.json().catch(() => ({}));
        msg.className = 'msg error'; msg.textContent = d.detail || 'Invalid credentials.';
      } catch (_) { msg.className = 'msg error'; msg.textContent = 'Something went wrong.'; }
      btn.disabled = false;
    });
  </script>"""
        return HTMLResponse(self._auth_page("Sign in", inner))

    @route("/forgot-password", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def portal_forgot_password_page(self, request: Request):
        """Request a password-reset link."""
        inner = """
  <h1>Reset your password</h1>
  <p class="sub">Enter your email and we'll send you a reset link.</p>
  <form id="f">
    <label for="email">Email</label>
    <input id="email" type="email" autocomplete="username" required/>
    <div id="msg" class="msg"></div>
    <button type="submit">Send reset link</button>
  </form>
  <div class="links"><a href="/portal/login">Back to sign in</a></div>
  <script>
    const f = document.getElementById('f'), msg = document.getElementById('msg');
    f.addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = f.querySelector('button'); btn.disabled = true;
      try {
        await fetch('/auth/request-password-reset', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({email: email.value}),
        });
      } catch (_) {}
      msg.className = 'msg ok';
      msg.textContent = 'If that email is registered, a reset link has been sent.';
    });
  </script>"""
        return HTMLResponse(self._auth_page("Reset your password", inner))

    @route("/reset-password", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def reset_password_page(self, request: Request):
        """Set a new password from an invite/reset email link (?token=...)."""
        token = request.query_params.get("token", "")
        inner = f"""
  <h1>Set your password</h1>
  <p class="sub">Choose a new password for your account.</p>
  <form id="f">
    <input id="token" type="hidden" value="{token}"/>
    <label for="password">New password</label>
    <input id="password" type="password" autocomplete="new-password" minlength="8" required/>
    <label for="confirm">Confirm password</label>
    <input id="confirm" type="password" autocomplete="new-password" minlength="8" required/>
    <div id="msg" class="msg"></div>
    <button type="submit">Set password</button>
  </form>
  <div class="links"><a href="/portal/login">Back to sign in</a></div>
  <script>
    const f = document.getElementById('f'), msg = document.getElementById('msg');
    f.addEventListener('submit', async (e) => {{
      e.preventDefault();
      msg.className = 'msg'; msg.textContent = '';
      if (password.value !== confirm.value) {{
        msg.className = 'msg error'; msg.textContent = 'Passwords do not match.'; return;
      }}
      const btn = f.querySelector('button'); btn.disabled = true;
      try {{
        const r = await fetch('/auth/reset-password', {{
          method: 'POST', headers: {{'Content-Type': 'application/json'}},
          body: JSON.stringify({{token: token.value, password: password.value}}),
        }});
        const d = await r.json().catch(() => ({{}}));
        if (r.ok) {{
          msg.className = 'msg ok';
          msg.textContent = (d.message || 'Password set.') + ' Redirecting to sign in...';
          setTimeout(() => window.location.href = '/portal/login', 1500);
          return;
        }}
        msg.className = 'msg error'; msg.textContent = d.detail || 'Could not set password.';
      }} catch (_) {{ msg.className = 'msg error'; msg.textContent = 'Something went wrong.'; }}
      btn.disabled = false;
    }});
  </script>"""
        return HTMLResponse(self._auth_page("Set your password", inner))

    @route("/portal", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_home(self, request: Request):
        """Portal home page showing document counts."""
        env = env_ctx.get()
        user = env.user
        is_portal_user = await self._is_portal_user(user)

        await user.fetch_related("contact")
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        # Get all portal document types
        portal_documents = await self._get_portal_documents()

        # Get contact IDs for portal user's organization
        contact_ids = None
        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)

        # Build document list with counts
        documents = []
        for slug, doc_config in portal_documents.items():
            ModelCls = get_model(doc_config["model"])
            filter_q = self._get_filter_q(doc_config["global_filter"])
            query = ModelCls.filter(filter_q) if filter_q else ModelCls.filter()

            # Filter by contact for portal users
            if contact_ids:
                contact_field_name = doc_config.get("contact_field", "contact")
                query = query.filter(**{f"{contact_field_name}__in": contact_ids})

            count = await query.count()

            documents.append(
                {
                    "slug": slug,
                    "name": doc_config["name"],
                    "icon": doc_config["icon"],
                    "count": count,
                    "url": f"/portal/{slug}",
                    "sequence": doc_config["sequence"],
                }
            )

        documents.sort(key=lambda x: x["sequence"])

        portal_context = {
            "documents": documents,
            "user": user,
            "contact": user.contact,
            "is_portal_user": is_portal_user,
            "portal_documents": portal_documents,
            "current_template": None,
        }

        return await self._render_portal_page(request, "portal_home", portal_context)

    # =========================================================================
    # Account / Profile
    # =========================================================================

    @route("/portal/account", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_account(self, request: Request):
        """Customer self-service profile page."""
        env = env_ctx.get()
        user = env.user
        await user.fetch_related("contact")
        if not user.contact:
            raise AccessError("No contact linked to your account.")

        portal_context = {
            "user": user,
            "contact": user.contact,
            "portal_documents": await self._get_portal_documents(),
            "is_portal_user": await self._is_portal_user(user),
            "saved": request.query_params.get("saved") == "1",
            "current_template": None,
        }
        return await self._render_portal_page(request, "portal_account", portal_context)

    @route("/portal/account", methods=["POST"], auth="user")
    async def portal_account_save(self, request: Request):
        """Save editable profile fields onto the user's own linked contact."""
        env = env_ctx.get()
        user = env.user
        await user.fetch_related("contact")
        if not user.contact:
            raise AccessError("No contact linked to your account.")

        form = await request.form()
        editable = ["name", "phone", "street", "street2", "city", "zip"]
        vals = {f: form.get(f) for f in editable if form.get(f) is not None}
        # Portal users are write-restricted by record rule; this edits only the
        # caller's own contact, so elevate to perform the write.
        with elevate():
            await user.contact.update(**vals)
        return RedirectResponse(url="/portal/account?saved=1", status_code=303)

    # =========================================================================
    # Document List
    # =========================================================================

    @route("/portal/{document_type}", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_document_list(self, request: Request, document_type: str):
        """List view for a document type."""
        env = env_ctx.get()
        user = env.user

        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        # Get all portal documents and find the requested one
        portal_documents = await self._get_portal_documents()
        if document_type not in portal_documents:
            raise MissingError(f"Document type '{document_type}' not found.")

        doc_config = portal_documents[document_type]
        model_name = doc_config["model"]

        # Parse query parameters
        search = request.query_params.get("search", "").strip()
        sort_by = request.query_params.get("sort", "created_date")
        sort_dir = request.query_params.get("dir", "desc").lower()
        page = int(request.query_params.get("page", 1))
        per_page = 20

        # Fetch records
        ModelCls = get_model(model_name)

        filter_q = self._get_filter_q(doc_config["global_filter"])
        query = ModelCls.filter(filter_q) if filter_q else ModelCls.filter()

        # Filter by contact for portal users
        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
            contact_field_name = doc_config.get("contact_field", "contact")
            query = query.filter(**{f"{contact_field_name}__in": contact_ids})

        # Apply search filter
        if search:
            name_field = doc_config.get("name_field", "name")
            query = query.filter(**{f"{name_field}__icontains": search})

        # Get total count before pagination
        total_count = await query.count()
        total_pages = (total_count + per_page - 1) // per_page

        # Apply sorting
        order_field = f"{sort_by} {'DESC' if sort_dir == 'desc' else 'ASC'}"
        query = query.order_by(order_field)

        # Apply pagination
        offset = (page - 1) * per_page
        query = query.offset(offset).limit(per_page)

        # Prefetch currency for monetary fields
        query = query.prefetch_related("currency")

        records = await query.all()

        # Render the list view if available
        list_view = doc_config.get("list_view")
        view_data = None
        if list_view:
            view_data = await render_portal_list_view(list_view, records, model_name)

        portal_context = {
            "records": records,
            "view_data": view_data,
            "current_template": doc_config,
            "user": user,
            "contact": user.contact,
            "is_portal_user": is_portal_user,
            "portal_documents": portal_documents,
            # Pagination & search context
            "search": search,
            "sort_by": sort_by,
            "sort_dir": sort_dir,
            "page": page,
            "per_page": per_page,
            "total_count": total_count,
            "total_pages": total_pages,
        }

        return await self._render_portal_page(request, "portal_list", portal_context)

    # =========================================================================
    # Document Detail
    # =========================================================================

    @route("/portal/{document_type}/{record_id:int}", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_document_detail(self, request: Request, document_type: str, record_id: int):
        """Detail view for a specific document."""
        env = env_ctx.get()
        user = env.user

        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        # Get document config
        portal_documents = await self._get_portal_documents()
        if document_type not in portal_documents:
            raise MissingError(f"Document type '{document_type}' not found.")

        doc_config = portal_documents[document_type]
        model_name = doc_config["model"]

        # Fetch record with contact filter for portal users
        ModelCls = get_model(model_name)
        query = ModelCls.filter(id=record_id)

        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
            contact_field_name = doc_config.get("contact_field", "contact")
            query = query.filter(**{f"{contact_field_name}__in": contact_ids})

        record, doc_data = await self._load_record_for_view(query, doc_config.get("detail_view"))
        if not record:
            raise AccessError("Document not found or access denied.")

        # Render the detail view if available
        detail_view = doc_config.get("detail_view")
        view_data = None
        lines_data = None
        if detail_view:
            view_data = await render_portal_detail_view(detail_view, record, doc_data, model_name)
            # Find and render lines from the processed arch
            # List-field tables are rendered per-node within render_portal_detail_view
            # (generic: any number of O2M list fields), attached to each node.

        # Fetch messages for this document (visible to portal users)
        messages = await self._get_document_messages(model_name, record_id, is_portal_user, user.contact)

        portal_context = {
            "doc": record,
            "view_data": view_data,
            "lines_data": lines_data,
            "messages": messages,
            "current_template": doc_config,
            "user": user,
            "contact": user.contact,
            "is_portal_user": is_portal_user,
            "portal_documents": portal_documents,
        }

        return await self._render_portal_page(request, "portal_detail", portal_context)

    # =========================================================================
    # Document Actions
    # =========================================================================

    def _assert_portal_action_allowed(self, action_name: str, doc_config: dict) -> None:
        """Guard the generic portal action dispatch.

        Raises AccessError unless ``action_name`` is a public method explicitly
        listed in the document type's ``allowed_actions`` allowlist. Private
        (``_``-prefixed) names are always rejected.
        """
        if not action_name or action_name.startswith("_"):
            raise AccessError(f"Action '{action_name}' is not permitted from the portal.")
        allowed = doc_config.get("allowed_actions") or []
        if action_name not in allowed:
            raise AccessError(f"Action '{action_name}' is not permitted from the portal.")

    @route("/portal/{document_type}/{record_id:int}/action/{action_name}", methods=["POST"], auth="user")
    async def portal_document_action(self, request: Request, document_type: str, record_id: int, action_name: str):
        """Execute a document action (method call on the record)."""
        env = env_ctx.get()
        user = env.user

        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        # Get document config
        portal_documents = await self._get_portal_documents()
        if document_type not in portal_documents:
            raise MissingError(f"Document type '{document_type}' not found.")

        doc_config = portal_documents[document_type]
        model_name = doc_config["model"]

        # Verify record exists and belongs to portal user's organization
        ModelCls = get_model(model_name)
        query = ModelCls.filter(id=record_id)

        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
            contact_field_name = doc_config.get("contact_field", "contact")
            query = query.filter(**{f"{contact_field_name}__in": contact_ids})

        record = await query.first()
        if not record:
            raise AccessError("Document not found.")

        # Safe-by-default dispatch: only methods explicitly allow-listed on the
        # PortalAction may be invoked, and never private (_-prefixed) ones.
        # This prevents the generic /action/<method> endpoint from silently
        # exposing every (possibly elevate()-ing) model method.
        self._assert_portal_action_allowed(action_name, doc_config)
        if not hasattr(record, action_name):
            raise MissingError(f"Action '{action_name}' not available.")

        # dynamic: action_name is the user-provided method name, validated above
        # against the document's allowed_actions allowlist.
        method = getattr(record, action_name)
        result = await method()

        # Action buttons submit via fetch (AJAX), so the response is JSON the
        # client interprets. We detect AJAX to stay backward compatible with a
        # plain (no-JS) form POST, which still falls through to a redirect.
        is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"

        # Handle different return types
        if isinstance(result, dict):
            result_type = result.get("type")

            # URL redirect (e.g., payment page)
            if result_type == "url":
                url = result.get("url")
                if url:
                    if is_ajax:
                        return JSONResponse({"type": "url", "url": url})
                    return RedirectResponse(url=url, status_code=303)

            # Payment selection - return JSON for frontend to handle
            if result_type == "payment_selection":
                return JSONResponse(result)

            # Payment initiated - return JSON for frontend to handle
            if result_type == "payment_initiated":
                return JSONResponse(result)

            # Message-style results (notification / success / error / warning /
            # info — the same family the main app's actionResultHandler renders)
            # come back in the response so the client shows a toast. Synchronous
            # request/response, so no need to round-trip the WebSocket (that
            # channel is for async, server-initiated pushes).
            if result_type in ("notification", "success", "error", "warning", "info"):
                if is_ajax:
                    level = (
                        result_type
                        if result_type in ("success", "error", "warning", "info")
                        else (result.get("level") or "info")
                    )
                    return JSONResponse(
                        {
                            "type": "notification",
                            "level": level,
                            "title": result.get("title"),
                            "message": result.get("message"),
                            # The toast IS the feedback, so don't reload by default
                            # (it would dismiss the toast). A success implies a
                            # completed mutation, so refresh after it's shown.
                            "reload": result.get("reload", result_type == "success"),
                        }
                    )

        # Default: refresh the document to reflect any changes.
        if is_ajax:
            return JSONResponse({"type": "reload"})
        return RedirectResponse(url=f"/portal/{document_type}/{record_id}", status_code=303)

    @route("/portal/{document_type}/{record_id:int}/report/{report_identifier}", methods=["GET"], auth="user")
    async def portal_document_report(
        self, request: Request, document_type: str, record_id: int, report_identifier: str
    ):
        """Download a PDF report for a document."""
        env = env_ctx.get()
        user = env.user

        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        # Get document config
        portal_documents = await self._get_portal_documents()
        if document_type not in portal_documents:
            raise MissingError(f"Document type '{document_type}' not found.")

        doc_config = portal_documents[document_type]
        model_name = doc_config["model"]

        # Verify record exists and belongs to portal user's organization
        ModelCls = get_model(model_name)
        query = ModelCls.filter(id=record_id)

        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
            contact_field_name = doc_config.get("contact_field", "contact")
            query = query.filter(**{f"{contact_field_name}__in": contact_ids})

        record = await query.first()
        if not record:
            raise AccessError("Document not found.")

        return await self._action_download_pdf(report_identifier, model_name, record)

    @route("/portal/{document_type}/{record_id:int}/sign/confirm", methods=["POST"], auth="user")
    async def portal_sign_confirm(
        self, request: Request, document_type: str, record_id: int, request_body: Dict[str, Any]
    ):
        """Confirm and sign the document."""
        env = env_ctx.get()
        user = env.user

        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        # Get document config
        portal_documents = await self._get_portal_documents()
        if document_type not in portal_documents:
            raise MissingError(f"Document type '{document_type}' not found.")

        doc_config = portal_documents[document_type]
        model_name = doc_config["model"]

        ModelCls = get_model(model_name)
        query = ModelCls.filter(id=record_id)

        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
            contact_field_name = doc_config.get("contact_field", "contact")
            query = query.filter(**{f"{contact_field_name}__in": contact_ids})

        record = await query.first()
        if not record:
            raise AccessError("Document not found.")

        if record.state not in ("Draft", "Quote"):
            raise UserError("This document cannot be signed in its current state.")

        # Get signature data
        signed_by = request_body.get("signed_by", user.contact.name if user.contact else "")
        signature_data = request_body.get("signature")  # Base64 signature image
        confirm_method = request_body.get("method", "action_confirm")  # Method to call after signing

        # The confirm method is client-supplied and runs under elevate() below,
        # so it must be on the document's allow-list (and never private).
        self._assert_portal_action_allowed(confirm_method, doc_config)

        # Update record with signature info
        update_data = {
            "signed_by": signed_by,
            "signed_on": datetime.now(),
        }
        if signature_data:
            update_data["signature"] = signature_data

        # The portal RecordRule grants the contact read-only access (write_perm
        # is false), but the record was already contact-scoped by the query
        # above, so elevate the signing write + confirm action. Without this the
        # signature write fails the portal ACL.
        result = None
        with elevate():
            await record.update(**update_data)

            # Call the confirm method (e.g., action_confirm, action_accept_and_pay).
            # The method name comes from view config, so it's a genuine dynamic
            # dispatch — kept as getattr with this note per the no-getattr rule.
            if confirm_method and hasattr(record, confirm_method):
                method = getattr(record, confirm_method)
                result = await method()

        # Handle method return value (may include payment redirect)
        if result:
            # If method returns a redirect URL, pass it to frontend
            if isinstance(result, dict):
                if result.get("type") == "url" and result.get("url"):
                    return JSONResponse(content={"success": True, "redirect_url": result["url"]})
                # Payment selection - frontend will show provider modal
                if result.get("type") == "payment_selection":
                    return JSONResponse(content={"success": True, "payment_selection": result})

        return JSONResponse(content={"success": True, "redirect": f"/portal/{document_type}/{record_id}"})

    async def _action_download_pdf(self, report_identifier: str, model_name: str, record):
        """Generate and return PDF for the document."""
        import io

        env = env_ctx.get()
        ReportAction = get_model("ReportAction")

        report_action = await ReportAction.filter(identifier=report_identifier).first()
        if not report_action:
            raise MissingError(f"Report '{report_identifier}' not found.")

        pdf_bytes, filename = await generate_pdf_bytes(
            report_id=report_action.id,
            model=model_name,
            instance_ids=[record.id],
        )

        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # =========================================================================
    # Portal Messaging
    # =========================================================================

    @route("/portal/message", methods=["POST"], auth="user")
    async def portal_send_message(self, request: Request, request_body: Dict[str, Any]):
        """Send a message from the portal."""
        env = env_ctx.get()
        user = env.user

        await user.fetch_related("contact")
        is_portal_user = await self._is_portal_user(user)
        if is_portal_user and not user.contact:
            raise AccessError("No contact linked to your account.")

        model = request_body.get("model")
        document_id = request_body.get("document")
        message_content = request_body.get("message", "").strip()

        if not model or not document_id:
            raise UserError("Missing model or document ID.")

        if not message_content:
            raise UserError("Message cannot be empty.")

        # Verify the user has access to this document
        portal_documents = await self._get_portal_documents()
        doc_config = None
        for config in portal_documents.values():
            if config["model"] == model:
                doc_config = config
                break

        if not doc_config:
            raise AccessError("Document type not available in portal.")

        # Verify record exists and belongs to portal user's organization
        ModelCls = get_model(model)
        query = ModelCls.filter(id=document_id)

        if is_portal_user and user.contact:
            contact_ids = await self._get_contact_ids_for_portal(user.contact)
            contact_field_name = doc_config.get("contact_field", "contact")
            query = query.filter(**{f"{contact_field_name}__in": contact_ids})

        record = await query.first()
        if not record:
            raise AccessError("Document not found.")

        # Create the message
        Message = get_model("Message")
        author = user.contact

        await Message.create(
            content=message_content,
            author=author,
            from_email=author.email if author else None,
            message_type="Message",
            model=model,
            document=document_id,
        )

        return JSONResponse(status_code=201, content={"message": "Message sent successfully"})

    # =========================================================================
    # Payment Link Access (Public)
    # =========================================================================

    @route("/portal/{document_type}/{record_id:int}/pay", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def portal_payment_link_access(self, request: Request, document_type: str, record_id: int):
        """
        Public access to portal document via payment_token.

        When a payment_token query param is provided, validates it against PaymentLink
        and grants read-only access to the document without login. This allows customers
        to view and pay invoices directly from email links.
        """
        payment_token = request.query_params.get("payment_token")

        if not payment_token:
            raise AccessError("Payment token is required.")

        env = env_ctx.get()

        # Validate payment token against PaymentLink model
        try:
            PaymentLink = get_model("PaymentLink")
        except Exception:
            raise AccessError("Payment links not available.")

        # Find the payment link by token
        link = await PaymentLink.filter(access_token=payment_token).first()
        if not link:
            raise AccessError("Invalid or expired payment link.")

        # Check if link is valid
        is_valid, reason = await link.is_valid()
        if not is_valid:
            raise AccessError(reason)

        # Verify the link matches the requested document
        await link.fetch_related("financial_document", "contact")
        if link.financial_document_id and link.financial_document_id != record_id:
            raise AccessError("Payment link does not match this document.")

        # Get document config
        portal_documents = await self._get_portal_documents()
        if document_type not in portal_documents:
            raise MissingError(f"Document type '{document_type}' not found.")

        doc_config = portal_documents[document_type]
        model_name = doc_config["model"]

        # Fetch record
        ModelCls = get_model(model_name)
        record, doc_data = await self._load_record_for_view(
            ModelCls.filter(id=record_id), doc_config.get("detail_view")
        )
        if not record:
            raise AccessError("Document not found.")

        # Mark the link as accessed
        await link.mark_accessed()

        # Render the detail view if available
        detail_view = doc_config.get("detail_view")
        view_data = None
        lines_data = None
        if detail_view:
            view_data = await render_portal_detail_view(detail_view, record, doc_data, model_name)
            # List-field tables are rendered per-node within render_portal_detail_view
            # (generic: any number of O2M list fields), attached to each node.

        # Don't show messages for payment link access (privacy)
        messages = []

        portal_context = {
            "doc": record,
            "view_data": view_data,
            "lines_data": lines_data,
            "messages": messages,
            "current_template": doc_config,
            "contact": link.contact,
            "is_payment_link": True,
            "is_portal_user": True,
            "is_public_access": True,  # Read-only, no login
            "payment_link": link,  # Pass link for PaymentButton component
            "payment_token": payment_token,
            "portal_documents": {},  # Hide sidebar nav for public access
        }

        return await self._render_portal_page(request, "portal_detail", portal_context)

    # =========================================================================
    # Magic Link Access (Public)
    # =========================================================================

    @route("/portal/access/{token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def portal_magic_link(self, request: Request, token: str):
        """Access a document via magic link token (no login required)."""
        env = env_ctx.get()
        PortalAccess = get_model("PortalAccess")

        access = await PortalAccess.validate_token(token)
        if not access:
            raise AccessError("Invalid or expired access link.")

        # Find document config for this model
        portal_documents = await self._get_portal_documents()
        doc_config = None
        document_type = None
        for slug, config in portal_documents.items():
            if config["model"] == access.model:
                doc_config = config
                document_type = slug
                break

        if not doc_config:
            raise MissingError("Document type not available in portal.")

        model_name = doc_config["model"]
        ModelCls = get_model(model_name)
        record, doc_data = await self._load_record_for_view(
            ModelCls.filter(id=access.record_id), doc_config.get("detail_view")
        )
        if not record:
            raise MissingError("Document not found.")

        await access.fetch_related("contact")

        # Render the detail view if available
        detail_view = doc_config.get("detail_view")
        view_data = None
        lines_data = None
        if detail_view:
            view_data = await render_portal_detail_view(detail_view, record, doc_data, model_name)
            # Find and render lines from the processed arch
            # List-field tables are rendered per-node within render_portal_detail_view
            # (generic: any number of O2M list fields), attached to each node.

        # Fetch messages (magic link users see same as portal users)
        messages = await self._get_document_messages(
            model_name, access.record_id, is_portal_user=True, contact=access.contact
        )

        portal_context = {
            "doc": record,
            "view_data": view_data,
            "lines_data": lines_data,
            "messages": messages,
            "current_template": doc_config,
            "contact": access.contact,
            "is_magic_link": True,
            "is_portal_user": True,
            "portal_documents": portal_documents,
        }

        return await self._render_portal_page(request, "portal_detail", portal_context)

    # =========================================================================
    # Template Rendering
    # =========================================================================

    async def _render_portal_page(self, request: Request, content_block_id: str, portal_context: dict) -> HTMLResponse:
        """
        Render a portal page by combining WebBlocks.

        Combines: macros + styles + layout (with content inside)
        """
        env = env_ctx.get()

        # Initialize parent controller attributes
        self._current_request = request
        self._draft_settings = None
        self._preview_theme_module_id = None
        self._preview_mode = False

        # Load required blocks
        styles_block = await self._get_portal_block("portal_styles")
        macros_block = await self._get_portal_block("portal_macros")
        layout_block = await self._get_portal_block("portal_layout")
        content_block = await self._get_portal_block(content_block_id)

        if not content_block:
            raise MissingError(f"Portal block '{content_block_id}' not found.")

        # Build Jinja environment
        jinja_env = Environment()

        # Load block content (from files or inline)
        styles_content = self._get_block_content(styles_block)
        macros_content = self._get_block_content(macros_block)
        layout_content = self._get_block_content(layout_block) or "{{ content }}"
        content_content = self._get_block_content(content_block)

        # Build render context with theme support
        request_context = await self._get_request_context(request, request.url.path.lstrip("/"))
        render_context = await self._build_portal_render_context(request_context)
        render_context.update(portal_context)
        render_context["now"] = datetime.now()

        # Render content first (prepend macros for access)
        content_template_str = macros_content + "\n" + content_content
        content_template = jinja_env.from_string(content_template_str)
        rendered_content = content_template.render(**render_context)

        # Render layout with content
        render_context["content"] = rendered_content
        layout_template_str = macros_content + "\n" + layout_content
        layout_template = jinja_env.from_string(layout_template_str)
        portal_html = layout_template.render(**render_context)

        # Add styles
        full_portal_html = styles_content + portal_html

        # Wrap in web_base_template for theme/nav/footer
        current_template = render_context.get("current_template")
        render_context["page_title"] = current_template.get("name", "Portal") if current_template else "Portal"
        env = env_ctx.get()
        WebBlock = get_model("WebBlock")
        block = await WebBlock.filter(identifier="web_base_template").first()
        if not block or not block.content:
            raise MissingError("Base template 'web_base_template' not found. Run module update for core.")
        base_template_content = block.content
        base_template = jinja_env.from_string(base_template_content)
        html_content = base_template.render(rendered_blocks=[full_portal_html], **render_context)

        # Auto-translate rendered content (same as website module)
        translations = render_context.get("_translations", {})
        if translations:
            html_content = auto_translate(html_content, translations)

        return await self._build_response(request, html_content, request_context)

    async def _build_portal_render_context(self, request_context: dict) -> dict:
        """Build render context with theme info and translation support."""
        env = env_ctx.get()
        user = env.user

        # Get module JS files for installed modules (Preact framework, components)
        current_db = request_context.get("current_db") or request_context.get("request", object()).cookies.get("db")
        installed_modules = get_installed_modules(current_db) if current_db else {"core"}
        module_js = get_module_frontend_js(installed_modules)

        context = {
            "page_title": "Portal",
            "meta_description": "",
            "nav_items": [],
            "theme_css": [],
            "theme_js": [],
            "theme_variables": {},
            "module_js": module_js,
            "footer_html": "",
            "website_logo": "",
            "company_logo": "",
            "request_context": request_context,
            "now": datetime.now(),
        }

        # Load translations: 1) Cookie (explicit selection), 2) User profile, 3) Default (en)
        translations = {}
        current_language_code = "en"
        current_language_direction = "ltr"
        selected_language = None
        try:
            Language = get_model("Language")
            # Check cookie first (set by LanguageSelector component)
            request = request_context.get("request")
            if request:
                lang_cookie = request.cookies.get("website_language")
                if lang_cookie:
                    with elevate():
                        selected_language = await Language.filter(code=lang_cookie, active=True).first()

            # Fall back to user profile language
            if not selected_language:
                await user.fetch_related("language")
                if user.language:
                    selected_language = user.language

            if selected_language:
                translations = await load_translations_for_language(env, selected_language.id)
                current_language_code = selected_language.code or "en"
                current_language_direction = selected_language.direction or "ltr"
        except Exception:
            pass

        context["t"] = create_translate_function(translations)
        context["_translations"] = translations  # For auto_translate if needed
        context["_language"] = current_language_code
        context["_language_direction"] = current_language_direction

        # Language selector - show if multiple languages are active
        try:
            Language = get_model("Language")
            with elevate():
                active_languages = await Language.filter(active=True).order_by("name ASC").all()
            languages_list = [
                {"code": lang.code, "name": lang.name, "direction": lang.direction or "ltr"}
                for lang in active_languages
            ]
            context["_languages"] = languages_list if len(languages_list) > 1 else []
        except Exception:
            context["_languages"] = []

        # Try to get company logo for fallback header
        try:
            if env.company and env.company.image:
                context["company_logo"] = f"/filestore/{env.company.image}"
        except Exception:
            pass

        # Add user authentication info for navbar
        user_data = env.user_data
        context["is_authenticated"] = True  # Portal users are always authenticated
        context["user_display_name"] = user_data.get("name", user.name if user else "")

        # Try to get website theme/header/footer if available
        try:
            Website = get_model("Website")
        except Exception:
            return context  # Website module not installed

        website = await Website.filter(is_default=True).first()
        if website:
            await website.fetch_related("theme", "default_menu", "footer_template")
            context["website"] = website
            context["website_name"] = website.name
            context["_website_id"] = website.id
            # Convert logo attachment ID to filestore URL
            logo = website.logo
            context["website_logo"] = f"/filestore/view/{logo}" if logo and isinstance(logo, int) else ""

            # Theme CSS/JS - resolve relative paths to full static paths
            if website.theme:
                theme = website.theme
                await theme.fetch_related("theme_module")
                theme_base = (
                    f"/{theme.theme_module.identifier}/static"
                    if theme.theme_module
                    else f"/website/static/themes/{theme.identifier}"
                )

                def resolve_asset_path(path):
                    if (
                        path.startswith("http://")
                        or path.startswith("https://")
                        or path.startswith("//")
                        or path.startswith("/")
                    ):
                        return path
                    return f"{theme_base}/{path}"

                context["theme_css"] = [resolve_asset_path(f) for f in (theme.css_files or [])]
                context["theme_js"] = [resolve_asset_path(f) for f in (theme.js_files or [])]
                context["theme_variables"] = {
                    **(theme.css_variables or {}),
                    **(theme.settings_data or {}),
                }
                context["supports_dark_mode"] = theme.supports_dark_mode or False

            # Navigation items (filter out "Sign in" since portal users are authenticated)
            if website.default_menu:
                await website.default_menu.fetch_related("items")
                nav_items = await self._build_nav_items_full(website.default_menu.items, context)
                context["nav_items"] = [item for item in nav_items if item.get("url") != "/app"]

            # Footer
            if website.footer_template:
                footer_html = await self._render_footer_template(website.footer_template, context, website=website)
                context["footer_html"] = footer_html

        return context

    async def _build_nav_items_full(self, menu_items, render_context: dict) -> list:
        """Build navigation items with mega menu support."""
        if not menu_items:
            return []

        items = []
        for item in sorted(menu_items, key=lambda x: x.sequence or 0):
            url = item.url
            if not url and item.page:
                await item.fetch_related("page")
                url = f"/{item.page.slug}" if item.page else "#"

            nav_item = {
                "label": item.label,
                "url": url or "#",
            }
            items.append(nav_item)

        return items

    # =========================================================================
    # Helpers
    # =========================================================================

    async def _is_portal_user(self, user) -> bool:
        """Check if user is a portal user."""
        await user.fetch_related("groups")
        group_ids = [g.identifier for g in (user.groups or [])]
        return "core_portal" in group_ids and "core_internal" not in group_ids

    async def _get_contact_ids_for_portal(self, contact) -> list:
        """
        Get all contact IDs that belong to the same commercial entity.

        For a Person contact with a parent Company:
          Returns [person_id, parent_company_id, sibling_ids...]
        For a Company contact (no parent):
          Returns [company_id, child_contact_ids...]
        """
        env = env_ctx.get()
        await contact.fetch_related("parent")

        if contact.parent:
            # Person under a company — get parent + all siblings
            parent_id = contact.parent.id
            with elevate():
                siblings = await get_model("Contact").filter(parent=parent_id).all()
            return list({contact.id, parent_id} | {s.id for s in siblings})
        else:
            # This IS a company (or standalone) — get self + all children
            with elevate():
                children = await get_model("Contact").filter(parent=contact.id).all()
            return list({contact.id} | {c.id for c in children})

    async def _load_record_for_view(self, query, detail_view):
        """Load AND serialize a record for a portal detail view.

        serialize() resolves each value the same way the backend does — but it
        (like getattr) only resolves a field whose ROOT relation is loaded as an
        object; computed fields then self-fetch their own deeper deps. So we
        prefetch the root relations the view's fields reference (derived from
        field metadata) and serialize over the view's fields.

        Returns (record, data): the record is kept for template "chrome" that
        reads relations as objects (doc.currency, doc.user); `data` holds the
        resolved field values. Driven by the view's fields — no per-model list.
        """
        from fullfinity.engine.utils import serialize

        env = env_ctx.get()
        fields = list(detail_view._collect_view_fields(detail_view.arch)) if detail_view and detail_view.arch else []
        # serialize() (like getattr) resolves a field's value only if its ROOT
        # relation is loaded as an object — computed fields then self-fetch their
        # own deeper deps (e.g. Contact.format_address fetches state/country). So
        # prefetch the root relations the view's fields reference, derived from
        # field metadata (relation fields + related_field / currency_field roots).
        # Build the set of candidate paths the view's fields reference (the
        # field itself plus its related_field / currency_field / prefix / suffix
        # paths), then resolve them to relation prefixes to prefetch as objects.
        model_fields = env.model_registry.get(query.model.__name__, {}).get("fields", {})
        candidate_paths = set()
        for name in fields:
            candidate_paths.add(name)
            info = model_fields.get(name) or {}
            for attr in ("related_field", "currency_field", "prefix_field", "suffix_field"):
                dep = info.get(attr)
                if isinstance(dep, str) and dep:
                    candidate_paths.add(dep)
        relations = collect_relation_prefixes(query.model.__name__, candidate_paths)
        if relations:
            query = query.prefetch_related(*relations)
        record = await query.first()
        if not record:
            return None, {}
        data = await serialize(record, fields=fields)
        return record, data

    def _find_lines_node(self, arch) -> dict | None:
        """
        Recursively find a field with widget: List in the processed arch.

        Returns the first List field found, or None.
        """
        if isinstance(arch, dict):
            if arch.get("type") == "field" and arch.get("widget") == "List":
                return arch
            # Check content for nested nodes
            for child in arch.get("content", []):
                result = self._find_lines_node(child)
                if result:
                    return result
        elif isinstance(arch, list):
            for item in arch:
                result = self._find_lines_node(item)
                if result:
                    return result
        return None

    async def _get_document_messages(self, model: str, document_id: int, is_portal_user: bool, contact=None) -> list:
        """
        Fetch messages for a document.

        For portal users, only show messages where:
        - The contact is in the message's contacts (recipients), OR
        - The contact is the author of the message
        And only regular Message type (not Notes or Tracking).

        For internal users, show all messages.
        """
        env = env_ctx.get()
        Message = get_model("Message")

        if is_portal_user and contact:
            # Portal users only see messages they sent or were sent to them
            query = Message.filter(
                Q(model=model, document=document_id, message_type="Message")
                & (Q(contacts__in=[contact]) | Q(author=contact))
            )
        else:
            # Internal users see all messages
            query = Message.filter(model=model, document=document_id)

        # Order by created date descending (newest first)
        query = query.order_by("created_date DESC").limit(50)

        # Prefetch author
        messages = await query.prefetch_related("author").all()

        return messages
