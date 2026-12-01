# SPDX-License-Identifier: Apache-2.0
"""A `modify` operation may not assign a collection property as a bare list.

`modify` ASSIGNS. On a node another module owns, `groups: [my_group]` replaces the node's whole
list instead of adding to it — silently dropping whatever anyone else contributed. Last writer
wins, nothing errors, and the symptom arrives months later as a role that inexplicably cannot see
a tab.

The importer already refuses a bare list on a real M2M field ("a bare list of identifiers is not
valid — wrap it"). Arch-node collections are JSON inside the arch blob rather than ORM fields, so
that check never saw them, even though the notation and the hazard are identical. This closes it at
the same point — import — rather than in a build gate, so a module that does it cannot install.

Declarations stay untouched: a node you are DEFINING has no existing list to clobber, which is why
all 173 bare `groups:` lists in the tree are correct and stay readable.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.models.module import _validate_modify_collection_commands


def _modify(value):
    return {"identifier": "some_view",
            "arch": {"operations": [{"action": "modify", "target": {"type": "tab", "name": "t"},
                                     "value": value}]}}


class ModifyCollectionCommandsTest(TestCase):
    def _raises(self, data):
        try:
            _validate_modify_collection_commands(data, "some_file.yaml")
        except ValueError as exc:
            return str(exc)
        return None

    def test_bare_list_on_modify_is_refused(self):
        """The exact shape enterprise/accounting shipped: renaming invoicing's tab while
        reassigning its groups."""
        message = self._raises(_modify({"title": "Accounting",
                                        "properties": {"icon": "Calculator",
                                                       "groups": ["invoicing_admin"]}}))
        assert message, "a bare list on a modify must not import"
        assert "groups" in message and "invoicing_admin" in message
        assert "REPLACES" in message, "the message must say what actually goes wrong"
        assert "'add'" in message or '"add"' in message, "and how to fix it"

    def test_command_notation_is_accepted(self):
        assert self._raises(_modify({"properties": {"groups": [["add", ["my_group"]]]}})) is None
        assert self._raises(_modify({"properties": {"groups": [["remove", ["my_group"]]]}})) is None

    def test_declarations_are_untouched(self):
        """A view DEFINING its own arch has nothing to clobber — enforcing commands there would
        make every simple declaration unreadable for no safety gain."""
        declaration = {"identifier": "v",
                       "arch": [{"type": "tab", "properties": {"groups": ["my_group"]}}]}
        assert self._validated(declaration)

    def test_add_and_remove_operations_are_untouched(self):
        """Only `modify` assigns. An `add` contributes a whole new node, which owns its own list."""
        for action in ("add", "remove"):
            data = {"identifier": "v", "arch": {"operations": [
                {"action": action, "target": {"type": "pageTabs"},
                 "value": {"type": "tab", "properties": {"groups": ["my_group"]}}}]}}
            assert self._validated(data), action

    def test_every_contributable_collection_is_covered(self):
        """`groups` is the one that bit us, but the hazard belongs to the property SHAPE, not the
        name — any collection another module contributes to has it."""
        for prop in ("groups", "rowActions", "totals", "fieldTypes", "choices"):
            assert self._raises(_modify({"properties": {prop: ["a"]}})), prop

    def _validated(self, data):
        _validate_modify_collection_commands(data, "some_file.yaml")
        return True
