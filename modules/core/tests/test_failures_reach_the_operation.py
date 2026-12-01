# SPDX-License-Identifier: Apache-2.0
"""A failure inside an operation fails the operation — or, where the work is a batch of
independent units, fails THAT unit cleanly — instead of being logged and dropped.

Each case here used to report success without its work:

- a module hook that raised was logged, and the install/update carried on as if it had run
  (invoicing "installed" with no journals);
- a model whose stored values could not be recomputed during an update kept the old
  calculation's answers, with only a progress line saying so;
- a mail reader that created its record and then failed left the half-made record behind
  while the mail went back to unread — a duplicate bill on every fetch;
- an attachment that could not be stored was dropped, the record created without it and the
  mail marked read: the document gone for good;
- one broken mailbox stopped the incoming-mail cron for every server after it.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_failures_reach_the_operation
"""

import os
import sys
import tempfile
import uuid
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.records import RecordList
from fullfinity.engine.testing import TestCase


class TestModuleHooksRaise(TestCase):
    """A hook is part of the module operation, so its failure is the operation's failure."""

    def _module_with_hooks(self, source: str):
        root = tempfile.mkdtemp(prefix="ff_hook_probe_")
        name = f"zz_hook_probe_{uuid.uuid4().hex[:8]}"
        os.makedirs(os.path.join(root, name))
        with open(os.path.join(root, name, "__init__.py"), "w") as f:
            f.write(source)
        self.addCleanup(sys.modules.pop, name, None)
        return get_model("Module")(name=name, identifier=name, path=os.path.join(root, name))

    async def test_a_hook_that_raises_fails_the_operation(self):
        module = self._module_with_hooks(
            "async def post_install():\n    raise RuntimeError('the hook broke')\n"
        )
        with self.assertRaises(RuntimeError):
            await module.execute_hooks("post_install")

    async def test_a_hook_whose_own_import_is_missing_fails_the_operation(self):
        """Only the module's OWN package being absent means "no hooks"; a hook that imports
        something missing is broken, and was swallowed as if it had no hooks at all."""
        module = self._module_with_hooks(
            "async def post_update():\n    import zz_no_such_package_anywhere  # noqa\n"
        )
        with self.assertRaises(ModuleNotFoundError):
            await module.execute_hooks("post_update")

    async def test_a_module_without_hooks_is_still_fine(self):
        module = self._module_with_hooks("VALUE = 1\n")
        await module.execute_hooks("post_install")  # no such hook defined: nothing to run
        missing = get_model("Module")(
            name="zz_absent", identifier="zz_absent",
            path=os.path.join(tempfile.gettempdir(), f"zz_absent_{uuid.uuid4().hex[:8]}"),
        )
        await missing.execute_hooks("post_install")  # no package at all: nothing to run


class TestRecomputeRaises(TestCase):
    async def test_a_model_that_cannot_be_recomputed_fails_the_update(self):
        async def broken(self, *args, **kwargs):
            raise RuntimeError("the calculation broke")

        with patch.object(RecordList, "hydrate_calculated_fields", broken):
            with self.assertRaises(RuntimeError):
                await get_model("Module")(name="core", identifier="core").recompute_stored_fields()


class InboundMailBase(TestCase):
    async def _route(self, address, **vals):
        return (await get_model("EmailRoute").create(
            address=address,
            target_model=(await get_model("ModelRegistry").filter(name="Contact").get()).id,
            target_name_field="name", **vals,
        ))[0]


class TestMailReaderLeavesNothingBehind(InboundMailBase):
    async def test_a_reader_that_fails_after_creating_its_record_leaves_no_record(self):
        Contact = get_model("Contact")
        marker = f"half-made {uuid.uuid4().hex[:8]}"
        route = await self._route(f"bills_{uuid.uuid4().hex[:6]}", read_attachments=True)

        # Patched onto the class after it was built, so it is called without `cls`.
        async def reader(**kwargs):
            await Contact.create(name=marker)
            raise RuntimeError("could not read the attachment")

        with patch.object(Contact, "create_from_email", reader, create=True):
            got_route, record = await get_model("EmailRoute").route_inbound(
                [f"{route.address}@example.com"], "vendor@example.com", "Bill", "body",
                attachments=[("bill.pdf", b"%PDF-1.4")],
            )
        self.assertIsNone(record)
        self.assertEqual(await Contact.filter(name=marker).count(), 0,
                         "the failed reader's half-made record survived — the next fetch makes another")


