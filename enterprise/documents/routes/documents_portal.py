# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Where people outside the company reach Documents.

Two doors, each authorised once and applied to every route under it:

- **Shared Folders** (`/portal/shared_folders/<id>`) — a signed-in portal contact. The folder
  list is the portal's own (`PortalAction` `portal_shared_folders`, scoped by the folder's
  `portal_contact`); the folder page here lists its files and, when the folder allows it and
  the Portal Uploads setting is on, takes uploads. The folder is resolved through the portal's
  `_resolve_user_document`, so the contact scoping and record rules are the same ones the list
  applied; its documents are then read elevated — a portal user has no read on Document at
  all, which keeps them out of the generic data API.
- **A request link** (`/documents/request/<token>`) — whoever a Requested document was sent
  to, usually without an account. The token is the whole authorisation and opens exactly one
  upload slot; it is cleared when the file arrives.

Uploads are plain multipart form posts answered by a page (no island): there is nothing to
validate in the browser that the server does not decide, and a form post needs no script on a
page an anonymous visitor opens from an email. The declared size is checked against Max Upload
Size before the body is read.
"""

import os

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import elevate, env_ctx, get_model, t
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.exceptions import AccessError, UserError, ValidationError
from fullfinity.engine.jinja_filters import install_translation_global
from fullfinity.engine.page_toast import redirect_with_toast
from fullfinity.engine.utils import build_file_url

_TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
_env = install_translation_global(
    Environment(loader=FileSystemLoader(_TEMPLATE_DIR), autoescape=True)
)

#: The portal document type the folder list is published as (PortalAction identifier minus
#: its `portal_` prefix). The folder page and its upload route answer under the same slug.
SHARED_FOLDERS = "shared_folders"


def _too_large(request: Request, limit: int) -> bool:
    """Whether the request declares a body over `limit` bytes (0 = no limit). Multipart
    framing adds a little on top of the file, so allow a small margin; the stored file is
    measured exactly again when it is snapshotted."""
    if not limit:
        return False
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        return True
    return declared > limit + 64 * 1024


async def _read_upload(request: Request):
    """`(filename, bytes)` of the form's `file` field, or `(None, None)` when none was sent."""
    form = await request.form()
    upload = form.get("file")
    if upload is None or isinstance(upload, str):
        return None, None
    content = await upload.read()
    if not content:
        return None, None
    return os.path.basename(upload.filename or ""), content


