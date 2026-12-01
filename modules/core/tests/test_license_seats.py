# SPDX-License-Identifier: Apache-2.0
"""Guard: the licensed user cap (`max_users`) round-trips through the signed license token.

The seat cap is signed into the token as the `u` claim by `custom/licensing` and read back by the
engine verifier. These prove the payload extension's contract without needing the vendor key: a
test keypair is patched into the verifier, a token is minted with (and without) `u`, and we assert
the verifier carries the claim through — and that an OLD token with no `u` reads as unlimited (0),
so existing licenses keep working.
"""
import base64
import json
import time

from fastapi import HTTPException

from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.licensing.seats import billable_user_q
from fullfinity.engine.testing import TestCase
import fullfinity.engine.licensing.check as check
import fullfinity.engine.api.auth as auth


def _mint(payload, signing_key):
    """Sign a payload the same way the licensing module does: base64(body).base64(detached-sig)."""
    body = json.dumps(payload, separators=(",", ":")).encode()
    sig = signing_key.sign(body).signature
    return base64.b64encode(body).decode() + "." + base64.b64encode(sig).decode()


class TestLicenseSeatClaim(TestCase):
    def _with_test_key(self):
        from nacl.signing import SigningKey
        sk = SigningKey.generate()
        return sk, base64.b64encode(sk.verify_key.encode()).decode()

    async def test_u_claim_round_trips(self):
        sk, pk_b64 = self._with_test_key()
        n, s, kv = "node-1", "seed-1", 99
        token = _mint({"n": n, "s": s, "e": int(time.time()) + 3600, "v": kv, "u": 5}, sk)
        payload = check._verify_token(token, n, s, _pk=pk_b64, _kv=kv)
        self.assertIsNotNone(payload, "a validly-signed token must verify")
        self.assertEqual(payload.get("u"), 5, "the seat cap must survive verification")

    async def test_old_token_without_u_reads_as_unlimited(self):
        sk, pk_b64 = self._with_test_key()
        n, s, kv = "node-2", "seed-2", 99
        token = _mint({"n": n, "s": s, "e": int(time.time()) + 3600, "v": kv}, sk)  # no "u"
        payload = check._verify_token(token, n, s, _pk=pk_b64, _kv=kv)
        self.assertIsNotNone(payload)
        self.assertEqual(int(payload.get("u", 0) or 0), 0, "absent `u` => unlimited (backward compat)")

    async def test_tampering_the_seat_count_breaks_the_signature(self):
        """Bumping `u` after signing must invalidate the token — the cap can't be self-raised."""
        sk, pk_b64 = self._with_test_key()
        n, s, kv = "node-3", "seed-3", 99
        good = _mint({"n": n, "s": s, "e": int(time.time()) + 3600, "v": kv, "u": 5}, sk)
        body_b64, sig_b64 = good.split(".")
        forged_body = json.dumps(
            {"n": n, "s": s, "e": int(time.time()) + 3600, "v": kv, "u": 500}, separators=(",", ":")
        ).encode()
        forged = base64.b64encode(forged_body).decode() + "." + sig_b64  # old signature, new body
        self.assertIsNone(
            check._verify_token(forged, n, s, _pk=pk_b64, _kv=kv),
            "raising the seat cap must fail verification",
        )


def _billable(User):
    """The shared definition, imported rather than restated — see licensing/seats.py."""
    return User.filter(billable_user_q())


async def _staff(name, email, extra_groups=()):
    """An ordinary staff login: `core_internal` (what every app group implies) plus anything else.

    Seats are counted POSITIVELY — by back-office access, not by the absence of a label — so a
    seat test has to give its users the group that access actually comes from.
    """
    User, Group = get_model("User"), get_model("Group")
    internal = await Group.filter(identifier="core_internal").first()
    ids = [internal.id] + [g.id for g in extra_groups]
    return (await User.create(name=name, email=email, hashed_password="x",
                              groups=[["link", ids]]))[0]


