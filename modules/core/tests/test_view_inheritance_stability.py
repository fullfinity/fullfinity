# SPDX-License-Identifier: Apache-2.0
"""View inheritance-stability gate (VIEW_INHERITANCE_STABILITY_SCOPE.md).

Covers the pure validators (R1-R4), the ambiguity-aware resolver, the whole-repo static gate
(a regression fence — the committed tree must stay green under enforcement), and the save-time
UiView hook that rejects an unstable hook loudly.
"""

import os

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.action_builder import find_elements, find_element
from fullfinity.engine.view_inheritance_validation import (
    validate_view_structure,
    validate_inheritance_ops,
)
from fullfinity.engine.view_gate import (
    check_all_views,
    gate_field_registry,
    check_primary_button_uniqueness,
    restamp_primary_owners,
)
from fullfinity.engine.view_anchor_baseline import (
    extract_view_anchors,
    build_anchor_baseline,
    diff_anchors,
    uncovered_anchor_removals,
    unresolved_anchor_destinations,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _tab(title, anchor, content=None):
    # Tabs require an icon (UiView rejects one without); these fixtures are about
    # anchors, so any real lucide name will do.
    return {
        "type": "tab",
        "title": title,
        "anchor": anchor,
        "properties": {"icon": "Info"},
        "content": content or [],
    }


class FindElementsTest(TestCase):
    async def test_duplicate_field_is_ambiguous(self):
        arch = [
            {"type": "field", "name": "total"},
            _tab("Details", "details", [{"type": "field", "name": "total"}]),
        ]
        self.assertEqual(len(find_elements(arch, {"field": "total"})), 2)

    async def test_anchor_scopes_a_field_lookup(self):
        arch = [
            {"type": "field", "name": "total"},
            _tab("Details", "details", [{"type": "field", "name": "total"}]),
        ]
        matches = find_elements(arch, {"anchor": "details", "field": "total"})
        self.assertEqual(len(matches), 1)
        # The scoped match is the one *inside* the tab, not the top-level field.
        self.assertTrue(matches[0][2] is arch[1]["content"][0])

    async def test_find_element_returns_first_in_document_order(self):
        arch = [{"type": "field", "name": "total"}, {"type": "field", "name": "total"}]
        _, _, el = find_element(arch, {"field": "total"})
        self.assertTrue(el is arch[0])


class StructureRulesTest(TestCase):
    async def test_titled_container_requires_anchor_when_strict(self):
        arch = [{"type": "pageTabs", "content": [{"type": "tab", "title": "Details", "content": []}]}]
        self.assertTrue(any("(R1)" in v for v in validate_view_structure(arch, strict=True)))
        # Lenient (pre-retrofit) does not enforce R1.
        self.assertFalse(any("(R1)" in v for v in validate_view_structure(arch, strict=False)))

    async def test_duplicate_anchor_always_flagged(self):
        arch = [_tab("A", "dup"), _tab("B", "dup")]
        self.assertTrue(any("(R2)" in v for v in validate_view_structure(arch, strict=False)))

    async def test_model_bound_nodes_need_no_anchor(self):
        # statusbar/linkButton are keyed by a model field name — never require an anchor.
        arch = [{"type": "statusbar", "name": "state"}, {"type": "linkButton", "name": "total_invoiced"}]
        self.assertEqual(validate_view_structure(arch, strict=True), [])

    async def test_titled_column_requires_anchor_untitled_does_not(self):
        # A titled column is a named section an add-on places fields into, so R1 covers it.
        titled = [{"type": "column", "span": 6, "title": "Shipping", "content": []}]
        self.assertTrue(any("(R1)" in v for v in validate_view_structure(titled, strict=True)))
        # An untitled column is layout scaffolding — no identity to target, no anchor demanded.
        untitled = [{"type": "column", "span": 6, "content": [{"type": "field", "name": "total"}]}]
        self.assertEqual(validate_view_structure(untitled, strict=True), [])

    async def test_anchor_scoped_field_target_pins_the_section(self):
        """The reason titled columns carry an anchor: it turns 'next to this field' into
        'inside this section', so relocating the field is caught instead of silently followed."""
        parent = [
            {"type": "column", "title": "Shipping", "anchor": "shipping",
             "content": [{"type": "field", "name": "incoterm"}]},
        ]
        ops = [{"action": "add", "target": {"anchor": "shipping", "field": "incoterm"},
                "position": "before", "value": {"type": "field", "name": "warehouse"}}]
        self.assertEqual(validate_inheritance_ops(parent, ops, strict=True), [])

        # Same op, after incoterm is moved out of that column -> unresolvable, always flagged.
        moved = [
            {"type": "column", "title": "Shipping", "anchor": "shipping", "content": []},
            {"type": "column", "title": "Invoicing", "anchor": "invoicing",
             "content": [{"type": "field", "name": "incoterm"}]},
        ]
        self.assertTrue(any("(R4)" in v for v in validate_inheritance_ops(moved, ops, strict=True)))

        # The unscoped spelling this replaced follows the field into Invoicing without complaint.
        unscoped = [{"action": "add", "target": {"field": "incoterm"}, "position": "before",
                     "value": {"type": "field", "name": "warehouse"}}]
        self.assertEqual(validate_inheritance_ops(moved, unscoped, strict=True), [])


class OperationRulesTest(TestCase):
    def _parent(self):
        return [
            {"type": "field", "name": "total"},
            _tab("Details", "details", [{"type": "field", "name": "total"}]),
        ]

    async def test_title_targeting_banned_when_strict(self):
        ops = [{"action": "add", "target": {"tab": "Details"}, "value": {"type": "field", "name": "x"}}]
        self.assertTrue(any("(R3)" in v for v in validate_inheritance_ops(self._parent(), ops, strict=True)))

    async def test_ambiguous_field_target_flagged(self):
        ops = [{"action": "add", "target": {"field": "total"}, "value": {"type": "field", "name": "y"}}]
        self.assertTrue(any("(R4)" in v for v in validate_inheritance_ops(self._parent(), ops, strict=True)))

    async def test_anchor_scoped_field_target_ok(self):
        ops = [{"action": "add", "target": {"anchor": "details", "field": "total"},
                "value": {"type": "field", "name": "z"}}]
        self.assertEqual(validate_inheritance_ops(self._parent(), ops, strict=True), [])

    async def test_unresolvable_target_always_flagged(self):
        ops = [{"action": "add", "target": {"field": "missing"}, "value": {"type": "field", "name": "w"}}]
        self.assertTrue(any("(R4)" in v for v in validate_inheritance_ops(self._parent(), ops, strict=False)))

    async def test_index_offset_reports_true_position(self):
        ops = [{"action": "add", "target": {"field": "missing"}, "value": {"type": "field", "name": "w"}}]
        msgs = validate_inheritance_ops(self._parent(), ops, index_offset=7)
        self.assertTrue(any("operation[7]" in m for m in msgs))


class PrimaryButtonUniquenessTest(TestCase):
    """One hero per state, but scoped by *ownership*: two co-primary buttons authored in the
    same view (or the same contributing module) conflict; a downstream module legitimately
    re-primarying a base form does not — the runtime resolves those by module rank."""

    def _btn(self, label, primary, owner=None, visible=None):
        props = {"label": label, "method": label.lower(), "primary": primary}
        if visible is not None:
            props["visible"] = visible
        node = {"type": "actionButton", "anchor": label.lower(), "properties": props}
        if owner is not None:
            node["_primary_owner"] = owner
        return node

    async def test_same_view_double_hero_flagged(self):
        # Two unstamped (same authored view) primaries eligible in every state → conflict.
        arch = [self._btn("Confirm", True), self._btn("Approve", True)]
        msgs = check_primary_button_uniqueness(arch)
        self.assertTrue(msgs and "both primary" in msgs[0])

    async def test_same_owner_double_hero_flagged(self):
        arch = [self._btn("Confirm", True, owner="sales"),
                self._btn("Approve", True, owner="sales")]
        self.assertTrue(check_primary_button_uniqueness(arch))

    async def test_cross_module_re_primary_allowed(self):
        # A downstream module (different owner) re-primarying the same state is legitimate —
        # rank arbitration picks the winner at runtime, so the gate stays quiet.
        arch = [self._btn("Confirm", True, owner="sales"),
                self._btn("Approve", True, owner="sales_approvals")]
        self.assertEqual(check_primary_button_uniqueness(arch), [])

    async def test_non_overlapping_states_never_conflict(self):
        arch = [self._btn("Confirm", True, visible="Q(state='Draft')"),
                self._btn("Invoice", True, visible="Q(state='Confirmed')")]
        self.assertEqual(check_primary_button_uniqueness(arch), [])

    async def test_restamp_marks_only_new_or_changed_heroes(self):
        # Base owns a hero; a later module adds a second hero — only the new one gets the new owner.
        confirm = self._btn("Confirm", True)
        arch = [confirm]
        sigs = restamp_primary_owners(arch, "sales", {})
        self.assertEqual(confirm["_primary_owner"], "sales")
        # Second composition step: append a button owned by a downstream module.
        approve = self._btn("Approve", True)
        arch.append(approve)
        restamp_primary_owners(arch, "sales_approvals", sigs)
        self.assertEqual(confirm["_primary_owner"], "sales")          # untouched
        self.assertEqual(approve["_primary_owner"], "sales_approvals")  # newly stamped

    async def test_restamp_ignores_non_hero_buttons(self):
        # A plain (non-primary, non-primary-variant) button never gets an owner stamp.
        plain = {"type": "actionButton", "anchor": "send",
                 "properties": {"label": "Send", "method": "send"}}
        restamp_primary_owners([plain], "sales", {})
        self.assertNotIn("_primary_owner", plain)

    async def test_runtime_rank_stamp_lets_higher_rank_win(self):
        # The runtime analog stamps a numeric rank into properties so the frontend can pick the
        # highest-rank eligible hero. Mirror a base (rank 0) + downstream (rank 5) composition.
        from fullfinity.engine.action_builder import (
            _restamp_primary_ranks,
            _button_primary_eligible,
        )
        confirm = self._btn("Confirm", True)
        arch = [confirm]
        sigs = _restamp_primary_ranks(arch, 0, {})
        self.assertEqual(confirm["properties"]["_primary_rank"], 0)
        approve = self._btn("Approve", True)
        arch.append(approve)
        _restamp_primary_ranks(arch, 5, sigs)
        self.assertEqual(confirm["properties"]["_primary_rank"], 0)   # base untouched
        self.assertEqual(approve["properties"]["_primary_rank"], 5)   # downstream wins ties
        # Eligibility mirrors the frontend: only a declared `primary` counts — a `variant`
        # was the retired second spelling and is not read.
        self.assertFalse(_button_primary_eligible({"variant": "primary"}))
        self.assertTrue(_button_primary_eligible({"primary": "Q(state='Draft')"}))
        self.assertFalse(_button_primary_eligible({"primary": False}))


class SettingsLayoutTest(TestCase):
    """S1/S2/S3/S4 — the Configuration form layout contract (settings_layout_validation.py)."""

    async def test_settings_row_without_a_label_is_rejected(self):
        """A row LABELS itself, and nothing else can.

        The settings form draws the label and its explanation in one column and the control
        in another. A row that carries neither renders as a switch floating against an empty
        column with only the field's caption beside it — the form renders, the toggle works,
        and it simply looks broken. That shipped once (six blog toggles) because the panel
        structure was copied from a file that contained only navigation links, so there was
        no labelled row in front of the author to copy.
        """
        from fullfinity.engine.settings_layout_validation import validate_settings_panels_local

        unlabelled = {
            "type": "settingsPanel",
            "anchor": "x_features",
            "properties": {"title": "Features"},
            "content": [
                {"type": "settingsRow", "content": [
                    {"type": "field", "name": "x_flag", "properties": {"widget": "Switch"}}]},
            ],
        }
        msgs = validate_settings_panels_local(unlabelled)
        self.assertTrue(any("(S4)" in m for m in msgs), msgs)
        self.assertTrue(any("x_flag" in m for m in msgs), "the violation must name the row's field")

        labelled = {
            "type": "settingsPanel",
            "anchor": "x_features",
            "properties": {"title": "Features"},
            "content": [
                {"type": "settingsRow",
                 "properties": {"label": "Flag", "description": "What it does"},
                 "content": [{"type": "field", "name": "x_flag", "properties": {"widget": "Switch"}}]},
            ],
        }
        self.assertFalse(
            [m for m in validate_settings_panels_local(labelled) if "(S4)" in m],
            "a labelled row must pass",
        )

    async def test_a_control_inside_a_row_needs_no_nolabel(self):
        """The row draws the caption, so the renderer draws its control without one — the
        author no longer has to say so. `nolabel: true` was the easiest line to leave out
        (S5 caught it); now there is nothing to leave out, and writing it is redundant."""
        from fullfinity.engine.settings_layout_validation import validate_settings_panels_local
        from fullfinity.engine.view_terseness import iter_redundant

        row = {
            "type": "settingsRow", "properties": {"label": "Flag", "description": "On or off"},
            "content": [{"type": "field", "name": "x_flag"}],
        }
        panel = {"type": "settingsPanel", "anchor": "x_features",
                 "properties": {"title": "Features"}, "content": [row]}
        fields = {"x_flag": {"type": "Boolean", "description": "Flag"}}
        self.assertEqual(validate_settings_panels_local(panel, fields), [])

        row["content"][0]["properties"] = {"nolabel": True, "widget": "Switch"}
        self.assertEqual(
            sorted(key for _n, _p, key, _r in iter_redundant([panel], "Form", fields)),
            ["nolabel", "widget"],
        )

    async def test_a_boolean_with_no_widget_is_a_toggle(self):
        """F1/F2 judge the widget a field RENDERS with, so a Boolean that names none is a
        Switch — and a panel of them is a 'Features' panel, exactly as when it was written."""
        from fullfinity.engine.settings_layout_validation import validate_settings_layout_composed

        toggle = lambda n: {"type": "settingsRow", "properties": {"label": n},
                            "content": [{"type": "field", "name": n}]}
        arch = _tab("Purchase", "purchase", [
            {"type": "settingsPanel", "properties": {"title": "Processes"}, "content": [toggle("a")]},
            {"type": "settingsPanel", "properties": {"title": "Shipping"}, "content": [toggle("b")]},
        ])
        fields = {"a": {"type": "Boolean"}, "b": {"type": "Boolean"}}
        msgs = validate_settings_layout_composed(arch, fields)
        self.assertTrue(any("(F1)" in m and "capability-toggle panels" in m for m in msgs), msgs)
        # A number is not a toggle, so the same layout of value settings is not judged by F1.
        self.assertFalse(
            [m for m in validate_settings_layout_composed(arch, {"a": {"type": "Integer"}, "b": {"type": "Integer"}})
             if "(F1)" in m]
        )

    async def test_a_conditional_setting_hides_the_whole_row(self):
        """S6 — hiding the field alone leaves its label and description above an empty slot."""
        from fullfinity.engine.settings_layout_validation import validate_settings_panels_local

        field_only = {
            "type": "settingsPanel", "anchor": "x_features",
            "properties": {"title": "Features"},
            "content": [{
                "type": "settingsRow", "properties": {"label": "Child"},
                "content": [{"type": "field", "name": "x_child",
                             "properties": {"widget": "Switch", "nolabel": True,
                                            "visible": "Q(x_parent=True)"}}],
            }],
        }
        self.assertTrue(any("(S6)" in m for m in validate_settings_panels_local(field_only)))

        on_the_row = {
            "type": "settingsPanel", "anchor": "x_features",
            "properties": {"title": "Features"},
            "content": [{
                "type": "settingsRow",
                "properties": {"label": "Child", "visible": "Q(x_parent=True)"},
                "content": [{"type": "field", "name": "x_child",
                             "properties": {"widget": "Switch", "nolabel": True}}],
            }],
        }
        self.assertFalse([m for m in validate_settings_panels_local(on_the_row) if "(S6)" in m])

    async def test_mixed_panel_rejected_locally(self):
        from fullfinity.engine.settings_layout_validation import validate_settings_panels_local

        arch = {
            "type": "settingsPanel",
            "anchor": "x_setup",
            "properties": {"title": "Setup"},
            "content": [
                {"type": "settingsRow", "content": [{"type": "field", "name": "flag"}]},
                {"type": "settingsLink", "properties": {"action": "a"}},
            ],
        }
        msgs = validate_settings_panels_local(arch)
        self.assertTrue(any("(S1)" in m for m in msgs), msgs)

    async def test_link_panel_without_anchor_rejected_locally(self):
        from fullfinity.engine.settings_layout_validation import validate_settings_panels_local

        arch = {
            "type": "settingsPanel",
            "properties": {"title": "Setup"},
            "content": [{"type": "settingsLink", "properties": {"action": "a"}}],
        }
        msgs = validate_settings_panels_local(arch)
        self.assertTrue(any("(S3)" in m for m in msgs), msgs)

    async def test_composed_two_link_panels_rejected(self):
        from fullfinity.engine.settings_layout_validation import validate_settings_layout_composed

        link = lambda a: {"type": "settingsLink", "properties": {"action": a}}
        arch = _tab("Sales", "sales", [
            {"type": "settingsPanel", "anchor": "sales_setup", "properties": {"title": "Setup"},
             "content": [link("a")]},
            {"type": "settingsPanel", "anchor": "extra", "properties": {"title": "Promotions"},
             "content": [link("b")]},
        ])
        msgs = validate_settings_layout_composed(arch)
        self.assertTrue(any("(S2)" in m and "link panels" in m for m in msgs), msgs)

    async def test_composed_setup_must_be_last(self):
        from fullfinity.engine.settings_layout_validation import validate_settings_layout_composed

        arch = _tab("Sales", "sales", [
            {"type": "settingsPanel", "anchor": "sales_setup", "properties": {"title": "Setup"},
             "content": [{"type": "settingsLink", "properties": {"action": "a"}}]},
            {"type": "settingsPanel", "properties": {"title": "Extra Fields"},
             "content": [{"type": "settingsRow", "content": [{"type": "field", "name": "f"}]}]},
        ])
        msgs = validate_settings_layout_composed(arch)
        self.assertTrue(any("not last" in m for m in msgs), msgs)

    async def test_composed_clean_layout_passes(self):
        from fullfinity.engine.settings_layout_validation import validate_settings_layout_composed

        toggle = lambda n: {"type": "settingsRow",
                            "content": [{"type": "field", "name": n, "properties": {"widget": "Switch"}}]}
        arch = _tab("Sales", "sales", [
            {"type": "settingsPanel", "anchor": "sales_features", "properties": {"title": "Features"},
             "content": [
                 {"type": "settingsDivider", "properties": {"title": "Selling"}},
                 toggle("a"), toggle("b"),
             ]},
            {"type": "settingsPanel", "anchor": "sales_setup", "properties": {"title": "Setup"},
             "content": [{"type": "settingsLink", "properties": {"action": "x"}}]},
        ])
        self.assertEqual(validate_settings_layout_composed(arch), [])

    async def test_two_toggle_panels_rejected(self):
        from fullfinity.engine.settings_layout_validation import validate_settings_layout_composed

        toggle = lambda n: {"type": "settingsRow",
                            "content": [{"type": "field", "name": n, "properties": {"widget": "Switch"}}]}
        arch = _tab("Purchase", "purchase", [
            {"type": "settingsPanel", "properties": {"title": "Processes"}, "content": [toggle("a")]},
            {"type": "settingsPanel", "properties": {"title": "Shipping"}, "content": [toggle("b")]},
        ])
        msgs = validate_settings_layout_composed(arch)
        self.assertTrue(any("(F1)" in m and "capability-toggle panels" in m for m in msgs), msgs)

    async def test_toggle_panel_wrong_title_rejected(self):
        from fullfinity.engine.settings_layout_validation import validate_settings_layout_composed

        toggle = {"type": "settingsRow",
                  "content": [{"type": "field", "name": "a", "properties": {"widget": "Switch"}}]}
        arch = _tab("Inventory", "inventory", [
            {"type": "settingsPanel", "anchor": "x", "properties": {"title": "Traceability"},
             "content": [toggle]},
        ])
        msgs = validate_settings_layout_composed(arch)
        self.assertTrue(any("(F1)" in m and "must be titled" in m for m in msgs), msgs)

    async def test_features_title_must_be_all_toggle_rejected_locally(self):
        from fullfinity.engine.settings_layout_validation import validate_settings_panels_local

        # A "Features" panel with a value input (not a Switch) is rejected — reserved for toggles.
        arch = {"type": "settingsPanel", "anchor": "x_features", "properties": {"title": "Features"},
                "content": [{"type": "settingsRow",
                             "content": [{"type": "field", "name": "acct", "properties": {"widget": "DataCombo"}}]}]}
        msgs = validate_settings_panels_local(arch)
        self.assertTrue(any("(F2)" in m for m in msgs), msgs)

    # -- B1: a pageBuilderPanel renders in the page builder, or nowhere ------------------
    #
    # Every way of getting this wrong is invisible: the Settings form deliberately skips these
    # panels, so a bad `tab` or a missing schema does not render badly — it renders NOTHING,
    # in a place the author is not looking. Hence a gate rather than a convention.

    async def test_page_builder_panel_needs_a_known_surface(self):
        from fullfinity.engine.settings_layout_validation import validate_settings_panels_local

        schema = [{"type": "switch", "id": "blog_show_tags", "label": "Tags"}]
        no_tab = {"type": "pageBuilderPanel", "anchor": "website_blog",
                  "properties": {"title": "Blog", "schema": schema}}
        self.assertTrue(any("(B1)" in m for m in validate_settings_panels_local(no_tab)))

        unknown = {"type": "pageBuilderPanel", "anchor": "website_blog",
                   "properties": {"title": "Blog", "tab": "email", "schema": schema}}
        self.assertTrue(any("(B1)" in m for m in validate_settings_panels_local(unknown)))

    async def test_page_builder_panel_needs_a_schema(self):
        """Its fields come from the BUILDER's field dialect, not from settingsRows.

        The builder draws these panels with the same renderer a theme's header, footer and
        section settings use, and that renderer reads `properties.schema`. A panel authored
        with settingsRows instead — the obvious mistake, since it sits in a settings view —
        draws a titled accordion with nothing inside it.
        """
        from fullfinity.engine.settings_layout_validation import validate_settings_panels_local

        rows_instead = {
            "type": "pageBuilderPanel", "anchor": "website_blog",
            "properties": {"title": "Blog", "tab": "website"},
            "content": [{"type": "settingsRow", "properties": {"label": "Tags"},
                         "content": [{"type": "field", "name": "blog_show_tags",
                                      "properties": {"widget": "Switch", "nolabel": True}}]}],
        }
        msgs = validate_settings_panels_local(rows_instead)
        self.assertTrue(any("(B1)" in m and "schema" in m for m in msgs), msgs)

    async def test_page_builder_panel_is_not_judged_as_a_settings_tab_panel(self):
        """It is not part of the Settings tab it is declared in, so the tab rules skip it.

        Otherwise a second app-declared panel would trip F1's "one Features panel per tab" and
        S2's "Setup goes last" against a layout the Settings form never renders.
        """
        from fullfinity.engine.settings_layout_validation import (
            validate_settings_layout_composed,
            validate_settings_panels_local,
        )

        panel = {"type": "pageBuilderPanel", "anchor": "website_blog",
                 "properties": {"title": "Blog", "tab": "website",
                                "schema": [{"type": "switch", "id": "blog_show_tags",
                                            "label": "Tags"}]}}
        self.assertEqual(validate_settings_panels_local(panel), [])
        arch = _tab("Website", "website", [
            panel,
            {"type": "settingsPanel", "anchor": "website_setup", "properties": {"title": "Setup"},
             "content": [{"type": "settingsLink", "properties": {"action": "x"}}]},
        ])
        self.assertEqual(validate_settings_layout_composed(arch), [])


class RepoGateRegressionTest(TestCase):
    async def test_whole_repo_passes_under_enforcement(self):
        # The committed tree must stay green with the full R1-R4 ruleset — this is the fence
        # that keeps a future unstable hook (or an un-anchored container) out of main.
        violations = check_all_views(
            REPO_ROOT, strict=True, field_registry=await gate_field_registry()
        )
        self.assertEqual(violations, [], "\n".join(violations))

    async def test_whole_repo_template_extensions_target_stable_handles(self):
        # Pre-commit fence for report/web template extensions (WebBlock/ReportTemplate): every
        # patch directive must target a stable #id/[data-anchor] present in its base (R5/R6).
        from fullfinity.engine.view_gate import check_all_templates

        violations = check_all_templates(REPO_ROOT)
        self.assertEqual(violations, [], "\n".join(violations))

    async def test_template_gate_discovers_m2o_extension_and_catches_content_target(self):
        # The gate must find M2O-based extensions (inherited_block/-template) from YAML records —
        # the case a {% inherit %}-only scan silently missed — and flag a content selector.
        import tempfile
        from fullfinity.engine.view_gate import check_all_templates

        with tempfile.TemporaryDirectory() as root:
            mod = os.path.join(root, "fullfinity", "modules", "probe")
            os.makedirs(os.path.join(mod, "views"))
            os.makedirs(os.path.join(mod, "templates"))
            with open(os.path.join(mod, "manifest.yaml"), "w") as fh:
                fh.write("identifier: probe\ndependencies: [core]\n")
            with open(os.path.join(mod, "templates", "base.jinja"), "w") as fh:
                fh.write('<nav id="navbar">n</nav>')
            with open(os.path.join(mod, "templates", "ext.jinja"), "w") as fh:
                fh.write('{% add before="content:Sign in" %}<li>x</li>{% endadd %}')
            with open(os.path.join(mod, "views", "blocks.yaml"), "w") as fh:
                fh.write(
                    "- data_type: WebBlock\n  identifier: probe_base\n  content: ../templates/base.jinja\n"
                    "- data_type: WebBlock\n  identifier: probe_ext\n  inherited_block: probe_base\n"
                    "  content: ../templates/ext.jinja\n"
                )
            violations = check_all_templates(root)
            self.assertTrue(any("probe_ext" in v and "(R5)" in v for v in violations), violations)


class ReportTemplateExtensionValidationTest(TestCase):
    """Report/PDF (ReportTemplate) and web (WebBlock) extensions validate R5/R6 on create/update
    — the same model-hook mechanism as UiView, resolving the base via the inheritance M2O."""

    async def test_report_extension_rejects_content_target(self):
        RT = get_model("ReportTemplate")
        base = await RT.create(name="Inv Base", content='<div id="totals">t</div>',
                               module="core", template_type="Report")
        with self.assertRaises(UserError):
            await RT.create(name="Inv Ext", module="core", template_type="Report",
                            inherited_template=base,
                            content='{% add before="<!-- marker -->" %}<p>x</p>{% endadd %}')

    async def test_report_extension_rejects_missing_anchor(self):
        RT = get_model("ReportTemplate")
        base = await RT.create(name="Inv Base3", content='<div id="totals">t</div>',
                               module="core", template_type="Report")
        with self.assertRaises(UserError):
            await RT.create(name="Inv Ext3", module="core", template_type="Report",
                            inherited_template=base,
                            content='{% add before="#missing" %}<p>x</p>{% endadd %}')

    async def test_report_extension_accepts_anchor_in_base(self):
        RT = get_model("ReportTemplate")
        base = await RT.create(name="Inv Base2", content='<div id="totals">t</div>',
                               module="core", template_type="Report")
        ext = await RT.create(name="Inv Ext2", module="core", template_type="Report",
                              inherited_template=base,
                              content='{% add before="#totals" %}<p>x</p>{% endadd %}')
        self.assertTrue(ext)

    async def test_webblock_extension_rejects_content_target(self):
        WB = get_model("WebBlock")
        base = await WB.create(name="Base", identifier="wb_base_probe",
                               content='<nav id="navbar">n</nav>', module="core", default_settings={})
        with self.assertRaises(UserError):
            await WB.create(name="Ext", identifier="wb_ext_probe", module="core", default_settings={},
                            inherited_block=base,
                            content='{% add before="content:Sign in" %}<li>x</li>{% endadd %}')


class FieldRenameViewRewriteTest(TestCase):
    async def test_rename_scoped_by_model_and_idempotent(self):
        import tempfile
        from fullfinity.engine.view_field_rewrite import rewrite_field_in_views

        with tempfile.TemporaryDirectory() as root:
            foo = os.path.join(root, "fullfinity", "modules", "foo", "views")
            bar = os.path.join(root, "fullfinity", "modules", "bar", "views")
            os.makedirs(foo)
            os.makedirs(bar)
            # SaleOrder view (owning) + a Contact view with a same-named field (must not change).
            with open(os.path.join(foo, "v.yaml"), "w") as fh:
                fh.write(
                    "- data_type: UiView\n  identifier: order_form\n  model: SaleOrder\n"
                    "  arch:\n  - content:\n    - type: field\n      name: total\n"
                    "- data_type: UiView\n  identifier: other_form\n  model: Contact\n"
                    "  arch:\n  - content:\n    - type: field\n      name: total\n"
                )
            # Inheriting view in a DIFFERENT module targets the field.
            with open(os.path.join(bar, "ext.yaml"), "w") as fh:
                fh.write(
                    "- data_type: UiView\n  identifier: order_form_ext\n  model: SaleOrder\n"
                    "  inherited_view: order_form\n  arch:\n    operations:\n"
                    "    - action: add\n      target: {field: total}\n      value: {type: field, name: x}\n"
                )

            changed = rewrite_field_in_views(root, "SaleOrder", "total", "amount")
            self.assertEqual(changed, 2)  # foo (field node) + bar (target), not the Contact view
            self.assertEqual(rewrite_field_in_views(root, "SaleOrder", "total", "amount"), 0)  # idempotent

            foo_text = open(os.path.join(foo, "v.yaml")).read()
            bar_text = open(os.path.join(bar, "ext.yaml")).read()
            self.assertIn("name: amount", foo_text)       # SaleOrder field renamed
            self.assertIn("model: Contact", foo_text)
            self.assertEqual(foo_text.count("name: total"), 1)  # Contact's field untouched
            self.assertIn("field: amount", bar_text)      # cross-module target rewritten


class TemplateExtensionRulesTest(TestCase):
    async def test_stable_target_predicate(self):
        from fullfinity.engine.template_compiler import is_stable_template_target as ok

        self.assertTrue(ok("#invoice-header"))
        self.assertTrue(ok("[data-anchor=totals]"))
        self.assertTrue(ok("css:#id"))
        for bad in (".customer-info", "content:Invoice", "xpath://div", "{{ contact.name }}"):
            self.assertFalse(ok(bad), bad)

    async def test_r5_rejects_content_target(self):
        from fullfinity.engine.template_compiler import validate_extension_directives

        ext = '{% inherit "base_tpl" %}\n{% add before="<!-- marker -->" %}<p>x</p>{% endadd %}'
        msgs = validate_extension_directives("ext_tpl", ext)
        self.assertTrue(any("(R5)" in m for m in msgs))

    async def test_r6_rejects_missing_anchor(self):
        from fullfinity.engine.template_compiler import validate_extension_directives

        ext = '{% inherit "base_tpl" %}\n{% add before="[data-anchor=missing]" %}<p>x</p>{% endadd %}'
        base = '<div><meta data-anchor="present"></div>'
        msgs = validate_extension_directives("ext_tpl", ext, base_html=base)
        self.assertTrue(any("(R6)" in m for m in msgs))

    async def test_valid_anchor_target_passes(self):
        from fullfinity.engine.template_compiler import validate_extension_directives

        ext = '{% inherit "base_tpl" %}\n{% add before="[data-anchor=present]" %}<p>x</p>{% endadd %}'
        base = '<div><meta data-anchor="present"></div>'
        self.assertEqual(validate_extension_directives("ext_tpl", ext, base_html=base), [])

    async def test_field_target_is_stable(self):
        from fullfinity.engine.template_compiler import is_stable_template_target as ok

        self.assertTrue(ok("field:line.unit_price"))
        self.assertTrue(ok("field:total@totals"))
        self.assertFalse(ok("field:"))  # empty chain

    async def test_field_target_resolves_and_applies_inside_loop(self):
        # field:line.price binds the <td> that renders {{ line.price }} — an add after it lands
        # inside the {% for %}, so the injected cell repeats per line.
        from fullfinity.engine.template_compiler import (
            validate_extension_directives, apply_operations, parse_extension_directives,
        )

        base = ('<table data-anchor="lt"><tbody data-anchor="lb">{% for line in lines %}'
                '<tr><td>{{ line.price | money }}</td></tr>{% endfor %}</tbody></table>')
        ext = ('{% inherit "b" %}\n{% add after="field:line.price" %}'
               '<td data-anchor="m">{{ line.margin }}</td>{% endadd %}')
        self.assertEqual(validate_extension_directives("e", ext, base_html=base), [])
        out = apply_operations(base, parse_extension_directives(ext)["operations"])
        self.assertIn('data-anchor="m"', out)
        self.assertIn("{% for line in lines %}", out)  # loop preserved → cell repeats

    async def test_ambiguous_field_target_rejected_unless_scoped(self):
        from fullfinity.engine.template_compiler import validate_extension_directives

        base = ('<div data-anchor="a">{{ total }}</div>'
                '<div data-anchor="b"><span data-anchor="bt">{{ total }}</span></div>')
        amb = '{% inherit "x" %}\n{% replace name="field:total" %}<b>x</b>{% endreplace %}'
        self.assertTrue(any("(R6)" in m for m in validate_extension_directives("e", amb, base_html=base)))
        scoped = '{% inherit "x" %}\n{% attributes "field:total@b" %}\nclass += "hit"\n{% endattributes %}'
        self.assertEqual(validate_extension_directives("e", scoped, base_html=base), [])

    async def test_anchor_coverage_flags_table_loop_and_root(self):
        from fullfinity.engine.template_compiler import report_anchor_coverage

        # bare body: an unanchored <table>, an unanchored loop-wrapping <tbody>, unanchored roots
        bare = ('<div><h1>{{ name }}</h1></div>'
                '<table><tbody>{% for l in lines %}<tr><td>{{ l.x }}</td></tr>{% endfor %}</tbody></table>')
        gaps = report_anchor_coverage(bare)
        self.assertTrue(any("<table>" in g for g in gaps))
        self.assertTrue(any("loop" in g for g in gaps))
        self.assertTrue(any("top-level" in g for g in gaps))
        # fully anchored body: no gaps. Every targetable node is anchored OR renders a field
        # directly (`<h1>{{ name }}</h1>`, `<td>{{ l.x }}</td>` are field-bound → auto-addressable);
        # the wrapper `<tr>` renders no field of its own, so under the TOTAL rule it needs an anchor.
        covered = ('<div data-anchor="hd"><h1>{{ name }}</h1></div>'
                   '<table data-anchor="lt"><tbody data-anchor="lb">'
                   '{% for l in lines %}<tr data-anchor="row"><td>{{ l.x }}</td></tr>{% endfor %}</tbody></table>')
        self.assertEqual(report_anchor_coverage(covered), [])

    async def test_schema_release_break_needs_ledger_entry(self):
        """Trustless across-release SCHEMA gate: a field/model/choice that shipped in a release
        can't vanish/retype without a ledger entry naming it — checked against the release-tag
        baseline, not the re-snapshottable in-tree one."""
        from fullfinity.engine.schema_baseline import uncovered_release_breaks

        released = {"Tax": {"__module__": "invoicing", "__table__": "tax",
                            "label": {"type": "Char", "max_length": 255},
                            "name": {"type": "Char", "max_length": 255},
                            "rate": {"type": "Float"}}}
        # 'label' removed, 'rate' retyped Float -> Char.
        current = {"Tax": {"__module__": "invoicing", "__table__": "tax",
                           "name": {"type": "Char", "max_length": 255},
                           "rate": {"type": "Char", "max_length": 32}}}

        breaks = uncovered_release_breaks(released, current, "invoicing", [])
        self.assertTrue(any("removed/renamed field Tax.label" in b for b in breaks), breaks)
        self.assertTrue(any("retyped field Tax.rate" in b for b in breaks), breaks)

        # Recording them clears the gate: delete for the field, complex on the model for the retype.
        ledger = [{"action": "delete", "model": "Tax", "field": "label"},
                  {"action": "complex", "model": "Tax", "hook": "h", "fixture": "f"}]
        self.assertEqual(uncovered_release_breaks(released, current, "invoicing", ledger), [])

        # Adding a field / no change is always free (no false positives).
        self.assertEqual(uncovered_release_breaks(released, released, "invoicing", []), [])

        # A removed OWNED model needs delete_model (matched by its table).
        gone = {"Old": {"__module__": "invoicing", "__table__": "old_t", "x": {"type": "Char"}}}
        self.assertTrue(uncovered_release_breaks(gone, {}, "invoicing", []))
        self.assertEqual(
            uncovered_release_breaks(gone, {}, "invoicing", [{"action": "delete_model", "table": "old_t"}]), [])

    async def test_ledger_is_append_only_across_releases(self):
        """Trustless ledger integrity: a released ledger entry can't be removed or edited; only
        new higher-id entries may be appended. Keyed on `git show <tag>:schema_changes.yaml`."""
        from fullfinity.engine.schema_changes import ledger_append_only_violations

        released = [
            {"id": 1, "module": "m", "model": "A", "action": "delete", "field": "x"},
            {"id": 2, "module": "m", "model": "A", "action": "rename", "from": "y", "to": "z"},
        ]
        # Appending id 3 is free.
        current_ok = released + [{"id": 3, "module": "m", "model": "B", "action": "delete", "field": "q"}]
        self.assertEqual(ledger_append_only_violations(released, current_ok), [])
        # Deleting a released entry is caught.
        self.assertEqual(ledger_append_only_violations(released, [released[0]]), [(2, "removed")])
        # Editing a released entry is caught.
        edited = [released[0], {"id": 2, "module": "m", "model": "A", "action": "delete", "field": "z"}]
        self.assertEqual(ledger_append_only_violations(released, edited), [(2, "altered")])

    async def test_shipped_body_must_be_a_file_not_inline(self):
        """A module-shipped Report/Email/WebBlock body must reference a template file, not inline
        its markup in the YAML (inline is a blind spot for the seeder / i18n / diffs)."""
        from fullfinity.engine.view_gate import _is_file_reference

        # File references pass.
        self.assertTrue(_is_file_reference("invoice.jinja"))
        self.assertTrue(_is_file_reference("../templates/email_x.jinja"))
        self.assertTrue(_is_file_reference("block.html"))
        # Inline markup and non-file strings fail.
        self.assertFalse(_is_file_reference("<div>{{ x }}</div>"))
        self.assertFalse(_is_file_reference("<h2>Hi</h2>\n<p>there</p>"))
        self.assertFalse(_is_file_reference("Just some text"))
        self.assertFalse(_is_file_reference(None))

    async def test_report_anchor_release_rename_is_a_tracked_breaking_change(self):
        """A report anchor that shipped in a release cannot vanish without a rename_anchor/
        remove_anchor ledger entry — the trustless across-release guard, keyed on the immutable
        release git tag (no re-snapshottable baseline). Here we exercise the diff+ledger core with
        a stand-in 'released' vs 'current' body."""
        from fullfinity.engine.report_anchor_stability import extract_report_anchors
        from fullfinity.engine.view_anchor_baseline import uncovered_anchor_removals

        released = '<div data-anchor="hdr"><span data-anchor="lbl">Total</span></div>'
        current = '<div data-anchor="hdr"><span data-anchor="total_lbl">Total</span></div>'  # lbl renamed
        base = {"r1": sorted(extract_report_anchors(released))}
        now = {"r1": sorted(extract_report_anchors(current))}

        # No ledger entry -> dropping the released `lbl` is an uncovered (build-failing) change.
        self.assertEqual(uncovered_anchor_removals(base, now, []), {"r1": ["lbl"]})
        # A rename_anchor entry sanctions it (and carries customizations across on -u all).
        ledger = [{"action": "rename_anchor", "from": "lbl", "to": "total_lbl"}]
        self.assertEqual(uncovered_anchor_removals(base, now, ledger), {})
        # Extraction picks up both data-anchor and id; adding anchors is always free.
        self.assertEqual(extract_report_anchors('<p id="x"></p><p data-anchor="y"></p>'), {"x", "y"})
        self.assertEqual(uncovered_anchor_removals({"r1": ["hdr"]}, {"r1": ["hdr", "new"]}, []), {})

    async def test_anchor_coverage_total_rule_static_vs_field(self):
        """The total rule (no dead zones): a targetable node that renders no field and carries no
        anchor is flagged; the same node is covered by an anchor OR by directly rendering a field."""
        from fullfinity.engine.template_compiler import report_anchor_coverage

        # A static label (no `{{ }}`, no anchor) is a dead zone under the total rule.
        static = '<div data-anchor="d"><span>Subtotal</span></div>'
        gaps = report_anchor_coverage(static)
        self.assertTrue(any("renders no field" in g and "<span>" in g for g in gaps), gaps)

        # Anchoring it closes the gap.
        self.assertEqual(report_anchor_coverage('<div data-anchor="d"><span data-anchor="s">Subtotal</span></div>'), [])
        # Rendering a field directly closes it too (field:total resolves to the span).
        self.assertEqual(report_anchor_coverage('<div data-anchor="d"><span>{{ total }}</span></div>'), [])

    async def test_email_extension_validates_r5_r6(self):
        # Email bodies extend like reports (EmailTemplate.inherited_template) — same R5/R6 rules.
        from fullfinity.engine.template_compiler import validate_extension_directives

        base = '<div data-anchor="greeting"><p>Hi {{ contact.name }}</p></div>'
        good = '{% inherit "welcome" %}\n{% add inside="[data-anchor=greeting]" %}<span>!</span>{% endadd %}'
        self.assertEqual(validate_extension_directives("e", good, base_html=base), [])
        bad = '{% inherit "welcome" %}\n{% add after=".greeting" %}<span>!</span>{% endadd %}'
        self.assertTrue(any("(R5)" in m for m in validate_extension_directives("e", bad, base_html=base)))


class SaveTimeEnforcementTest(TestCase):
    async def _make_base(self):
        UiView = get_model("UiView")
        return await UiView.create(
            name="Stability Base",
            identifier="stability_base_form",
            type="Form",
            model="Contact",
            arch=[{"content": [
                {"type": "field", "name": "name", "properties": {"widget": "TextInput"}},
                _tab("Details", "details", [{"type": "field", "name": "email", "properties": {"widget": "TextInput"}}]),
            ]}],
        )

    async def test_untitled_container_without_anchor_rejected(self):
        UiView = get_model("UiView")
        with self.assertRaises(UserError):
            await UiView.create(
                name="Bad Base", identifier="stability_bad_base", type="Form", model="Contact",
                arch=[{"content": [{"type": "tab", "title": "Oops", "content": []}]}],  # no anchor
            )

    async def test_inheriting_by_title_rejected_but_by_anchor_ok(self):
        base = await self._make_base()
        UiView = get_model("UiView")
        # Targeting the tab by its title is banned.
        with self.assertRaises(UserError):
            await UiView.create(
                name="Child By Title", identifier="stability_child_title", type="Form", model="Contact",
                inherited_view=base,
                arch={"operations": [{"action": "add", "target": {"tab": "Details"}, "position": "inside",
                                      "value": {"type": "field", "name": "phone", "properties": {"widget": "TextInput"}}}]},
            )
        # Targeting the same tab by its anchor succeeds.
        child = await UiView.create(
            name="Child By Anchor", identifier="stability_child_anchor", type="Form", model="Contact",
            inherited_view=base,
            arch={"operations": [{"action": "add", "target": {"anchor": "details"}, "position": "inside",
                                  "value": {"type": "field", "name": "phone", "properties": {"widget": "TextInput"}}}]},
        )
        self.assertTrue(child)

    async def test_op_can_target_its_own_earlier_addition(self):
        # A view's op[1] may target an element that op[0] of the SAME view introduced (chained
        # adds). The parent surface excludes self, so this only works because ops are validated
        # and applied incrementally — the regression the self-inclusion/until_view fix guards.
        base = await self._make_base()
        UiView = get_model("UiView")
        child = await UiView.create(
            name="Chained", identifier="stability_chained", type="Form", model="Contact",
            inherited_view=base,
            arch={"operations": [
                {"action": "add", "target": {"anchor": "details"}, "position": "after",
                 "value": _tab("Extra", "extra", [])},
                {"action": "add", "target": {"anchor": "extra"}, "position": "inside",
                 "value": {"type": "field", "name": "phone", "properties": {"widget": "TextInput"}}},
            ]},
        )
        self.assertTrue(child)

    async def test_self_added_node_does_not_make_type_target_ambiguous(self):
        # A view that adds a SECOND node of a type it also targets by {type: X} must not be
        # judged ambiguous against itself: the before-self surface has only the base's node.
        UiView = get_model("UiView")
        # action_manage_company_address is a real Contact method (core), reused for both buttons
        # — the test is about {type: actionButton} resolution, not method identity.
        method = "action_manage_company_address"
        # Buttons sit at the arch ROOT (that is where the action bar is collected from), so the
        # layout wrapper holds only the field.
        base = await UiView.create(
            name="One Button", identifier="stability_one_button", type="Form", model="Contact",
            arch=[
                {"type": "actionButton", "anchor": "act_primary", "properties": {"method": method}},
                {"content": [{"type": "field", "name": "name", "properties": {"widget": "TextInput"}}]},
            ],
        )
        child = await UiView.create(
            name="Adds Second Button", identifier="stability_second_button", type="Form", model="Contact",
            inherited_view=base,
            arch={"operations": [{"action": "add", "target": {"type": "actionButton"}, "position": "after",
                                  "value": {"type": "actionButton", "anchor": "act_secondary",
                                            "properties": {"method": method}}}]},
        )
        self.assertTrue(child)


class AnchorBaselineTest(TestCase):
    """Cross-release anchor stability (view_anchor_baseline): a vanished anchor must be sanctioned
    by a rename_anchor/remove_anchor ledger entry, mirroring a field rename. Pure functions."""

    _ARCH = [{"content": [
        {"type": "field", "name": "name"},
        {"type": "tab", "title": "Details", "anchor": "details",
         "content": [{"type": "fieldset", "title": "Addr", "anchor": "addr"}]},
        {"type": "tab", "title": "Summary", "anchor": "summary"},
    ]}]

    async def test_extract_and_build_baseline(self):
        self.assertEqual(extract_view_anchors(self._ARCH), {"details", "addr", "summary"})
        self.assertEqual(
            build_anchor_baseline([{"identifier": "v1", "arch": self._ARCH}]),
            {"v1": ["addr", "details", "summary"]},
        )

    async def test_removed_anchor_is_a_diff(self):
        baseline = {"v1": ["addr", "details", "summary"]}
        self.assertEqual(diff_anchors(baseline, {"v1": ["addr", "summary"]}), {"v1": ["details"]})

    async def test_uncovered_removal_flagged_covered_removal_ok(self):
        baseline = {"v1": ["addr", "details", "summary"]}
        current = {"v1": ["addr", "summary"]}  # 'details' gone
        # No ledger entry -> flagged.
        self.assertEqual(uncovered_anchor_removals(baseline, current, []), {"v1": ["details"]})
        # remove_anchor covers it.
        removed = [{"action": "remove_anchor", "anchor": "details", "rehome_to": "summary"}]
        self.assertEqual(uncovered_anchor_removals(baseline, current, removed), {})
        # rename_anchor covers it.
        renamed = [{"action": "rename_anchor", "from": "details", "to": "general"}]
        self.assertEqual(uncovered_anchor_removals(baseline, current, renamed), {})

    async def test_anchor_destination_must_exist(self):
        """Recording the removal is half the contract — `rehome_to` is where the customer's
        content lands. A destination no view declares would re-home it onto a dead handle: the
        rewritten view fails re-validation, rolls back, and the customization is dropped at
        compose with no error. So the gate refuses the entry."""
        anchors = {"Contact": {"addr", "summary"}}
        bad = [{"id": 4, "action": "remove_anchor", "model": "Contact",
                "anchor": "details", "rehome_to": "sumary"}]  # typo
        self.assertEqual(unresolved_anchor_destinations(bad, anchors, set()),
                         [(4, "remove_anchor", "Contact", "sumary")])
        good = [{"id": 4, "action": "remove_anchor", "model": "Contact",
                 "anchor": "details", "rehome_to": "summary"}]
        self.assertEqual(unresolved_anchor_destinations(good, anchors, set()), [])
        # A rename's `to` is the same kind of destination.
        renamed = [{"id": 5, "action": "rename_anchor", "model": "Contact",
                    "from": "details", "to": "genral"}]
        self.assertEqual(unresolved_anchor_destinations(renamed, anchors, set()),
                         [(5, "rename_anchor", "Contact", "genral")])

    async def test_null_rehome_and_unknown_model_are_not_destinations(self):
        """`rehome_to: null` is a deliberate prune, not a broken target; and a model with no
        views in the corpus (per-module intake) can't be judged, so it's skipped — neither
        may fail the build."""
        anchors = {"Contact": {"summary"}}
        pruned = [{"id": 4, "action": "remove_anchor", "model": "Contact",
                   "anchor": "details", "rehome_to": None}]
        self.assertEqual(unresolved_anchor_destinations(pruned, anchors, set()), [])
        elsewhere = [{"id": 4, "action": "remove_anchor", "model": "Elsewhere",
                      "anchor": "details", "rehome_to": "whatever"}]
        self.assertEqual(unresolved_anchor_destinations(elsewhere, anchors, set()), [])

    async def test_chained_anchor_entries_do_not_false_positive(self):
        """An older entry's destination that was ITSELF later renamed/removed in a recorded
        chain is fine — it existed when written. Only an unrecorded name is a typo."""
        anchors = {"Contact": {"summary"}}
        chain = [
            {"id": 4, "action": "rename_anchor", "model": "Contact", "from": "details", "to": "general"},
            {"id": 9, "action": "remove_anchor", "model": "Contact", "anchor": "general",
             "rehome_to": "summary"},
        ]
        self.assertEqual(unresolved_anchor_destinations(chain, anchors), [])

    async def test_added_anchor_is_free(self):
        baseline = {"v1": ["addr", "details", "summary"]}
        current = {"v1": ["addr", "details", "summary", "extra"]}  # only added
        self.assertEqual(uncovered_anchor_removals(baseline, current, []), {})

    async def test_operation_target_is_not_a_declared_anchor(self):
        """An op's `target` references its base's anchor; only its `value` declares one.

        Baselining the reference would read a retarget (moving a contributed section to another
        of the base's bands) as an anchor removal, demanding a ledger entry for a handle the
        base still declares.
        """
        arch = {"operations": [{
            "action": "add",
            "target": {"anchor": "settings_band"},
            "position": "inside",
            "value": {"type": "column", "span": 6, "title": "Accounting", "anchor": "acct_col"},
        }]}
        self.assertEqual(extract_view_anchors(arch), {"acct_col"})

    async def test_retargeting_an_operation_is_not_a_removal(self):
        def arch_targeting(anchor):
            return {"operations": [{
                "action": "add",
                "target": {"anchor": anchor},
                "value": {"type": "column", "span": 6, "anchor": "acct_col"},
            }]}

    def test_an_unknown_node_type_is_rejected(self):
        """T1 — a type no renderer dispatches on drops the element and everything in it.

        Three of these were live in the shipped tree: `action_buttons` around a form's Mark Done
        button, `StatusBar` where `statusbar` was meant, and `separator` where `divider` was. Each
        one rendered nothing, silently, and each was found by a person noticing an absence.
        """
        arch = [{"type": "action_buttons", "content": [{"type": "button", "name": "act"}]}]
        violations = validate_view_structure(arch, view_type="Form")
        self.assertTrue(any("(T1)" in v for v in violations), violations)
        self.assertTrue(
            any("action_buttons" in v for v in violations),
            "the message has to name the offending type — that is the whole clue",
        )

    def test_a_known_node_type_passes_and_an_unknown_view_type_is_skipped(self):
        good = [{"type": "actionButton", "anchor": "act", "properties": {"method": "act"}}]
        self.assertEqual([], validate_view_structure(good, view_type="Form"))
        # A view type with no declared vocabulary is not guessed at: a rule that has to be right
        # about a renderer it has never seen is a rule that gets switched off.
        self.assertEqual(
            [],
            validate_view_structure([{"type": "whatever"}], view_type="SomeFutureViewType"),
        )

    def test_a_malformed_q_expression_is_rejected(self):
        """T2 — a `visible` that cannot parse evaluates to hidden, which looks like it works."""
        arch = [{"type": "field", "name": "x", "properties": {"visible": "Q(a=1) and Q(b=2)"}}]
        violations = validate_view_structure(arch, view_type="Form")
        self.assertTrue(any("(T2)" in v for v in violations), violations)

    def test_an_unquoted_value_is_rejected(self):
        """T2 — `Q(state=Sent)` parses, but `Sent` is a bare name that resolves to nothing, so
        the condition is always False: a tender's Award and Start Tender buttons never showed."""
        for expr in ("Q(state=Sent)", "Q(state__in=[Draft, 'Sent'])", "Q(check_type__eq=Measure)"):
            arch = [{"type": "field", "name": "x", "properties": {"visible": expr}}]
            violations = validate_view_structure(arch, view_type="Form")
            self.assertTrue(any("(T2)" in v and "quote it" in v for v in violations), (expr, violations))

    def test_the_child_list_and_runtime_name_dialects_are_understood(self):
        """Both forms are correct and used in hundreds of places — a checker that rejected them
        would be switched off within the hour."""
        parent = [{"type": "field", "name": "x",
                   "properties": {"visible": "Q(_parent.state__in=['Quote'])"}}]
        runtime = [{"type": "field", "name": "x",
                    "properties": {"filter": "Q(user=uid) & Q(company=cid)"}}]
        self.assertEqual([], validate_view_structure(parent, view_type="Form"))
        self.assertEqual([], validate_view_structure(runtime, view_type="Form"))
