# SPDX-License-Identifier: Apache-2.0
"""A resource board's arch is checked against its model's field TYPES.

The board places each record by what its fields are, and every mistake draws without a
word: a `resource` that is not a ManyToOne sends every bar to the Unassigned row, a
`duration` that is not a number gives every bar one hour, a `resource_scope` the resource
model lacks leaves every row empty. `resource_timeline_errors` is what UiView save runs.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k resource_timeline_arch
"""

from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.models.ui_view import resource_timeline_errors

BOOKING = {
    "name": {"type": "Char"},
    "technician": {"type": "ManyToOne", "related_model": "User"},
    "room": {"type": "ManyToOne", "related_model": "Room"},
    "event": {"type": "ManyToOne", "related_model": "Event"},
    "start": {"type": "Datetime"},
    "stop": {"type": "Datetime"},
    "hours": {"type": "Float"},
}
REGISTRY = {
    "User": {"fields": {}},
    "Room": {"fields": {"event": {"type": "ManyToOne", "related_model": "Event"}}},
}


def board(*fields, **container):
    return [{**container, "content": [{"type": "field", "name": n, "display_mode": m} if m else {"type": "field", "name": n} for n, m in fields]}]


class TestResourceTimelineArch(TestCase):
    async def test_a_well_formed_board_passes(self):
        arch = board(("name", "title"), ("technician", "resource"), ("start", "start"), ("hours", "duration"))
        self.assertEqual(resource_timeline_errors(arch, BOOKING, REGISTRY), [])

    async def test_a_resource_that_is_not_a_relation_is_refused(self):
        arch = board(("name", "resource"), ("start", "start"))
        errors = resource_timeline_errors(arch, BOOKING, REGISTRY)
        self.assertTrue(any("'name'" in e and "ManyToOne" in e for e in errors), errors)

    async def test_a_board_needs_a_resource_and_a_start(self):
        errors = resource_timeline_errors(board(("name", "title")), BOOKING, REGISTRY)
        self.assertIn("no field has display_mode 'resource'", errors)
        self.assertIn("no field has display_mode 'start'", errors)

    async def test_a_duration_must_be_a_number_and_excludes_an_end(self):
        arch = board(("technician", "resource"), ("start", "start"), ("stop", "end"), ("name", "duration"))
        errors = resource_timeline_errors(arch, BOOKING, REGISTRY)
        self.assertTrue(any("'name' (display_mode 'duration')" in e for e in errors), errors)
        self.assertTrue(any("either an 'end' or a 'duration'" in e for e in errors), errors)

    async def test_resource_scope_must_be_shared_and_fetched(self):
        good = board(("room", "resource"), ("start", "start"), ("event", None), resource_scope="event")
        self.assertEqual(resource_timeline_errors(good, BOOKING, REGISTRY), [])

        unfetched = board(("room", "resource"), ("start", "start"), resource_scope="event")
        self.assertTrue(any("must also be a field node" in e for e in resource_timeline_errors(unfetched, BOOKING, REGISTRY)))

        unshared = board(("technician", "resource"), ("start", "start"), ("event", None), resource_scope="event")
        self.assertTrue(any("same model on User" in e for e in resource_timeline_errors(unshared, BOOKING, REGISTRY)))
