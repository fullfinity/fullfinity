# SPDX-License-Identifier: Apache-2.0
"""Changing a password without email — your own from Preferences, someone else's as an admin.

The only way to change a password used to be a reset link by email, so on an install that could
not send mail nobody could change one at all. What must hold:

* **Your own needs your current password.** A session left open on someone else's screen must
  not be enough to take the account over.
* **Someone else's needs the right to edit them**, checked by the User model's own access rules
  — an ordinary user cannot set a colleague's password through this wizard.
* **One rule for what a password may be**, the same in the wizard and the reset link.
* **Setting one signs that user out everywhere**, as a reset always has.
* **Email a Reset Link** still sends the link.
"""

from fullfinity.engine.base import AccessError, UserError, ValidationError, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.passwords import hash_password, verify_password
from fullfinity.engine.testing import TestCase


class ChangePasswordTest(TestCase):
    async def setUp(self):
        self.env = env_ctx.get()
        self._orig_user_id = self.env.user_id
        User = get_model("User")
        self.me = (await User.create(name="Pat Changer", email="pat.changer@example.com", timezone="UTC",
                                     hashed_password=hash_password("old-password-1")))[0]
        self.colleague = (await User.create(name="Sam Colleague", email="sam.colleague@example.com",
                                            timezone="UTC", hashed_password=hash_password("sams-password")))[0]

    async def tearDown(self):
        self.env.user_id = self._orig_user_id

    async def _wizard(self, **ctx):
        Wizard = get_model("ChangePasswordWizard")
        return await Wizard.new(await Wizard._default_get(ctx))

    async def _stored(self, user):
        return await get_model("User").filter(id=user.id).first()

    async def test_your_own_needs_your_current_password(self):
        self.env.user_id = self.me.id
        wizard = await self._wizard()
        self.assertTrue(wizard.for_self)
        wizard.new_password = wizard.confirm_password = "brand-new-pass"
        wizard.current_password = "not-my-password"
        with self.assertRaises(ValidationError):
            await wizard.action_confirm()
        self.assertTrue(verify_password("old-password-1", (await self._stored(self.me)).hashed_password))

        wizard.current_password = "old-password-1"
        result = await wizard.action_confirm()
        stored = await self._stored(self.me)
        self.assertEqual(result["type"], "close")
        self.assertTrue(verify_password("brand-new-pass", stored.hashed_password))
        self.assertIsNotNone(stored.sessions_revoked_at)          # signed out everywhere

    async def test_guessing_your_current_password_is_limited(self):
        """The current-password check is a password oracle to whoever holds the session — a
        login's guesses are limited, and so were the 2FA-disable form's, but this one answered
        every guess. Its failures now count against the same per-account limit as a login, and
        once over it even the right password is refused until the window passes."""
        from fullfinity.engine.api.auth import PASSWORD_FAILURES_PER_ACCOUNT

        # An account of its own: the attempt counters live in the key/value store, outside the
        # test's rollback, so locking `self.me` would lock every later test that signs in as it.
        self.me = (await get_model("User").create(
            name="Guess Target", email="guess.target@example.com", timezone="UTC",
            hashed_password=hash_password("old-password-1")))[0]
        self.env.user_id = self.me.id
        for _ in range(PASSWORD_FAILURES_PER_ACCOUNT):
            wizard = await self._wizard()
            wizard.current_password = "a-wrong-guess"
            wizard.new_password = wizard.confirm_password = "taken-over-pass"
            with self.assertRaises(ValidationError):
                await wizard.action_confirm()
        wizard = await self._wizard()
        wizard.current_password = "old-password-1"
        wizard.new_password = wizard.confirm_password = "taken-over-pass"
        with self.assertRaises(UserError):
            await wizard.action_confirm()
        self.assertTrue(verify_password("old-password-1", (await self._stored(self.me)).hashed_password))

    async def test_one_rule_and_matching_confirmation(self):
        self.env.user_id = self.me.id
        wizard = await self._wizard()
        wizard.current_password = "old-password-1"
        wizard.new_password = wizard.confirm_password = "short"
        with self.assertRaises(ValidationError):
            await wizard.action_confirm()
        wizard.new_password, wizard.confirm_password = "long-enough-1", "long-enough-2"
        with self.assertRaises(ValidationError):
            await wizard.action_confirm()
        self.assertTrue(verify_password("old-password-1", (await self._stored(self.me)).hashed_password))

    async def test_an_admin_sets_someone_elses_without_knowing_it(self):
        async with self.act_as_role("core_admin"):
            wizard = await self._wizard(default_user=self.colleague.id)
            self.assertFalse(wizard.for_self)
            wizard.new_password = wizard.confirm_password = "set-by-the-admin"
            await wizard.action_confirm()
        self.assertTrue(verify_password("set-by-the-admin", (await self._stored(self.colleague)).hashed_password))

    async def test_an_ordinary_user_cannot_set_a_colleagues(self):
        async with self.act_as_role("core_internal"):
            wizard = await self._wizard(default_user=self.colleague.id)
            wizard.new_password = wizard.confirm_password = "taken-over-pass"
            with self.assertRaises(AccessError):
                await wizard.action_confirm()
        self.assertTrue(verify_password("sams-password", (await self._stored(self.colleague)).hashed_password))

    async def test_email_a_reset_link_still_sends_the_link(self):
        self.env.user_id = self.me.id
        wizard = await self._wizard()
        wizard.method = "Email a Reset Link"
        # The email that actually goes out, read back — never a stand-in for the User method:
        # patching a model class's method does not restore cleanly and broke every later
        # credential email in the same test process (CI shard: the portal invite tests).
        result = await wizard.action_confirm()
        # Read back outside the user's session: a user with no company selected reads nothing.
        self.env.user_id = self._orig_user_id
        sent = await get_model("Message").filter(tracking_identifier=f"user_{self.me.id}_reset").all()
        self.assertEqual(len(sent), 1, "no reset link was emailed")
        self.assertIn("pat.changer@example.com", result["notify"])
        self.assertTrue(verify_password("old-password-1", (await self._stored(self.me)).hashed_password))


class TurnOffTwoStepTest(TestCase):
    """The way back in after a lost phone AND lost backup codes: an administrator turns two-step
    off on the user's form. An ordinary user cannot do it to someone else."""

    async def setUp(self):
        self.locked_out = (await get_model("User").create(
            name="Lost Phone", email="lost.phone@example.com", timezone="UTC",
            totp_enabled=True, totp_secret="JBSWY3DPEHPK3PXP", backup_codes=["x"]))[0]

    async def test_an_admin_turns_it_off_and_an_ordinary_user_cannot(self):
        async with self.act_as_role("core_internal"):
            user = await get_model("User").filter(id=self.locked_out.id).first()
            with self.assertRaises(AccessError):
                await user.action_turn_off_two_step()
        self.assertTrue((await get_model("User").filter(id=self.locked_out.id).first()).totp_enabled)

        async with self.act_as_role("core_admin"):
            user = await get_model("User").filter(id=self.locked_out.id).first()
            result = await user.action_turn_off_two_step()
        stored = await get_model("User").filter(id=self.locked_out.id).first()
        self.assertFalse(stored.totp_enabled)
        self.assertFalse(stored.totp_secret)                     # cleared (stored empty)
        self.assertEqual(result["color"], "green")
