# SPDX-License-Identifier: Apache-2.0
import hashlib
import secrets
from datetime import datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.utils import get_current_user_group_identifiers


# Every key is presented as `ff_<random>`. The prefix is what `_authenticate_user` dispatches
# on: a credential starting with it is an API key, anything else is a session token. Changing
# it invalidates every key in the field, so it is a constant, not a setting.
KEY_PREFIX = "ff_"

# How much of the key we keep in the clear so a human can tell two keys apart in a list.
# Enough to recognise, far too little to reconstruct.
_SHOWN_PREFIX_LEN = len(KEY_PREFIX) + 8

# A write on every authenticated request would make `last_used` the most-updated column in the
# database for no operational gain — "used in the last few minutes" answers every question
# "used 40 seconds ago" does. Stamp at most once per window.
_LAST_USED_THROTTLE = timedelta(minutes=5)

# An administrator implies every group, so the delegation check below is a no-op for them.
_ADMIN_GROUP = "core_admin"

# The two external user types. Neither is a meaningful grant for an integration, and each
# fails in its own confusing way: `core_public` authenticates and is then refused by every
# route needing a user, while `core_portal` half-works — reads pass `requires_user`, writes are
# refused by `requires_internal` — and carries contact-scoped record rules a service account
# has no contact for.
_EXTERNAL_GROUPS = frozenset({"core_public", "core_portal"})


def hash_key(raw: str) -> str:
    """Hash a presented key for storage and lookup.

    SHA-256 rather than bcrypt, deliberately. A password is low-entropy and must be slow to
    guess; a key is 32 bytes from `secrets.token_urlsafe`, so brute force is not the threat and
    a per-request bcrypt (~100ms) would be. What matters here is that the stored form is not a
    usable credential — a database dump yields hashes, not working keys.
    """
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class UserApiKey(Model):
    """A non-interactive credential belonging to one user.

    The key carries exactly the authority of `user` — its groups, its companies, its record
    rules. There is deliberately no scope/permission field here: access rights are already
    expressed per model and per operation on `ModelAccess`, so a narrower key is a narrower
    user, not a second permission system to keep in step with the first.
    """

    _verbose_name = "API Key"
    _api_doc = False  # a credential store must not appear in the generated API reference

    name = Char(
        max_length=255,
        required=True,
        index=True,
        description="Name",
        hint="What holds this key — the service, script or environment it was issued for.",
    )
    user = ManyToOne(
        "User",
        related_name="api_keys",
        required=True,
        on_delete="CASCADE",
        description="Account",
        hint="The key acts as this account and inherits its access rights.",
    )
    # write_only: the whole point of storing a hash is that the stored value never travels.
    # Read in-process by `resolve()` via an indexed equality lookup, never serialized.
    key_hash = Char(
        max_length=64,
        required=True,
        index=True,
        unique=True,
        write_only=True,
        clone=False,
        description="Key Hash",
    )
    key_hint = Char(
        max_length=32,
        readonly=True,
        clone=False,
        description="Key",
        hint="The visible fragment of the key. The full value is shown only once, when created.",
    )
    expires_on = Date(
        description="Expires On",
        hint="Left empty the key never expires. An expired key is refused without being deleted, "
             "so its history stays readable.",
    )
    last_used = Datetime(
        readonly=True,
        clone=False,
        description="Last Used",
        hint="Stamped at most once every few minutes, so a busy key does not write on every call.",
    )
    active = Boolean(
        default=True,
        description="Active",
        hint="Archiving a key revokes it immediately. Revoked keys are kept so the audit trail "
             "still resolves.",
    )

    async def resolve(cls, presented: str):
        """Return the user id a presented key authenticates as, or None.

        Called on the request path before any user context exists, so it runs elevated and
        answers only from its own table. Every refusal returns None — a caller must not be able
        to tell "no such key" from "revoked" from "expired".
        """
        if not presented or not presented.startswith(KEY_PREFIX):
            return None

        with elevate():
            key = await cls.filter(key_hash=hash_key(presented)).include_archived().first()
            if not key or not key.active:
                return None
            # An archived owner must not authenticate — deactivating the account is the one
            # action an admin expects to cut off everything it holds.
            User = get_model("User")
            owner = await User.filter(id=key.user_id).include_archived().first()
            if not owner or not owner.active:
                return None
            # Expired by the owner's company's day — no user context exists yet to say whose.
            if key.expires_on and key.expires_on < await company_today(owner.default_company_id):
                return None

            now = datetime.utcnow()
            if not key.last_used or (now - key.last_used) > _LAST_USED_THROTTLE:
                await key.update(last_used=now)

            # WHICH key, for anything downstream that audits what a credential did. The
            # user id alone cannot answer it: a service account may hold several keys —
            # one per environment is the normal shape — and revoking the right one after
            # the fact means knowing which was presented. Stamped here because this is the
            # only place the key record is in hand.
            from fullfinity.engine.middleware import set_request_ctx

            set_request_ctx("api_key_id", key.id)

            return key.user_id

    async def issue(cls, user_id: int, name: str, expires_on=None):
        """Mint a key for `user_id` and return (record, plaintext).

        The plaintext exists only in this return value — it is hashed on the way into storage
        and cannot be recovered afterwards, by anyone. Callers must hand it to the user in the
        same interaction or discard it.
        """
        raw = KEY_PREFIX + secrets.token_urlsafe(32)
        record = await cls.create(
            name=name,
            user=user_id,
            key_hash=hash_key(raw),
            key_hint=f"{raw[:_SHOWN_PREFIX_LEN]}…{raw[-4:]}",
            expires_on=expires_on,
        )
        return record[0], raw

    async def action_new_key(cls):
        """Open the creation wizard from the key register.

        Declared `(cls)` — about the model, not any record — so it needs no selection and is
        unaffected by one. The dispatcher reads that from the signature; nothing has to be
        added here to absorb a record the button never asked for.
        """
        return {
            "type": "wizard",
            "model": "ApiKeyNewWizard",
            "title": t("New API Key"),
        }

    async def action_revoke(self):
        """Revoke this key. Kept rather than deleted so past activity still names it."""
        for record in self:
            await record.update(active=False)
        return {
            "type": "notify",
            "title": t("Key revoked"),
            "message": t("Calls presenting this key are refused from now on."),
            "color": "green",
        }


