# SPDX-License-Identifier: Apache-2.0
"""
Email Route (inbound mail → record) tests.

Covers EmailRoute.route_inbound: an inbound email addressed to a configured
local-part creates a record in the target model and logs the email as that
record's first collaboration message. Reply-threading onto existing records is
handled separately (by tracking id) and is not exercised here.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


async def registry(name):
    """The ModelRegistry row a route points at — a route names a model by relation."""
    return (await get_model("ModelRegistry").filter(name=name).get()).id


class TestEmailRoute(TestCase):
    async def test_route_creates_record_and_logs_message(self):
        """A matching route creates the target record and logs the email."""
        EmailRoute = get_model("EmailRoute")
        Message = get_model("Message")

        await EmailRoute.create(
            address="leads",
            target_model=await registry("Contact"),
            target_name_field="name",
            active=True,
        )

        route, record = await EmailRoute.route_inbound(
            recipients=["leads@example.com", "someone-else@example.com"],
            sender_email="prospect@acme.com",
            subject="New enquiry",
            body="We would like a quote.",
        )

        self.assertIsNotNone(route)
        self.assertIsNotNone(record)
        self.assertEqual(record.name, "New enquiry")

        # The inbound email is logged as a collaboration message on the new record.
        messages = await Message.filter(model="Contact", document=record.id).all()
        self.assertTrue(
            any(m.content == "We would like a quote." for m in messages),
            "inbound email body should be logged as a collaboration message",
        )

    async def test_no_matching_route_returns_none(self):
        """No active route for any recipient → nothing created."""
        EmailRoute = get_model("EmailRoute")
        route, record = await EmailRoute.route_inbound(
            recipients=["nobody@example.com"],
            sender_email="x@y.com",
            subject="Hi",
            body="",
        )
        self.assertIsNone(route)
        self.assertIsNone(record)

    async def test_inactive_route_not_matched(self):
        """An inactive route is ignored."""
        EmailRoute = get_model("EmailRoute")
        await EmailRoute.create(
            address="archive",
            target_model=await registry("Contact"),
            active=False,
        )
        route, record = await EmailRoute.route_inbound(
            recipients=["archive@example.com"],
            sender_email="x@y.com",
            subject="Hi",
            body="",
        )
        self.assertIsNone(route)
        self.assertIsNone(record)

    async def test_subject_defaults_when_missing(self):
        """A blank subject falls back to a placeholder so the record has a name."""
        EmailRoute = get_model("EmailRoute")
        # An address no shipped module seeds a route for (helpdesk ships `support`).
        await EmailRoute.create(
            address="no-subject-test",
            target_model=await registry("Contact"),
            target_name_field="name",
            active=True,
        )
        route, record = await EmailRoute.route_inbound(
            recipients=["no-subject-test@example.com"],
            sender_email="x@y.com",
            subject="",
            body="help me",
        )
        self.assertIsNotNone(record)
        self.assertEqual(record.name, "(no subject)")

    async def test_a_model_that_keeps_no_records_is_rejected(self):
        """A junction table or a transient model can never hold the record an email makes."""
        from fullfinity.engine.base import ValidationError

        EmailRoute = get_model("EmailRoute")
        Registry = get_model("ModelRegistry")
        for flag in ("is_through_table", "is_transient"):
            target = await Registry.filter(**{flag: True}).first()
            self.assertIsNotNone(target, flag)
            with self.assertRaises(ValidationError):
                await EmailRoute.create(address=f"bogus_{flag}", target_model=target.id)

    async def test_subject_must_go_into_a_text_field(self):
        """`target_name_field` is chosen from the model's text fields; anything else is refused."""
        from fullfinity.engine.base import ValidationError

        EmailRoute = get_model("EmailRoute")
        contact = await registry("Contact")
        for bad in ("no_such_field", "active"):
            with self.assertRaises(ValidationError):
                await EmailRoute.create(
                    address=f"bad_{bad}", target_model=contact, target_name_field=bad,
                )

    async def test_the_model_is_read_through_the_relation(self):
        """The route holds a registry RECORD: its label ("Contact Category") is what the Email
        Routes list shows, and its class name is what inbound mail is created in."""
        from fullfinity.engine.utils import serialize

        EmailRoute = get_model("EmailRoute")
        route = (await EmailRoute.create(
            address="via_relation", target_model=await registry("ContactCategory"),
        ))[0]
        route = await EmailRoute.filter(id=route.id).first()
        await route.fetch_related("target_model")
        self.assertEqual(route.target_model.name, "ContactCategory")
        self.assertEqual(route.target_model.label, "Contact Category")
        row = await serialize(route, ["address", "target_model"])
        self.assertEqual(row["target_model"]["display_name"], "Contact Category")

        _route, record = await EmailRoute.route_inbound(
            ["via_relation@example.com"], "sender@example.com", "Through the relation", "",
        )
        self.assertIsNotNone(record)
        self.assertEqual(record.name, "Through the relation")
        made = await get_model("ContactCategory").filter(id=record.id).first()
        self.assertEqual(made.name, "Through the relation")


