# SPDX-License-Identifier: Apache-2.0
"""The promotion screens show what the promotion enforces, in the states it has.

Total Usage Limit, Per Customer Limit and First Order Only were enforced on redemption
but on no view — their section had been dropped from the form, so nobody could set them.
And the list coloured a "Depleted" status a promotion never reaches (it belongs to gift
cards).
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


def _nodes(arch):
    for node in arch if isinstance(arch, list) else [arch]:
        if isinstance(node, dict):
            yield node
            yield from _nodes(node.get("content") or [])


class TestPromotionViews(TestCase):
    async def _arch(self, identifier):
        view = await get_model("UiView").filter(identifier=identifier).first()
        self.assertIsNotNone(view, identifier)
        return view.arch

    async def test_usage_limits_are_on_the_form(self):
        arch = await self._arch("promotion_form_view")
        names = {n.get("name") for n in _nodes(arch) if n.get("type") == "field"}
        for field in ("usage_limit", "usage_limit_per_customer", "first_order_only"):
            self.assertIn(field, names, f"{field} is enforced but cannot be set on the form")

    async def test_state_colours_name_real_states(self):
        states = set(get_model("Promotion")._fields["state"].choices)
        for identifier in ("promotion_list_view", "promotion_form_view"):
            for node in _nodes(await self._arch(identifier)):
                if node.get("name") != "state":
                    continue
                colours = set(((node.get("properties") or {}).get("colors") or {}).keys())
                self.assertLessEqual(colours, states, f"{identifier} colours states a promotion has not got")
