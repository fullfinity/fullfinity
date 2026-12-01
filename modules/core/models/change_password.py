# SPDX-License-Identifier: Apache-2.0
"""Changing a password — your own from Preferences, or someone else's from their user form.

The only way to change a password used to be a reset link by email. So with no mail server —
any new install, any test server — nobody could change one at all, not even their own while
signed in, and an administrator could not set one for anyone.

One wizard, two ways, either door:
- **Set It Now.** For yourself it asks for your current password first: a session left open on
  someone else's screen must not be enough to take the account over. For someone else it asks
  for nothing of theirs — an administrator cannot know it — and the right to edit that user is
  what is checked instead, through the User model's own access rules.
- **Email a Reset Link.** The link `User.reset_password` has always sent.

Setting a password signs that user out everywhere (`User.update` revokes their sessions when
`hashed_password` changes), the current session included when it is your own.
"""

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.passwords import check_new_password, hash_password, verify_password

SET_NOW = "Set It Now"
EMAIL_LINK = "Email a Reset Link"


class ChangePasswordWizard(Model):
    _verbose_name = "Change Password"
    _transient = True

    user = ManyToOne("User", related_name="password_change_wizards", on_delete="CASCADE",
                     description="User", readonly=True)
    for_self = Boolean(description="Your Own Password", readonly=True)
    method = Selection(choices=[SET_NOW, EMAIL_LINK], default=SET_NOW, description="How",
                       hint="Email a Reset Link sends a link, valid for 24 hours, to choose a new one.")
    current_password = Char(max_length=128, description="Current Password")
    new_password = Char(max_length=128, description="New Password")
    confirm_password = Char(max_length=128, description="Confirm New Password")

    async def _default_get(cls, context: dict = None) -> dict:
        """The user this is for: the one the user form named, else whoever is signed in."""
        context = context or {}
        env = env_ctx.get()
        user_id = context.get("default_user") or env.user_id
        user = await get_model("User").filter(id=user_id).first()
        if user is None:
            raise UserError(t("No user record found for the current session."))
        return {"user": user, "for_self": user.id == env.user_id, "method": SET_NOW,
                "current_password": "", "new_password": "", "confirm_password": ""}

    async def action_confirm(self):
        env = env_ctx.get()
        await self.fetch_related("user")
        user = self.user
        if user is None:
            raise UserError(t("Choose the user whose password to change."))
        own = user.id == env.user_id
        if not own:
            # Someone else's account: only someone allowed to edit users may touch it.
            await type(user).validate_access([user], "update", env)

        if self.method == EMAIL_LINK:
            if not user.email:
                raise UserError(t("{user} has no email address to send a link to.", user=user.display_name))
            with elevate():
                await user.reset_password()
            return {"type": "close", "notify": t("A link to choose a new password was sent to {email}.",
                                                 email=user.email)}

        if own:
            # A password oracle to whoever holds this session, so its guesses count against
            # the same per-account limit as a login's — and once over it, even the right
            # password is refused until the window passes.
            from fullfinity.engine.api.auth import count_password_failure, password_guess_allowed

            if not await password_guess_allowed(user.email):
                raise UserError(t("Too many attempts. Wait a few minutes and try again."))
            if not verify_password(self.current_password or "", user.hashed_password or ""):
                await count_password_failure(user.email)
                raise ValidationError(t("Your current password is not correct."))
        check_new_password(self.new_password)
        if self.new_password != self.confirm_password:
            raise ValidationError(t("The two new passwords do not match."))
        with elevate():
            await user.update(hashed_password=hash_password(self.new_password), reset_token=None,
                              reset_token_expiry=None, state="Activated")
        if own:
            message = t("Your password has been changed. You are signed out everywhere, here too: "
                        "sign in again with the new password.")
        else:
            message = t("The password for {user} has been changed. They are signed out everywhere "
                        "and sign in with the new password.", user=user.display_name)
        return {"type": "close", "notify": message}
