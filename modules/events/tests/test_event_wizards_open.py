# SPDX-License-Identifier: Apache-2.0
"""Guard: the event's Register Attendees and Scan Badges wizards open with something in them.

Both views were declared `type: Form`. A wizard is drawn from its `type: Wizard` view, so the
client opened an EMPTY dialog with a generic Confirm — no Event, Ticket or Attendees, no badge
box — and nothing raised anywhere. Opening a wizard now refuses a model with no Wizard view
(`_enrich_wizard_result`), and this drives the real open path for both.

Run: ./fullfinity-server -c config.yaml test --module events -k test_event_wizards_open
"""

from fullfinity.engine.api.api import _enrich_wizard_result
from fullfinity.engine.base import ConfigurationError, get_model
from fullfinity.engine.testing import TestCase


class TestEventWizardsOpen(TestCase):
    async def _event(self):
        event = await get_model("Event").filter().first()
        if not event:
            self.skipTest("no event to open the wizards on")
        return event

    def _field_names(self, arch):
        names = set()
        for node in arch or []:
            if not isinstance(node, dict):
                continue
            if node.get("type") == "field":
                names.add(node.get("name"))
            names |= self._field_names(node.get("content"))
        return names

    async def test_register_attendees_shows_its_fields(self):
        event = await self._event()
        result = await _enrich_wizard_result(await event.action_register_attendees())
        view = result["meta"]["view"]
        self.assertEqual({"event", "ticket", "attendees"} - self._field_names(view["arch"]), set())

    async def test_scan_badges_shows_the_badge_box(self):
        event = await self._event()
        result = await _enrich_wizard_result(await event.action_scan_badges())
        self.assertIn("barcode", self._field_names(result["meta"]["view"]["arch"]))

    async def test_a_wizard_without_a_wizard_view_raises(self):
        # Any transient model that has no Wizard view stands in for the old Events ones.
        with self.assertRaises(ConfigurationError):
            await _enrich_wizard_result({"type": "wizard", "model": "Configuration", "ctx": {}})
