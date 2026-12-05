# SPDX-License-Identifier: Apache-2.0
"""
Tests for Portal module.

Covers:
- PortalAccess token generation, validation, expiration, and revocation
- End-to-end render smoke test for every portal-enabled document type

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module portal -k test_portal
"""

import glob
import os
import re
from datetime import datetime, timedelta
from types import SimpleNamespace

from jinja2 import Environment

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.utils import rounding_to_digits
from fullfinity.modules.portal.routes.portal import PortalController
from fullfinity.engine.utils import utc_now


class TestPortalAccessToken(TestCase):
    """Test PortalAccess token generation, validation, revocation, and URL format."""

    async def _create_contact(self):
        """Helper to create a test contact."""
        Contact = get_model("Contact")
        return await Contact.create(name="Portal Test Contact")

    async def test_generate_token_creates_record(self):
        """Test that generate_token creates a PortalAccess record with correct fields."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
            expires_days=30,
        )

        self.assertIsNotNone(access.id)
        self.assertIsNotNone(access.token)
        self.assertEqual(access.model, "SaleOrder")
        self.assertEqual(access.record_id, 1)
        self.assertTrue(access.is_active)

    async def test_generated_token_is_unique(self):
        """Test that two generate_token calls produce different tokens."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access1 = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        access2 = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=2,
            contact=contact,
        )

        self.assertNotEqual(access1.token, access2.token)

    async def test_token_expires_at_set_correctly(self):
        """Test that expires_at is approximately now + expires_days."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        before = utc_now()
        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
            expires_days=7,
        )
        after = utc_now()

        self.assertIsNotNone(access.expires_at)
        expected_min = before + timedelta(days=7)
        expected_max = after + timedelta(days=7)
        self.assertGreaterEqual(access.expires_at, expected_min)
        self.assertLessEqual(access.expires_at, expected_max)

    async def test_no_expiry_when_expires_days_is_none(self):
        """Test that expires_at is None when expires_days is None."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
            expires_days=None,
        )

        self.assertIsNone(access.expires_at)

    async def test_validate_token_returns_record(self):
        """Test that validate_token returns the PortalAccess record for a valid token."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
            expires_days=30,
        )

        validated = await PortalAccess.validate_token(access.token)
        self.assertIsNotNone(validated)
        self.assertEqual(validated.id, access.id)

    async def test_validate_token_increments_access_count(self):
        """Test that each validate_token call increments access_count."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        self.assertEqual(access.access_count, 0)

        validated = await PortalAccess.validate_token(access.token)
        self.assertEqual(validated.access_count, 1)

        validated2 = await PortalAccess.validate_token(access.token)
        self.assertEqual(validated2.access_count, 2)

    async def test_validate_token_updates_last_accessed(self):
        """Test that validate_token sets last_accessed to approximately now."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        self.assertIsNone(access.last_accessed)

        before = utc_now()
        validated = await PortalAccess.validate_token(access.token)
        self.assertIsNotNone(validated.last_accessed)
        self.assertGreaterEqual(validated.last_accessed, before)

    async def test_validate_expired_token_returns_none(self):
        """Test that an expired token returns None on validation."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
            expires_days=1,
        )
        # Manually set expires_at to the past
        await access.update(expires_at=utc_now() - timedelta(hours=1))

        result = await PortalAccess.validate_token(access.token)
        self.assertIsNone(result)

    async def test_validate_revoked_token_returns_none(self):
        """Test that a revoked (is_active=False) token returns None."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        await access.update(is_active=False)

        result = await PortalAccess.validate_token(access.token)
        self.assertIsNone(result)

    async def test_validate_nonexistent_token_returns_none(self):
        """Test that a nonexistent token returns None."""
        PortalAccess = get_model("PortalAccess")

        result = await PortalAccess.validate_token("nonexistent-token-xyz-12345")
        self.assertIsNone(result)

    async def test_revoke_sets_inactive(self):
        """Test that revoke() sets is_active to False."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        self.assertTrue(access.is_active)

        await access.revoke()
        self.assertFalse(access.is_active)

    async def test_revoked_token_cannot_be_validated(self):
        """Test that after revoke(), validate_token returns None."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )
        await access.revoke()

        result = await PortalAccess.validate_token(access.token)
        self.assertIsNone(result)

    async def test_get_portal_url_format(self):
        """Test that get_portal_url returns a URL containing the token."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )

        url = access.get_portal_url()
        self.assertIn(access.token, url)
        self.assertIn("/portal/access/", url)

    async def test_generate_token_with_contact_id(self):
        """Test that generate_token works when passing contact as integer ID."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="Invoice",
            record_id=42,
            contact=contact.id,
            expires_days=15,
        )

        self.assertIsNotNone(access.id)
        self.assertIsNotNone(access.token)
        self.assertEqual(access.model, "Invoice")
        self.assertEqual(access.record_id, 42)

    async def test_token_length_sufficient(self):
        """Test that generated tokens have sufficient length for security."""
        PortalAccess = get_model("PortalAccess")
        contact = await self._create_contact()

        access = await PortalAccess.generate_token(
            model="SaleOrder",
            record_id=1,
            contact=contact,
        )

        # secrets.token_urlsafe(48) produces ~64 characters
        self.assertGreater(len(access.token), 32)


class _SmokeRequest:
    """Minimal stand-in for the parts of Request the list/detail handlers read.

    ``portal_document_list`` reads ``request.query_params.get(...)``; the render
    step (which we replace below) is the only other consumer of ``request``.
    """

    def __init__(self):
        self.query_params = {}
        self.url = SimpleNamespace(path="/portal")


class TestPortalRenderSmoke(TestCase):
    """Render every portal-enabled document type end-to-end so a new model shape
    or a renderer regression fails HERE, not in production.

    The portal render path was only ever exercised against money-documents
    (invoices/orders); the first structurally-different model (helpdesk tickets:
    no ``currency``, a ManyToOne ``stage`` shown as a Badge) flushed a string of
    bugs across prefetching, serialize()/native value resolution, and the Jinja
    macros. This drives the REAL ``portal_document_list`` / ``portal_document_detail``
    handlers (so the prefetch + serialize path runs) and renders the REAL content
    templates (so the Badge/date/Monetary macros run) for each registered
    PortalAction — asserting a non-empty page instead of a 500.

    Not covered: the outer web/theme page chrome (nav/footer/layout), which needs
    a full web request context and is not part of the portal render path here.
    """

    # A `--module portal` run installs only portal, so there are no document types to render.
    # Every module that ships a PortalAction (with deps) is installed up front; demo data loads
    # during that install because the test DB has demo=true.
    requires_modules = ["contributes:PortalAction"]

    def _make_controller(self):
        """A PortalController whose page render is reduced to the portal content
        block (macros + list/detail template) — the exact surface that has thrown
        ``unhashable type: 'dict'`` and ``'str' has no attribute 'strftime'`` —
        without the web/theme wrapper. Patched on the instance to avoid the
        route-registering Controller metaclass that a subclass would trigger.
        """
        controller = PortalController()

        async def _render_content_only(request, content_block_id, portal_context):
            macros = controller._get_block_content(await controller._get_portal_block("portal_macros"))
            content = controller._get_block_content(await controller._get_portal_block(content_block_id))
            from fullfinity.modules.portal.routes.portal import build_portal_jinja_env
            template = build_portal_jinja_env().from_string(macros + "\n" + content)
            return template.render(now=utc_now(), **portal_context)

        controller._render_portal_page = _render_content_only
        return controller

    async def test_all_portal_documents_render(self):
        """List + detail render for every PortalAction, against demo records."""
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._make_controller()

        documents = await controller._get_portal_documents()
        self.assertTrue(
            documents,
            "No active PortalAction records — the portal has nothing to render (demo data missing?).",
        )

        covered_detail = 0
        for slug, cfg in documents.items():
            model_name = cfg["model"]

            # LIST — always renders; also catches prefetch field errors (e.g. a
            # relation/currency field that doesn't exist on the model) even at 0 rows.
            list_html = await controller.portal_document_list(_SmokeRequest(), slug)
            self.assertIsInstance(list_html, str)
            self.assertTrue(list_html.strip(), f"{slug}: list view rendered empty")
            self.assertIn("portal", list_html.lower(), f"{slug}: list view produced no portal markup")

            # DETAIL — render against a real demo record if one exists. Admin is a
            # non-portal internal user, so no contact scoping is applied.
            with elevate():
                record = await get_model(model_name).filter().first()
            if not record:
                # Not a silent cap: surface which document types lacked a record
                # so detail coverage gaps are visible in the test log.
                print(f"  [portal-smoke] {slug}: no {model_name} demo record — detail not covered")
                continue

            detail_html = await controller.portal_document_detail(_SmokeRequest(), slug, record.id)
            self.assertIsInstance(detail_html, str)
            self.assertTrue(detail_html.strip(), f"{slug}: detail view rendered empty for id={record.id}")
            self.assertIn("portal", detail_html.lower(), f"{slug}: detail view produced no portal markup")
            covered_detail += 1

        self.assertGreater(
            covered_detail,
            0,
            "No portal document type had a demo record to render a detail page — "
            "detail rendering is entirely uncovered.",
        )

    async def test_quantity_renders_with_unit_and_uom_rounding(self):
        """A quantity cell prints its UNIT and is rounded to that unit's own precision.

        `quantity` declares `precision="uom__rounding"` and `suffix_field="uom"` on the
        model, but the portal resolved neither into the rendered cell: a line-table cell
        carried no `field_type`, so a Float column whose widget was not literally
        "Number" fell through to the raw value — Python's float repr ("3.0"), with no
        unit at all.

        Asserts the EXACT cell text, not `assertIn` on the page: a loose containment
        check passes against the broken output too (a bare "3" is in any page, and the
        unit name appears in product descriptions), which is how the first version of
        this test passed with the fix reverted.
        """
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._make_controller()

        SaleOrder = get_model("SaleOrder")
        with elevate():
            order = await SaleOrder.filter(lines__isnull=False).order_by("id ASC").first()
        if not order:
            self.skipTest("no demo SaleOrder with lines to render")
        with elevate():
            await order.fetch_related("lines")
            line = order.lines[0]
            await line.fetch_related("uom")
            if not line.uom:
                self.skipTest("demo sale order line has no unit of measure")
            unit = line.uom.display_name
            digits = rounding_to_digits(line.uom.rounding)
            quantity = float(line.quantity)

        documents = await controller._get_portal_documents()
        slug = next(s for s, c in documents.items() if c["model"] == "SaleOrder")
        html = await controller.portal_document_detail(_SmokeRequest(), slug, order.id)

        table = re.search(r'<div[^>]*class="portal-items".*?</table>', html, re.S)
        self.assertIsNotNone(table, "order lines table did not render")
        cells = [
            " ".join(re.sub(r"<[^>]+>", " ", cell).split())
            for cell in re.findall(r"<td[^>]*>(.*?)</td>", table.group(0), re.S)
        ]

        expected = f"{quantity:,.{digits}f} {unit}"
        self.assertIn(
            expected,
            cells,
            f"no quantity cell rendered as {expected!r} (unit rounding -> {digits} dp). "
            f"Cells: {cells[:8]}. A cell of {quantity!r} means the raw float repr was "
            "printed: the cell lost its precision and its unit.",
        )
        self.assertNotIn(
            str(quantity),
            cells,
            "a quantity cell rendered as a raw Python float repr instead of a "
            "formatted number with its unit",
        )


    async def test_list_and_detail_quantity_carry_unit_and_rounding(self):
        """A DOCUMENT-level quantity reads the same in the list and on the detail page.

        The line-table test above covers lines; this covers the other two surfaces, which
        each formatted the number their own way and got it wrong differently:

        - the LIST printed the unit with no space ("1Unit"), and every column WITHOUT a
          unit printed Jinja's rendering of None after its value ("Complete Workstation
          KitNone") — `row.suffixes.get(col)` is None for a unit-less column;
        - the DETAIL serialized only the fields the view names, so `uom` and
          `uom__rounding` were never loaded: "1.00", no unit.

        Uses the subcontracting document because it is the one that shows a scalar
        quantity in both places; exact cell text, for the reason given above.
        """
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._make_controller()

        documents = await controller._get_portal_documents()
        slug = next((s for s, c in documents.items() if c["model"] == "ManufacturingOrder"), None)
        if not slug:
            self.skipTest("subcontracting portal document not installed")

        with elevate():
            # Demo data raises no subcontracted production, so stage one from a demo BoM.
            # A kit's bill explodes at delivery and cannot drive production.
            bom = await get_model("Bom").filter(product__is_kit=False).order_by("id ASC").first()
            vendor = await get_model("Contact").filter().order_by("id ASC").first()
            if not bom or not vendor:
                self.skipTest("no demo bill of materials / contact to stage subcontracted work from")
            variant = bom.product_variant_id or (
                await get_model("ProductVariant").filter(product=bom.product_id).first()
            ).id
            mo = (await get_model("ManufacturingOrder").create(
                product_variant=variant, bom=bom.id, quantity=3.0, subcontractor=vendor.id,
                uom=bom.uom_id or (await get_model("UoM").filter().order_by("id ASC").first()).id,
            ))[0]
            await mo.update(state="Confirmed")
            mo = await get_model("ManufacturingOrder").filter(id=mo.id).first()
            await mo.fetch_related("uom")
            if not mo.uom:
                self.skipTest("demo manufacturing order has no unit of measure")
            expected = f"{float(mo.quantity):,.{rounding_to_digits(mo.uom.rounding)}f} {mo.uom.display_name}"

        def cell_texts(html):
            return [
                " ".join(re.sub(r"<[^>]+>", " ", cell).split())
                for cell in re.findall(r"<td[^>]*>(.*?)</td>", html, re.S)
            ]

        list_html = await controller.portal_document_list(_SmokeRequest(), slug)
        cells = cell_texts(list_html)
        self.assertIn(expected, cells, f"no list cell rendered as {expected!r}. Cells: {cells[:12]}")
        glued = [c for c in cells if c.endswith("None")]
        self.assertFalse(glued, f"list cells carry a literal 'None' suffix: {glued[:5]}")

        detail_html = await controller.portal_document_detail(_SmokeRequest(), slug, mo.id)
        meta = [
            " ".join(re.sub(r"<[^>]+>", " ", v).split())
            for v in re.findall(r'class="portal-doc-meta-value">(.*?)</span>', detail_html, re.S)
        ]
        self.assertIn(
            expected,
            meta,
            f"the detail's To Build value is not {expected!r}: {meta}. A two-decimal "
            "number with no unit means the unit relation was never loaded for the page.",
        )

    async def test_sent_quote_can_still_be_signed(self):
        """A quote that has been EMAILED (state Sent) is still signable.

        Signing was gated on a hardcoded ("Draft", "Quote") list in two places — the
        modal in the template and the route below it. "Draft" is not a state a sale order
        has at all, and "Sent" (where a quote lands the moment it is emailed) was absent,
        so the Accept & Sign button rendered on a Sent quote and both the modal and the
        route then refused it. Both now judge by the button's own `visible:` expression.
        """
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._make_controller()

        SaleOrder = get_model("SaleOrder")
        self.assertNotIn(
            "Draft",
            SaleOrder._fields["state"].choices,
            "SaleOrder gained a Draft state — the gates this test pins were written "
            "against a state that did not exist; re-check them.",
        )

        with elevate():
            order = await SaleOrder.filter(state="Quote").order_by("id ASC").first()
            if not order:
                self.skipTest("no demo SaleOrder in Quote state")
            await order.update(state="Sent")

        documents = await controller._get_portal_documents()
        slug = next(s for s, c in documents.items() if c["model"] == "SaleOrder")
        doc_config = documents[slug]

        # The page offers signing...
        html = await controller.portal_document_detail(_SmokeRequest(), slug, order.id)
        # The ELEMENT, not the bare string: the modal's opener JS also mentions
        # "sign-modal" and sits outside the conditional, so a loose check passes
        # against the broken output too.
        self.assertIn(
            'id="sign-modal"',
            html,
            "Sent quote renders no signature modal — the Accept & Sign button has "
            "nothing to open, which surfaced as 'Signing is not available for this document'",
        )
        # ...and the route agrees, rather than rejecting what the page just offered.
        self.assertTrue(
            controller._signature_action_offered(doc_config, order, "action_confirm"),
            "route refuses to sign a Sent quote whose Accept & Sign button is visible",
        )

        with elevate():
            await order.update(state="Confirmed")
        self.assertFalse(
            controller._signature_action_offered(doc_config, order, "action_confirm"),
            "route would sign an already-Confirmed order — the guard is not enforcing",
        )


    async def test_portal_opts_into_attribution_through_composition(self):
        """The portal carries free-edition attribution, and it reaches a rendered page only
        via per-database controller composition.

        `PortalController`'s Python base is `Controller`, not `WebController` — composition
        is what puts `web` in its MRO. Every other portal test builds the controller RAW, so
        none of them exercise that path, and a wrong assumption here would 500 every portal
        page rather than merely lose the footer.

        Installed modules come from the Module TABLE, not `get_installed_modules()`: that
        reads an in-process cache which is unpopulated for an ephemeral test database and
        falls back to {"core"} — composing against it would silently assert on a portal-less
        MRO and pass for the wrong reason.
        """
        from fullfinity.engine import controller as controller_mod
        from fullfinity.engine.controller import compose_controllers_for_db

        with elevate():
            records = await get_model("Module").filter(state="Installed").all()
        installed = {m.identifier for m in records}
        self.assertIn("portal", installed, "portal is not installed — nothing to assert")

        # Compose under a THROWAWAY key. The real entry may have been cached before this
        # class installed its modules, but evicting it would hand the next caller a
        # recomposition it never asked for — a test must not mutate engine state to observe
        # it. A probe key exercises the identical composition and is removed afterwards.
        probe = f"{self.env.db_name}__attribution_probe"
        try:
            composed = compose_controllers_for_db(probe, installed).get("web")
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)

        self.assertIsNotNone(composed, "no composed 'web' controller with the portal installed")
        self.assertTrue(
            hasattr(composed, "public_chrome_context"),
            "the portal calls public_chrome_context through the composed MRO; it is absent",
        )
        self.assertFalse(
            any(hasattr(k, "shows_attribution") for k in composed.__mro__),
            "attribution is back on a class attribute. This class is what serves the portal "
            "AND the customer's own website, so `self` answers for both at once — which is "
            "how a free-edition customer's site came to carry our branding. The opt-in is a "
            "call the surface makes (`attribution_context`), asserted on rendered pages in "
            "test_portal_page_carries_module_chrome.",
        )

class TestPortalDatesFollowTheReader(TestCase):
    """Portal dates are written in the READER's locale and time zone.

    The portal formatted dates itself in three places: a US pattern with translated month
    names (German words in American order), and an English `strftime` in the list cells
    and the message thread. None shifted a stored UTC moment into the reader's zone. It now
    delegates to the engine's `locale_format` with the `_format_locale` / `_timezone` the
    shared render context sets, the same formatter as every website page.

    Rendered through the REAL portal Jinja env, because the filter is context-bound and the
    context is the thing under test.
    """

    def _render(self, source, **context):
        from fullfinity.modules.portal.routes.portal import build_portal_jinja_env

        return build_portal_jinja_env().from_string(source).render(**context)

    async def test_date_follows_the_readers_locale(self):
        from datetime import date

        day = date(2026, 9, 15)
        for locale, expected in (("en_US", "Sep 15, 2026"), ("de_DE", "15.09.2026"), ("en_AU", "15 Sept 2026")):
            self.assertEqual(
                self._render("{{ d|portal_datetime('Date') }}", d=day, _format_locale=locale),
                expected,
                f"a {locale} reader should see the date in their own form",
            )
        # No formatting locale (a surface with no website) → the page language, not English.
        self.assertEqual(self._render("{{ d|portal_datetime('Date') }}", d=day, _language="de"), "15.09.2026")

    async def test_moment_is_shown_in_the_readers_zone(self):
        from fullfinity.engine.locale_format import resolve_timezone

        late_utc = datetime(2026, 9, 15, 22, 30)  # stored naive UTC; 04:00 on the 16th in India
        tz = resolve_timezone("Asia/Kolkata")
        self.assertEqual(
            self._render("{{ d|portal_datetime('Date') }}", d=late_utc, _format_locale="en_US", _timezone=tz),
            "Sep 16, 2026",
            "the day must be the reader's day, not UTC's",
        )
        # Serialized Datetimes arrive as ISO strings — same answer.
        shown = self._render(
            "{{ d|portal_datetime }}", d="2026-09-15T22:30:00Z", _format_locale="en_US", _timezone=tz
        )
        self.assertTrue(shown.startswith("Sep 16, 2026") and "4:00" in shown, shown)

    async def test_portal_templates_do_not_format_dates_by_hand(self):
        """A hand-written `strftime` renders an English date for every reader and raises
        nothing — the bug this class exists for. Every portal date goes through
        `portal_datetime`."""
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        offenders = []
        for path in glob.glob(os.path.join(root, "*", "templates", "portal*.jinja")):
            with open(path) as fh:
                for number, line in enumerate(fh, 1):
                    if ".strftime(" in line:
                        offenders.append(f"{os.path.relpath(path, root)}:{number}")
        self.assertFalse(offenders, f"portal templates format dates by hand: {offenders}")


class TestPortalNavVisibility(TestCase):
    """What the portal OFFERS a customer — the menu entries and the home cards, one decision.

    Both are drawn from `portal_sections` through `_portal_navigation`: a section the visitor
    has nothing in is dropped from BOTH, one with something in it appears in BOTH. A section
    may say it is always there (a type the customer raises — its empty list IS the entry
    point), and the one being viewed stays lit so an emailed link into an emptied list still
    renders with its own entry.

    Driven with document configs COPIED from the live `_get_portal_documents()` output, so the
    shape can't drift from what the routes actually pass; only the filter and the flags are
    overridden.
    """

    # A `--module portal` run installs only portal, and the document types live in the modules
    # that contribute them.
    requires_modules = ["contributes:PortalAction"]

    async def _offered(self, documents, **context):
        """`(menu keys, home card keys)` for a page showing `documents`."""
        controller = PortalController()
        nav = await controller._portal_navigation({"portal_documents": documents, **context})
        menu = {s["key"] for g in nav["portal_nav_groups"] for s in g["sections"]}
        cards = {s["key"] for s in nav["portal_cards"]}
        return menu, cards

    async def _variants(self):
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        documents = await PortalController()._get_portal_documents()
        self.assertTrue(documents, "No active PortalAction records to filter.")
        base = dict(next(iter(documents.values())))

        def variant(slug, **overrides):
            return {**base, "identifier": slug, "always_visible": False, "create_url": "",
                    "attention_filter": "", **overrides}

        return variant

    async def test_a_section_with_nothing_is_in_neither_the_menu_nor_the_home(self):
        variant = await self._variants()
        # id=-1 matches no row, so this type is empty for every visitor.
        empty = variant("empty_type", global_filter="Q(id__eq=-1)")
        menu, cards = await self._offered({"empty_type": empty})
        self.assertNotIn("documents:empty_type", menu, "an empty section stayed in the menu")
        self.assertNotIn("documents:empty_type", cards, "an empty section got a home card")

    async def test_a_contributed_section_with_something_is_in_both_and_without_in_neither(self):
        """The rule every module's section obeys, whatever it counts."""
        from fullfinity.modules.portal.utils.sections import portal_section

        class _WithSections(PortalController):
            async def portal_sections(self, visitor):
                sections = await super().portal_sections(visitor)
                return sections + [
                    portal_section(key="has", group="account", label="Has", url="/has", count=2),
                    portal_section(key="hasnt", group="account", label="Hasnt", url="/hasnt",
                                   count=0),
                ]

        admin = await self.ensure_admin_user()
        self.act_as(admin)
        nav = await _WithSections()._portal_navigation({"portal_documents": {}})
        menu = {s["key"] for g in nav["portal_nav_groups"] for s in g["sections"]}
        cards = {s["key"] for s in nav["portal_cards"]}
        self.assertIn("has", menu)
        self.assertIn("has", cards)
        self.assertNotIn("hasnt", menu)
        self.assertNotIn("hasnt", cards)
        self.assertTrue(nav["portal_has_anything"])

    async def test_a_section_the_customer_starts_stays_at_zero(self):
        variant = await self._variants()
        flagged = variant("flagged_type", global_filter="Q(id__eq=-1)", always_visible=True)
        raisable = variant("raisable_type", global_filter="Q(id__eq=-1)",
                           create_url="/portal/raisable/new")
        menu, cards = await self._offered({"flagged_type": flagged, "raisable_type": raisable})
        self.assertEqual({k for k in menu if k.startswith("documents:")},
                         {"documents:flagged_type", "documents:raisable_type"})
        self.assertEqual(menu & cards, {"documents:flagged_type", "documents:raisable_type"},
                         "the home and the menu disagree about a section offered at zero")

    async def test_the_viewed_section_stays_lit_at_zero(self):
        variant = await self._variants()
        empty = variant("empty_type", global_filter="Q(id__eq=-1)")
        menu, _cards = await self._offered(
            {"empty_type": empty}, current_template={"identifier": "empty_type"})
        self.assertIn("documents:empty_type", menu,
                      "the type being viewed was dropped from its own page's menu")

    async def test_a_section_naming_an_undeclared_group_is_refused(self):
        from fullfinity.engine.exceptions import InternalError
        from fullfinity.modules.portal.utils.sections import portal_section

        class _Stray(PortalController):
            async def portal_sections(self, visitor):
                return [portal_section(key="stray", group="nowhere", label="Stray", url="/x",
                                       count=1)]

        admin = await self.ensure_admin_user()
        self.act_as(admin)
        with self.assertRaises(InternalError):
            await _Stray()._portal_navigation({"portal_documents": {}})


