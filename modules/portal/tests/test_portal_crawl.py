# SPDX-License-Identifier: Apache-2.0
"""Every portal document, opened from the link its customer is emailed, every action it offers
pressed — and undone.

The emailed link (`/portal/access/<token>`) is how most customers meet the product: they open
a quote, an invoice or a ticket from their inbox, without an account, and accept, sign or pay
it there. Those routes run elevated on the token's say-so and render a different page path
from the signed-in portal, so the back-office role crawl never reaches them. Two serious bugs
lived exactly here (signing or paying from the link failed; paying a sent quote did not
confirm it).

For every document type the portal publishes (`PortalAction`), records in each of their
states are taken from the demo data. For each: the link is minted the way a send mints it,
the page is rendered, and every allow-listed action the page actually OFFERS that record is
pressed through the link's own action route, inside a savepoint that is always rolled back.

A finding is a crash, or a refusal of an action the page offered. A business refusal
(`UserError`, `ValidationError`) is the action doing its job.

What the page OFFERS is checked too: `_MUST_OFFER` names the buttons a customer cannot do
without — download the PDF, accept and sign a quote, pay an invoice — and each must be offered
on at least one of the records opened. A rule that quietly stops offering one (a tightened
`visible:`, a renamed method) renders a page that works and is missing the one thing the
customer came to do.

Run with:
    ./fullfinity-server -c config.yaml test --module portal -k PortalCrawl --verbose
"""
import traceback
from types import SimpleNamespace

from fullfinity.engine.base import elevate, get_model, utc_now
from fullfinity.engine.exceptions import UserError, ValidationError
from fullfinity.engine.savepoint import savepoint
from fullfinity.engine.testing import TestCase
from fullfinity.modules.portal.routes.portal import PortalController, build_portal_jinja_env

_PER_STATE = 1      # records taken per (document type, state)
_MAX_RECORDS = 12   # per document type

# document type -> [(what the customer reads, the button, the module that provides it)].
# A button is matched by its `method`, or by its `report` for a download. Checked for the
# document types the portal publishes, when the providing module is installed.
_MUST_OFFER = {
    "invoices": [("Download PDF", {"report": "financial_document_print"}, "invoicing"),
                 ("Pay Now", {"method": "action_pay_online"}, "online_payment")],
    "quotes": [("Download PDF", {"report": "sale_order_print"}, "sales"),
               ("Accept & Sign", {"method": "action_confirm"}, "sales")],
    "orders": [("Download PDF", {"report": "sale_order_print"}, "sales")],
}


class _Request:
    def __init__(self, path="/portal"):
        self.query_params = {}
        self.headers = {}
        self.cookies = {}
        self.url = SimpleNamespace(path=path)

    async def json(self):
        return {}


def _repo_path(filename):
    for root in ("/fullfinity/", "/custom/"):
        if root in filename:
            return root.strip("/") + "/" + filename.split(root, 1)[1]
    return filename


class _Undo(Exception):
    """Raised inside a savepoint to undo an action that succeeded."""


def _controller():
    """A PortalController whose page render is the portal content block alone (macros +
    page template) — the surface that breaks — without the theme chrome around it."""
    controller = PortalController()

    async def _render_content_only(request, content_block_id, portal_context):
        macros = controller._get_block_content(await controller._get_portal_block("portal_macros"))
        content = controller._get_block_content(await controller._get_portal_block(content_block_id))
        template = build_portal_jinja_env().from_string(macros + "\n" + content)
        return template.render(now=utc_now(), **portal_context)

    controller._render_portal_page = _render_content_only
    return controller


