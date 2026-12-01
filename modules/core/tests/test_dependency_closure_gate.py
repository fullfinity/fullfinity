# SPDX-License-Identifier: Apache-2.0
"""A module may only reference identifiers its declared dependencies provide.

This is the one cross-module mistake nothing else catches. A menu pointing at another module's
action resolves perfectly in this repo, in CI and in the full test suite — every module is on disk,
so the identifier is always there — and then fails at install for the single customer who has the
referencing module without the one it silently needed. The view gate composes with every module
present; the test suite installs the whole graph. Neither can see it.

The awkward part, and the reason a naive version of this check is wrong: an identifier may be
declared by MANY modules on purpose (`accounts_payable` in every l10n_* chart, `carousel` in every
website theme). Attributing each identifier to one owner reports violations that do not exist — so
a reference is satisfied when *any* declaring module is reachable.
"""

import os

import yaml

from fullfinity.engine.manifest_gate import check_dependency_closure
from fullfinity.engine.testing import TestCase


def _module(tmp, identifier, dependencies, records, subdir="views"):
    """Write a minimal module on disk: a manifest plus one YAML of records."""
    module_dir = os.path.join(tmp, identifier)
    os.makedirs(os.path.join(module_dir, subdir), exist_ok=True)
    with open(os.path.join(module_dir, "manifest.yaml"), "w") as fh:
        yaml.safe_dump({"name": identifier, "identifier": identifier,
                        "category": "module_category_tools",
                        "dependencies": dependencies}, fh)
    with open(os.path.join(module_dir, subdir, "records.yaml"), "w") as fh:
        yaml.safe_dump(records, fh)
    return module_dir


class DependencyClosureGateTest(TestCase):
    def _tree(self, consumer_deps):
        import tempfile

        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        provider = _module(tmp, "provider", ["core"], [
            {"data_type": "WindowAction", "identifier": "provider_action",
             "name": "Provider", "model": "Contact"},
        ])
        consumer = _module(tmp, "consumer", consumer_deps, [
            {"data_type": "UiMenu", "identifier": "consumer_menu", "name": "Consumer",
             "action": "provider_action"},
        ])
        return {"provider": provider, "consumer": consumer}

    def test_undeclared_cross_module_reference_is_reported(self):
        violations = check_dependency_closure(self._tree(consumer_deps=["core"]))
        assert len(violations) == 1, violations
        assert "consumer" in violations[0]
        assert "provider_action" in violations[0]
        assert "provider" in violations[0], "the message must name where the identifier came from"

    def test_declaring_the_dependency_clears_it(self):
        assert check_dependency_closure(self._tree(consumer_deps=["core", "provider"])) == []

    def test_transitive_dependencies_count(self):
        """Declaring a module that itself depends on the provider is enough — the closure is
        transitive, exactly as the installer's dependency graph is."""
        import tempfile

        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        dirs = {
            "provider": _module(tmp, "provider", ["core"], [
                {"data_type": "WindowAction", "identifier": "provider_action",
                 "name": "P", "model": "Contact"}]),
            "middle": _module(tmp, "middle", ["provider"], []),
            "consumer": _module(tmp, "consumer", ["middle"], [
                {"data_type": "UiMenu", "identifier": "consumer_menu", "name": "C",
                 "action": "provider_action"}]),
        }
        assert check_dependency_closure(dirs) == []

    def test_an_identifier_declared_by_several_modules_needs_only_one_reachable(self):
        """`accounts_payable` exists in every l10n_* chart. Keying on a single owner would report
        every module that references its OWN copy as a violation."""
        import tempfile

        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        shared = [{"data_type": "WindowAction", "identifier": "shared_action",
                   "name": "S", "model": "Contact"}]
        dirs = {
            "alpha": _module(tmp, "alpha", ["core"], shared + [
                {"data_type": "UiMenu", "identifier": "alpha_menu", "name": "A",
                 "action": "shared_action"}]),
            "beta": _module(tmp, "beta", ["core"], shared),
        }
        assert check_dependency_closure(dirs) == [], "a module referencing its own copy is fine"

    def test_a_dangling_identifier_is_left_to_the_other_gates(self):
        """Nothing on disk declares it — that's a broken reference, which the view and reference
        gates already report with the file and node. A second vaguer message helps nobody."""
        import tempfile

        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        dirs = {"consumer": _module(tmp, "consumer", ["core"], [
            {"data_type": "UiMenu", "identifier": "m", "name": "C", "action": "no_such_action"}])}
        assert check_dependency_closure(dirs) == []

    def _borrowing(self, tmp, consumer_record):
        """A provider declaring a view and a group, and a consumer that borrows without declaring."""
        provider = _module(tmp, "provider", ["core"], [
            {"data_type": "UiView", "identifier": "provider_list_view", "name": "P",
             "type": "List", "model": "Contact", "arch": []},
            {"data_type": "Group", "identifier": "provider_group", "name": "P"},
        ])
        consumer = _module(tmp, "consumer", ["core"], [consumer_record])
        return {"provider": provider, "consumer": consumer}

    def test_identifiers_inside_command_notation_are_checked(self):
        """`views: [["set", [...]]]` is the single most common reference in the tree (418 of them).
        Checking only plain scalars would leave every WindowAction's view list unguarded."""
        import tempfile

        for record, expected in (
            ({"data_type": "WindowAction", "identifier": "c_action", "name": "C",
              "model": "Contact", "views": [["set", ["provider_list_view"]]]}, "provider_list_view"),
            ({"data_type": "UiMenu", "identifier": "c_menu", "name": "C",
              "groups": [["link", "provider_group"]]}, "provider_group"),
            ({"data_type": "UiMenu", "identifier": "c_menu2", "name": "C",
              "groups": ["provider_group"]}, "provider_group"),
            ({"data_type": "UiMenu", "identifier": "c_menu3", "name": "C",
              "groups": [["set", ["provider_group"]]]}, "provider_group"),
        ):
            tmp = tempfile.mkdtemp()
            self.addCleanup(lambda t=tmp: __import__("shutil").rmtree(t, ignore_errors=True))
            violations = check_dependency_closure(self._borrowing(tmp, record))
            assert len(violations) == 1, f"{record.get('identifier')}: {violations}"
            assert expected in violations[0], violations

    def test_command_letters_are_not_mistaken_for_identifiers(self):
        """`set`/`link`/`unlink` are commands, not references. If they were collected, every module using
        command notation would be reported the moment some module declared an identifier 'R'."""
        import tempfile

        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        dirs = {
            # A module perversely declaring an identifier named like a command letter.
            "odd": _module(tmp, "odd", ["core"], [
                {"data_type": "Group", "identifier": "R", "name": "R"}]),
            "consumer": _module(tmp, "consumer", ["core"], [
                {"data_type": "UiMenu", "identifier": "m", "name": "C",
                 "groups": [["set", ["own_group"]]]},
                {"data_type": "Group", "identifier": "own_group", "name": "Own"}]),
        }
        assert check_dependency_closure(dirs, only_module="consumer") == []

    def test_only_module_scopes_the_report(self):
        """App-store intake checks one submitted package; it must not fail on someone else's."""
        dirs = self._tree(consumer_deps=["core"])
        assert check_dependency_closure(dirs, only_module="provider") == []
        assert len(check_dependency_closure(dirs, only_module="consumer")) == 1
