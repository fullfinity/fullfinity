# SPDX-License-Identifier: Apache-2.0
"""Giving an existing contact a login, and the invitation that follows.

Three things went wrong the first time a portal account was created by hand, and each is
pinned here because none of them announced itself:

  1. The invitation arrived as "Portal User <admin@…>" — the RECIPIENT'S name in the From
     line — because credential mail named the invitee as its own author.
  2. `User.create(contact=…)` manufactured a SECOND contact and linked that instead, so the
     account was attached to an empty duplicate rather than the customer's real record.
  3. The new account authenticated but arrived with no groups and no company scope: it is
     the cached access registry, not the row, that a request reads, and nothing on the
     create path moved the registry's version. Every company-scoped read then returned
     nothing, which surfaced far away as a shop cart failing on its not-null pricelist.

Run: ./fullfinity-server -c config.yaml test --module core -k portal_account
"""

import json

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


class PortalAccountTestBase(TestCase):
    async def setUp(self):
        self.Contact = get_model("Contact")
        self.User = get_model("User")
        self.Message = get_model("Message")

    async def make_contact(self, name, email):
        return (await self.Contact.create(name=name, email=email, entity_type="Person"))[0]

    async def invites_for(self, user):
        """The queued credential emails addressed to this user."""
        return await self.Message.filter(tracking_identifier=f"user_{user.id}_invite").all()


class TestCredentialMailIsAuthorless(PortalAccountTestBase):
    async def test_the_invite_names_no_author(self):
        """An author is what puts a name in the From line — and here the only candidate is
        the person being written TO, which reads as if they emailed themselves."""
        contact = await self.make_contact("Jordan Reyes", "jordan.reyes@example.com")
        user = (await self.User.create(name="Jordan Reyes", email=contact.email, contact=contact.id))[0]

        await user.send_invite()

        invites = await self.invites_for(user)
        self.assertEqual(len(invites), 1, "the invitation was not queued")
        self.assertIsNone(
            invites[0].author_id,
            "credential mail carries an author, so it sends under the recipient's own name",
        )

    async def test_the_invite_and_the_reset_name_the_company_and_the_link_lifetime(self):
        """A credential email that names no company reads like phishing; and the validity it
        states is the token's real lifetime."""
        from datetime import datetime, timedelta

        contact = await self.make_contact("Ana Lima", "ana.lima@example.com")
        user = (await self.User.create(name="Ana Lima", email=contact.email, contact=contact.id))[0]
        await user.fetch_related("default_company")
        company = user.default_company.name

        await user.send_invite()
        invite = (await self.invites_for(user))[0]
        self.assertEqual(invite.name, f"Your account at {company}")
        self.assertIn("Hello Ana Lima,", invite.content)
        self.assertIn("The link is valid for 7 days.", invite.content)
        expiry = (await self.User.filter(id=user.id).first()).reset_token_expiry
        self.assertLess(abs(expiry.replace(tzinfo=None) - datetime.utcnow() - timedelta(days=7)), timedelta(minutes=5))

        await user.reset_password()
        reset = (await self.Message.filter(tracking_identifier=f"user_{user.id}_reset").all())[0]
        self.assertEqual(reset.name, f"Reset your password for {company}")
        self.assertIn("The link is valid for 24 hours.", reset.content)
        self.assertIn("your password will not change", reset.content)

    async def test_the_body_carries_the_token_link(self):
        contact = await self.make_contact("Sam Okafor", "sam.okafor@example.com")
        user = (await self.User.create(name="Sam Okafor", email=contact.email, contact=contact.id))[0]

        await user.send_invite()

        body = (await self.invites_for(user))[0].content
        self.assertTrue(user.reset_token, "no token was issued, so the link cannot work")
        import re

        match = re.search(r"/reset-password\?token=([A-Za-z0-9_\-]+)", body)
        self.assertIsNotNone(match, "the invite carries no set-password link")
        # The link carries the token; the user row holds only its digest.
        self.assertNotEqual(match.group(1), user.reset_token, "the token is stored in clear")
        self.assertEqual(self.User._reset_token_digest(match.group(1)), user.reset_token)


