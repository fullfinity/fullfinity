# SPDX-License-Identifier: Apache-2.0
"""A credential (`Encrypted`) never leaves the server as itself.

It used to be decrypted on read and serialized in full to every role that could read its
record — a POS manager, who is given read access to payment providers, could read every
company's gateway secret key through the API. Now a response carries SECRET_MASK where a
value is stored and None where none is, a filter/sort naming the field is refused, and
the mask written back (a form saved untouched) leaves the stored value alone. Code reading
`record.<field>` in Python still gets the plaintext.
"""

from fullfinity.engine.api.api import fetch_model_data
from fullfinity.engine.base import AccessError, get_model
from fullfinity.engine.fields import SECRET_MASK
from fullfinity.engine.testing import TestCase


class CredentialMaskTest(TestCase):
    async def setUp(self):
        Server = get_model("OutgoingMailServer")
        self.with_password = await Server.create(name="Relay A", server="smtp.a.test", password="hunter2-secret")
        self.without = await Server.create(name="Relay B", server="smtp.b.test")

    async def _rows(self):
        result = await fetch_model_data(
            "OutgoingMailServer", fields=["id", "password"],
            filter_str=f"Q(id__in=[{self.with_password.id}, {self.without.id}])",
        )
        rows, _count = result
        return {row["id"]: row for row in rows}

    async def test_a_response_says_whether_it_is_set_never_what_it_is(self):
        async with self.act_as_role("core_admin"):
            rows = await self._rows()
        self.assertEqual(rows[self.with_password.id]["password"], SECRET_MASK)
        self.assertIsNone(rows[self.without.id]["password"])

    async def test_python_still_reads_the_secret(self):
        server = await get_model("OutgoingMailServer").filter(id=self.with_password.id).first()
        self.assertEqual(server.password, "hunter2-secret")

    async def test_the_mask_written_back_keeps_the_stored_secret(self):
        server = await get_model("OutgoingMailServer").filter(id=self.with_password.id).first()
        await server.update(password=SECRET_MASK, name="Relay A2")
        server = await get_model("OutgoingMailServer").filter(id=self.with_password.id).first()
        self.assertEqual(server.password, "hunter2-secret")
        self.assertEqual(server.name, "Relay A2")

    async def test_a_new_value_still_replaces_it(self):
        server = await get_model("OutgoingMailServer").filter(id=self.with_password.id).first()
        await server.update(password="rotated")
        server = await get_model("OutgoingMailServer").filter(id=self.with_password.id).first()
        self.assertEqual(server.password, "rotated")

    async def test_the_mask_copied_into_a_new_record_is_no_value(self):
        copy = await get_model("OutgoingMailServer").create(
            name="Relay C", server="smtp.c.test", password=SECRET_MASK
        )
        copy = await get_model("OutgoingMailServer").filter(id=copy.id).first()
        self.assertFalse(copy.password)

    async def test_filtering_on_a_credential_is_refused_even_for_an_admin(self):
        async with self.act_as_role("core_admin"):
            with self.assertRaises(AccessError):
                await fetch_model_data(
                    "OutgoingMailServer", filter_str="Q(password__startswith='h')", counter=True
                )

    async def test_sorting_on_a_credential_is_refused(self):
        async with self.act_as_role("core_admin"):
            with self.assertRaises(AccessError):
                await fetch_model_data("OutgoingMailServer", order_by=["password ASC"], fields=["id"])


class NoPlaintextCredentialTest(TestCase):
    """Every credential an integration stores is `Encrypted` — the only way its value stays
    on the server. A provider module adding its secret as a plain `Char` reads fine in every
    test and hands the key to anyone who can read the integration; seventeen had."""

    # Public by design: sent to the browser to start a checkout or render a payment form.
    PUBLIC = {"stripe_publishable_key", "adyen_client_key"}
    LOOKS_SECRET = ("secret", "password", "token", "api_key", "private_key", "signature_key",
                    "transaction_key", "hmac_key", "access_key", "client_key")

    async def test_every_integration_credential_is_encrypted(self):
        from fullfinity.engine.fields import Char, Encrypted

        plain = [
            name for name, field in get_model("Integration").get_fields().items()
            if name not in self.PUBLIC
            and any(part in name for part in self.LOOKS_SECRET)
            and isinstance(field, Char) and not isinstance(field, Encrypted)
            and not field.write_only
        ]
        self.assertEqual(plain, [], "store these as Encrypted(...)")
