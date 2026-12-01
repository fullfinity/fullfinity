# SPDX-License-Identifier: Apache-2.0
"""The engine-built half of a ManyToMany belongs to no module's schema.

Both sides of a ManyToMany share ONE through table. That table is the only real artifact, it is a
model in its own right, and it belongs to whoever declared the forward side. The reverse accessor
the engine adds to the target model owns nothing.

Counting it anyway had a consequence that took a rolled-back production upgrade to notice. Declaring
a ManyToMany in module A onto a model owned by module B put a field into **B's** schema baseline —
because baselines attribute a field to the module of the model it lands on, and nothing had marked
the field as generated. B's recorded surface then contained a field that exists only while A is
installed. That is a dependency B → A, which no manifest can state whenever A already depends on B,
and it surfaced much later as a database refusing to upgrade over a field nobody had removed.

Pinned here rather than forbidden by a rule elsewhere: a relation across a module boundary is
ordinary, correct code, and a developer should not have to know any of the above to write one.
"""
from fullfinity.engine.schema_baseline import extract_surface
from fullfinity.engine.testing import TestCase


def _registry(**field_overrides):
    """A registry with one declared ManyToMany and one engine-built reverse of it."""
    return {
        "Incident": {
            "_module": "status",
            "_table_name": "incident",
            "fields": {
                "regions": {"type": "ManyToMany", "store": True, "through": "FkIncidentRegion"},
            },
        },
        "Region": {
            "_module": "deploy",
            "_table_name": "region",
            "fields": {
                "slug": {"type": "Char", "store": True},
                # What the engine adds to the target when the forward side is declared.
                "incidents": dict(
                    {"type": "ManyToMany", "store": True, "through": "FkIncidentRegion",
                     "is_generated_reverse": True},
                    **field_overrides),
            },
        },
    }


class TestGeneratedReverseNotInBaseline(TestCase):
    def test_the_reverse_half_is_not_part_of_the_target_s_surface(self):
        surface = extract_surface(_registry())

        self.assertNotIn(
            "incidents", surface.get("Region", {}),
            "the target module's baseline gained a field that only exists while another module is "
            "installed — a dependency no manifest can declare")

    def test_the_declared_half_still_is(self):
        """The forward side is a real declaration and stays: this must not quietly stop tracking
        relations altogether."""
        surface = extract_surface(_registry())

        self.assertIn("regions", surface.get("Incident", {}))

    def test_the_target_keeps_its_own_fields(self):
        surface = extract_surface(_registry())

        self.assertIn("slug", surface.get("Region", {}))

    def test_a_declared_field_on_the_target_is_never_dropped(self):
        """The marker is what distinguishes them. A ManyToMany somebody wrote by hand on the target
        is theirs, and must survive."""
        surface = extract_surface(_registry(is_generated_reverse=False))

        self.assertIn("incidents", surface.get("Region", {}))