class TestUserCreateKeepsTheGivenContact(PortalAccountTestBase):
    async def test_an_explicit_contact_is_linked_not_duplicated(self):
        contact = await self.make_contact("Ada Bright", "ada.bright@example.com")
        before = await self.Contact.filter(email="ada.bright@example.com").count()

        user = (await self.User.create(name="Ada Bright", email=contact.email, contact=contact.id))[0]

        self.assertEqual(user.contact_id, contact.id)
        self.assertEqual(
            await self.Contact.filter(email="ada.bright@example.com").count(),
            before,
            "a second contact was minted, splitting this customer's history in two",
        )

    async def test_a_user_created_without_one_still_gets_a_contact(self):
        user = (await self.User.create(name="Rae Lin", email="rae.lin@example.com"))[0]
        self.assertIsNotNone(user.contact_id)


class TestNewUsersReachTheAccessRegistry(PortalAccountTestBase):
    async def test_a_new_user_has_company_scope_immediately(self):
        """Absent from the registry, a live request reads this user as belonging to no
        company at all — and then every company-scoped read returns nothing."""
        user = (await self.User.create(name="Kit Alvarez", email="kit.alvarez@example.com"))[0]

        entry = self.env.user_registry.get(user.id)
        self.assertIsNotNone(entry, "the new user never reached the access registry")
        self.assertTrue(
            [c["id"] for c in entry.get("allowed_companies", []) if c.get("id")],
            "the new user is in the registry with no allowed companies — every "
            "company-scoped read returns nothing (logged as 'has no allowed companies')",
        )

    async def test_changing_allowed_companies_reaches_the_registry(self):
        """The registry caches the company scope beside the groups, so a company change has
        to invalidate it too — otherwise it takes effect only by accident."""
        Company = get_model("Company")
        second = (await Company.create(name="Second Entity"))[0]

        user = (await self.User.create(name="Noor Haddad", email="noor.haddad@example.com"))[0]
        await user.update(allowed_companies=[["link", [second.id]]])

        entry = self.env.user_registry.get(user.id, {})
        self.assertIn(
            second.id,
            {c["id"] for c in entry.get("allowed_companies", [])},
            "the widened company scope is not what a request would read",
        )


class TestCreatePortalAccountAction(PortalAccountTestBase):
    async def test_it_links_the_contact_and_sends_the_invitation(self):
        contact = await self.make_contact("Priya Nair", "priya.nair@example.com")

        result = await contact.action_create_portal_account()

        self.assertEqual(result["type"], "notify")
        account = await self.User.filter(contact=contact.id).first()
        self.assertIsNotNone(account, "the contact has no linked account")
        await account.fetch_related("groups")
        self.assertIn(
            "core_portal",
            [g.identifier for g in account.groups],
            "a customer account was not given portal access",
        )
        self.assertEqual(len(await self.invites_for(account)), 1)

    async def test_the_account_is_not_given_the_default_user_template_groups(self):
        """A customer must never inherit the group set a new colleague gets."""
        contact = await self.make_contact("Tomas Ek", "tomas.ek@example.com")

        await contact.action_create_portal_account()

        account = await self.User.filter(contact=contact.id).first()
        await account.fetch_related("groups")
        self.assertNotIn("core_internal", [g.identifier for g in account.groups])

    async def test_a_second_call_is_refused(self):
        contact = await self.make_contact("Lena Fox", "lena.fox@example.com")
        await contact.action_create_portal_account()

        with self.assertRaises(UserError):
            await contact.action_create_portal_account()

    async def test_a_contact_with_no_email_is_refused(self):
        contact = (await self.Contact.create(name="No Address", entity_type="Person"))[0]

        with self.assertRaises(UserError):
            await contact.action_create_portal_account()

    async def test_an_address_already_in_use_is_refused(self):
        await self.User.create(name="Existing", email="shared@example.com")
        contact = await self.make_contact("Someone Else", "shared@example.com")

        with self.assertRaises(UserError):
            await contact.action_create_portal_account()

    async def test_the_button_hides_once_the_account_exists(self):
        """`has_portal_account` is the only thing the form has to go on."""
        contact = await self.make_contact("Mika Sol", "mika.sol@example.com")

        async def flag():
            return (await self.Contact.filter(id=contact.id).first()).has_portal_account

        self.assertFalse(await flag())

        await contact.action_create_portal_account()

        self.assertTrue(await flag())


