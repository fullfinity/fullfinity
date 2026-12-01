# SPDX-License-Identifier: Apache-2.0
"""Guard: the per-install provenance marker is stable, opaque, and actually emitted.

The marker traces a running instance back to the licensee it was issued to. It is evidence, not
enforcement — nothing is gated on it — which is exactly why it needs a test: every way it can
break is SILENT. A marker that changes between processes, or that leaks the node ref, or that
quietly stops being emitted, breaks nothing a user or a test would otherwise notice.

See `engine/licensing/provenance.py` for why attribution is the lever that works against a
rebrander (who must market publicly, and is therefore findable) when hardening has hit its ceiling.
"""

import pathlib

from fullfinity.engine.licensing.provenance import marker_for_database, provenance_marker
from fullfinity.engine.testing import TestCase

_NODE = "3f2b1c88-9a4e-4d21-b0d7-5e6c1a2f9b34"
_MIDDLEWARE = pathlib.Path("fullfinity/engine/middleware.py")


class TestProvenanceMarker(TestCase):
    async def test_is_stable_for_the_same_install(self):
        """Attribution is worthless if the value moves — it must be the same on every response,
        in every worker, for the life of the install."""
        self.assertEqual(provenance_marker(_NODE), provenance_marker(_NODE))

    async def test_differs_between_installs(self):
        self.assertNotEqual(provenance_marker(_NODE), provenance_marker(_NODE[:-1] + "5"))

    async def test_does_not_leak_the_node_ref(self):
        """The node ref is an internal identifier; the header goes to every client on every
        response. One-way means it discloses nothing on its own — we attribute from our side by
        deriving the marker for each node ref the licence server issued."""
        marker = provenance_marker(_NODE)
        self.assertNotIn(marker, _NODE)
        self.assertNotIn(_NODE, marker)
        self.assertNotIn(_NODE.replace("-", ""), marker)

    async def test_is_short_and_hex(self):
        marker = provenance_marker(_NODE)
        self.assertEqual(len(marker), 16)
        self.assertTrue(all(ch in "0123456789abcdef" for ch in marker))

    async def test_absent_node_ref_yields_empty_not_a_placeholder(self):
        """Empty is a real answer — a database whose licence state has never been resolved has no
        node ref. The caller omits the header entirely rather than emitting a constant, which would
        otherwise show up as one enormous 'install' in whatever collects these."""
        for missing in (None, "", 0):
            self.assertEqual(provenance_marker(missing), "")
        self.assertEqual(marker_for_database(None), "")
        self.assertEqual(marker_for_database(""), "")

    async def test_unknown_database_does_not_query(self):
        """Cache-only: this runs on the response path of every request. A database with nothing
        cached must return empty rather than reaching for the node ref."""
        self.assertEqual(marker_for_database("a_database_that_does_not_exist"), "")

    async def test_middleware_still_emits_the_header(self):
        """Deleting the two lines in the response path breaks no feature and fails no other test —
        it just makes every instance anonymous, which is precisely what a reseller wants."""
        source = _MIDDLEWARE.read_text(encoding="utf-8")
        self.assertIn("marker_for_database", source)
        self.assertIn("X-Instance-Ref", source)
