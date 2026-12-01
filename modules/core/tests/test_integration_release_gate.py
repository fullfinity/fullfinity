# SPDX-License-Identifier: Apache-2.0
"""The integration-release gate — nothing reaches the Integrations catalogue unverified.

Every module in the integrations category is listed automatically, so an unverified
connector looks exactly like a finished one until a customer's payment never confirms. The
gate makes each one declare Ready (with the tests that prove it) or Withdrawn (with a reason).
These tests pin that the tree is clean, that the gate fails on each shape it exists for, and
that the PENDING ratchet only shrinks.
"""

import os
import tempfile

import yaml

from fullfinity.engine.testing import TestCase
from fullfinity.engine.integration_release_gate import (
    PENDING,
    category_choices,
    check_integration_releases,
    check_integration_vocabulary,
    shipped_kinds,
)

# tests → core → modules → fullfinity → the repository. (Four levels stopped at the
# `fullfinity` package, where no MODULE_ROOT exists — so the tree-is-clean check found no
# manifests at all and passed vacuously.)
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

_TEST_FILE = (
    "class ProbeTest:\n"
    "    async def test_happy(self):\n        pass\n"
    "    async def test_forged_signature_is_rejected(self):\n        pass\n"
    "    async def test_decline(self):\n        pass\n"
)


def _ready(**over):
    block = {
        "status": "Ready",
        "verified_on": "2026-11-01",
        "api": "Probe API v2",
        "docs": "https://example.com/api",
        "inbound": ["Signed webhook"],
        "tests": {
            "happy_path": "tests/test_probe.py::ProbeTest::test_happy",
            "inbound_verification": "tests/test_probe.py::ProbeTest::test_forged_signature_is_rejected",
            "failure_modes": ["tests/test_probe.py::ProbeTest::test_decline"],
        },
    }
    block.update(over)
    return block


class TestIntegrationReleaseGate(TestCase):
    def _run(self, release, category="module_category_integrations", identifier="probe_gateway",
             pending=frozenset()):
        with tempfile.TemporaryDirectory() as tmp:
            module = os.path.join(tmp, "fullfinity", "modules", identifier)
            os.makedirs(os.path.join(module, "tests"))
            with open(os.path.join(module, "tests", "test_probe.py"), "w") as fh:
                fh.write(_TEST_FILE)
            manifest = {"name": "Probe", "identifier": identifier, "category": category}
            if release is not None:
                manifest["integration_release"] = release
            with open(os.path.join(module, "manifest.yaml"), "w") as fh:
                yaml.safe_dump(manifest, fh)
            return check_integration_releases(tmp, pending=pending)

    async def test_the_tree_is_clean(self):
        self.assertTrue(os.path.isdir(os.path.join(REPO_ROOT, "fullfinity", "modules")), REPO_ROOT)
        findings = check_integration_releases(REPO_ROOT)
        self.assertEqual(findings, [], "unverified integrations in the catalogue:\n  "
                         + "\n  ".join(findings))

    async def test_a_complete_record_passes(self):
        self.assertEqual(self._run(_ready()), [])
        self.assertEqual(self._run({"status": "Withdrawn", "reason": "No sandbox."}), [])

    async def test_a_listed_module_without_a_record_fails(self):
        findings = self._run(None)
        self.assertEqual(len(findings), 1)
        self.assertIn("no `integration_release`", findings[0])

    async def test_a_missing_test_fails(self):
        """The record is not prose: renaming the test that proves a forged webhook is refused
        must fail the build, not leave a claim pointing at nothing."""
        block = _ready()
        block["tests"]["inbound_verification"] = "tests/test_probe.py::ProbeTest::test_gone"
        self.assertTrue(any("no method test_gone" in f for f in self._run(block)))
        block["tests"]["inbound_verification"] = "tests/test_nowhere.py::ProbeTest::test_happy"
        self.assertTrue(any("no file" in f for f in self._run(block)))

    async def test_inbound_requires_a_rejection_test(self):
        block = _ready()
        del block["tests"]["inbound_verification"]
        self.assertTrue(any("inbound_verification is missing" in f for f in self._run(block)))
        # Polled only: nothing comes in, nothing to reject.
        self.assertEqual(self._run(_ready(inbound=["Polled"], tests={
            "happy_path": "tests/test_probe.py::ProbeTest::test_happy",
            "failure_modes": "tests/test_probe.py::ProbeTest::test_decline",
        })), [])

    async def test_ready_needs_a_failure_test_and_a_vendor_reference(self):
        block = _ready(docs="", api="")
        del block["tests"]["failure_modes"]
        findings = self._run(block)
        self.assertTrue(any("failure_modes is missing" in f for f in findings))
        self.assertTrue(any(".docs" in f for f in findings))
        self.assertTrue(any(".api" in f for f in findings))

    async def test_bad_status_and_vocabulary_fail(self):
        self.assertTrue(self._run({"status": "Beta"}))
        self.assertTrue(any("inbound has" in f for f in self._run(_ready(inbound=["webhook"]))))
        self.assertTrue(any("reason" in f for f in self._run({"status": "Withdrawn"})))

    async def test_a_record_on_a_module_that_is_never_listed_fails(self):
        self.assertTrue(self._run(_ready(), category="module_category_tools"))

    async def test_pending_is_a_ratchet(self):
        """PENDING may only shrink; an entry that has gained its record must be removed."""
        self.assertLessEqual(PENDING, frozenset({"l10n_gb_mtd"}))
        self.assertEqual(self._run(None, pending=frozenset({"probe_gateway"})), [])
        self.assertTrue(any("remove it from PENDING" in f
                            for f in self._run(_ready(), pending=frozenset({"probe_gateway"}))))


