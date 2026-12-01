# SPDX-License-Identifier: Apache-2.0
"""Model-level access as a QUESTION — `Model.probe_access(op)` — and where the engine asks it.

Enforcement (`validate_access`, `validate_model_read_access`) answers "may this go ahead?"
and refuses if not. Some engine code needs the other half: "may this user see that model at
all?", asked about a model it merely *encountered*. Bulk hydration is the case that forced
it — any module may hang a relation off a model it does not own (install payroll and
Employee grows `payslips`; recruitment and it grows `applicants`), so hydrating everything a
model carries meant an unrelated module's ACL could refuse the read of the PARENT. An hr_user
listing employees got "You are not allowed to perform read operations on model Payslip".

Both sides go through one decision (`_model_access_denial`), so the asked answer and the
enforced one cannot drift apart. Skipping leaks nothing: the relation is left unhydrated,
serialize() drops what the user may not see, and reaching for it directly still enforces.
"""

from fullfinity.engine.base import AccessError, get_model
from fullfinity.engine.models import elevate
from fullfinity.engine.testing import TestCase


class TestAccessProbe(TestCase):
    async def test_probe_access_agrees_with_enforcement(self):
        """The probe and the raise are the same decision, for every operation."""
        Params = get_model("Params")
        async with self.act_as_role("core_user"):
            for operation in ("read", "create", "update", "delete"):
                allowed = Params.probe_access(operation)
                try:
                    await Params.validate_access([], operation, self.env)
                    enforced = True
                except AccessError:
                    enforced = False
                self.assertEqual(
                    allowed, enforced,
                    f"probe_access({operation!r}) said {allowed} but enforcement said {enforced}",
                )

    async def test_probe_access_is_true_under_elevate(self):
        """Elevated code bypasses ACLs, so the probe must not report a false refusal —
        otherwise a system job would silently skip loading data it is entitled to."""
        User = get_model("User")
        with elevate():
            self.assertTrue(User.probe_access("read"))
            self.assertTrue(User.probe_access("delete"))

    async def test_probe_access_read_defaults(self):
        """`read` is the default operation — the question hydration asks."""
        Params = get_model("Params")
        async with self.act_as_role("core_user"):
            self.assertEqual(Params.probe_access(), Params.probe_access("read"))

    async def test_unreadable_relation_is_skipped_not_refused(self):
        """A relation the user cannot read must not fail the read of the record carrying it.

        The gate is staged rather than borrowed from a shipped role, so the test proves the
        behaviour instead of depending on which models today's roles happen to exclude: a
        group that may read Contact and nothing else, reading a Contact while prefetching its
        `user` relation. Before the skip this raised "not allowed to read User" and lost the
        Contact with it — the failure a payroll install produced on the employee list.
        """
        Contact = get_model("Contact")
        Group = get_model("Group")
        ModelAccess = get_model("ModelAccess")
        ModelRegistry = get_model("ModelRegistry")

        User = get_model("User")
        Company = get_model("Company")

        group = await Group.create(name="Contact Reader Probe", identifier="access_probe_contact_reader")
        contact_model = await ModelRegistry.filter(model="Contact").first()
        self.assertIsNotNone(contact_model, "Contact must be in the model registry")
        await ModelAccess.create(
            name="Contact Reader Probe / Contact",
            model=contact_model,
            group=group,
            read_perm=True,
        )
        contact = await Contact.create(name="Access Probe Contact")

        # `act_as_role` reuses a role user keyed by email, and a user created without an
        # explicit `groups` value inherits the Default User Template's — which can read User
        # and would erase the very gate this test needs. So the role user is staged here
        # holding the group above and nothing else that reads anything: Public is the
        # minimal answer to the mandatory User Type category (it grants website pages and
        # languages, none of which this test looks at). act_as_role then finds it by email
        # and uses it as is.
        public = await Group.filter(identifier="core_public").first()
        await User.create(
            name="role:access_probe_contact_reader",
            email="role_access_probe_contact_reader@test.fullfinity",
            state="Activated",
            default_company=await Company.filter().first(),
            groups=[["link", [group.id, public.id]]],
        )

        async with self.act_as_role("access_probe_contact_reader"):
            # The premise: Contact is readable, the relation hanging off it is not.
            self.assertTrue(Contact.probe_access("read"))
            self.assertFalse(get_model("User").probe_access("read"))

            rows = await Contact.filter(id=contact.id).prefetch_related("user").all()
            self.assertEqual(len(rows), 1, "the gated relation must not take the read with it")
            self.assertEqual(rows[0].id, contact.id)
