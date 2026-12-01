# SPDX-License-Identifier: Apache-2.0
"""A List's container is the one top-level node that is not chrome — never `arch[0]`.

A top-level button is the container's SIBLING: the action bar is collected by filtering the
arch's top-level nodes by type, which is exactly why buttons live there. So indexing 0 to
find the grid refuses a perfectly good list whose button happens to be written first — and,
worse, refuses any INHERITING view that contributes one with `position: first`, which is the
only form a root-level contribution takes anywhere in the tree.

That was already known: `app/src/utils/viewArchRoot.js` resolves the container by type for
exactly this reason (a root-level button at index 0 crashed the Meetings calendar), and
`check_single_arch_container` guarantees there is exactly one to find. The List validator
was still indexing 0, so the three did not agree — and the disagreement surfaced as a module
install dying on a view the renderer would have drawn correctly.

Pinned at both layers: the build gate that reads the YAML, and the save-time validator that
refuses the record.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.list_container_gate import arch_container
from fullfinity.engine.testing import TestCase

# A real method on the probe model: `_validate_view` also refuses a button naming one that
# does not exist, and that is a different rule from the one under test here.
BUTTON = {
    "type": "actionButton",
    "anchor": "new_thing",
    "properties": {"label": "Portal Account", "method": "action_create_portal_account"},
}
GRID = {"content": [{"type": "field", "name": "name"}]}


class TestListContainerResolution(TestCase):
    def test_the_container_is_found_past_leading_chrome(self):
        self.assertIs(arch_container([BUTTON, GRID]), GRID)

    def test_the_container_is_found_when_written_first(self):
        self.assertIs(arch_container([GRID, BUTTON]), GRID)

    def test_chrome_alone_has_no_container(self):
        self.assertIsNone(arch_container([BUTTON]))

    async def test_a_list_whose_button_comes_first_is_accepted(self):
        """The regression: legal arch that the index-0 rule refused."""
        UiView = get_model("UiView")
        view = await UiView.create(
            name="container_probe_button_first",
            identifier="container_probe_button_first",
            type="List",
            model="Contact",
            arch=[BUTTON, {"content": [{"type": "field", "name": "name"}]}],
        )
        self.assertTrue(view[0].id)

    async def test_columns_loose_at_the_arch_root_are_still_refused(self):
        """The rule the resolution must not weaken: no container, no columns."""
        UiView = get_model("UiView")
        with self.assertRaises(UserError):
            await UiView.create(
                name="container_probe_loose",
                identifier="container_probe_loose",
                type="List",
                model="Contact",
                arch=[{"type": "field", "name": "name"}],
            )
