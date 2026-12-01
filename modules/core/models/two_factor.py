# SPDX-License-Identifier: Apache-2.0
"""Two-step verification enrolment, from the signed-in person's own Preferences.

The backend for 2FA has been complete for a while — secret generation, QR provisioning, TOTP
verification, backup codes, and a login challenge that enforces it. What was missing was any
way for a user to *turn it on*: an administrator could require 2FA org-wide and nobody could
enrol, because enrolling needs a screen (scan this, type the code back) and there wasn't one.

Enrolment is a multi-step wizard, which the client renders as a modal — the right shape here,
unlike Preferences itself: it is a task with an order (scan → confirm → save your codes), not
a set of fields to edit.

It calls `engine.totp` directly rather than the `/auth/2fa/*` endpoints. Those exist to serve
the *login* flow and finish by issuing a session, which is meaningless for someone already
signed in and would needlessly re-mint their cookie.
"""

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.totp import (
    generate_secret,
    provisioning_uri,
    qr_data_uri,
    verify_totp,
    generate_backup_codes,
)

from fullfinity.engine.passwords import hash_password  # the hasher auth uses for backup codes


async def _current_user():
    user = await get_model("User").filter(id=env_ctx.get().user_id).first()
    if not user:
        raise UserError(t("No user record found for the current session."))
    return user


class TwoFactorSetupWizard(Model):
    _verbose_name = "Set up two-step verification"
    _transient = True

    secret = Char(max_length=64, description="Setup Key", readonly=True,
                  hint="Type this into your authenticator app if you cannot scan the code.")
    qr = Text(description="QR Code", readonly=True)
    code = Char(max_length=10, description="Verification code",
                hint="The 6-digit code your authenticator app is showing now.")
    backup_codes = Text(description="Backup codes", readonly=True)

    async def _default_get(cls, context: dict = None) -> dict:
        """Mint a fresh secret and render its QR.

        The secret is stored on the user immediately but 2FA is NOT enabled until a code is
        verified — so an abandoned enrolment leaves an unused secret rather than locking
        someone out of their own account.
        """
        user = await _current_user()

        # Reuse an existing UNCONFIRMED secret rather than minting a new one. This method runs
        # more than once per enrolment — the action result carries wizard metadata AND the
        # wizard may fetch its own — so minting each time replaced the secret behind the QR the
        # user had already scanned, and every code they typed was checked against a secret their
        # authenticator had never seen. Reusing it also means closing and reopening the dialog
        # does not silently invalidate a half-finished setup.
        #
        # Only safe while `totp_enabled` is false: once enrolment completes the secret is live,
        # and re-issuing it here would hand a fresh one to anyone reopening the dialog.
        secret = user.totp_secret if (user.totp_secret and not user.totp_enabled) else None
        if not secret:
            secret = generate_secret()
            with elevate():
                await user.update(totp_secret=secret)

        uri = provisioning_uri(secret, user.email)
        return {"secret": secret, "qr": qr_data_uri(uri), "code": "", "backup_codes": ""}

    async def action_confirm(self):
        """Verify the code, switch 2FA on, and show the backup codes.

        Returns `wizard_update` rather than closing: the codes are shown exactly once and the
        user has to write them down, so the flow must stay open until they say they are done.
        Closing on success — or putting the codes in a toast that fades — would hand someone
        their only recovery route and take it away in the same motion.
        """
        user = await _current_user()
        entered = (self.code or "").strip()
        if not entered:
            raise ValidationError(t("Enter the 6-digit code from your authenticator app."))
        if not user.totp_secret or not verify_totp(user.totp_secret, entered):
            raise ValidationError(
                t("That code did not match. Check your authenticator app and try again — codes "
                  "change every 30 seconds.")
            )

        plain = generate_backup_codes(10)
        with elevate():
            await user.update(
                totp_enabled=True,
                backup_codes=[hash_password(c) for c in plain],
            )

        return {
            "type": "wizard_update",
            "values": {"backup_codes": "\n".join(plain), "code": "", "qr": "", "secret": ""},
            "notify": t("Two-step verification is on. Save your backup codes before closing."),
            "color": "green",
        }
