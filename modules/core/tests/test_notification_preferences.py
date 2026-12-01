# SPDX-License-Identifier: Apache-2.0
"""How a person hears about a record's messages: their everywhere-default (`User.notify_by`,
set on Preferences) and a per-record override set from the record's People panel.

- Email default → emailed and in the inbox; In App default → inbox only.
- A record override wins for that record only: Email / In App / Never ("Never" = no email,
  no inbox row, no toast, no push — also for an emailed reply that lands on the record).
- Choosing your own default removes the override, so the record follows the default again.
- A message whose whole audience prefers In App still posts (it used to raise "No email
  recipients found").
- Also the fixture for ledger entry 45 (`move_notification_defaults_to_users`).

Run: ./fullfinity-server -c config.yaml test --module core -k test_notification_preferences
"""

import uuid
from unittest import mock

from fullfinity.engine.base import get_model, ValidationError, MissingError, AccessError
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import move_notification_defaults_to_users


class NotificationPreferenceBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        admin = await cls.ensure_admin_user()
        await admin.fetch_related("contact")
        cls.author = admin.contact

    async def _person(self, **vals):
        User = get_model("User")
        email = f"np-{uuid.uuid4().hex[:8]}@example.com"
        await User.create(name="Notify Person", email=email, **vals)
        user = await User.filter(email=email).prefetch_related("contact").first()
        return user, user.contact

    async def _followed_record(self, *contacts):
        doc = await get_model("Contact").create(name=f"Followed {uuid.uuid4().hex[:6]}")
        await doc.update(followers=[["link", [c.id for c in contacts]]])
        return doc

    async def _post(self, doc):
        """Post a message on `doc`; returns (message, emailed addresses)."""
        sent = []

        async def fake_send_email(*args, **kwargs):
            sent.extend(kwargs.get("contact_emails") or [])

        Message = get_model("Message")
        with mock.patch.object(get_model("OutgoingMailServer"), "send_email", fake_send_email):
            msg = await Message.create_message(
                body="status update", subject="", author=self.author,
                message_type="Message", model="Contact", document=doc.id,
                contacts=[], attachments=[], send=True,
            )
        return msg, set(sent)

    async def _inboxed(self, msg, contact):
        return await get_model("FkMessageNotifiedContact").filter(message=msg.id, contact=contact.id).count() == 1


class TestDelivery(NotificationPreferenceBase):
    async def test_email_default_is_emailed_and_inboxed(self):
        user, contact = await self._person()
        self.assertEqual(user.notify_by, "Email")
        msg, emailed = await self._post(await self._followed_record(contact))
        self.assertIn(contact.email, emailed)
        self.assertTrue(await self._inboxed(msg, contact))

    async def test_in_app_default_is_inboxed_not_emailed(self):
        _, email_contact = await self._person()
        _, app_contact = await self._person(notify_by="In App")
        msg, emailed = await self._post(await self._followed_record(email_contact, app_contact))
        self.assertNotIn(app_contact.email, emailed)
        self.assertIn(email_contact.email, emailed)
        self.assertTrue(await self._inboxed(msg, app_contact))

    async def test_record_override_wins_for_that_record_only(self):
        user, contact = await self._person()
        noisy = await self._followed_record(contact)
        quiet = await self._followed_record(contact)
        self.act_as(user)
        await get_model("NotificationPreference").set_for_record("Contact", noisy.id, "In App")

        _, emailed = await self._post(noisy)
        self.assertNotIn(contact.email, emailed, "the override must stop email on THIS record")
        _, emailed = await self._post(quiet)
        self.assertIn(contact.email, emailed, "and only on this record")

    async def test_override_can_ask_for_email_against_an_in_app_default(self):
        user, contact = await self._person(notify_by="In App")
        doc = await self._followed_record(contact)
        self.act_as(user)
        await get_model("NotificationPreference").set_for_record("Contact", doc.id, "Email")
        _, emailed = await self._post(doc)
        self.assertIn(contact.email, emailed)

    async def test_never_means_no_email_and_no_inbox(self):
        user, contact = await self._person()
        _, other = await self._person()
        doc = await self._followed_record(contact, other)
        self.act_as(user)
        await get_model("NotificationPreference").set_for_record("Contact", doc.id, "Never")
        msg, emailed = await self._post(doc)
        self.assertNotIn(contact.email, emailed)
        self.assertFalse(await self._inboxed(msg, contact))
        self.assertTrue(await self._inboxed(msg, other))

    async def test_never_also_mutes_an_emailed_reply(self):
        user, contact = await self._person()
        _, other = await self._person()
        doc = await self._followed_record(contact, other)
        self.act_as(user)
        await get_model("NotificationPreference").set_for_record("Contact", doc.id, "Never")
        reply = await get_model("Message").create(
            content="inbound reply", model="Contact", document=doc.id, message_type="Message",
        )
        await reply.set_notified_contacts_from_email("Contact", doc.id, "someone@outside.example")
        self.assertFalse(await self._inboxed(reply, contact))
        self.assertTrue(await self._inboxed(reply, other))

    async def test_an_all_in_app_audience_still_accepts_a_message(self):
        _, contact = await self._person(notify_by="In App")
        msg, emailed = await self._post(await self._followed_record(contact))
        self.assertEqual(emailed, set())
        self.assertTrue(await self._inboxed(msg, contact))


