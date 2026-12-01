# SPDX-License-Identifier: Apache-2.0
"""Demo data never leaves a message waiting to be delivered.

Demo records are fiction addressed to real-looking parties — `info@pinnacle-design.com`,
`enquiries@aurora-consulting.co.uk` are real domains — and loading them runs the real lifecycle:
a demo helpdesk ticket queues its reply, a demo subscription its dunning email, a campaign its
sends, the Sign seeder its signature requests and completion notices (to the System user's bare
`system` address too). Demo databases are also the ones made most often — scratch, crawl,
load-test and screenshot databases, and the public demo's per-visitor copies — and any server
with a real mail key that ran their jobs delivered the backlog. It shipped as phishing-looking
"Signature requested: Mutual NDA — …" mail from our own domain, peaking near a thousand a day,
sent by a development machine's scheduler through its SendGrid key. Nothing errored anywhere:
the seed and the delivery both succeeded, and each database was dropped afterwards.

So every module install and update on a demo database withholds what it queued
(`Module._demo_mail_floor` / `_withhold_demo_mail`), and the `data` ledger entry
`core.migrations.withhold_demo_mail_backlog` (id 56) settles the backlog left before that —
this file is that entry's fixture.

The test database is installed with demo data for every module, so the first test sees exactly
what a fresh demo database holds before anyone has touched it.

Run with:
    ./fullfinity-server -c config.yaml test -k test_demo_data_sends_no_mail
"""
import json
from unittest import mock

from fullfinity.engine.base import Q, get_model
from fullfinity.engine.middleware import get_param
from fullfinity.engine import testing
from fullfinity.engine.testing import TestCase

from fullfinity.modules.core.migrations import withhold_demo_mail_backlog


async def _queued(subject, *recipients):
    return (await get_model("Message").create(
        name=subject, content="<p>x</p>", delivery_channel="Email", direction="Outbound",
        message_type="Message", recipients=json.dumps(list(recipients)),
        email_layout="Branded", send_state="Queued",
    ))[0]


async def _state(message):
    return (await get_model("Message").filter(id=message.id).get()).send_state


class TestDemoDataSendsNoMail(TestCase):
    async def _require_demo(self):
        if await get_param("demo") != "true":
            self.skipTest("This database was installed without demo data.")

    async def test_a_demo_install_leaves_nothing_queued(self):
        await self._require_demo()
        # What the send cron would pick up: queued, or failed with a retry still due. A Failed
        # message with no retry time is final (a demo SMS shows a carrier rejection that way).
        pending = await get_model("Message").filter(
            Q(direction="Outbound")
            & (Q(send_state__in=["Queued", "Sending"])
               | (Q(send_state="Failed") & Q(next_retry_at__neq=None)))
        ).all()
        if pending:
            listed = "\n".join(f"  {m.name!r} -> {m.recipients} [{m.delivery_channel} {m.send_state} "
                f"{m.model}/{m.document} id={m.id} scheduled={m.scheduled_at}]" for m in pending)
            raise AssertionError(
                "Installing demo data left outbound messages waiting to be delivered. A demo "
                "database is copied for every demo visitor, so each one is sent once per copy, "
                "to real addresses:\n" + listed
            )

    async def test_the_demo_flows_still_ran(self):
        """Withheld, not skipped: the seeders still exercise the real send paths, so a demo
        shows sent signature requests and answered tickets."""
        if not testing.FULL_INSTALL:
            self.skipTest("Needs the whole product: the seeders that send are in other apps.")
        await self._require_demo()
        withheld = await get_model("Message").filter(
            direction="Outbound", send_state="Withheld",
        ).count()
        self.assertGreater(withheld, 0, "No demo email was produced at all — did the seeds run?")

    async def test_the_backlog_is_withheld_and_real_mail_is_not(self):
        await self._require_demo()
        demo = await get_model("Contact").filter(identifier="demo_customer_pinnacle_design").first()
        if demo is None or not demo.email:
            self.skipTest("The demo contact this test addresses is not seeded.")
        backlog = await _queued("Signature requested: Mutual NDA — Pinnacle Design", demo.email)
        to_system = await _queued("Completed: Employment Offer — Aurora Consulting", "system")
        real = await _queued("Your quote", "someone@customer.test")
        mixed = await _queued("Your quote", demo.email, "someone@customer.test")

        await withhold_demo_mail_backlog(mock.Mock(db_name="test"))

        self.assertEqual("Withheld", await _state(backlog))
        self.assertEqual("Withheld", await _state(to_system))
        # Anyone real among the recipients keeps the message: it may be someone's real email.
        self.assertEqual("Queued", await _state(real))
        self.assertEqual("Queued", await _state(mixed))

        # Idempotent.
        await withhold_demo_mail_backlog(mock.Mock(db_name="test"))
        self.assertEqual("Queued", await _state(real))

    async def test_a_database_without_demo_data_is_left_alone(self):
        backlog = await _queued("Signature requested: Mutual NDA — Pinnacle Design", "system")
        with mock.patch(
            "fullfinity.engine.middleware.get_param", new=mock.AsyncMock(return_value=None)
        ):
            await withhold_demo_mail_backlog(mock.Mock(db_name="test"))
        self.assertEqual("Queued", await _state(backlog))