class TestLostAttachmentIsNotSilent(InboundMailBase):
    async def test_an_attachment_that_cannot_be_stored_fails_the_email(self):
        Attachment = get_model("Attachment")
        address = f"intake_{uuid.uuid4().hex[:6]}"
        await self._route(address)

        async def refuse(*args, **kwargs):
            raise RuntimeError("storage refused the file")

        with patch.object(Attachment, "create_from_file", refuse):
            with self.assertRaises(RuntimeError):
                await get_model("EmailRoute").route_inbound(
                    [f"{address}@example.com"], "sender@example.com", "Screenshot", "body",
                    attachments=[("screenshot.png", b"\x89PNG\r\n")],
                )


class _FakeImap:
    """Two unread emails; records the flags the fetch leaves on each."""

    def __init__(self, messages):
        self.messages = messages
        self.unseen_again = []

    def select(self, folder):
        return "OK", [b""]

    def search(self, charset, criterion):
        return "OK", [b" ".join(str(i).encode() for i in range(1, len(self.messages) + 1))]

    def fetch(self, email_id, parts):
        return "OK", [(b"", self.messages[int(email_id) - 1])]

    def store(self, email_id, op, flag):
        if op == "-FLAGS":
            self.unseen_again.append(int(email_id))

    def logout(self):
        pass


def _mail(to, subject, attachment_name):
    from email.mime.application import MIMEApplication
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    msg = MIMEMultipart()
    msg["From"] = "sender@example.com"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{uuid.uuid4().hex}@example.com>"
    msg.attach(MIMEText("body"))
    part = MIMEApplication(b"file-bytes", Name=attachment_name)
    part["Content-Disposition"] = f'attachment; filename="{attachment_name}"'
    msg.attach(part)
    return msg.as_bytes()


class TestFetchIsolatesEachEmail(InboundMailBase):
    async def test_a_failing_email_is_undone_and_left_unread_while_the_rest_arrive(self):
        Contact = get_model("Contact")
        Attachment = get_model("Attachment")
        address = f"inbox_{uuid.uuid4().hex[:6]}"
        await self._route(address)
        good, bad = f"good {uuid.uuid4().hex[:6]}", f"bad {uuid.uuid4().hex[:6]}"
        imap = _FakeImap([
            _mail(f"{address}@example.com", good, "fine.pdf"),
            _mail(f"{address}@example.com", bad, "refused.pdf"),
        ])
        server = (await get_model("IncomingMailServer").create(
            name="Probe mailbox", server="imap.example.com"))[0]
        original = Attachment.create_from_file

        async def picky(data, filename, *args, **kwargs):
            if filename == "refused.pdf":
                raise RuntimeError("storage refused the file")
            return await original(data, filename, *args, **kwargs)

        async def open_fake(self):
            return imap

        with patch.object(type(server), "_open_imap_connection", open_fake), \
                patch.object(Attachment, "create_from_file", picky):
            result = await server.fetch_emails()

        self.assertEqual(await Contact.filter(name=good).count(), 1)
        self.assertEqual(await Contact.filter(name=bad).count(), 0,
                         "the failed email's record survived without its attachment")
        self.assertEqual(imap.unseen_again, [2], "the failed email must go back to unread")
        self.assertEqual(result["color"], "orange")


class TestOneBrokenMailboxDoesNotStopTheOthers(TestCase):
    async def test_every_server_is_fetched_even_after_one_fails(self):
        Server = get_model("IncomingMailServer")
        broken = (await Server.create(name="Broken mailbox", server="imap.broken.example"))[0]
        healthy = (await Server.create(name="Healthy mailbox", server="imap.ok.example"))[0]
        fetched = []

        async def fetch(self, folder="inbox", limit=10):
            if self.id == broken.id:
                raise RuntimeError("authentication failed")
            fetched.append(self.id)

        with patch.object(Server, "fetch_emails", fetch):
            await Server.fetch_emails_from_all_servers()
        self.assertIn(healthy.id, fetched, "a broken mailbox stopped the fetch for the others")