class TestInboundAttachments(TestCase):
    """An email that carried a document must not arrive as a subject line alone.

    Attachments never reached the routing gateway, so a customer emailing support with a
    screenshot lost the screenshot — and to them, they sent it.

    Run with:
        ./fullfinity-server -c config.yaml test --module core -k email_route
    """

    async def _route(self, **vals):
        EmailRoute = get_model("EmailRoute")
        return (await EmailRoute.create(
            address=vals.pop("address", "leads"),
            target_model=vals.pop("target_model", None) or await registry("Contact"),
            target_name_field=vals.pop("target_name_field", "name"),
            **vals,
        ))[0]

    async def test_attachments_are_kept_on_the_created_record(self):
        EmailRoute = get_model("EmailRoute")
        Attachment = get_model("Attachment")
        await self._route(address="intake_att")

        _route, record = await EmailRoute.route_inbound(
            ["intake_att@example.com"], "sender@example.com", "A question", "body",
            attachments=[("screenshot.png", b"\x89PNG\r\n")],
        )
        self.assertIsNotNone(record)
        kept = await Attachment.filter(model="Contact", record=record.id).all()
        self.assertEqual([a.name for a in kept], ["screenshot.png"])

    async def test_an_email_with_no_attachments_still_routes(self):
        EmailRoute = get_model("EmailRoute")
        await self._route(address="intake_plain")
        _route, record = await EmailRoute.route_inbound(
            ["intake_plain@example.com"], "sender@example.com", "Just text", "body",
        )
        self.assertIsNotNone(record)


class TestReadAttachmentsRoute(TestCase):
    """A route that reads its attachment hands the whole email to the target model."""

    async def test_a_model_that_cannot_read_mail_is_reported_not_crashed(self):
        """A misconfigured route leaves the mail unread rather than taking the mailbox
        down — one bad route must not stop every later email from being fetched."""
        EmailRoute = get_model("EmailRoute")
        await EmailRoute.create(
            address="bills_nohandler", target_model=await registry("Contact"), read_attachments=True,
        )
        route, record = await EmailRoute.route_inbound(
            ["bills_nohandler@example.com"], "sender@example.com", "Bill", "body",
            attachments=[("bill.pdf", b"%PDF-1.4")],
        )
        self.assertIsNone(route)
        self.assertIsNone(record)

    async def test_the_standard_rule_still_runs_when_the_flag_is_off(self):
        EmailRoute = get_model("EmailRoute")
        await EmailRoute.create(
            address="bills_off", target_model=await registry("Contact"), read_attachments=False,
        )
        _route, record = await EmailRoute.route_inbound(
            ["bills_off@example.com"], "sender@example.com", "Still a subject", "body",
            attachments=[("bill.pdf", b"%PDF-1.4")],
        )
        self.assertIsNotNone(record)
        self.assertEqual(record.name, "Still a subject")


