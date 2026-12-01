# SPDX-License-Identifier: Apache-2.0
"""The security gate, and the rules it is there to hold.

Two jobs. The first is the ratchet: the tree is clean right now, and this fails the moment
it isn't — a model shipped without a grant, a grant left on a link table, a portal grant
whose rows nobody scoped. The second is proving the gate can actually see those things, by
feeding it a module that has each fault and checking it says so; a gate that returns an
empty list because its scan quietly found nothing would otherwise look exactly like a clean
tree.

Static (AST + YAML) like the gate itself, so it covers every module on disk regardless of
which ones this test database happens to install.
"""

import os
import textwrap

import fullfinity
from fullfinity.engine.security_gate import check_security, _load_exceptions
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _write_module(repo_root: str, identifier: str, model_src: str, security_src: str) -> None:
    """A minimal module inside a throwaway repo root: manifest, one model file, one security file."""
    path = os.path.join(repo_root, "fullfinity", "modules", identifier)
    os.makedirs(os.path.join(path, "models"), exist_ok=True)
    os.makedirs(os.path.join(path, "security"), exist_ok=True)
    with open(os.path.join(path, "manifest.yaml"), "w", encoding="utf-8") as fh:
        fh.write(
            f"name: {identifier}\nidentifier: {identifier}\nversion: '1.0'\n"
            f"category: module_category_tools\ndescription: gate fixture\ndependencies: [core]\n"
        )
    with open(os.path.join(path, "models", "models.py"), "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(model_src))
    with open(os.path.join(path, "security", "security.yaml"), "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(security_src))


class TestSecurityGateHoldsTheTree(TestCase):
    async def test_shipped_tree_is_clean(self):
        violations = check_security(REPO_ROOT)
        self.assertEqual(
            violations,
            [],
            "Security gate violations in the tree:\n" + "\n".join(violations),
        )

    async def test_every_exception_states_a_reason(self):
        """A waiver without a reason is just the omission it was meant to replace.

        `_load_exceptions` drops any entry missing model/rule/reason, so an unexplained
        waiver silently stops waiving and the gate fails — this asserts the file the tree
        actually ships parses into the entries it appears to contain.
        """
        import yaml

        path = os.path.join(REPO_ROOT, "fullfinity", "engine", "security_exceptions.yaml")
        raw = yaml.safe_load(open(path, encoding="utf-8")) or {}
        declared = raw.get("exceptions") or []
        loaded = _load_exceptions(REPO_ROOT)
        loaded_count = sum(len(rules) for rules in loaded.values())
        self.assertEqual(
            len(declared),
            loaded_count,
            "Every exception needs model, rule AND a non-empty reason — one of them is bare.",
        )


class TestSecurityGateDetects(TestCase):
    """Each rule, against a module written to break exactly that rule."""

    def _run(self, repo_root, identifier, model_src, security_src):
        _write_module(repo_root, identifier, model_src, security_src)
        return check_security(repo_root, only_module=identifier)

    async def test_a1_missing_grant(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            violations = self._run(
                tmp,
                "gate_a1",
                """
                from fullfinity.engine.base import *

                class GateUngranted(Model):
                    _verbose_name = "Gate Ungranted"
                    name = Char(max_length=64)
                """,
                "[]\n",
            )
        self.assertTrue(
            any(v.startswith("A1") and "GateUngranted" in v for v in violations),
            f"A1 did not fire for a model with no grant: {violations}",
        )

    async def test_a1_ignores_transient_and_link_tables(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            violations = self._run(
                tmp,
                "gate_a1_ok",
                """
                from fullfinity.engine.base import *

                class GateWizard(Model):
                    _verbose_name = "Gate Wizard"
                    _transient = True
                    name = Char(max_length=64)

                class GateLink(Model):
                    left = ManyToOne("GateWizard", related_name="links", on_delete="CASCADE")
                    right = ManyToOne("GateWizard", related_name="rlinks", on_delete="CASCADE")

                class GateOwner(Model):
                    _verbose_name = "Gate Owner"
                    peers = ManyToMany("GateWizard", through="GateLink", related_name="owners")
                """,
                """
                - data_type: ModelAccess
                  identifier: gate_owner_access
                  name: Gate Owner Access
                  model: GateOwner
                  read_perm: true
                  write_perm: true
                  create_perm: true
                  delete_perm: true
                  group: core_admin
                """,
            )
        self.assertEqual(
            [v for v in violations if v.startswith("A1")],
            [],
            f"A1 fired for a transient model or a link table: {violations}",
        )

    async def test_a2_grant_on_link_table_and_unknown_model(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            violations = self._run(
                tmp,
                "gate_a2",
                """
                from fullfinity.engine.base import *

                class GateThing(Model):
                    _verbose_name = "Gate Thing"
                    name = Char(max_length=64)

                class GateThingLink(Model):
                    a = ManyToOne("GateThing", related_name="la", on_delete="CASCADE")
                    b = ManyToOne("GateThing", related_name="lb", on_delete="CASCADE")

                class GateHolder(Model):
                    _verbose_name = "Gate Holder"
                    things = ManyToMany("GateThing", through="GateThingLink", related_name="holders")
                """,
                """
                - data_type: ModelAccess
                  identifier: gate_thing_access
                  name: Gate Thing Access
                  model: GateThing
                  read_perm: true
                  write_perm: true
                  create_perm: true
                  delete_perm: true
                  group: core_admin
                - data_type: ModelAccess
                  identifier: gate_holder_access
                  name: Gate Holder Access
                  model: GateHolder
                  read_perm: true
                  write_perm: true
                  create_perm: true
                  delete_perm: true
                  group: core_admin
                - data_type: ModelAccess
                  identifier: gate_link_access
                  name: Gate Link Access
                  model: GateThingLink
                  read_perm: true
                  write_perm: true
                  create_perm: true
                  delete_perm: true
                  group: core_admin
                - data_type: ModelAccess
                  identifier: gate_ghost_access
                  name: Gate Ghost Access
                  model: GateModelThatDoesNotExist
                  read_perm: true
                  write_perm: true
                  create_perm: true
                  delete_perm: true
                  group: core_admin
                """,
            )
        self.assertTrue(
            any(v.startswith("A2") and "GateThingLink" in v for v in violations),
            f"A2 did not fire for a grant on a link table: {violations}",
        )
        self.assertTrue(
            any(v.startswith("A2") and "GateModelThatDoesNotExist" in v for v in violations),
            f"A2 did not fire for a grant on an unknown model: {violations}",
        )

    async def test_r1_portal_grant_without_a_rule(self):
        """The rule that matters most: a portal grant nobody scoped."""
        import tempfile

        model_src = """
            from fullfinity.engine.base import *

            class GateCustomerDoc(Model):
                _verbose_name = "Gate Customer Doc"
                name = Char(max_length=64)
                contact = ManyToOne("Contact", related_name="gate_docs", on_delete="CASCADE")
            """
        grant = """
            - data_type: ModelAccess
              identifier: gate_doc_portal_access
              name: Gate Doc Portal Access
              model: GateCustomerDoc
              read_perm: true
              write_perm: false
              create_perm: false
              delete_perm: false
              group: core_portal
            """
        with tempfile.TemporaryDirectory() as tmp:
            violations = self._run(tmp, "gate_r1", model_src, grant)
        self.assertTrue(
            any(v.startswith("R1") and "GateCustomerDoc" in v for v in violations),
            f"R1 did not fire for an unscoped portal grant: {violations}",
        )

        # …and stops firing once the rule is there.
        with tempfile.TemporaryDirectory() as tmp:
            violations = self._run(
                tmp,
                "gate_r1",
                model_src,
                grant
                + """
                - data_type: RecordRule
                  identifier: gate_doc_portal_rule
                  name: 'Gate Doc: Portal Own'
                  model: GateCustomerDoc
                  groups:
                  - - set
                    - - core_portal
                  rule: Q(contact__user__id__eq=uid)
                  read_perm: true
                  write_perm: false
                  create_perm: false
                  delete_perm: false
                """,
            )
        self.assertEqual(
            [v for v in violations if v.startswith("R1")],
            [],
            f"R1 still fired after the portal rule was added: {violations}",
        )

    async def test_r3_a_rule_without_groups_scopes_nothing(self):
        """A groupless rule is never loaded, so it must neither pass R1 nor go unreported."""
        import tempfile

        model_src = """
            from fullfinity.engine.base import *

            class GateGlobalDoc(Model):
                _verbose_name = "Gate Global Doc"
                name = Char(max_length=64)
                contact = ManyToOne("Contact", related_name="gate_global_docs", on_delete="CASCADE")
            """
        security = """
            - data_type: ModelAccess
              identifier: gate_global_portal_access
              name: Gate Global Portal Access
              model: GateGlobalDoc
              read_perm: true
              write_perm: false
              create_perm: false
              delete_perm: false
              group: core_portal
            - data_type: RecordRule
              identifier: gate_global_rule
              name: 'Gate Global: Own'
              model: GateGlobalDoc
              rule: Q(contact__user__id__eq=uid)
              read_perm: true
              write_perm: false
              create_perm: false
              delete_perm: false
            """
        with tempfile.TemporaryDirectory() as tmp:
            violations = self._run(tmp, "gate_r3", model_src, security)
        self.assertTrue(
            any(v.startswith("R3") and "gate_global_rule" in v for v in violations),
            f"R3 did not fire for a rule with no groups: {violations}",
        )
        self.assertTrue(
            any(v.startswith("R1") and "GateGlobalDoc" in v for v in violations),
            f"a groupless rule still counted as scoping the portal grant: {violations}",
        )

    async def test_r2_owner_model_with_no_row_scoping(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            violations = self._run(
                tmp,
                "gate_r2",
                """
                from fullfinity.engine.base import *

                class GatePersonalNote(Model):
                    _verbose_name = "Gate Personal Note"
                    name = Char(max_length=64)
                    user = ManyToOne("User", related_name="gate_notes", on_delete="CASCADE")
                """,
                """
                - data_type: ModelAccess
                  identifier: gate_note_access
                  name: Gate Note Access
                  model: GatePersonalNote
                  read_perm: true
                  write_perm: true
                  create_perm: true
                  delete_perm: true
                  group: core_internal
                """,
            )
        self.assertTrue(
            any(v.startswith("R2") and "GatePersonalNote" in v for v in violations),
            f"R2 did not fire for a per-user model with no row scoping: {violations}",
        )


class TestModuleOwnWaivers(TestCase):
    """A module outside the engine records its waivers in its own folder — and only its own.

    The gates read `engine/security_exceptions.yaml` / `engine/menu_exceptions.yaml`, which a
    module in a MODULE_PATHS folder cannot write. Each module may carry the same files at its
    root; an entry there must not be able to silence a finding in another module.
    """

    _MODEL = """
        from fullfinity.engine.base import *

        class GatePublicNotice(Model):
            _verbose_name = "Gate Public Notice"
            name = Char(max_length=64)
        """
    _GRANT = """
        - data_type: ModelAccess
          identifier: gate_notice_portal_access
          name: Gate Notice Portal Access
          model: GatePublicNotice
          read_perm: true
          write_perm: false
          create_perm: false
          delete_perm: false
          group: core_portal
        """
    _WAIVER = (
        "exceptions:\n"
        "- model: GatePublicNotice\n"
        "  rule: R1\n"
        "  reason: Notices are published to every portal user by design.\n"
    )

    async def test_a_module_waives_its_own_finding(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            _write_module(tmp, "gate_own_waiver", self._MODEL, self._GRANT)
            with open(
                os.path.join(tmp, "fullfinity", "modules", "gate_own_waiver", "security_exceptions.yaml"),
                "w",
                encoding="utf-8",
            ) as fh:
                fh.write(self._WAIVER)
            violations = check_security(tmp, only_module="gate_own_waiver")
        self.assertEqual([v for v in violations if v.startswith("R1")], [], violations)

    async def test_a_module_cannot_waive_another_modules_finding(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            _write_module(tmp, "gate_victim", self._MODEL, self._GRANT)
            _write_module(tmp, "gate_other", "", "[]\n")
            with open(
                os.path.join(tmp, "fullfinity", "modules", "gate_other", "security_exceptions.yaml"),
                "w",
                encoding="utf-8",
            ) as fh:
                fh.write(self._WAIVER)
            violations = check_security(tmp, only_module="gate_victim")
        self.assertTrue(
            any(v.startswith("R1") and "GatePublicNotice" in v for v in violations),
            f"Another module's waiver silenced R1: {violations}",
        )

    async def test_menu_waiver_is_limited_to_its_module(self):
        import tempfile

        from fullfinity.engine.menu_gate import _load_module_exceptions

        with tempfile.TemporaryDirectory() as tmp:
            _write_module(tmp, "gate_menus", "", "[]\n")
            with open(
                os.path.join(tmp, "fullfinity", "modules", "gate_menus", "menu_exceptions.yaml"),
                "w",
                encoding="utf-8",
            ) as fh:
                fh.write(
                    "exceptions:\n"
                    "- key: 'M3 gate_menus:gate_menus_kiosk'\n"
                    "  reason: A kiosk login, never an administrator's.\n"
                    "- key: 'M3 sales:sales_user_group'\n"
                    "  reason: Not this module's to waive.\n"
                )
            waived = _load_module_exceptions(tmp)
        self.assertIn("M3 gate_menus:gate_menus_kiosk", waived)
        self.assertNotIn("M3 sales:sales_user_group", waived)
