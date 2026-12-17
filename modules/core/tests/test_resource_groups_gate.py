# SPDX-License-Identifier: Apache-2.0
"""`resource_groups` on a resource board maps a booking field the toolbar groups by to the
relation on the resource model that places each row. Every wrong version is silent — the
grouping is never offered, or every row lands in the catch-all group — so the views gate
reports each one."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import check_resource_groups

REGISTRY = {
    "Job": {
        "team": {"type": "ManyToOne", "related_model": "Team"},
        "technician": {"type": "ManyToOne", "related_model": "User"},
        "contact": {"type": "ManyToOne", "related_model": "Contact"},
    },
    "User": {
        "teams": {"type": "ManyToMany", "related_model": "Team"},
        "contacts": {"type": "ManyToMany", "related_model": "Contact"},
    },
}


def board(groups):
    return [{
        "resource_groups": groups,
        "content": [{"type": "field", "name": "technician", "display_mode": "resource"}],
    }]


class TestResourceGroupsGate(TestCase):
    def test_a_correct_mapping_passes(self):
        self.assertEqual(check_resource_groups(board({"team": "teams"}), "ResourceTimeline", "Job", REGISTRY), [])

    def test_a_booking_field_the_model_lacks(self):
        [msg] = check_resource_groups(board({"crew": "teams"}), "ResourceTimeline", "Job", REGISTRY)
        self.assertIn("'crew', which is not a field of Job", msg)

    def test_a_relation_the_resource_model_lacks(self):
        [msg] = check_resource_groups(board({"team": "crews"}), "ResourceTimeline", "Job", REGISTRY)
        self.assertIn("'crews', which is not a field of User", msg)

    def test_a_relation_to_another_model(self):
        [msg] = check_resource_groups(board({"team": "contacts"}), "ResourceTimeline", "Job", REGISTRY)
        self.assertIn("must point at the same model", msg)

    def test_on_a_view_that_ignores_it(self):
        [msg] = check_resource_groups(board({"team": "teams"}), "Calendar", "Job", REGISTRY)
        self.assertIn("only a ResourceTimeline reads it", msg)