class _patch:
    """Patch the engine's SIGNED seat inputs (cap + grace-until) for a block — mirrors what the
    license token carries, without needing the vendor key."""
    def __init__(self, cap, grace_until=0):
        self.cap, self.grace_until = cap, grace_until

    def __enter__(self):
        self._oc, self._og = check.get_max_users, check.get_seat_grace_until
        async def _cap(env=None):
            return self.cap
        async def _grace(env=None):
            return self.grace_until
        check.get_max_users, check.get_seat_grace_until = _cap, _grace
        return self

    def __exit__(self, *a):
        check.get_max_users, check.get_seat_grace_until = self._oc, self._og


class TestLoginSeatGate(TestCase):
    """The AUTHORITATIVE engine login gate — enterprise-only, every input SIGNED (cap + grace come
    from the token, never a tamperable param), no admin bypass, farming-proof."""

    async def test_free_cap_zero_is_noop(self):
        User = get_model("User")
        u = await _staff("Comm", "seat_comm@x.com")
        with _patch(0):
            await auth._enforce_login_seat_limit(u)  # cap 0 => free => never raises

    async def test_within_cap_allowed_over_cap_blocked(self):
        User = get_model("User")
        base = await _billable(User).count()
        u_ok = await _staff("In", "seat_in@x.com")
        u_over = await _staff("Over", "seat_over@x.com")
        with _patch(base + 1):  # no grace signed => a stable-cap addition is blocked (un-farmable)
            await auth._enforce_login_seat_limit(u_ok)
            with self.assertRaises(HTTPException):
                await auth._enforce_login_seat_limit(u_over)

    async def test_over_cap_admin_is_also_blocked(self):
        """No admin bypass — 'make everyone admin' must not be a loophole; fixing happens on the
        main billing instance, and rank-1 is always seated so nobody is ever fully locked out."""
        User = get_model("User")
        Group = get_model("Group")
        base = await _billable(User).count()
        await _staff("FillerA", "seat_af_fill@x.com")
        u = await _staff("AdminOver", "seat_af_admin@x.com")
        admin = await Group.filter(identifier="core_admin").first()
        await u.update(groups=[["link", admin.id]])
        with _patch(base + 1):
            with self.assertRaises(HTTPException):
                await auth._enforce_login_seat_limit(u)

    async def test_portal_user_never_seat_limited(self):
        User = get_model("User")
        Group = get_model("Group")
        base = await _billable(User).count()
        portal = await Group.filter(identifier="core_portal").first()
        pu = (await User.create(name="Portal", email="seat_portal@x.com", hashed_password="x",
                                groups=[["link", portal.id]]))[0]
        with _patch(base + 1):
            await auth._enforce_login_seat_limit(pu)  # portal user is never a seat

    async def test_signed_grace_allows_over_cap_user(self):
        User = get_model("User")
        base = await _billable(User).count()
        await _staff("FillerG", "seat_ge_fill@x.com")
        u_over = await _staff("Over", "seat_ge_over@x.com")
        with _patch(base + 1, grace_until=int(time.time()) + 3600):  # server-signed grace active
            await auth._enforce_login_seat_limit(u_over)  # allowed during the downgrade grace

    async def test_expired_grace_blocks_over_cap_user(self):
        User = get_model("User")
        base = await _billable(User).count()
        await _staff("FillerE", "seat_ee_fill@x.com")
        u_over = await _staff("Over", "seat_ee_over@x.com")
        with _patch(base + 1, grace_until=int(time.time()) - 3600):  # grace window has passed
            with self.assertRaises(HTTPException):
                await auth._enforce_login_seat_limit(u_over)