class TestRecordSetting(NotificationPreferenceBase):
    async def test_unset_record_shows_the_default(self):
        user, contact = await self._person(notify_by="In App")
        doc = await self._followed_record(contact)
        self.act_as(user)
        setting = await get_model("NotificationPreference").for_record("Contact", doc.id)
        self.assertEqual(setting, {"preference": "In App", "default": "In App", "overridden": False})

    async def test_choosing_the_default_removes_the_override(self):
        user, contact = await self._person()
        doc = await self._followed_record(contact)
        Pref = get_model("NotificationPreference")
        self.act_as(user)
        setting = await Pref.set_for_record("Contact", doc.id, "Never")
        self.assertEqual(setting, {"preference": "Never", "default": "Email", "overridden": True})
        setting = await Pref.set_for_record("Contact", doc.id, "Email")
        self.assertFalse(setting["overridden"])
        self.assertEqual(await Pref.filter(user=user.id, model="Contact", document=doc.id).count(), 0)

    async def test_changing_the_default_moves_records_that_follow_it(self):
        user, contact = await self._person()
        followed = await self._followed_record(contact)
        pinned = await self._followed_record(contact)
        Pref = get_model("NotificationPreference")
        self.act_as(user)
        await Pref.set_for_record("Contact", pinned.id, "Never")
        await user.update(notify_by="In App")
        self.assertEqual((await Pref.for_record("Contact", followed.id))["preference"], "In App")
        self.assertEqual((await Pref.for_record("Contact", pinned.id))["preference"], "Never")

    async def test_unknown_choice_is_refused(self):
        user, contact = await self._person()
        doc = await self._followed_record(contact)
        self.act_as(user)
        with self.assertRaises(ValidationError):
            await get_model("NotificationPreference").set_for_record("Contact", doc.id, "Pigeon")

    async def test_missing_record_is_refused(self):
        user, _ = await self._person()
        self.act_as(user)
        with self.assertRaises(MissingError):
            await get_model("NotificationPreference").set_for_record("Contact", 987654321, "Never")

    async def test_a_preference_must_name_a_record(self):
        user, _ = await self._person()
        with self.assertRaises(ValidationError):
            await get_model("NotificationPreference").create(user=user.id, preference="Never")

    async def test_nobody_can_set_someone_elses_preference(self):
        victim, contact = await self._person()
        doc = await self._followed_record(contact)
        async with self.act_as_role("core_internal"):
            with self.assertRaises(AccessError):
                await get_model("NotificationPreference").create(
                    user=victim.id, model="Contact", document=doc.id, preference="Never",
                )

    async def test_routes_answer_for_the_signed_in_user(self):
        from fullfinity.modules.core.routes.message import MessageController

        user, contact = await self._person()
        doc = await self._followed_record(contact)
        self.act_as(user)
        ctrl = MessageController(request=None)
        result = await ctrl.set_record_notification(None, {"model": "Contact", "document": doc.id, "preference": "In App"})
        self.assertEqual(result["preference"], "In App")
        result = await ctrl.record_notification(None, {"model": "Contact", "document": doc.id})
        self.assertTrue(result["overridden"])


class TestPreferencesScreen(NotificationPreferenceBase):
    async def test_profile_saves_the_default(self):
        user, _ = await self._person()
        self.act_as(user)
        Profile = get_model("UserProfile")
        profile = Profile(**await Profile._default_get({}))
        self.assertEqual(profile.notify_by, "Email")
        profile.notify_by = "In App"
        await profile.action_save()
        self.assertEqual((await get_model("User").filter(id=user.id).first()).notify_by, "In App")