class TestPortalRenderAsPortalUser(TestPortalRenderSmoke):
    """Drive the SAME portal render path as ``TestPortalRenderSmoke`` — but as a real
    ``core_portal`` customer, with access control ENFORCED, which the admin-based smoke
    never did.

    The whole portal was only ever tested as an internal/admin user (who holds read on
    every model), so an entire class of bug hid in plain sight: a portal customer 500'd
    because ``core_portal`` had no read grant for their own ``Contact``, for the framework
    metadata the render reads (``ModelRegistry``/``UiView``/``Module``), or for a document
    type (helpdesk tickets). This test runs home + every document list under the portal
    user's real ACL + record rules, so any such gap fails HERE, not in production.
    """

    async def test_portal_render_as_portal_user(self):
        """Home + every document list must render for a core_portal user (no access refusal)."""
        email = "portal_render_role@test.fullfinity"
        Contact = get_model("Contact")
        User = get_model("User")
        Group = get_model("Group")

        # Fixtures are created elevated (the ambient test elevate() is on outside the
        # act_as_role block): a customer contact + a core_portal user linked to it.
        contact = await Contact.create(name="Portal Customer (test)")
        portal_group = await Group.filter(identifier__eq="core_portal").first()
        self.assertIsNotNone(portal_group, "core_portal group is missing")
        user = await User.filter(email__eq=email).first()
        if not user:
            await User.create(name="Portal Customer", email=email, state="Activated", contact=contact)
            user = await User.filter(email__eq=email).first()
        else:
            await user.update(contact=contact)
        # `set`, not `link`: a new user starts from the Default User Template, which
        # includes core_internal — and the portal reads anyone internal as STAFF, so a
        # linked-on portal group leaves a hybrid account that skips contact scoping
        # entirely. The fixture then believes it is a customer and is not one.
        await user.update(groups=[["set", [portal_group.id]]])
        # The linkage is the whole fixture: every record rule below scopes on
        # `contact__user`, so a user attached to some OTHER contact sees nothing and every
        # assertion in this test passes over empty lists. `User.create` used to discard the
        # contact it was handed and mint a fresh one, which is exactly how this test ran
        # green for months while rendering not one row.
        await user.fetch_related("contact")
        self.assertEqual(
            user.contact_id,
            contact.id,
            "the portal user is not linked to the fixture contact — every list below "
            "would be empty and this test would assert nothing",
        )

        controller = self._make_controller()
        # Read the document catalog elevated to enumerate the slugs to drive.
        documents = await controller._get_portal_documents()
        self.assertTrue(documents, "No active PortalAction records to render.")
        slugs = list(documents.keys())

        # Give the customer one record of each type (in scope) so counts/lists exercise
        # the record rule with real rows, not just the empty-set fast path.
        seeded = []
        for slug, cfg in documents.items():
            field = cfg.get("contact_field", "contact")
            record = await get_model(cfg["model"]).filter().first()
            if record:
                await record.update(**{field: contact.id})
                seeded.append(slug)
        self.assertTrue(seeded, "no demo records to attach — every list would be empty")

        # Now run the REAL handlers with the portal user's ACL enforced (elevate OFF).
        # Home, list AND detail: detail used to be left to TestPortalRenderSmoke, which runs
        # as an ADMIN — so the detail page had never once been rendered under a customer's
        # permissions, and two grants it needs were simply missing (UiView for an embedded
        # lines table, Message for the conversation). Whatever the smoke test covers about
        # serialization, only this class covers what a customer is allowed to read.
        async with self.act_as_role("core_portal", email=email):
            # HOME — reads the user's own Contact + commercial entity + per-type counts,
            # every one under core_portal ACL + record rules. The Contact read here is the
            # reported 500.
            home_html = await controller.portal_home(_SmokeRequest())
            self.assertTrue(home_html.strip(), "portal home rendered empty for a portal user")

            # LIST for every document type — exercises _get_portal_documents (framework
            # metadata, read elevated) and each document model's core_portal read grant.
            with_rows = []
            for slug in slugs:
                list_html = await controller.portal_document_list(_SmokeRequest(), slug)
                self.assertTrue(list_html.strip(), f"{slug}: list rendered empty as a portal user")
                self.assertIn("portal", list_html.lower(), f"{slug}: list produced no portal markup")
                # The no-records placeholder: present means the template never touched a
                # record, so nothing about serialization or the relation widgets was
                # exercised on this page.
                #
                # Matched on the ELEMENT, not the bare class name. The bare substring also
                # occurs in the page's own <style> block, which is emitted whether or not
                # there were rows — so any rule naming .portal-empty made every page look
                # empty and this whole test assert nothing.
                if 'class="portal-empty"' not in list_html:
                    with_rows.append(slug)

            # DETAIL for every type the customer can actually see one of. This is a wider
            # surface than the list: embedded line tables load their column definitions from
            # UiView, and the page carries the document's message thread — neither of which
            # a list page touches. `.first()` runs under their ACL + record rules here, so
            # it returns only a document they are entitled to open.
            detail_rendered = []
            for slug in with_rows:
                record = await get_model(documents[slug]["model"]).filter().first()
                if not record:
                    continue
                detail_html = await controller.portal_document_detail(
                    _SmokeRequest(), slug, record.id
                )
                self.assertTrue(detail_html.strip(), f"{slug}: detail rendered empty")
                detail_rendered.append(slug)

        # A page of rows is where the render actually happens — printing a ManyToOne the
        # customer can't read (the missing core_portal grant on HelpdeskStage) only fails
        # once a row exists. A run where EVERY list came back empty proves nothing, and
        # must fail here rather than report success.
        self.assertTrue(
            with_rows,
            f"every portal list rendered the empty placeholder (seeded: {seeded}) — the "
            "record rules matched nothing, so no row was ever serialized or rendered",
        )
        self.assertTrue(
            detail_rendered,
            f"no detail page was opened as a customer (lists with rows: {with_rows}) — the "
            "grants a detail page needs beyond a list one would go untested",
        )


    async def test_a_customer_reads_the_unit_not_its_id(self):
        """The unit after a quantity, as the CUSTOMER sees it. `core_portal` could not read
        units, so `uom` serialized as its id and every line read "3.00 7"; the admin-run line
        test above never saw it. Asserts the exact cell, and that no bare id is printed."""
        email = "portal_unit_reader@test.fullfinity"
        contact = (await get_model("Contact").create(name="Portal Unit Reader"))[0]
        portal_group = await get_model("Group").filter(identifier="core_portal").get()
        user = (await get_model("User").create(name="Unit Reader", email=email, state="Activated",
                                               contact=contact.id))[0]
        await user.update(groups=[["set", [portal_group.id]]])

        # An invoice: where the journey saw "3.00 7" on a customer's own document.
        order = await get_model("FinancialDocument").filter(
            type="Customer Invoice", state="Posted", lines__isnull=False).order_by("id ASC").first()
        if not order:
            self.skipTest("no posted demo invoice with lines to render")
        await order.update(contact=contact.id)
        await order.fetch_related("lines")
        line = next((l for l in order.lines if l.uom_id), None)
        if line is None:
            self.skipTest("no order line with a unit")
        await line.fetch_related("uom")
        with_name = re.compile(rf"^[\d,.]+ {re.escape(line.uom.display_name)}$")
        with_id = re.compile(rf"^[\d,.]+ {line.uom_id}$")

        controller = self._make_controller()
        documents = await controller._get_portal_documents()
        slug = next(s for s, c in documents.items() if c["model"] == "FinancialDocument")
        async with self.act_as_role("core_portal", email=email):
            html = await controller.portal_document_detail(_SmokeRequest(), slug, order.id)
        table = re.search(r'<div[^>]*class="portal-items".*?</table>', html, re.S)
        self.assertIsNotNone(table, "invoice lines table did not render for the customer")
        cells = [" ".join(re.sub(r"<[^>]+>", " ", c).split())
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", table.group(0), re.S)]
        self.assertFalse([c for c in cells if with_id.match(c)],
                         f"the customer was shown the unit's record id: {cells[:8]}")
        self.assertTrue([c for c in cells if with_name.match(c)],
                        f"no quantity cell names its unit ({line.uom.display_name}): {cells[:8]}")


class TestPortalSortResolution(TestCase):
    """The `sort` query parameter is whatever the visitor typed.

    Passing it to `order_by()` unchecked raised a developer diagnostic — one that names the
    model class and lists ten of its field names — on a customer-facing page, for nothing
    worse than a stale link. It must resolve to something orderable instead.
    """

    # These resolve field names against a REAL model, and portal ships none of its own: under
    # `test --module portal` SaleOrder was absent, so every lookup fell through to the same
    # `created_date` the tests assert and they passed without exercising anything.
    requires_modules = ["sales"]

    @property
    def controller(self):
        return PortalController()

    async def test_a_real_stored_field_is_honoured(self):
        self.assertEqual(
            self.controller._resolve_sort_field("SaleOrder", "name"), "name"
        )

    async def test_unknown_field_falls_back_instead_of_raising(self):
        self.assertEqual(
            self.controller._resolve_sort_field("SaleOrder", "not_a_field"), "created_date"
        )

    async def test_injected_direction_or_second_column_is_refused(self):
        """A space would be read as a direction and a comma as another column; neither
        belongs in a value arriving as one parameter."""
        self.assertEqual(
            self.controller._resolve_sort_field("SaleOrder", "name DESC"), "created_date"
        )
        self.assertEqual(
            self.controller._resolve_sort_field("SaleOrder", "name,id"), "created_date"
        )

    async def test_blank_and_missing_fall_back(self):
        self.assertEqual(self.controller._resolve_sort_field("SaleOrder", None), "created_date")
        self.assertEqual(self.controller._resolve_sort_field("SaleOrder", "   "), "created_date")

    async def test_computed_field_is_refused(self):
        """A store=False field has no column to order on — order_by() rejects it outright."""
        env = self.env
        fields = env.model_registry.get("SaleOrder", {}).get("fields", {})
        unstored = [n for n, i in fields.items() if not i.get("store", True)]
        if not unstored:
            self.skipTest("SaleOrder declares no unstored field to exercise this with")
        self.assertEqual(
            self.controller._resolve_sort_field("SaleOrder", unstored[0]), "created_date"
        )

    async def test_collection_field_is_refused(self):
        """Ordering rows by a one-to-many has no meaning."""
        self.assertEqual(
            self.controller._resolve_sort_field("SaleOrder", "lines"), "created_date"
        )

    async def test_result_is_always_orderable_even_if_the_default_is_not(self):
        """Falls through requested -> default -> id, so a caller's bad default cannot
        put an unusable column into the query either."""
        self.assertEqual(
            self.controller._resolve_sort_field("SaleOrder", "nope", default="also_nope"),
            "id",
        )

    async def test_every_resolved_value_is_accepted_by_order_by(self):
        """The contract that matters: whatever this returns, order_by() must take."""
        SaleOrder = get_model("SaleOrder")
        for requested in ("name", "not_a_field", "name DESC", "lines", None, "   ", "id"):
            resolved = self.controller._resolve_sort_field("SaleOrder", requested)
            # Raises ValidationError if the column is not orderable.
            SaleOrder.filter().order_by(f"{resolved} DESC")


class TestPortalPageResolution(TestCase):
    """`?page=` is untrusted too — `int()` on it raised, turning a truncated link into a
    500, and a negative page made the offset negative so the query failed in the database."""

    @property
    def controller(self):
        return PortalController()

    async def test_a_real_page_is_honoured(self):
        self.assertEqual(self.controller._resolve_page("3"), 3)
        self.assertEqual(self.controller._resolve_page(3), 3)

    async def test_junk_falls_back_to_the_first_page(self):
        for junk in ("abc", "", "  ", "1.5", "9e9", None, [], {}):
            self.assertEqual(self.controller._resolve_page(junk), 1, f"failed for {junk!r}")

    async def test_non_ascii_digits_are_accepted_as_numbers(self):
        """Not a bug worth closing: `int()` accepts any Unicode decimal digit, so an
        Arabic-Indic '٣' yields page 3 — a real page, reached by a real reader. Pinned so
        nobody mistakes it for a hole and rejects it."""
        self.assertEqual(self.controller._resolve_page("٣"), 3)

    async def test_zero_and_negative_are_floored(self):
        """A page below 1 makes the offset negative, which the database refuses."""
        self.assertEqual(self.controller._resolve_page("0"), 1)
        self.assertEqual(self.controller._resolve_page("-5"), 1)


class TestPortalConversationExcludesInternalTrail(TestCase):
    """The portal thread is the conversation with the customer — nothing else.

    Field-change logs ("Payment Terms: None → Immediate Payment", "Record Created") are an
    internal audit trail and a Note is internal by definition. Both were rendered to anyone
    opening a portal document as an internal user, because that branch fetched every Message
    row on the document with no type filter at all.
    """

    async def _seed_thread(self, contact):
        """One row of each type on the same document, authored by the customer so the
        portal-user scoping cannot be what excludes them."""
        Message = get_model("Message")
        for message_type, content in (
            ("Message", "Can you confirm the delivery date?"),
            ("Note", "Customer chased twice — watch this one."),
            ("Tracking", "Payment Terms: None → Immediate Payment"),
        ):
            await Message.create(
                model="SaleOrder",
                document=4242,
                message_type=message_type,
                content=content,
                author=contact.id,
                contacts=[["link", [contact.id]]],
            )

    async def _fetch(self, is_portal_user, contact):
        controller = PortalController()
        return await controller._get_document_messages(
            "SaleOrder", 4242, is_portal_user=is_portal_user, contact=contact
        )

    async def test_only_real_messages_reach_the_portal(self):
        contact = await get_model("Contact").create(name="Portal Thread Customer")
        await self._seed_thread(contact[0])

        for is_portal_user in (True, False):
            messages = await self._fetch(is_portal_user, contact[0])
            types = sorted({m.message_type for m in messages})
            self.assertEqual(
                types,
                ["Message"],
                f"is_portal_user={is_portal_user}: the portal thread carried {types} — a "
                "customer must never be shown the audit trail or an internal note",
            )
            self.assertEqual(len(messages), 1)


class PortalHeroIsDeclaredTest(TestCase):
    """The portal's hero action is DECLARED with `primary`, as in the app's header.

    It used to read a button's `variant: primary` — the second spelling the app retired —
    so a portal view converted to `primary: true` would have rendered every action as a
    plain secondary button, with its hero no longer first. Rendered through the real macro.
    """

    def _render_actions(self, actions):
        import os
        from fullfinity.modules.portal.routes.portal import build_portal_jinja_env

        macros_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "portal_macros.jinja"
        )
        with open(macros_path) as fh:
            macros = fh.read()
        return build_portal_jinja_env().from_string(
            macros + "\n{{ portal_actions(actions, tpl, doc) }}"
        ).render(actions=actions, tpl={"identifier": "probe"}, doc={"id": 1})

    async def test_the_declared_primary_is_the_hero_and_comes_first(self):
        from fullfinity.modules.portal.utils.view_renderer import _is_primary

        self.assertTrue(_is_primary(True, None))
        self.assertFalse(_is_primary(None, None))
        self.assertFalse(_is_primary(False, None))
        html = self._render_actions([
            {"label": "Download", "primary": False, "properties": {}, "link": "/download"},
            {"label": "Accept", "primary": True, "properties": {}, "link": "/accept"},
        ])
        self.assertLess(html.index("Accept"), html.index("Download"))
        accept = html[html.rindex("<a", 0, html.index("Accept")):html.index("Accept")]
        download = html[html.rindex("<a", 0, html.index("Download")):html.index("Download")]
        self.assertIn("portal-btn-primary", accept)
        self.assertIn("portal-btn-secondary", download)


