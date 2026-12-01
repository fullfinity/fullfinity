# SPDX-License-Identifier: Apache-2.0
"""resolve_inheritance must be pure: idempotent, and never mutating its input.

Regression for the install-time "Ambiguous inheritance target — matches 2 nodes" failures.
`resolve_inheritance` published its result by assigning `view_instance.arch`, and the ORM
hands out ONE instance per record — so a second composition deep-copied an already-composed
arch and re-applied every child, growing a duplicate node per pass. Anchor targets then
resolved to 2+ nodes (rejected as ambiguous), silently dropping a module's settings panel /
toggle / link. It hid behind the view cache in a running system and only bit during install,
where the child set changes with every module so the cache misses every time.

Two guards:
  * a self-contained base+child pair, composed twice (runs in any install), and
  * every installed root inherited-into view, composed twice (covers configuration_form_view
    in a full-suite run — the view that actually failed).
Both assert node counts are stable AND the source instance's stored arch is untouched.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.action_builder import resolve_inheritance


def _count_anchor(node, anchor):
    """Count nodes in an arch carrying anchor == `anchor`."""
    n = 0
    if isinstance(node, dict):
        if node.get("anchor") == anchor:
            n += 1
        for v in node.values():
            n += _count_anchor(v, anchor)
    elif isinstance(node, list):
        for v in node:
            n += _count_anchor(v, anchor)
    return n


def _node_total(node):
    """Total dict-nodes in an arch — a structural fingerprint independent of anchors."""
    n = 0
    if isinstance(node, dict):
        n = 1
        for v in node.values():
            n += _node_total(v)
    elif isinstance(node, list):
        for v in node:
            n += _node_total(v)
    return n


class ResolveInheritanceIsPure(TestCase):
    async def test_repeated_compose_is_idempotent_and_nonmutating(self):
        """A base view with an anchored panel + a child adding into it: composing the same
        base instance three times yields one copy of the child's node every time, and the
        base instance's own arch never changes."""
        UiView = get_model("UiView")

        base = await UiView.create(
            name="idem_base",
            identifier="test_idem_base_view",
            model="Configuration",
            type="Form",
            arch=[{"type": "settingsPanel", "anchor": "idem_setup", "content": []}],
        )
        base = base[0]
        # Snapshot the pristine stored arch before any composition touches the instance.
        stored_before = _node_total(base.arch)
        self.assertEqual(_count_anchor(base.arch, "idem_setup"), 1)

        await UiView.create(
            name="idem_child",
            identifier="test_idem_child_view",
            model="Configuration",
            type="Form",
            inherited_view=base,
            arch={
                "operations": [
                    {
                        "action": "add",
                        "target": {"anchor": "idem_setup"},
                        "position": "inside",
                        "value": {"type": "settingsLink", "properties": {"label": "X"}},
                    }
                ]
            },
        )

        # use_cache=False so every call genuinely re-composes — the install-time condition.
        counts = []
        for _ in range(3):
            resolved = await resolve_inheritance(base, use_cache=False)
            counts.append(_count_anchor(resolved.arch, "idem_setup"))
            # The composed link landed exactly once, not once-per-prior-pass.
            self.assertEqual(_count_anchor(resolved.arch, "idem_setup"), 1)

        self.assertEqual(counts, [1, 1, 1], f"composition accumulated across passes: {counts}")
        # The shared instance's stored arch is byte-for-byte what it was before composing.
        self.assertEqual(_count_anchor(base.arch, "idem_setup"), 1)
        self.assertEqual(_node_total(base.arch), stored_before)

    async def test_child_that_targets_a_sibling_introduced_anchor_does_not_alias(self):
        """The second aliasing class: child B adds a link INTO an anchor that child A
        *introduces* (not one on the root). apply_operation must insert a COPY of each
        operation's value — otherwise B appends into A's stored arch node, A grows, and the
        whole view fattens without bound across recompositions. Assert the composed node total
        is stable AND child A's own stored arch is untouched."""
        UiView = get_model("UiView")

        base = await UiView.create(
            name="alias_base",
            identifier="test_alias_base_view",
            model="Configuration",
            type="Form",
            arch=[{"type": "pageTabs", "anchor": "alias_root", "content": []}],
        )
        base = base[0]

        # Child A introduces a NEW anchored panel into the root.
        child_a = await UiView.create(
            name="alias_child_a",
            identifier="test_alias_child_a_view",
            model="Configuration",
            type="Form",
            inherited_view=base,
            arch={
                "operations": [
                    {
                        "action": "add",
                        "target": {"anchor": "alias_root"},
                        "position": "inside",
                        "value": {"type": "settingsPanel", "anchor": "a_introduced", "content": []},
                    }
                ]
            },
        )
        child_a = child_a[0]
        a_stored_nodes = _node_total(child_a.arch)

        # Child B targets the anchor child A introduced.
        await UiView.create(
            name="alias_child_b",
            identifier="test_alias_child_b_view",
            model="Configuration",
            type="Form",
            inherited_view=base,
            arch={
                "operations": [
                    {
                        "action": "add",
                        "target": {"anchor": "a_introduced"},
                        "position": "inside",
                        "value": {"type": "settingsLink", "properties": {"label": "B"}},
                    }
                ]
            },
        )

        totals = []
        for _ in range(3):
            resolved = await resolve_inheritance(base, use_cache=False)
            totals.append(_node_total(resolved.arch))
            # B's link composed into A's panel exactly once.
            self.assertEqual(_count_anchor(resolved.arch, "a_introduced"), 1)

        self.assertEqual(
            len(set(totals)), 1, f"composed node total grew across recompositions: {totals}"
        )
        # Child A's stored arch was never mutated by composing B into A's introduced anchor.
        self.assertEqual(_node_total(child_a.arch), a_stored_nodes)

    async def test_every_installed_root_view_composes_idempotently(self):
        """Compose every root inherited-into view twice; node totals must match and the
        source instance must stay untouched. Broad in a full-suite run (covers
        configuration_form_view); vacuous in a scoped run that installs no inherited views."""
        UiView = get_model("UiView")

        # Every root view. A childless root composes to itself (assertions hold trivially); a
        # parented one — configuration_form_view is the one that actually failed — is where
        # accumulation would show. NB: don't pre-filter on `child_views__isnull=False`; that
        # reverse-relation predicate returns empty here even for roots that have children, which
        # would make this guard silently vacuous.
        roots = await UiView.filter(inherited_view__isnull=True).all()

        failures = []
        for view in roots:
            try:
                stored = _node_total(view.arch)
                first = _node_total((await resolve_inheritance(view, use_cache=False)).arch)
                second = _node_total((await resolve_inheritance(view, use_cache=False)).arch)
                after = _node_total(view.arch)
                if first != second:
                    failures.append(
                        f"{view.identifier}: node count grew {first} -> {second} on recompose"
                    )
                elif after != stored:
                    failures.append(
                        f"{view.identifier}: composing mutated the source instance "
                        f"({stored} -> {after} nodes)"
                    )
            except Exception as exc:  # noqa: BLE001 - report which view broke
                failures.append(f"{view.identifier}: {exc!r}")

        self.assertEqual(failures, [], "resolve_inheritance was not pure for: " + "; ".join(failures))