class TestMigrationMovesDefaultsToUsers(NotificationPreferenceBase):
    async def test_default_rows_become_the_user_field(self):
        """Ledger entry 45. Rows are written raw: they are exactly what the model now refuses."""
        conn = type(self).env.conn
        email_user, _ = await self._person(notify_by="In App")
        never_user, _ = await self._person()
        keep_user, contact = await self._person()
        doc = await self._followed_record(contact)

        async def row(user, model, document, pref):
            await conn.execute(
                "INSERT INTO notificationpreference (user_id, model, document, preference, created_date) "
                "VALUES ($1, $2, $3, $4, now())",
                user.id, model, document, pref,
            )

        await row(email_user, None, None, "Email")
        await row(never_user, None, None, "Never")
        await row(keep_user, "Contact", None, "Never")          # per-model tier: dropped
        await row(keep_user, "Contact", doc.id, "Never")        # real override: kept
        await row(email_user, "Contact", doc.id, "Email")       # equals new default: dropped

        await move_notification_defaults_to_users(type(self).env)

        async def notify_by(user):
            return await conn.fetchval("SELECT notify_by FROM sysuser WHERE id = $1", user.id)

        self.assertEqual(await notify_by(email_user), "Email")
        self.assertEqual(await notify_by(never_user), "In App", "Never is not an everywhere-default")
        rows = await conn.fetch(
            "SELECT user_id, model, document, preference FROM notificationpreference WHERE user_id = ANY($1::int[])",
            [email_user.id, never_user.id, keep_user.id],
        )
        self.assertEqual(
            [(r["user_id"], r["model"], r["document"], r["preference"]) for r in rows],
            [(keep_user.id, "Contact", doc.id, "Never")],
        )


class TestMentionInANote(NotificationPreferenceBase):
    """A Log Note is not sent, so it used to notify nobody — including the colleague it
    @mentioned, who had been named precisely to get their attention."""

    async def _note(self, doc, body):
        sent = []

        async def fake_send_email(*args, **kwargs):
            sent.extend(kwargs.get("contact_emails") or [])

        Message = get_model("Message")
        with mock.patch.object(get_model("OutgoingMailServer"), "send_email", fake_send_email):
            msg = await Message.create_message(
                body=body, subject="", author=self.author,
                message_type="Note", model="Contact", document=doc.id,
                contacts=[], attachments=[], send=False,
            )
        return msg, set(sent)

    async def test_the_mentioned_colleague_is_notified(self):
        user, contact = await self._person()
        _, follower = await self._person()
        customer = (await get_model("Contact").create(name="Outside Co", email=f"oc-{uuid.uuid4().hex[:6]}@example.com"))[0]
        doc = await self._followed_record(follower, customer)

        msg, emailed = await self._note(doc, f"please check this @[{user.id}]")

        self.assertTrue(await self._inboxed(msg, contact), "the mentioned colleague got no notification")
        self.assertIn(contact.email, emailed, "their preference is Email, so they are emailed too")
        # A note stays internal: followers who were not mentioned, and above all the
        # customer, hear nothing.
        self.assertFalse(await self._inboxed(msg, follower))
        self.assertNotIn(follower.email, emailed)
        self.assertNotIn(customer.email, emailed)
        self.assertFalse(await self._inboxed(msg, customer))

    async def test_in_app_preference_is_not_emailed(self):
        user, contact = await self._person(notify_by="In App")
        doc = await self._followed_record()
        msg, emailed = await self._note(doc, f"fyi @[{user.id}]")
        self.assertTrue(await self._inboxed(msg, contact))
        self.assertNotIn(contact.email, emailed)

    async def test_a_note_without_a_mention_notifies_nobody(self):
        _, follower = await self._person()
        doc = await self._followed_record(follower)
        msg, emailed = await self._note(doc, "just for the record")
        self.assertFalse(await self._inboxed(msg, follower))
        self.assertEqual(emailed, set())

    async def test_a_mentioned_portal_login_is_not_reached(self):
        """A note is internal. Mentioning a customer who has a portal login must not deliver
        the note to them by inbox or email."""
        customer = (await get_model("Contact").create(
            name="Portal Pat", email=f"pp-{uuid.uuid4().hex[:6]}@example.com", entity_type="Person",
        ))[0]
        await customer.action_create_portal_account()
        account = await get_model("User").filter(contact=customer.id).first()
        doc = await self._followed_record()
        msg, emailed = await self._note(doc, f"ask @[{account.id}] about it")
        self.assertFalse(await self._inboxed(msg, customer))
        self.assertNotIn(customer.email, emailed)