class TestRevokePortalAccountAction(PortalAccountTestBase):
    """Withdrawing access from the record that granted it.

    Granting was one click; withdrawing meant finding the right row under Settings > Users,
    so in practice access was rarely withdrawn at all.
    """

    async def granted(self, name, email):
        contact = await self.make_contact(name, email)
        await contact.action_create_portal_account()
        return contact, await self.User.filter(contact=contact.id).first()

    async def test_it_archives_the_login_rather_than_deleting_it(self):
        """The account authored orders and messages that must keep naming their author."""
        contact, account = await self.granted("Owen Blake", "owen.blake@example.com")

        await contact.action_revoke_portal_account()

        still_there = await self.User.filter(id=account.id).include_archived().first()
        self.assertIsNotNone(still_there, "the login was deleted, orphaning what it authored")
        self.assertFalse(still_there.active, "the login is still active after revoking")

    async def test_the_contact_reads_as_having_no_account_again(self):
        contact, _ = await self.granted("Iris Vance", "iris.vance@example.com")

        await contact.action_revoke_portal_account()

        refreshed = await self.Contact.filter(id=contact.id).first()
        self.assertFalse(refreshed.has_portal_account)

    async def test_revoking_without_an_account_is_refused(self):
        contact = await self.make_contact("Never Had One", "never.had@example.com")

        with self.assertRaises(UserError):
            await contact.action_revoke_portal_account()

    async def test_re_granting_restores_the_same_account(self):
        """A second account would fail on the address the archived one still holds — and
        would strand everything the first one authored under a login nobody can use."""
        contact, account = await self.granted("Dana Ruiz", "dana.ruiz@example.com")
        await contact.action_revoke_portal_account()

        await contact.action_create_portal_account()

        restored = await self.User.filter(contact=contact.id).first()
        self.assertIsNotNone(restored, "re-granting left the contact with no usable login")
        self.assertEqual(restored.id, account.id, "a second account was minted")
        self.assertTrue(restored.active)

    async def test_re_granting_does_not_leave_two_accounts_behind(self):
        contact, _ = await self.granted("Paul Ito", "paul.ito@example.com")
        await contact.action_revoke_portal_account()

        await contact.action_create_portal_account()

        self.assertEqual(
            await self.User.filter(contact=contact.id).include_archived().count(),
            1,
        )


class TestAcceptingTheInviteActivatesTheUser(PortalAccountTestBase):
    async def test_setting_the_password_marks_the_user_activated(self):
        """An invited user starts Pending; setting the password from the emailed link is
        accepting the invitation. It used to leave the state Pending forever, so the
        Pending Activation filter listed every user who had ever been invited."""
        import re

        from fullfinity.engine.api.auth import PasswordResetConfirm, reset_password_confirm

        contact = await self.make_contact("Ana Lima", "ana.lima@example.com")
        user = (await self.User.create(name="Ana Lima", email=contact.email, contact=contact.id))[0]
        self.assertEqual(user.state, "Pending")
        await user.send_invite()
        body = (await self.invites_for(user))[0].content
        token = re.search(r"/reset-password\?token=([A-Za-z0-9_\-]+)", body).group(1)

        await reset_password_confirm(PasswordResetConfirm(token=token, password="a-long-password-1"))

        user = await self.User.filter(id=user.id).first()
        self.assertEqual(user.state, "Activated")
        self.assertFalse(user.reset_token, "the invite link still works after it was used")