class DocumentsPortalController(Controller):
    __inherit__ = "web"

    # ----------------------------------------------------------------- shared folders
    async def _shared_folder(self, folder_id: int):
        """The signed-in contact's shared folder, or AccessError — the portal's own scoping."""
        doc_config, folder, user = await self._resolve_user_document(SHARED_FOLDERS, folder_id)
        await user.fetch_related("contact")
        if not user.contact:
            raise AccessError(t("No contact linked to your account."))
        return doc_config, folder, user

    async def _shared_folder_files(self, folder) -> list:
        """The folder's files and links, newest first, each with the address that opens it.
        Read elevated: the folder has been authorised; its documents carry no ACL for a
        portal user. Requested placeholders (no file yet) are internal and left out."""
        with elevate():
            documents = await (
                get_model("Document")
                .filter(folder=folder.id, doc_type__in=["File", "Link"], active=True)
                .prefetch_related("current_version")
                .order_by("updated_date DESC")
                .all()
            )
            rows = []
            for document in documents:
                url = document.url if document.doc_type == "Link" else None
                if document.doc_type == "File" and document.current_version:
                    attachment_id = get_model("Attachment").attachment_id(document.current_version.file)
                    url = build_file_url(attachment_id, action="download", relative=True)
                if url:
                    rows.append({
                        "name": document.name,
                        "is_link": document.doc_type == "Link",
                        "file_size": document.file_size,
                        "updated": document.updated_date,
                        "url": url,
                    })
        return rows

    @route("/portal/shared_folders/{folder_id:int}", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_shared_folder(self, request: Request, folder_id: int):
        doc_config, folder, user = await self._shared_folder(folder_id)
        portal_documents = await self._get_portal_documents()
        contact_ids = await self._get_contact_ids_for_portal(user.contact)
        with elevate():
            can_upload = await folder.accepts_portal_uploads()
            limit = await get_model("Document").upload_limit_bytes(folder.company_id)
        context = {
            "current_template": doc_config,
            "user": user,
            "contact": user.contact,
            "is_portal_user": await self._is_portal_user(user),
            "portal_documents": await self._nav_documents(
                portal_documents, contact_ids, current_slug=SHARED_FOLDERS),
            "folder": folder,
            "files": await self._shared_folder_files(folder),
            "can_upload": can_upload,
            "max_upload_mb": limit // (1024 * 1024) if limit else 0,
            "upload_url": f"/portal/{SHARED_FOLDERS}/{folder.id}/upload",
        }
        return await self._render_portal_page(request, "documents_portal_folder", context)

    @route("/portal/shared_folders/{folder_id:int}/upload", methods=["POST"], auth="user")
    async def portal_shared_folder_upload(self, request: Request, folder_id: int):
        _doc_config, folder, user = await self._shared_folder(folder_id)
        back = f"/portal/{SHARED_FOLDERS}/{folder.id}"
        with elevate():
            if not await folder.accepts_portal_uploads():
                raise AccessError(t("This folder does not accept uploads."))
            limit = await get_model("Document").upload_limit_bytes(folder.company_id)
        if _too_large(request, limit):
            return redirect_with_toast(back, t(
                "That file is larger than the {limit} MB an upload may be.",
                limit=limit // (1024 * 1024)), type="error")
        filename, content = await _read_upload(request)
        if not content:
            return redirect_with_toast(back, t("Choose a file to upload."), type="error")
        if limit and len(content) > limit:
            return redirect_with_toast(back, t(
                "That file is larger than the {limit} MB an upload may be.",
                limit=limit // (1024 * 1024)), type="error")
        with elevate():
            document = await get_model("Document").portal_upload(folder, filename, content, user.contact)
        return redirect_with_toast(back, t("{file} uploaded.", file=document.name))

    # ----------------------------------------------------------------- request links
    async def _public_shell(self, request: Request, path: str):
        """The website's public shell (theme, header, footer) for a visitor with no account."""
        self._current_request = request
        self._preview_mode = False
        self._draft_settings = None
        self._preview_theme_module_id = None
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result, None, None
        page = self._create_dynamic_page(t("Upload a document"), meta_description=t("Upload a requested document."))
        request_context = await self._get_request_context(request, path)
        render_context = await self._build_render_context(page, [], request_context)
        return page, request_context, render_context

    async def _request_page(self, request, token, **extra):
        page, request_context, render_context = await self._public_shell(request, f"documents/request/{token}")
        if request_context is None:
            return page
        render_context.update(extra)
        content = _env.get_template("document_request_upload.jinja").render(**render_context)
        html = await self._render_page(page, [content], render_context)
        return await self._build_response(request, html, request_context)

    async def _requested_document(self, token: str):
        """The open request a link names, or None — a fulfilled, archived or unknown one."""
        if not token:
            return None
        with elevate():
            return await get_model("Document").filter(
                request_token=token, doc_type="Requested", active=True).first()

    async def _request_context(self, document) -> dict:
        with elevate():
            await document.fetch_related("requested_by", "company")
            limit = await get_model("Document").upload_limit_bytes(document.company_id)
        return {
            "document_name": document.name,
            "requester_name": document.requested_by.name if document.requested_by else "",
            "company_name": document.company.name if document.company else "",
            "max_upload_mb": limit // (1024 * 1024) if limit else 0,
        }

    @route("/documents/request/{token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def document_request_page(self, request: Request, token: str):
        document = await self._requested_document(token)
        if document is None:
            return await self._request_page(request, token, state="unavailable")
        return await self._request_page(
            request, token, state="open", upload_url=f"/documents/request/{token}",
            **await self._request_context(document))

    @route("/documents/request/{token}", methods=["POST"], auth="public", response_class=HTMLResponse)
    async def document_request_upload(self, request: Request, token: str):
        document = await self._requested_document(token)
        if document is None:
            return await self._request_page(request, token, state="unavailable")
        context = await self._request_context(document)
        context["upload_url"] = f"/documents/request/{token}"
        limit = context["max_upload_mb"] * 1024 * 1024
        if _too_large(request, limit):
            return await self._request_page(request, token, state="open", error=t(
                "That file is larger than the {limit} MB an upload may be.",
                limit=context["max_upload_mb"]), **context)
        filename, content = await _read_upload(request)
        if not content:
            return await self._request_page(
                request, token, state="open", error=t("Choose a file to upload."), **context)
        try:
            with elevate():
                await document.receive_requested_file(filename, content)
        except (UserError, ValidationError) as exc:
            return await self._request_page(request, token, state="open", error=str(exc), **context)
        return await self._request_page(request, token, state="received", file_name=filename, **context)
