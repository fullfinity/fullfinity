# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Documents reaches people outside the company: shared folders in the portal, and requests.

Two settings were on screen and read by nothing — "Portal Uploads" and a folder's "Allow
Portal Upload" — because the portal had no Documents page at all. And a Requested document
told nobody it was requested. Pinned here:

- a folder is shared with contacts (`portal_contact`); a portal user sees exactly the folders
  shared with them or their company, opens one, downloads its files, and uploads into it only
  when the folder allows it AND Portal Uploads is on, within Max Upload Size;
- Send Request emails the person asked a link that uploads the file, and the request closes
  (link dead, note logged, requester emailed) when the file arrives — by link or in the app.

Run with:
    ./fullfinity-server -c config.yaml test --module documents -k test_document_portal
"""
import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

from fullfinity.engine.base import AccessError, as_company, elevate, get_model
from fullfinity.engine.context import elevate_ctx
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class _Upload:
    def __init__(self, filename, content):
        self.filename = filename
        self._content = content

    async def read(self):
        return self._content


class _Request:
    """The parts of a Request the documents routes read: headers, a path, and a form."""

    def __init__(self, path="/", form=None, length=None):
        self.query_params = {}
        self.url = SimpleNamespace(path=path)
        self.headers = {"content-length": str(length)} if length is not None else {}
        self.cookies = {}
        self._form = form or {}

    async def form(self):
        return self._form


class DocumentPortalTest(TestCase):
    async def setUp(self):
        self.Folder = get_model("DocumentFolder")
        self.Document = get_model("Document")
        self.company = await get_model("Company").filter().first()
        self.admin = await self.ensure_admin_user()

    @contextmanager
    def _enforced(self, user):
        """Act as `user` with access control ON — tests otherwise run elevated, which would
        let the record rule under test pass for the wrong reason."""
        self.act_as(user)
        token = elevate_ctx.set(False)
        try:
            yield
        finally:
            elevate_ctx.reset(token)

    # ------------------------------------------------------------------ fixtures
    async def _portal_customer(self, parent=None):
        Contact, User, Group = get_model("Contact"), get_model("User"), get_model("Group")
        contact = (await Contact.create(
            name=f"Portal Customer {uuid.uuid4().hex[:6]}", parent=parent))[0]
        email = f"docs-{uuid.uuid4().hex[:8]}@test.fullfinity"
        await User.create(name="Docs Customer", email=email, state="Activated", contact=contact)
        user = await User.filter(email__eq=email).first()
        portal = await Group.filter(identifier__eq="core_portal").first()
        # `set`: a new user starts with core_internal, and an internal user is not scoped.
        await user.update(groups=[["set", [portal.id]]], contact=contact)
        await user.fetch_related("contact")
        self.assertEqual(user.contact_id, contact.id)
        return user, contact

    async def _portal_uploads(self, on):
        conf = await get_model("Configuration").new({"documents_allow_portal_upload": on})
        await conf.action_save()

    async def _max_upload(self, mb):
        with as_company(self.company.id):
            conf = await get_model("Configuration").new({"documents_max_upload_mb": mb})
            await conf.action_save()

    async def _controller(self):
        """The COMPOSED web controller (the documents routes merged onto the portal's
        helpers), with page rendering reduced to the content block — as helpdesk's test does."""
        from fullfinity.engine import controller as controller_mod
        from fullfinity.engine.controller import compose_controllers_for_db
        from fullfinity.modules.portal.routes.portal import build_portal_jinja_env

        with elevate():
            installed = {m.identifier for m in await get_model("Module").filter(state="Installed").all()}
        probe = f"{self.env.db_name}__documents_portal_probe"
        try:
            composed = compose_controllers_for_db(probe, installed).get("web")
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)
        self.assertTrue(hasattr(composed, "portal_shared_folder"),
                        "the documents portal routes are not on the composed controller")
        controller = composed()

        async def _content_only(request, block_id, context):
            macros = controller._get_block_content(await controller._get_portal_block("portal_macros"))
            content = controller._get_block_content(await controller._get_portal_block(block_id))
            self.assertTrue(content.strip(), f"WebBlock '{block_id}' is not registered")
            return build_portal_jinja_env().from_string(macros + "\n" + content).render(
                now=utc_now(), **context)

        async def _request_page(request, token, **extra):
            return extra

        controller._render_portal_page = _content_only
        controller._request_page = _request_page
        return controller

    async def _shared_folder(self, contact, allow_upload=True, name=None):
        return (await self.Folder.create(
            name=name or f"Shared {uuid.uuid4().hex[:6]}",
            company=self.company.id,
            allow_portal_upload=allow_upload,
            portal_contact=contact.id,
        ))[0]

    async def _file_document(self, folder, name, content=b"hello"):
        doc = (await self.Document.create(name=name, folder=folder.id, company=self.company.id))[0]
        await doc._attach_uploaded_file(f"{name}.txt", content)
        return doc

    # ------------------------------------------------------------------ shared folders
    async def test_portal_user_sees_only_folders_shared_with_them(self):
        user, contact = await self._portal_customer()
        _other_user, other = await self._portal_customer()
        mine = await self._shared_folder(contact)
        theirs = await self._shared_folder(other)
        internal = (await self.Folder.create(name="Internal Only", company=self.company.id))[0]

        with self._enforced(user):
            visible = {f.id for f in await self.Folder.filter().all()}
        self.assertIn(mine.id, visible)
        self.assertNotIn(theirs.id, visible)
        self.assertNotIn(internal.id, visible)

    async def test_sharing_a_company_shares_with_its_people(self):
        company_contact = (await get_model("Contact").create(name=f"Acme {uuid.uuid4().hex[:6]}"))[0]
        user, _person = await self._portal_customer(parent=company_contact.id)
        folder = await self._shared_folder(company_contact)
        with self._enforced(user):
            visible = {f.id for f in await self.Folder.filter().all()}
        self.assertIn(folder.id, visible)

    async def test_folder_page_lists_files_and_offers_upload_only_when_allowed(self):
        user, contact = await self._portal_customer()
        folder = await self._shared_folder(contact, allow_upload=True)
        await self._file_document(folder, "Signed Lease")
        controller = await self._controller()

        await self._portal_uploads(True)
        self.act_as(user)
        html = await controller.portal_shared_folder(_Request(), folder.id)
        self.assertIn("Signed Lease", html)
        self.assertIn("/filestore/download/", html, "the file has no download link")
        self.assertIn(f"/portal/shared_folders/{folder.id}/upload", html)

        await self._portal_uploads(False)
        html = await controller.portal_shared_folder(_Request(), folder.id)
        self.assertNotIn(f"/portal/shared_folders/{folder.id}/upload", html,
                         "Portal Uploads is off, yet the upload form is offered")

    async def test_another_contacts_folder_is_refused(self):
        user, _contact = await self._portal_customer()
        _other_user, other = await self._portal_customer()
        folder = await self._shared_folder(other)
        controller = await self._controller()
        self.act_as(user)
        with self.assertRaises(AccessError):
            await controller.portal_shared_folder(_Request(), folder.id)

    async def test_upload_files_a_document_in_the_folder(self):
        user, contact = await self._portal_customer()
        folder = await self._shared_folder(contact, allow_upload=True)
        await self._portal_uploads(True)
        controller = await self._controller()
        self.act_as(user)
        response = await controller.portal_shared_folder_upload(
            _Request(form={"file": _Upload("w9.pdf", b"%PDF-1.4 test")}, length=100), folder.id)
        self.assertEqual(response.status_code, 303)

        doc = await self.Document.filter(folder=folder.id, name="w9.pdf").first()
        self.assertIsNotNone(doc, "the upload filed no document")
        self.assertEqual(doc.doc_type, "File")
        self.assertEqual(doc.company_id, folder.company_id)
        self.assertEqual(await get_model("DocumentVersion").filter(document=doc.id).count(), 1)

    async def test_upload_refused_when_folder_or_setting_says_no(self):
        user, contact = await self._portal_customer()
        closed = await self._shared_folder(contact, allow_upload=False)
        open_folder = await self._shared_folder(contact, allow_upload=True)
        controller = await self._controller()
        form = {"file": _Upload("x.txt", b"x")}

        await self._portal_uploads(True)
        self.act_as(user)
        with self.assertRaises(AccessError):
            await controller.portal_shared_folder_upload(_Request(form=form, length=10), closed.id)

        await self._portal_uploads(False)
        with self.assertRaises(AccessError):
            await controller.portal_shared_folder_upload(_Request(form=form, length=10), open_folder.id)
        self.assertEqual(await self.Document.filter(folder__in=[closed.id, open_folder.id]).count(), 0)

    async def test_upload_over_max_size_is_refused_before_reading(self):
        user, contact = await self._portal_customer()
        folder = await self._shared_folder(contact, allow_upload=True)
        await self._portal_uploads(True)
        await self._max_upload(1)
        controller = await self._controller()
        self.act_as(user)
        response = await controller.portal_shared_folder_upload(
            _Request(form={"file": _Upload("big.bin", b"x")}, length=5 * 1024 * 1024), folder.id)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(await self.Document.filter(folder=folder.id).count(), 0)

    # ------------------------------------------------------------------ requests
    async def _requested(self, **vals):
        vals.setdefault("request_email", "vendor-accounts@example.com")
        return (await self.Document.create(
            name="Signed W-9", doc_type="Requested", company=self.company.id, **vals))[0]

    async def test_send_request_emails_an_upload_link(self):
        doc = await self._requested()
        result = await doc.action_send_request()
        self.assertEqual(result["type"], "notify")

        doc = await self.Document.filter(id=doc.id).first()
        self.assertTrue(doc.request_token, "no upload link was minted")
        self.assertIsNotNone(doc.request_sent_date)
        sent = await get_model("Message").filter(
            model="Document", document=doc.id, delivery_channel="Email", send_state="Queued").all()
        self.assertEqual(len(sent), 1, "the request email was not queued")
        self.assertIn("vendor-accounts@example.com", json.loads(sent[0].recipients))
        self.assertIn(f"/documents/request/{doc.request_token}", sent[0].content)

    async def test_send_request_needs_someone_to_send_to(self):
        from fullfinity.engine.base import UserError

        doc = await self._requested(request_email="")
        with self.assertRaises(UserError):
            await doc.action_send_request()

    async def test_file_by_link_closes_the_request(self):
        requester = self.admin
        doc = await self._requested(requested_by=requester.id)
        await doc.action_send_request()
        token = (await self.Document.filter(id=doc.id).first()).request_token
        controller = await self._controller()

        page = await controller.document_request_page(_Request(), token)
        self.assertEqual(page["state"], "open")
        page = await controller.document_request_upload(
            _Request(form={"file": _Upload("w9-signed.pdf", b"%PDF-1.4 signed")}, length=100), token)
        self.assertEqual(page["state"], "received")

        doc = await self.Document.filter(id=doc.id).first()
        self.assertEqual(doc.doc_type, "File")
        self.assertFalse(doc.request_token, "a fulfilled request's link still works")
        self.assertEqual(doc.file_name, "w9-signed.pdf")
        notes = await get_model("Message").filter(
            model="Document", document=doc.id, message_type="Note").all()
        self.assertTrue(any("w9-signed.pdf" in (n.content or "") for n in notes))
        if requester.email:
            told = await get_model("Message").filter(
                model="Document", document=doc.id, delivery_channel="Email").all()
            self.assertTrue(any(requester.email in json.loads(m.recipients or "[]") for m in told),
                            "whoever requested the file was not told it arrived")

        # The link is dead now: a second file is not taken.
        page = await controller.document_request_upload(
            _Request(form={"file": _Upload("again.pdf", b"again")}, length=10), token)
        self.assertEqual(page["state"], "unavailable")

    async def test_unknown_link_is_unavailable(self):
        controller = await self._controller()
        page = await controller.document_request_page(_Request(), "not-a-real-token")
        self.assertEqual(page["state"], "unavailable")

    async def test_dropping_the_file_in_the_app_also_closes_the_request(self):
        doc = await self._requested()
        await doc.action_send_request()
        await doc._attach_uploaded_file("w9.pdf", b"%PDF-1.4 in app")
        doc = await self.Document.filter(id=doc.id).first()
        self.assertEqual(doc.doc_type, "File")
        self.assertFalse(doc.request_token)