class TestEmailRouteTargetModelMigration(TestCase):
    """`complex` fixture: EmailRoute.target_model typed class name -> ModelRegistry record.

    Rebuilds the pre-upgrade shape — the old VARCHAR column beside the new FK, the FK still
    empty as the additive pass leaves it — and runs the hook on it.
    """

    async def test_class_names_become_registry_records_and_strays_are_deleted(self):
        from fullfinity.modules.core.migrations import email_route_target_model_to_registry

        EmailRoute = get_model("EmailRoute")
        conn = self.env.conn
        contact_id = await registry("Contact")
        kept = (await EmailRoute.create(address="mig_kept", target_model=contact_id))[0]
        stray = (await EmailRoute.create(address="mig_stray", target_model=contact_id))[0]

        await self.execute_ddl('ALTER TABLE "emailroute" ADD COLUMN IF NOT EXISTS "target_model" varchar(100)')
        await self.execute_ddl('ALTER TABLE "emailroute" ALTER COLUMN "target_model_id" DROP NOT NULL')
        try:
            await conn.execute(
                'UPDATE "emailroute" SET target_model = $1, target_model_id = NULL WHERE id = $2',
                "Contact", kept.id,
            )
            await conn.execute(
                'UPDATE "emailroute" SET target_model = $1, target_model_id = NULL WHERE id = $2',
                "NoSuchModel", stray.id,
            )

            await email_route_target_model_to_registry(self.env)

            # Read the ROWS: the hook is raw SQL the ORM cache knows nothing about.
            row = await conn.fetchrow('SELECT target_model_id FROM "emailroute" WHERE id = $1', kept.id)
            self.assertEqual(row["target_model_id"], contact_id)
            gone = await conn.fetchrow('SELECT 1 FROM "emailroute" WHERE id = $1', stray.id)
            self.assertIsNone(gone, "a route naming no loaded model could never route; it is deleted")
            old = await conn.fetchrow(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'emailroute' AND column_name = 'target_model'"
            )
            self.assertIsNone(old, "the typed-name column is dropped")

            # A second run (and a fresh database) is a clean no-op.
            await email_route_target_model_to_registry(self.env)
            row = await conn.fetchrow('SELECT target_model_id FROM "emailroute" WHERE id = $1', kept.id)
            self.assertEqual(row["target_model_id"], contact_id)
        finally:
            await self.execute_ddl('ALTER TABLE "emailroute" DROP COLUMN IF EXISTS "target_model"')
            await self.execute_ddl('ALTER TABLE "emailroute" ALTER COLUMN "target_model_id" SET NOT NULL')


class TestEmailRouteAcrossCompanies(TestCase):
    """Two companies, each with a `helpme` route (an address nothing ships, so the helpdesk's
    own `support` route cannot interfere). Routing used to take whichever route sorted
    first, so one company's support mail was filed in the other's — silently."""

    async def setUp(self):
        await super().setUp()
        Company = get_model("Company")
        self.a = (await Company.create(name="Route Co A"))[0]
        self.b = (await Company.create(name="Route Co B"))[0]
        self.contact = await registry("Contact")

    async def _route(self, address, company):
        return (await get_model("EmailRoute").create(
            address=address, target_model=self.contact, target_name_field="name",
            active=True, company=company.id))[0]

    async def _send(self, to, company_id=None):
        return await get_model("EmailRoute").route_inbound(
            recipients=[to], sender_email="customer@example.com", subject="Help",
            body="It broke.", company_id=company_id)

    async def test_a_companys_mailbox_uses_its_own_route(self):
        await self._route("helpme", self.a)
        mine = await self._route("helpme", self.b)
        route, _record = await self._send("helpme@b.example", company_id=self.b.id)
        self.assertEqual(route.id, mine.id)

    async def test_a_companys_mailbox_never_takes_another_companys_route(self):
        await self._route("helpme", self.a)
        route, record = await self._send("helpme@b.example", company_id=self.b.id)
        self.assertIsNone(route)
        self.assertIsNone(record)

    async def test_a_shared_mailbox_does_not_guess_between_companies(self):
        await self._route("helpme", self.a)
        await self._route("helpme", self.b)
        route, record = await self._send("helpme@b.example")
        self.assertIsNone(route, "filed under one company's route when two matched")
        self.assertIsNone(record)

    async def test_full_addresses_tell_companies_apart_in_a_shared_mailbox(self):
        await self._route("helpme@a.example", self.a)
        theirs = await self._route("helpme@b.example", self.b)
        route, _record = await self._send("Helpme@B.example")
        self.assertEqual(route.id, theirs.id)

    async def test_a_companys_route_wins_over_a_shared_one(self):
        shared = (await get_model("EmailRoute").create(
            address="helpme", target_model=self.contact, target_name_field="name", active=True))[0]
        own = await self._route("helpme", self.b)
        route, _record = await self._send("helpme@b.example")
        self.assertEqual(route.id, own.id)
        self.assertNotEqual(route.id, shared.id)

    async def test_a_full_address_wins_over_a_bare_one(self):
        await self._route("helpme", self.a)
        exact = await self._route("helpme@b.example", self.b)
        route, _record = await self._send("helpme@b.example")
        self.assertEqual(route.id, exact.id)

    async def test_a_clash_tells_the_user_to_write_full_addresses(self):
        mine = await self._route("helpme", self.a)
        await self._route("helpme", self.b)
        mine = await get_model("EmailRoute").filter(id=mine.id).first()
        self.assertIn("Route Co B", mine.conflict)
        self.assertIn("full address", mine.conflict)

    async def test_a_full_address_route_has_no_clash(self):
        mine = await self._route("helpme@a.example", self.a)
        await self._route("helpme", self.b)
        mine = await get_model("EmailRoute").filter(id=mine.id).first()
        self.assertFalse(mine.conflict)