class TestPortalFrame(TestCase):
    """The site chooses the frame around the portal; everything inside it is the same.

    "Website" keeps the site's own header and footer; "App" draws the portal's compact header
    (logo, search, account menu, the way back to the site) and neither of the site's. Asked of
    `portal_frame`, which the website module answers from the Website record."""

    async def _render(self, frame, block="portal_home", **extra):
        from fullfinity.modules.core.routes.web import WebController

        class _Framed(PortalController, WebController):
            async def portal_frame(self, render_context):
                return frame

            async def portal_header_chrome(self, render_context):
                from markupsafe import Markup

                return {"brand": Markup('<a class="site-brand-probe"></a>'),
                        "controls": Markup('<li class="site-controls-probe"></li>')}

        admin = await self.ensure_admin_user()
        self.act_as(admin)
        request = SimpleNamespace(query_params={}, cookies={}, headers={},
                                  url=SimpleNamespace(path="/portal"))
        response = await _Framed()._render_portal_page(request, block, {
            "user": admin, "contact": None, "is_portal_user": False,
            "portal_documents": {}, "current_template": None, **extra})
        return response.body.decode()

    async def test_the_app_frame_draws_the_compact_header_and_no_site_chrome(self):
        html = await self._render("App")
        self.assertIn('data-anchor="portal_app_header"', html)
        self.assertIn('action="/portal/search"', html)
        self.assertNotIn("<footer>", html, "the App frame must not draw the site's footer")

    async def test_the_app_header_takes_the_site_headers_own_controls(self):
        """The brand, language picker, mode switch and account menu are the site header's
        (`portal_header_chrome`), placed inside the compact header — the portal draws no
        copies of its own, which is how they came to look different from the site's."""
        html = await self._render("App")
        header = html[html.index('data-anchor="portal_app_header"'):html.index("</header>")]
        self.assertIn('<a class="site-brand-probe"></a>', header)
        self.assertIn('<li class="site-controls-probe"></li>', header)
        self.assertNotIn("<img", header, "the portal drew a logo of its own")
        self.assertNotIn('data-component="ThemeToggle"', header,
                         "the portal drew a mode switch of its own beside the site's")
        self.assertNotIn('data-component="LanguageSelector"', header)
        self.assertNotIn("dropdown-menu", header, "the portal drew an account menu of its own")

    async def test_the_website_frame_keeps_the_site_chrome(self):
        html = await self._render("Website")
        self.assertNotIn('data-anchor="portal_app_header"', html)
        self.assertIn("<footer>", html)
        # The menu is the same under both frames.
        self.assertIn('id="portal-sidebar"', html)
        self.assertIn('data-component="PortalSidebar"', html)

    async def test_the_search_page_has_one_search_box_in_either_frame(self):
        """Under the App frame the header's box is the portal search and holds the query; the
        page drawing its own as well was two boxes for one search. The site's header has no
        portal search, so under the Website frame the page keeps its own."""
        context = {"current_section": "search", "portal_search_text": "INV-0042", "search_results": []}
        for frame in ("App", "Website"):
            html = await self._render(frame, "portal_search", **context)
            self.assertEqual(html.count('action="/portal/search"'), 1, f"{frame} frame")
            self.assertIn('value="INV-0042"', html, f"{frame} frame lost the query")
        app = await self._render("App", "portal_search", **context)
        self.assertNotIn('data-anchor="portal_search_form"', app)
        self.assertIn('data-component="PortalAppSearch"', app,
                      "on a phone nothing would open the header's box")