class TestSeatsAreCountedByAccess(TestCase):
    """A seat follows BACK-OFFICE ACCESS, not the User Type label an account happens to carry.

    The subtractive rule this replaces ("everyone except `core_portal`") could be defeated by
    ticking one extra box: "User Type" enforces *at least one* type, never at most one, and the
    exclusivity users see is a radio in the picker — an API call or a data import walks past it.
    An account holding Portal AND any app group therefore had the backend through the
    `core_internal` every app group implies, while the count skipped it through `core_portal`.
    """

    async def _internal_implying_group(self, name):
        """Stand-in for any module's user group — they all imply `core_internal`."""
        Group = get_model("Group")
        internal = await Group.filter(identifier="core_internal").first()
        return (await Group.create(name=name, identifier=name.lower().replace(" ", "_"),
                                   category="Seat Probe",
                                   implied_groups=[["link", [internal.id]]]))[0]

    async def test_portal_plus_an_app_group_still_occupies_a_seat(self):
        """THE REGRESSION: backend access must be billed however the account is labelled."""
        User, Group = get_model("User"), get_model("Group")
        portal = await Group.filter(identifier="core_portal").first()
        staffish = await self._internal_implying_group("Seat Probe Sales")

        u = (await User.create(name="Both", email="seat_both@x.com", hashed_password="x",
                               groups=[["link", [portal.id, staffish.id]]]))[0]
        await u.sync_implied_groups()

        held = {g.identifier for g in (await User.filter(id=u.id).prefetch_related("groups").first()).groups or []}
        self.assertIn("core_internal", held, "an app group must still imply backend access")
        self.assertIn("core_portal", held, "holding both types is a supported state")

        self.assertEqual(await _billable(User).filter(Q(id=u.id)).count(), 1,
                         "an account with backend access occupies a seat whatever else it holds")
        with _patch(await _billable(User).count() - 1):
            with self.assertRaises(HTTPException):
                await auth._enforce_login_seat_limit(u)

    async def test_a_new_user_is_billed_because_the_template_grants_access(self):
        """Counting positively must not UNDER-bill by omission, and it doesn't: a user created
        with no explicit groups still starts from the Default User Template, which carries
        `core_internal`. So "forgot to set groups" is not a free seat."""
        User = get_model("User")
        u = (await User.create(name="Fresh", email="seat_fresh@x.com", hashed_password="x"))[0]
        held = {g.identifier for g in (await User.filter(id=u.id).prefetch_related("groups").first()).groups or []}
        self.assertIn("core_internal", held, "the default template grants backend access")
        self.assertEqual(await _billable(User).filter(Q(id=u.id)).count(), 1)

    async def test_moving_an_account_to_self_service_releases_its_seat(self):
        """The converse, and the point of counting by access: take the backend away and the
        seat goes with it — no second exemption list to keep in step. This is what lets a
        self-service tier exist without touching the gate again."""
        User, Group = get_model("User"), get_model("Group")
        portal = await Group.filter(identifier="core_portal").first()
        u = await _staff("Demoted", "seat_demoted@x.com")
        self.assertEqual(await _billable(User).filter(Q(id=u.id)).count(), 1, "staff hold a seat")

        await u.update(groups=[["set", [portal.id]]])  # self-service only, no backend
        self.assertEqual(await _billable(User).filter(Q(id=u.id)).count(), 0,
                         "an account with no backend access holds no seat")
        with _patch(1):
            await auth._enforce_login_seat_limit(u)  # and is never blocked by the cap

    async def test_membership_join_does_not_inflate_the_count(self):
        """`count()` over a to-many membership test must count USERS, not group rows — an
        inflated rank would lock out accounts that are inside the cap."""
        User = get_model("User")
        before = await _billable(User).count()
        await _staff("CountA", "seat_count_a@x.com")
        await _staff("CountB", "seat_count_b@x.com", extra_groups=[await self._internal_implying_group("Seat Probe Ops")])
        self.assertEqual(await _billable(User).count(), before + 2,
                         "two new staff must add exactly two seats")
