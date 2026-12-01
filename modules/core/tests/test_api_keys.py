# SPDX-License-Identifier: Apache-2.0
"""API keys and service accounts.

Two rules carry the whole design and both are pinned here:

  * A key authenticates as its user and carries exactly that user's authority — there is no
    second permission system, so these tests assert identity resolution, not scopes.
  * A service account can NEVER hold an interactive session. That single restriction is what
    makes the seat exemption safe to grant without capping how many may exist, so a regression
    in it is a billing hole, not just an auth bug.
"""

from datetime import date, datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model
from fullfinity.engine.models import elevate
from fullfinity.modules.core.models.user_api_key import hash_key, KEY_PREFIX


async def _make_service_account(name="Test Integration"):
    User = get_model("User")
    with elevate():
        users = await User.create(
            name=name,
            email=f"{name.lower().replace(' ', '-')}@service.invalid",
            service_account=True,
            state="Activated",
        )
    return users[0]


class ApiKeyResolutionTest(TestCase):
    async def test_issued_key_authenticates_as_its_owner(self):
        account = await _make_service_account("Shopify Sync")
        Key = get_model("UserApiKey")
        record, raw = await Key.issue(account.id, "Shopify Sync")

        assert raw.startswith(KEY_PREFIX), "a key must be recognisable by its prefix"
        assert await Key.resolve(raw) == account.id

    async def test_plaintext_is_never_stored(self):
        account = await _make_service_account("No Plaintext")
        Key = get_model("UserApiKey")
        record, raw = await Key.issue(account.id, "No Plaintext")

        with elevate():
            stored = await Key.filter(id=record.id).first()
        # The only stored form is the hash; the hint is a fragment, never the whole key.
        assert stored.key_hash == hash_key(raw)
        assert raw not in stored.key_hint
        assert stored.key_hash != raw

    async def test_unknown_and_malformed_keys_resolve_to_nobody(self):
        Key = get_model("UserApiKey")
        assert await Key.resolve("") is None
        assert await Key.resolve(None) is None
        assert await Key.resolve("not-a-key") is None
        assert await Key.resolve(KEY_PREFIX + "totally-made-up") is None

    async def test_revoked_key_is_refused(self):
        account = await _make_service_account("Revoked")
        Key = get_model("UserApiKey")
        record, raw = await Key.issue(account.id, "Revoked")
        assert await Key.resolve(raw) == account.id

        await record.action_revoke()
        assert await Key.resolve(raw) is None, "a revoked key must stop authenticating at once"

    async def test_expired_key_is_refused(self):
        account = await _make_service_account("Expired")
        Key = get_model("UserApiKey")
        # `resolve()` compares against `datetime.utcnow().date()`, so the fixture must be
        # relative to the SAME calendar — `date.today()` is local, and between local
        # midnight and UTC midnight "yesterday, locally" is still today in UTC, which made
        # this pass or fail depending on the hour it was run.
        record, raw = await Key.issue(
            account.id, "Expired", expires_on=datetime.utcnow().date() - timedelta(days=1)
        )
        assert await Key.resolve(raw) is None

    async def test_key_of_archived_account_is_refused(self):
        """Deactivating the account is the one action an admin expects to cut off everything
        it holds — the keys must not outlive it."""
        account = await _make_service_account("Archived Owner")
        Key = get_model("UserApiKey")
        record, raw = await Key.issue(account.id, "Archived Owner")
        assert await Key.resolve(raw) == account.id

        with elevate():
            await account.update(active=False)
        assert await Key.resolve(raw) is None

    async def test_last_used_is_stamped_but_throttled(self):
        account = await _make_service_account("Throttled")
        Key = get_model("UserApiKey")
        record, raw = await Key.issue(account.id, "Throttled")

        await Key.resolve(raw)
        with elevate():
            first = (await Key.filter(id=record.id).first()).last_used
        assert first is not None, "first use must stamp last_used"

        await Key.resolve(raw)
        with elevate():
            second = (await Key.filter(id=record.id).first()).last_used
        assert second == first, "a second call inside the window must not write again"