_CATEGORIES = ["Online Payment", "Shipping", "Other"]
_KINDS = ["payments", "shipping"]


class TestIntegrationVocabularyGate(TestCase):
    """The category is the catalogue shelf and `provides` is how code finds providers; both
    fail silently when wrong (an uncategorized listing, a provider no lookup ever finds), so
    every first-party misuse fails the build. Each refusal is pinned here."""

    def _run(self, manifest_extra=None, files=None, identifier="probe_gateway", root="fullfinity/modules"):
        with tempfile.TemporaryDirectory() as tmp:
            module = os.path.join(tmp, *root.split("/"), identifier)
            os.makedirs(os.path.join(module, "models"))
            manifest = {"name": "Probe", "identifier": identifier,
                        "category": "module_category_integrations"}
            manifest.update(manifest_extra or {})
            with open(os.path.join(module, "manifest.yaml"), "w") as fh:
                yaml.safe_dump(manifest, fh)
            for rel, text in (files or {}).items():
                path = os.path.join(module, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as fh:
                    fh.write(text)
            return check_integration_vocabulary(tmp, categories=_CATEGORIES, kinds=_KINDS)

    async def test_the_tree_is_clean(self):
        findings = check_integration_vocabulary(REPO_ROOT)
        self.assertEqual(findings, [], "integration vocabulary misuse:\n  " + "\n  ".join(findings))

    async def test_the_vocabularies_are_read_from_their_one_definition(self):
        """Read statically from the Selection and the seeded kinds — never re-listed."""
        self.assertEqual(category_choices(REPO_ROOT), [
            "Online Payment", "Banking", "Accounting", "Shipping", "Sales Channels", "Marketing",
            "Communication", "Storage", "Sign-In", "Automation", "AI", "Other",
        ])
        self.assertEqual(sorted(shipped_kinds(REPO_ROOT)),
                         ["bank_feed", "e_invoicing", "messaging", "payments", "shipping"])

    async def test_a_known_category_and_kind_pass(self):
        self.assertEqual(self._run({"integration_category": "Other", "provides": ["payments"]}), [])

    async def test_an_unknown_category_fails(self):
        findings = self._run({"integration_category": "Marketplace"})
        self.assertEqual(len(findings), 1)
        self.assertIn("not a catalogue category", findings[0])

    async def test_a_catalogue_module_without_a_category_fails(self):
        findings = self._run()
        self.assertEqual(len(findings), 1)
        self.assertIn("no integration_category", findings[0])

    async def test_an_unknown_kind_fails(self):
        findings = self._run({"integration_category": "Other", "provides": ["payment"]})
        self.assertEqual(len(findings), 1)
        self.assertIn("not a shipped integration kind", findings[0])
        self.assertTrue(any("must be a list" in f for f in self._run({"provides": "payments"})))

    async def test_adding_a_category_through_selection_add_fails(self):
        findings = self._run({"integration_category": "Other"}, files={"models/probe.py": (
            "class ProbeIntegration(Model):\n"
            "    __inherit__ = 'Integration'\n"
            "    _selection_add = {'integration_category': ['Probing']}\n"
        )})
        self.assertEqual(len(findings), 1)
        self.assertIn("_selection_add", findings[0])

    async def test_custom_modules_are_first_party_too(self):
        self.assertTrue(self._run({"integration_category": "Probing"}, root="custom"))
        self.assertTrue(self._run({"integration_category": "Other", "provides": ["teleport"]},
                                  root="fullfinity/enterprise"))

    async def test_a_provider_hook_without_its_kind_fails(self):
        """Implementing a kind's hook without declaring the kind: the code answers for the
        record, and no lookup ever finds it."""
        provider = {"models/probe.py": (
            "class ProbeIntegration(Model):\n"
            "    __inherit__ = 'Integration'\n"
            "    async def supports_shipping(self):\n"
            "        return True\n"
        )}
        findings = self._run({"integration_category": "Shipping"}, files=provider)
        self.assertEqual(len(findings), 1)
        self.assertIn("provides: [shipping]", findings[0])
        self.assertEqual(self._run({"integration_category": "Shipping", "provides": ["shipping"]},
                                   files=provider), [])
        # The interface module that DEFINES the base hook is not a provider of it.
        self.assertEqual(self._run({"category": "module_category_tools"}, files=provider,
                                   identifier="shipping_carrier"), [])

    async def test_a_kind_named_in_code_or_a_view_must_be_shipped(self):
        """`Q(provides__code='payment')` in a picker matches nothing, silently."""
        findings = self._run({"integration_category": "Other"}, files={
            "views/probe.yaml": "filter: Q(provides__code='payment') & Q(enabled=True)\n",
            "models/probe.py": "x = await Integration.providers('shiping')\n",
        })
        self.assertEqual(len(findings), 2, findings)
        self.assertTrue(all("not shipped" in f for f in findings))
        # A test may name an unknown kind on purpose, to prove it raises.
        self.assertEqual(self._run({"integration_category": "Other"}, files={
            "tests/test_probe.py": "await Integration.providers('nonsense')\n",
        }), [])
