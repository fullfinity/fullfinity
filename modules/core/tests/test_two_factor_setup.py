# SPDX-License-Identifier: Apache-2.0
"""Enrolling in two-step verification from Preferences.

The backend for 2FA was complete long before this — secret generation, QR provisioning,
verification, backup codes, and a login challenge that enforces it. What did not exist was a
way to *enrol*: an administrator could require 2FA org-wide while no user could turn it on.

Two properties matter enough to pin:

* **An abandoned enrolment must not lock anyone out.** The secret is written to the user as
  soon as the wizard opens (the QR has to encode something), but `totp_enabled` stays false
  until a code verifies. Someone who opens the dialog and closes it must still be able to sign
  in with just their password.
* **Backup codes are stored hashed and shown once.** They are the recovery route when the
  authenticator is lost, so a readable copy in the database would make 2FA decorative.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase
from fullfinity.engine.totp import totp_now


class TwoFactorSetupTest(TestCase):
    async def setUp(self):
        self.env = env_ctx.get()
        self._orig_user_id = self.env.user_id
        self.me = (await get_model("User").create(
            name="2FA Enroller", email="twofa.enroller@example.com", timezone="UTC"
        ))[0]
        self.env.user_id = self.me.id

    async def tearDown(self):
        self.env.user_id = self._orig_user_id

    async def _wizard(self):
        Wizard = get_model("TwoFactorSetupWizard")
        defaults = await Wizard._default_get({})
        return Wizard(**defaults), defaults

    async def test_opening_the_wizard_does_not_enable_2fa(self):
        """The secret is minted so the QR can encode it — but abandoning here must leave the
        account exactly as it was, signing in with a password alone."""
        _, defaults = await self._wizard()
        self.assertTrue(defaults["secret"])
        self.assertTrue(defaults["qr"].startswith("data:image"))

        user = await get_model("User").filter(id=self.me.id).first()
        self.assertTrue(user.totp_secret)
        self.assertFalse(user.totp_enabled)

    async def test_a_valid_code_turns_it_on_and_returns_backup_codes(self):
        wizard, defaults = await self._wizard()
        wizard.code = totp_now(defaults["secret"])
        result = await wizard.action_confirm()

        user = await get_model("User").filter(id=self.me.id).first()
        self.assertTrue(user.totp_enabled)
        # Kept open so the codes can be written down, rather than closing on success.
        self.assertEqual(result["type"], "wizard_update")
        self.assertTrue(result["values"]["backup_codes"])

    async def test_backup_codes_are_stored_hashed_never_in_the_clear(self):
        wizard, defaults = await self._wizard()
        wizard.code = totp_now(defaults["secret"])
        result = await wizard.action_confirm()
        shown = result["values"]["backup_codes"].split("\n")

        user = await get_model("User").filter(id=self.me.id).first()
        stored = user.backup_codes or []
        self.assertEqual(len(stored), len(shown))
        for plain in shown:
            self.assertNotIn(plain, stored)

    async def test_a_wrong_code_is_refused_and_changes_nothing(self):
        from fullfinity.engine.exceptions import ValidationError

        wizard, _ = await self._wizard()
        wizard.code = "000000"
        with self.assertRaises(ValidationError):
            await wizard.action_confirm()

        user = await get_model("User").filter(id=self.me.id).first()
        self.assertFalse(user.totp_enabled)

    async def test_turning_it_off_clears_the_secret_and_codes(self):
        wizard, defaults = await self._wizard()
        wizard.code = totp_now(defaults["secret"])
        await wizard.action_confirm()

        UserProfile = get_model("UserProfile")
        profile = UserProfile(**await UserProfile._default_get({}))
        await profile.action_disable_two_factor()

        user = await get_model("User").filter(id=self.me.id).first()
        self.assertFalse(user.totp_enabled)
        # Leaving the secret behind would let a stale authenticator entry keep working if 2FA
        # were re-enabled without a fresh enrolment.
        self.assertFalse(user.totp_secret)
        self.assertFalse(user.backup_codes)

    async def test_reopening_keeps_the_same_secret(self):
        """`_default_get` runs more than once per enrolment — the action result carries wizard
        metadata and the wizard may fetch its own. Minting a new secret each time replaced the
        one behind the QR the user had already scanned, so every code they entered was checked
        against a secret their authenticator had never seen."""
        _, first = await self._wizard()
        _, second = await self._wizard()
        self.assertEqual(first["secret"], second["secret"])

        user = await get_model("User").filter(id=self.me.id).first()
        self.assertEqual(user.totp_secret, first["secret"])

    async def test_a_code_still_verifies_after_reopening(self):
        """The end-to-end shape of the bug: scan, reopen, then type the code."""
        _, first = await self._wizard()
        wizard, _ = await self._wizard()
        wizard.code = totp_now(first["secret"])
        await wizard.action_confirm()

        user = await get_model("User").filter(id=self.me.id).first()
        self.assertTrue(user.totp_enabled)

    async def test_an_enabled_secret_is_never_reissued(self):
        """Reuse is only safe while enrolment is unconfirmed — once 2FA is live, reopening must
        not hand out the working secret."""
        wizard, defaults = await self._wizard()
        wizard.code = totp_now(defaults["secret"])
        await wizard.action_confirm()

        _, reopened = await self._wizard()
        self.assertNotEqual(reopened["secret"], defaults["secret"])
