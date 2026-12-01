# SPDX-License-Identifier: Apache-2.0
"""The signed-in person's own settings — the one screen every user can reach.

Everything about a user lived on the admin Users screen, so an ordinary employee could not
change their own timezone, and a per-user integration (calendar) had nowhere to be connected
from. That is why the calendar connect action ended up as a button on a shared calendar
toolbar: it was the only surface a non-admin could touch.

**Transient on purpose — this is the security boundary.** The obvious alternative, a record
rule letting a user write their own `User` row, is unsafe: `groups` is an ordinary writable
field, `field.groups` is enforced only by `Configuration.action_save` and not by the ORM, and
a view-level gate hides a widget without stopping an API call. A user could therefore POST
themselves into any group. Here the writable surface is exactly the fields declared below;
`action_save` writes those, to `env.user_id`, and nothing else — so a crafted payload naming
`groups` or `active` has nowhere to land.
"""

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ..timezones import TIMEZONE_CHOICES
from ._client_actions import app_reload


# The fields a person may change about themselves. Deliberately a literal, not derived from the
# User model: anything added to User later must be considered and listed here, rather than
# becoming self-writable the moment it is declared.
_EDITABLE = ("name", "image", "signature", "timezone", "timezone_auto", "language", "notify_by")


class UserProfile(Model):
    _verbose_name = "Preferences"
    _transient = True

    name = Char(max_length=255, description="Name", required=True)
    email = Char(max_length=255, description="Email", readonly=True,
                 hint="Your sign-in address. Ask an administrator to change it.")
    image = File(description="Photo")
    signature = Text(description="Signature", hint="Appended to emails you send.")
    timezone = Selection(
        choices=TIMEZONE_CHOICES,
        max_length=30,
        description="Timezone",
        hint="Times across the app are shown in this zone.",
    )
    timezone_auto = Boolean(
        description="Set Time Zone Automatically",
        hint="Follow the time zone of the device you sign in from.",
    )
    language = ManyToOne("Language", related_name="profiles", on_delete="SET NULL",
                         description="Language")
    notify_by = Selection(
        choices=["Email", "In App"],
        default="Email",
        description="Notifications",
        hint="How you hear about messages on records you follow or are mentioned in.",
    )
    two_factor_enabled = Boolean(
        calculate="calc_two_factor_enabled",
        store=False,
        description="Two-step verification",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Load the signed-in user's own values."""
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        if not user:
            return {}
        await user.fetch_related("language")
        return {
            "name": user.name,
            "email": user.email,
            "image": user.image,
            "signature": user.signature,
            "timezone": user.timezone,
            "timezone_auto": user.timezone_auto,
            "language": user.language,
            "notify_by": user.notify_by,
        }

    @Model.client_callable
    async def action_save(self):
        """Write the declared fields back to the signed-in user's own record.

        Elevated because an ordinary user has no write access to `User` — which is the point:
        the permission is not granted broadly and then narrowed by a rule, it is never granted
        at all, and this method is the only path through. It writes to `env.user_id`, so the
        record being changed is not something the caller can choose.
        """
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        if not user:
            raise UserError(t("No user record found for the current session."))

        vals = {}
        for field_name in _EDITABLE:
            value = getattr(self, field_name, None)
            if field_name == "language":
                vals[field_name] = self.language_id if self.language else None
            else:
                vals[field_name] = value

        language_changed = vals.get("language") != (user.language_id or None)

        # Picking a different zone is the decision to stop following the device, whatever
        # the switch beside it still says — otherwise the next sign-in silently undoes it.
        if vals.get("timezone") != user.timezone:
            vals["timezone_auto"] = False
        else:
            vals["timezone_auto"] = bool(vals.get("timezone_auto"))

        with elevate():
            await user.update(**vals)

        # A language change is a BOOT, not a re-render.
        #
        # The client translates its own strings live, but everything the SERVER translated
        # was fetched in the old language and is cached: view archs, model registries, menu
        # labels, action names. Without a full reload the screen ends up half in each — the
        # menus in one language and the form's captions in the other — which reads as the
        # translation being broken rather than as stale data. Same reasoning as an app
        # install: what changed is not the records on screen but the shape of everything
        # around them.
        if language_changed:
            return app_reload(t("Language updated."))

        # `close`: the work is done. A wizard otherwise stays open after a notification,
        # and Preferences opens as one — it sat there with the changes still in it.
        return {
            "type": "notify",
            "title": t("Profile saved"),
            "message": t("Your changes have been applied."),
            "color": "green",
            "close": True,
        }


    @Model.calculate()
    async def calc_two_factor_enabled(self):
        user = await get_model("User").filter(id=env_ctx.get().user_id).first()
        enabled = bool(user and user.totp_enabled)
        for record in self:
            record.two_factor_enabled = enabled

    async def action_change_password(self):
        """Open Change Password for yourself. The wizard asks for your current password."""
        return {"type": "wizard", "model": "ChangePasswordWizard", "title": t("Change Password")}

    async def action_setup_two_factor(self):
        """Open the enrolment wizard. Its own model owns the flow; this is just the door."""
        return {"type": "wizard", "model": "TwoFactorSetupWizard", "method": "action_confirm",
                "title": t("Set up two-step verification")}

    async def action_disable_two_factor(self):
        """Turn 2FA off.

        Deliberately NOT re-authenticating here, unlike the `/auth/2fa/disable` endpoint: that
        one is reachable with a pending login token, so it re-checks a password or code before
        stripping the second factor. This runs behind a live session on the user's own record.
        If we later decide a fresh challenge is warranted even so, it belongs here as a
        confirm-with-password step rather than being left implicit.
        """
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        if not user:
            raise UserError(t("No user record found for the current session."))
        if not user.totp_enabled:
            raise UserError(t("Two-step verification is already off."))

        with elevate():
            await user.update(totp_enabled=False, totp_secret=None, backup_codes=None)

        return {
            "type": "notify",
            "title": t("Two-step verification is off"),
            "message": t("You will sign in with just your password from now on."),
            "color": "orange",
        }