class ServiceAccountSessionTest(TestCase):
    async def test_service_account_is_refused_an_interactive_login(self):
        from fullfinity.engine.api.auth import refuse_service_account_login
        from fastapi import HTTPException

        account = await _make_service_account("No Login")
        try:
            refuse_service_account_login(account)
        except HTTPException as exc:
            assert exc.status_code == 403
            assert exc.detail == "SERVICE_ACCOUNT_NO_SESSION"
        else:
            raise AssertionError("a service account must not be allowed to log in")

    async def test_ordinary_user_is_unaffected(self):
        from fullfinity.engine.api.auth import refuse_service_account_login

        User = get_model("User")
        with elevate():
            users = await User.create(
                name="Real Person", email="person@example.com", state="Activated"
            )
        refuse_service_account_login(users[0])  # must not raise


class NewKeyButtonTest(TestCase):
    """The register's "New API Key" button must work whether or not rows are ticked.

    `/api/execute` loops the selected ids and passes each record positionally, so a method with
    nowhere to put it raises TypeError the moment a checkbox is on — a create button breaking
    because of an unrelated selection.
    """

    async def test_opens_the_wizard_with_no_selection(self):
        Key = get_model("UserApiKey")
        result = await Key.action_new_key()
        assert result["type"] == "wizard"
        assert result["model"] == "ApiKeyNewWizard"

    async def test_is_dispatched_as_class_level_so_a_selection_cannot_reach_it(self):
        """The declaration is what protects this, not a dummy parameter.

        `/api/execute` calls a class-level action once with no record. Before that, it looped
        the selected ids and passed each one positionally, so ticking any checkbox turned this
        button into `TypeError: takes 1 positional argument but 2 were given`.
        """
        from fullfinity.engine.models import is_recordset_method, is_class_level_method

        Key = get_model("UserApiKey")
        assert is_class_level_method(Key, "action_new_key") is True
        assert is_recordset_method(Key, "action_new_key") is False

        # And the two per-record shapes must NOT be mistaken for class-level.
        assert is_class_level_method(Key, "action_revoke") is False   # `self`
        assert is_class_level_method(Key, "issue") is False           # (cls, user_id, …)


class ExternalAccessRefusalTest(TestCase):
    """An integration may not be given an external user type.

    The picker hides `core_portal`/`core_public`, but a picker filter is a UI scope and does
    not police a direct call — so the refusal is asserted at the model, where it actually binds.
    """

    async def _refuses(self, identifier):
        from fullfinity.engine.exceptions import ValidationError

        Group = get_model("Group")
        Wizard = get_model("ApiKeyNewWizard")
        with elevate():
            group = await Group.filter(identifier=identifier).first()
        assert group is not None, f"{identifier} must exist for this test to mean anything"

        # `new()` — a transient has no table, so `create()` would try to INSERT into one.
        wizard = await Wizard.new(
            {"name": f"Bad {identifier}", "groups": [["link", [group.id]]]}
        )
        try:
            await wizard.action_create()
        except ValidationError:
            return
        raise AssertionError(f"granting {identifier} to a service account must be refused")

    async def test_portal_is_refused(self):
        await self._refuses("core_portal")

    async def test_public_is_refused(self):
        await self._refuses("core_public")


class SeatExemptionTest(TestCase):
    async def test_service_account_does_not_consume_a_seat(self):
        """The seat predicate in `_enforce_login_seat_limit` must exclude service accounts.

        Asserted against the same Q the enforcement builds, because the exemption is only safe
        while it stays tied to "cannot log in" — if this drifts, marking staff as service
        accounts becomes a way to stop paying.
        """
        from fullfinity.engine.Q import Q
        from fullfinity.engine.licensing.seats import billable_user_q

        User = get_model("User")
        Group = get_model("Group")
        account = await _make_service_account("Unbilled")

        # Hand it the group a seat is counted BY, so the exclusion is what the assertion
        # actually exercises — otherwise this passes for the unrelated reason that a bare
        # account holds no groups at all.
        internal = await Group.filter(identifier="core_internal").first()
        with elevate():
            await account.update(groups=[["link", [internal.id]]])
            counted = await User.filter(billable_user_q() & Q(id=account.id)).count()
        assert counted == 0, "a service account must not be billable"


