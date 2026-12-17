# SPDX-License-Identifier: Apache-2.0
"""Self-registration claims the customer's existing contact — but only once the address is proven.

Signup used to create a working login at once, always on a brand-new contact: a returning
customer saw an empty portal, and duplicates piled up. Claiming the existing contact on the
typed address alone would be worse — the portal shows a login everything on its contact, so
anyone who knew a customer's email could read their invoices. So signup now only emails a
single-use link, and the account (and any claim) is made when it is followed, under one exact
rule: exactly one contact has the address, a Person with no contact people of its own and no
login.

Run: ./fullfinity-server -c config.yaml test --module core -k test_signup_claims_contact
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from fullfinity.engine.api import auth
from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


def _request(cookies=None, accept_language=None):
    headers = {"accept-language": accept_language} if accept_language else {}
    return SimpleNamespace(headers=headers, cookies=cookies or {}, client=None)


class SignupClaimsContactTest(TestCase):
    async def setUp(self):
        Params = get_model("Params")
        existing = await Params.filter(name="allow_signup").first()
        if existing:
            await existing.update(value="True")
        else:
            await Params.create(name="allow_signup", value="True")
        self.Contact = get_model("Contact")
        self.User = get_model("User")
        self.tokens = []

    def _email(self, label):
        return f"{label}.{uuid.uuid4().hex[:8]}@example.com"

    async def _sign_up(self, email, name=None, accept_language=None):
        """Post the signup form; return the token the confirmation email carried."""
        User = self.User
        original = User._send_signup_confirmation
        tokens = self.tokens

        async def capture(**kwargs):
            tokens.append(kwargs["token"])
            return await original(**kwargs)

        with patch.object(auth, "_require_altcha", lambda payload: None), \
                patch.object(User, "_send_signup_confirmation", capture):
            await auth.create_user(
                auth.UserAuth(email=email, password="s3cret-pass", name=name),
                request=_request(accept_language=accept_language))
        return tokens[-1]

    async def _sign_up_and_confirm(self, email, **kwargs):
        token = await self._sign_up(email, **kwargs)
        await auth.confirm_signup(auth.SignupConfirm(token=token), request=_request())
        user = await self.User.filter(Q(email__iexact=email)).prefetch_related("contact").first()
        self.assertIsNotNone(user, "following the link created no account")
        return user

    # --- before the link is followed -----------------------------------------------------

    async def test_an_unconfirmed_signup_reaches_nothing(self):
        email = self._email("pat")
        contact = (await self.Contact.create(name="Pat Customer", email=email, entity_type="Person"))[0]

        await self._sign_up(email)

        # No login exists to sign in with, and the contact holds no link to anyone.
        self.assertIsNone(await self.User.filter(Q(email__iexact=email)).include_archived().first())
        await contact.fetch_related("user")
        self.assertIsNone(contact.user)

        # A guessed or mistyped token completes nothing.
        with self.assertRaises(HTTPException) as caught:
            await auth.confirm_signup(auth.SignupConfirm(token="not-the-token"), request=_request())
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIsNone(await self.User.filter(Q(email__iexact=email)).include_archived().first())

    async def test_the_link_works_once(self):
        email = self._email("once")
        token = await self._sign_up(email)
        await auth.confirm_signup(auth.SignupConfirm(token=token), request=_request())
        with self.assertRaises(HTTPException):
            await auth.confirm_signup(auth.SignupConfirm(token=token), request=_request())
        self.assertEqual(await self.User.filter(Q(email__iexact=email)).count(), 1)

    async def test_sending_again_retires_the_earlier_link(self):
        email = self._email("again")
        first = await self._sign_up(email)
        second = await self._sign_up(email)
        self.assertNotEqual(first, second)
        with self.assertRaises(HTTPException):
            await auth.confirm_signup(auth.SignupConfirm(token=first), request=_request())
        await auth.confirm_signup(auth.SignupConfirm(token=second), request=_request())
        self.assertEqual(await self.User.filter(Q(email__iexact=email)).count(), 1)

    async def test_the_confirmed_account_is_active_and_signs_in(self):
        user = await self._sign_up_and_confirm(self._email("ready"))
        self.assertEqual(user.state, "Activated")
        self.assertTrue(user.hashed_password)

    # --- the claim rule, after confirmation ------------------------------------------------

    async def test_one_matching_person_without_a_login_is_claimed(self):
        email = self._email("Returning.Customer")
        english = await get_model("Language").filter(code="en").first()
        contact = (await self.Contact.create(
            name="Returning Customer Ltd Contact", email=email.upper(), entity_type="Person",
            street="1 Existing Street", language=english.id,
        ))[0]

        user = await self._sign_up_and_confirm(email.lower(), name="Typed Name",
                                               accept_language="ar")

        self.assertEqual(user.contact.id, contact.id, "signup did not claim the existing contact")
        contact = await self.Contact.filter(id=contact.id).prefetch_related("language").first()
        # What the address book already said stands; nothing typed at signup overwrote it.
        self.assertEqual(contact.name, "Returning Customer Ltd Contact")
        self.assertEqual(contact.street, "1 Existing Street")
        self.assertEqual(contact.language.id, english.id)
        self.assertEqual(contact.email, email.upper())

    async def test_a_claimed_contact_only_gets_a_blank_filled(self):
        arabic = await get_model("Language").filter(code="ar").include_archived().first()
        await arabic.update(active=True)
        email = self._email("blank")
        contact = (await self.Contact.create(name="Blank Language", email=email, entity_type="Person"))[0]

        user = await self._sign_up_and_confirm(email, accept_language="ar")

        self.assertEqual(user.contact.id, contact.id)
        contact = await self.Contact.filter(id=contact.id).prefetch_related("language").first()
        self.assertEqual(contact.language.id, arabic.id)

    async def test_a_person_with_saved_addresses_is_still_claimed(self):
        email = self._email("shopper")
        contact = (await self.Contact.create(name="Shopper", email=email, entity_type="Person"))[0]
        await self.Contact.create(name="Home", parent=contact.id, entity_type="Address",
                                  street="2 Delivery Road")

        user = await self._sign_up_and_confirm(email)
        self.assertEqual(user.contact.id, contact.id)

    async def _assert_new_contact(self, email, not_ids):
        user = await self._sign_up_and_confirm(email)
        self.assertNotIn(user.contact.id, not_ids, "signup claimed a contact it must not")
        self.assertEqual(user.contact.entity_type, "Person")
        return user

    async def test_a_company_contact_is_not_claimed(self):
        email = self._email("owner")
        company = (await self.Contact.create(name="Owner's Business", email=email, entity_type="Company"))[0]
        await self._assert_new_contact(email, {company.id})

    async def test_a_person_with_contact_people_is_not_claimed(self):
        email = self._email("boss")
        person = (await self.Contact.create(name="Sole Trader", email=email, entity_type="Person"))[0]
        await self.Contact.create(name="Assistant", parent=person.id, entity_type="Person")
        await self._assert_new_contact(email, {person.id})

    async def test_a_contact_with_a_login_is_not_claimed(self):
        email = self._email("taken")
        contact = (await self.Contact.create(name="Has Login", email=email, entity_type="Person"))[0]
        # Their login signs in with another address; the contact still has an account.
        await self.User.create(name="Has Login", email=self._email("other-login"), contact=contact.id)
        await self._assert_new_contact(email, {contact.id})

    async def test_an_address_on_several_contacts_claims_none(self):
        email = self._email("shared")
        first = (await self.Contact.create(name="First", email=email, entity_type="Person"))[0]
        second = (await self.Contact.create(name="Second", email=email.upper(), entity_type="Person"))[0]
        await self._assert_new_contact(email, {first.id, second.id})

    async def test_no_match_creates_a_contact_as_before(self):
        email = self._email("new")
        user = await self._sign_up_and_confirm(email, name="Brand New")
        self.assertEqual(user.contact.name, "Brand New")
        self.assertEqual(user.contact.email, email)
