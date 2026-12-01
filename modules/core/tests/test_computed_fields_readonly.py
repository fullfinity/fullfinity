# SPDX-License-Identifier: Apache-2.0
"""A derived field is readonly by default.

The value belongs to its compute method, so an edit would be accepted and then
discarded by the next recompute — a form input on one is a dead end. `readonly`
therefore defaults to True for `related_field` and for `calculate` without a
`setter`, and the model metadata carries it to every surface (form inputs, list
inline editing, the import endpoint) from that single declaration.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.fields import Char, Float, Monetary


class TestComputedFieldReadonlyDefault(TestCase):
    """The Field constructor's default, in isolation."""

    async def test_calculate_without_setter_defaults_readonly(self):
        self.assertTrue(Monetary(calculate="_compute_total").readonly)

    async def test_calculate_with_setter_stays_writable(self):
        self.assertFalse(Char(calculate="_compute_name", setter="_set_name").readonly)

    async def test_related_field_still_defaults_readonly(self):
        self.assertTrue(Char(related_field="order__name", store=False).readonly)

    async def test_plain_field_stays_writable(self):
        self.assertFalse(Char().readonly)

    async def test_explicit_readonly_wins_in_both_directions(self):
        # A module that wants a computed field a user can override says so.
        self.assertFalse(Float(calculate="_compute_estimate", readonly=False).readonly)
        # ...and readonly=True on an ordinary field is untouched.
        self.assertTrue(Char(readonly=True).readonly)


class TestComputedReadonlyReachesTheClient(TestCase):
    """The flag must reach the model registry — that payload is what every
    surface reads, so a correct constructor with a stale registry fixes nothing."""

    async def test_registry_marks_computed_readonly(self):
        env = env_ctx.get()
        registry = {}
        await env._update_model_registry(get_model("Contact"), registry)
        fields = registry["Contact"]["fields"]

        # calculate, no setter -> readonly in the payload the client consumes
        self.assertTrue(fields["formatted_address"]["readonly"])
        self.assertTrue(fields["has_portal_account"]["readonly"])

        # an ordinary stored field is untouched
        self.assertFalse(fields["name"]["readonly"])