class PickerVisibilityTest(TestCase):
    """A service account is a credential's identity, never one of the people a picker offers.

    Every relation to `User` resolves its options through `User.name_search`, so the rule is
    asserted there — the one place that covers a salesperson field, an assignee, a channel
    member and the next relation somebody adds.
    """

    async def _person(self, name="Real Person"):
        User = get_model("User")
        with elevate():
            users = await User.create(
                name=name,
                email=f"{name.lower().replace(' ', '.')}@example.test",
                state="Activated",
            )
        return users[0]

    async def test_service_account_is_not_offered_as_an_option(self):
        User = get_model("User")
        person = await self._person("Picker Person")
        account = await _make_service_account("Picker Integration")

        found = {u.id for u in await User.name_search(term=None, limit=200)}
        assert person.id in found, "a real user must still be offered"
        assert account.id not in found, "a service account must not appear in a user picker"

    async def test_matching_by_name_does_not_surface_one_either(self):
        """The exclusion has to survive a term that matches the account exactly — that is the
        case a user hits when they type the integration's name looking for a colleague."""
        User = get_model("User")
        account = await _make_service_account("Zapier Bridge")

        found = {u.id for u in await User.name_search(term="Zapier Bridge", limit=200)}
        assert account.id not in found

    async def test_a_picker_can_opt_in(self):
        from fullfinity.engine.context import name_search_ctx

        User = get_model("User")
        account = await _make_service_account("Opted In")

        token = name_search_ctx.set({"include_service_accounts": True})
        try:
            found = {u.id for u in await User.name_search(term=None, limit=200)}
        finally:
            name_search_ctx.reset(token)
        assert account.id in found, "an explicit opt-in must still reach service accounts"

    async def test_caller_filters_are_narrowed_not_replaced(self):
        """The scope ANDs onto whatever the field's own `filter=` asked for — it must not
        drop the caller's restriction, nor be dropped by it."""
        from fullfinity.engine.Q import Q

        User = get_model("User")
        person = await self._person("Filtered Person")
        account = await _make_service_account("Filtered Integration")

        only_account = await User.name_search(filters=Q(id=account.id), limit=200)
        assert [u.id for u in only_account] == [], "the caller's filter must not re-admit it"

        only_person = await User.name_search(filters=Q(id=person.id), limit=200)
        assert [u.id for u in only_person] == [person.id], "the caller's filter must still apply"

    async def _portal_user(self, name="Portal Customer"):
        User = get_model("User")
        Group = get_model("Group")
        with elevate():
            portal = await Group.filter(identifier="core_portal").first()
            assert portal is not None
            users = await User.create(
                name=name,
                email=f"{name.lower().replace(' ', '.')}@customer.test",
                state="Activated",
                groups=[["link", [portal.id]]],
            )
        return users[0]

    async def test_portal_login_is_not_offered_either(self):
        """A portal account is a customer, not a colleague — the same rule, one class wider."""
        User = get_model("User")
        person = await self._person("Staff Member")
        customer = await self._portal_user("Portal Buyer")

        found = {u.id for u in await User.name_search(term=None, limit=500)}
        assert person.id in found
        assert customer.id not in found

    async def test_a_new_user_is_offered_the_moment_it_exists(self):
        """The picker asks for a User Type, so a user who has not been given one would be
        invisible — which is exactly why "no type" is refused at the write (see
        MandatoryUserTypeTest). A user created with nothing but a name is offered."""
        User = get_model("User")
        with elevate():
            fresh = (await User.create(
                name="Brand New Newcomer",
                email="brand.new.newcomer@example.test",
                state="Pending",
            ))[0]

        found = {u.id for u in await User.name_search(term="Brand New", limit=200)}
        assert fresh.id in found

    async def test_an_employee_who_is_also_a_customer_is_still_offered(self):
        """The scope asks "is this person staff?", not "is this person free of a portal
        login" — an employee whose own customer record was given portal access holds both
        types and is still a colleague."""
        User = get_model("User")
        Group = get_model("Group")
        with elevate():
            internal = await Group.filter(identifier="core_internal").first()
            portal = await Group.filter(identifier="core_portal").first()
            both = (await User.create(
                name="Dual Type Employee",
                email="dual.type@example.test",
                state="Activated",
                groups=[["link", [internal.id, portal.id]]],
            ))[0]

        found = {u.id for u in await User.name_search(term="Dual Type", limit=200)}
        assert both.id in found

    async def test_the_two_opt_ins_are_independent(self):
        """An administration screen asking for integrations must not also be handed the
        customer list — and vice versa."""
        from fullfinity.engine.context import name_search_ctx

        User = get_model("User")
        account = await _make_service_account("Independent Integration")
        customer = await self._portal_user("Independent Buyer")

        token = name_search_ctx.set({"include_service_accounts": True})
        try:
            found = {u.id for u in await User.name_search(term="Independent", limit=200)}
        finally:
            name_search_ctx.reset(token)
        assert account.id in found
        assert customer.id not in found, "opting into service accounts must not admit portal logins"

        token = name_search_ctx.set({"include_external_users": True})
        try:
            found = {u.id for u in await User.name_search(term="Independent", limit=200)}
        finally:
            name_search_ctx.reset(token)
        assert customer.id in found
        assert account.id not in found, "opting into portal logins must not admit service accounts"

    async def test_workspace_channels_leave_service_accounts_out(self):
        """A channel the whole company is put into is a room of colleagues — an account that
        can never hold a session would sit in every one of them reading nothing."""
        from fullfinity.modules.core.models.collaborate import staff_user_ids

        person = await self._person("Channel Person")
        account = await _make_service_account("Channel Integration")

        with elevate():
            ids = set(await staff_user_ids())
        assert person.id in ids
        assert account.id not in ids