class ApiKeyNewWizard(Model):
    """Create a service account and its first key, in one step.

    Deliberately one step: making an admin create a login-less user first, then find it, then
    add a key, is the friction that pushes people to reuse an administrator's own credentials —
    which is the outcome this whole feature exists to prevent.
    """

    _verbose_name = "New API Key"
    _transient = True

    name = Char(
        max_length=255,
        required=True,
        description="Name",
        hint="Name it after what will hold the key — \"Shopify sync\", \"Nightly export\".",
    )
    groups = ManyToMany(
        "Group",
        related_name="api_key_wizards",
        description="Access",
        hint="What this key may do. It can be granted only groups you hold yourself.",
        # Neither external user type is a meaningful grant for an integration, and offering
        # them produces keys that fail in confusing ways rather than plainly:
        #   * `core_public` is what an anonymous visitor gets — the key authenticates and is
        #     then refused by every route that requires a user at all.
        #   * `core_portal` is worse, because it half-works: it satisfies `requires_user`, so
        #     reads succeed, while every `requires_internal` write is refused. A portal account
        #     is also scoped to a contact by record rules, which a service account has none of.
        filter="Q(identifier__nin=['core_public', 'core_portal'])",
        # Internal is not a choice for an integration, it is the only one: a user must answer
        # the User Type category (`Group.category_required`) and the other two answers are
        # refused above. So the wizard opens with it already selected rather than making an
        # admin discover the requirement through a save that fails.
        default=lambda self: self._default_internal_group_commands(),
    )
    default_company = ManyToOne(
        "Company",
        related_name="api_key_wizards",
        on_delete="CASCADE",
        description="Company",
        hint="The company the key acts for.",
        default=lambda self: self.get_default_company(),
    )
    expires_on = Date(
        description="Expires On",
        hint="Optional. Leave empty for a key that does not expire.",
    )

    async def _default_internal_group_commands(self):
        """The Internal group, in command notation — a bare list never reaches the join table."""
        with elevate():
            internal = await get_model("Group").filter(identifier="core_internal").first()
        return [["link", [internal.id]]] if internal else None

    async def get_default_company(self):
        # The RECORD, not its id. A transient row is never re-queryable, so a bare id hydrates
        # into an {id}-only stub with no display name and the picker has nothing to render.
        return await get_user_company(env_ctx.get().user)

    async def action_create(self):
        """Create the service account, mint its key, and hand the secret to the wizard that
        displays it. The plaintext is passed forward in the action context and never stored."""
        # Who may create one at all: those who manage user access (as they can create users). A
        # key is a lasting credential that outlives its creator's own access, so any employee
        # minting one meant access that survived their offboarding, outside every review of users.
        if not elevate_ctx.get() and not (
            set(get_current_user_group_identifiers()) & {_ADMIN_GROUP, "core_access_management"}
        ):
            raise AccessError(t("Only people who manage user access can create API keys."))
        for record in self:
            await record.fetch_related("groups")
            group_ids = [g.id for g in (record.groups or [])]

            Group = get_model("Group")
            requested = await Group.filter(id__in=group_ids).all() if group_ids else []

            # The picker hides these, but a picker filter is a UI scope — it does not police a
            # direct API call. Refused here too, so the rule holds wherever the wizard is driven
            # from.
            external = [g for g in requested if g.identifier in _EXTERNAL_GROUPS]
            if external:
                raise ValidationError(
                    t(
                        "An integration cannot be given external access ({groups}). "
                        "Grant it the access an internal user would have.",
                        groups=summarize_list([g.name for g in external]),
                    )
                )

            held = set(get_current_user_group_identifiers())
            if _ADMIN_GROUP not in held and requested:
                over = [g for g in requested if g.identifier not in held]
                if over:
                    raise AccessError(
                        t(
                            "You can grant only access you hold yourself. Remove: {groups}",
                            groups=summarize_list([g.name for g in over]),
                        )
                    )

            User = get_model("User")
            with elevate():
                account = await User.create(
                    name=record.name,
                    # A service account has no mailbox and can never reach a login or reset
                    # flow, but `User.email` is required — so it carries a readable,
                    # unroutable address (`.invalid` is reserved for exactly this by RFC 2606)
                    # rather than a blank that later code would have to special-case.
                    email=f"{secrets.token_hex(8)}@service.invalid",
                    service_account=True,
                    state="Activated",
                    default_company=record.default_company_id,
                    groups=[["link", group_ids]] if group_ids else [],
                )
                key, raw = await get_model("UserApiKey").issue(
                    account[0].id, record.name, record.expires_on
                )

            return {
                "type": "wizard",
                "model": "ApiKeySecretWizard",
                "title": t("Copy your API key"),
                "ctx": {
                    "default_name": record.name,
                    "default_secret": raw,
                },
            }


class ApiKeySecretWizard(Model):
    """Shows a freshly minted key, once.

    It exists because the key is stored hashed: this screen is the only moment the value can be
    read, and it must be unmistakable about that. Nothing here is persisted.
    """

    _verbose_name = "Copy Your API Key"
    _transient = True

    name = Char(max_length=255, readonly=True, description="Name")
    secret = Char(max_length=128, readonly=True, description="API Key")

    async def action_done(self):
        """Dismiss the screen and refresh the register behind it, so the new key is listed."""
        return {"type": "close", "reload": True}