class TestPortalCrawl(TestCase):
    requires_modules = ["contributes:PortalAction"]

    async def test_every_document_from_its_emailed_link(self):
        controller = _controller()
        documents = await controller._get_portal_documents()
        self.assertTrue(documents, "No PortalAction is active — the portal publishes nothing.")
        PortalAccess = get_model("PortalAccess")

        findings = []
        stats = {"document_types": 0, "links": 0, "pages": 0, "presses": 0}
        with elevate():
            installed = {m.identifier for m in await get_model("Module").filter(state="Installed").all()}
        # (document type, label) -> offered on some record opened
        must_offer = {
            (slug, label): (want, False)
            for slug, entries in _MUST_OFFER.items() if slug in documents
            for label, want, module in entries if module in installed
        }

        def found(where, exc):
            frames = [f for f in traceback.extract_tb(exc.__traceback__)
                      if "/fullfinity/" in f.filename or "/custom/" in f.filename]
            detail = f"{type(exc).__name__}: {exc}" + "".join(
                f"\n    at {_repo_path(f.filename)}:{f.lineno} {f.name}" for f in frames[-8:]
            )
            findings.append(f"{where} — {detail}")

        for slug, cfg in documents.items():
            stats["document_types"] += 1
            model_name, contact_field = cfg["model"], cfg["contact_field"]
            Model = get_model(model_name)
            # The stored field that says what stage a document is at — the one whose value
            # changes which actions the page offers. A calculated one cannot be queried.
            registry_fields = (self.env.model_registry.get(model_name) or {}).get("fields") or {}
            state_field = next(
                (f for f in ("state", "status", "stage")
                 if (registry_fields.get(f) or {}).get("store")),
                None,
            )
            columns = ["id", contact_field] + ([state_field] if state_field else [])
            with elevate():
                rows = await (
                    Model.filter(**{f"{contact_field}__isnull": False})
                    .order_by("id ASC")
                    .values(*columns)
                    .all()
                )
            picked, per_state = [], {}
            for row in rows:
                key = row.get(state_field) if state_field else None
                if per_state.get(key, 0) >= _PER_STATE:
                    continue
                per_state[key] = per_state.get(key, 0) + 1
                picked.append(row)
                if len(picked) >= _MAX_RECORDS:
                    break

            for row in picked:
                where = f"{slug} #{row['id']} ({row.get(state_field) if state_field else '-'})"
                with elevate():
                    access = await PortalAccess.get_or_create_token(model_name, row["id"], row[contact_field])
                token = access.token  # a record, or the one-record list `create` returns
                stats["links"] += 1
                try:
                    async with savepoint():
                        await controller.portal_magic_link(_Request(f"/portal/access/{token}"), token)
                except Exception as exc:
                    found(f"{where} — emailed link page", exc)
                    continue
                stats["pages"] += 1

                with elevate():
                    record = await Model.filter(id=row["id"]).first()
                for (doc, label), (want, offered) in must_offer.items():
                    if doc == slug and not offered and controller._offers_button(
                            cfg, record,
                            lambda props, want=want: all(props.get(k) == v for k, v in want.items())):
                        must_offer[(doc, label)] = (want, True)
                for action_name in cfg["allowed_actions"]:
                    if not controller._action_offered(cfg, record, action_name):
                        continue
                    stats["presses"] += 1
                    try:
                        async with savepoint():
                            await controller.portal_access_action(_Request(), token, action_name)
                            raise _Undo()
                    except _Undo:
                        pass
                    except (UserError, ValidationError):
                        pass  # a business refusal — the action doing its job
                    except Exception as exc:
                        found(f"{where} — action {action_name}", exc)

        stats["must_offer_checked"] = len(must_offer)
        for (slug, label), (_want, offered) in must_offer.items():
            if not offered:
                findings.append(f"{slug} — '{label}' was offered on none of the records opened "
                                f"(see _MUST_OFFER)")

        print(f"\nPORTAL CRAWL {stats}\n" + "\n".join(findings))
        self.assertGreater(stats["presses"], 0, f"no portal action was offered anywhere: {stats}")
        self.assertEqual(findings, [], f"{len(findings)} finding(s); crawl {stats}")