class MandatoryUserTypeTest(TestCase):
    """Every user answers the User Type category — "No Access" is not one of the answers.

    A typeless account signs in and reaches nothing, consumes a seat doing it, and is invisible
    to every query that asks who the staff are. The access picker stops offering the option;
    these pin the same refusal on the write paths a picker cannot police.
    """

    async def _group(self, identifier):
        Group = get_model("Group")
        with elevate():
            group = await Group.filter(identifier=identifier).first()
        assert group is not None, f"{identifier} must exist for this test to mean anything"
        return group

    async def test_the_user_type_groups_declare_the_requirement(self):
        for identifier in ("core_internal", "core_portal", "core_public"):
            group = await self._group(identifier)
            assert group.category_required is True, f"{identifier} must mark its category mandatory"

    async def test_a_user_with_no_type_is_refused(self):
        from fullfinity.engine.exceptions import ValidationError

        User = get_model("User")
        with elevate():
            try:
                await User.create(
                    name="Typeless Account",
                    email="typeless@example.test",
                    state="Activated",
                    groups=[],
                )
            except ValidationError as exc:
                assert "User Type" in str(exc), f"the message must name the category: {exc}"
                return
        raise AssertionError("a user with no User Type group must be refused")

    async def test_revoking_the_type_of_an_existing_user_is_refused(self):
        from fullfinity.engine.exceptions import ValidationError

        User = get_model("User")
        with elevate():
            user = (await User.create(
                name="Demoted Person",
                email="demoted.person@example.test",
                state="Activated",
            ))[0]
            try:
                await user.update(groups=[["clear"]])
            except ValidationError:
                return
        raise AssertionError("clearing a user's type must be refused, not silently accepted")

    async def test_an_implied_type_satisfies_it(self):
        """Settings implies Access Management implies Internal — the form shows Internal
        already selected, so the write path must agree with what the admin sees."""
        User = get_model("User")
        admin_group = await self._group("core_admin")
        with elevate():
            user = (await User.create(
                name="Implied Type Person",
                email="implied.type@example.test",
                state="Activated",
                groups=[["link", [admin_group.id]]],
            ))[0]
            await user.fetch_related("groups")
        assert user.id, "a user whose type comes through the implication chain must be accepted"

    async def test_a_portal_login_satisfies_it(self):
        portal = await self._group("core_portal")
        User = get_model("User")
        with elevate():
            user = (await User.create(
                name="Portal Signup",
                email="portal.signup@customer.test",
                state="Activated",
                groups=[["link", [portal.id]]],
            ))[0]
        assert user.id

    async def test_linking_a_group_keeps_the_type_the_user_already_had(self):
        """`link` ADDS — so granting a user an app group must not read as "replace".

        A constraint judges the record it is about to become, and the staging that builds
        that prospective set started from an empty collection for every record loaded the
        normal way: a `link` looked exactly like a `set`, so this refused a user who was
        keeping the very type the write left alone. Every constraint reading a to-many was
        affected; this is the one that noticed.
        """
        User = get_model("User")
        Group = get_model("Group")
        with elevate():
            user = (await User.create(
                name="Granted Extra Access",
                email="granted.extra@example.test",
                state="Activated",
            ))[0]
            internal = await Group.filter(identifier="core_internal").first()
            extra = (await Group.create(name="Extra Access Probe"))[0]
            await user.update(groups=[["link", [extra.id]]])
            await user.fetch_related("groups")

        # Compared by id: an ad-hoc group is stamped with a generated `identifier`, so
        # matching on a name never finds it.
        held = {g.id for g in (user.groups or [])}
        assert internal.id in held, "linking a group must not drop the user's type"
        assert extra.id in held, "the linked group must actually be linked"

    async def test_the_key_wizard_opens_on_internal(self):
        """The only type an integration may hold — so the wizard must not make an admin
        discover the requirement through a save that fails."""
        Wizard = get_model("ApiKeyNewWizard")
        internal = await self._group("core_internal")

        wizard = await Wizard.new({"name": "Defaulted Key"})
        await wizard.fetch_related("groups")
        assert internal.id in {g.id for g in (wizard.groups or [])}

    async def test_a_key_created_through_the_wizard_yields_a_typed_account(self):
        Wizard = get_model("ApiKeyNewWizard")
        User = get_model("User")

        async with self.act_as_role("core_admin"):
            wizard = await Wizard.new({"name": "Wizard Typed Key"})
            result = await wizard.action_create()
        assert result["model"] == "ApiKeySecretWizard"

        with elevate():
            account = await User.filter(name="Wizard Typed Key", service_account=True).first()
            assert account is not None
            await account.fetch_related("groups")
        assert "core_internal" in {g.identifier for g in (account.groups or [])}


class OnlyAccessManagersMintKeysTest(TestCase):
    """An API key is a lasting credential that outlives its creator's own access; any employee
    could mint one, keeping access past their offboarding and outside every review of users."""

    async def _create(self):
        wizard = await get_model("ApiKeyNewWizard").new({"name": "Integration"})
        return await wizard.action_create()

    async def test_an_ordinary_employee_cannot(self):
        from fullfinity.engine.exceptions import AccessError

        async with self.act_as_role("core_internal"):
            with self.assertRaises(AccessError):
                await self._create()

    async def test_someone_who_manages_access_can(self):
        async with self.act_as_role("core_internal", "core_access_management"):
            result = await self._create()
        self.assertEqual(result["model"], "ApiKeySecretWizard")
