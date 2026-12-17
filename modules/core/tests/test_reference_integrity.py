# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the schema-reference validator family (engine/reference_surfaces.py).

Each validator must FLAG a real break and produce ZERO false positives on valid data — a
false positive would block a legitimate commit/upgrade. Tests run against a hand-built
`StaticSchema` (no DB, deterministic): a small SaleOrder/Contact/Configuration surface.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine import reference_surfaces as rs


def _schema():
    surface = {
        "SaleOrder": {
            "name": {"type": "Char", "related_model": None},
            "total": {"type": "Float", "related_model": None},
            "contact": {"type": "ManyToOne", "related_model": "Contact"},
            "lines": {"type": "OneToMany", "related_model": "SaleOrderLine"},
            "__table__": "sale_order", "__module__": "sales",
        },
        "Contact": {
            "name": {"type": "Char", "related_model": None},
            "email": {"type": "Char", "related_model": None},
            "__table__": "contact", "__module__": "core",
        },
        "SaleOrderLine": {
            "amount": {"type": "Float", "related_model": None},
            "__table__": "sale_order_line", "__module__": "sales",
        },
        "Configuration": {
            "use_lots": {"type": "Boolean", "related_model": None},
            "__table__": "configuration", "__module__": "core",
        },
    }
    return rs.StaticSchema(surface)


class ReferenceResolverTest(TestCase):
    async def setUp(self):
        self.s = _schema()

    async def test_resolve_path_scalar_relational_and_universal(self):
        assert rs.resolve_path(self.s, "SaleOrder", "total") is None            # valid scalar
        assert rs.resolve_path(self.s, "SaleOrder", "gone") == ("SaleOrder", "gone")
        assert rs.resolve_path(self.s, "SaleOrder", "contact.email") is None    # valid M2O hop
        assert rs.resolve_path(self.s, "SaleOrder", "contact__email") is None   # __ separator too
        assert rs.resolve_path(self.s, "SaleOrder", "contact.emial") == ("Contact", "emial")
        assert rs.resolve_path(self.s, "SaleOrder", "lines.amount") is None     # O2M loop leaf
        assert rs.resolve_path(self.s, "SaleOrder", "lines.amont") == ("SaleOrderLine", "amont")
        assert rs.resolve_path(self.s, "SaleOrder", "id") is None               # universal leaf
        assert rs.resolve_path(self.s, "SaleOrder", "contact.display_name") is None

    async def test_qstring(self):
        assert rs.validate_qstring("Q(total__gt=5)", "SaleOrder", self.s, "w") == []
        assert rs.validate_qstring("Q(contact__email='x')", "SaleOrder", self.s, "w") == []
        bad = rs.validate_qstring("Q(grand_total=5)", "SaleOrder", self.s, "w")
        assert len(bad) == 1 and bad[0][3:] == ("SaleOrder", "grand_total")
        # relational miss deep in the path
        bad2 = rs.validate_qstring("Q(contact__emial='x')", "SaleOrder", self.s, "w")
        assert len(bad2) == 1 and bad2[0][3:] == ("Contact", "emial")

    async def test_qstring_collects_all(self):
        bad = rs.validate_qstring("Q(gone_a=1) | Q(gone_b=2)", "SaleOrder", self.s, "w")
        assert {f[4] for f in bad} == {"gone_a", "gone_b"}

    async def test_jsonfilter_nested(self):
        fg = {"type": "group", "match": "ALL", "conditions": [
            {"type": "condition", "field": "total", "operator": "greater than", "value": 0},
            {"type": "group", "match": "ANY", "conditions": [
                {"type": "condition", "field": "contact.email", "operator": "is not empty"},
                {"type": "condition", "field": "gone_field", "operator": "equals", "value": 1},
            ]},
        ]}
        bad = rs.validate_jsonfilter(fg, "SaleOrder", self.s, "w")
        assert len(bad) == 1 and bad[0][4] == "gone_field"

    async def test_fieldpath_with_direction(self):
        assert rs.validate_fieldpath("name DESC", "SaleOrder", self.s, "w") == []
        assert rs.validate_fieldpath("name DESC, id ASC", "SaleOrder", self.s, "w") == []
        bad = rs.validate_fieldpath("name DESC, gone ASC", "SaleOrder", self.s, "w")
        assert len(bad) == 1 and bad[0][4] == "gone"

    async def test_modelname(self):
        assert rs.validate_modelname("SaleOrder", None, self.s, "w") == []
        bad = rs.validate_modelname("GoneModel", None, self.s, "w")
        assert len(bad) == 1 and bad[0][3] == "GoneModel"

    async def test_qconfig(self):
        assert rs.validate_qconfig("Q(use_lots__eq=True)", None, self.s, "w") == []
        bad = rs.validate_qconfig("Q(use_widgets__eq=True)", None, self.s, "w")
        assert len(bad) == 1 and bad[0][4] == "use_widgets"

    async def test_model_less_surface_skips(self):
        # No host model → no field checks (sound: nothing to validate against).
        assert rs.validate_qstring("Q(anything=1)", None, self.s, "w") == []
        assert rs.resolve_path(self.s, None, "anything") is None


class RelationPickerScopeTest(TestCase):
    """A picker scope is the one Q-expression whose two sides resolve against DIFFERENT
    models — left against the target the dropdown queries, right against the record on
    screen. Both halves must be checked: a break in either shows up only as a dropdown that
    is silently always empty, never as an error."""

    async def setUp(self):
        await super().setUp()
        self.s = _schema()

    # target=Contact (what the dropdown lists), owner=SaleOrder (the record being edited)
    def _check(self, expr):
        return rs.validate_relation_filter(expr, "Contact", "SaleOrder", self.s, "w")

    async def test_valid_scope_passes(self):
        assert self._check("Q(email='a@b.c')") == []
        assert self._check("Q(name=name)") == []

    async def test_left_side_resolves_against_the_target(self):
        bad = self._check("Q(total=1)")  # `total` is on SaleOrder, NOT on Contact
        assert len(bad) == 1 and bad[0][3] == "Contact" and bad[0][4] == "total"

    async def test_right_side_resolves_against_the_record_being_edited(self):
        bad = self._check("Q(email=contact_email)")  # no such field on SaleOrder
        assert len(bad) == 1 and bad[0][3] == "SaleOrder" and bad[0][4] == "contact_email"

    async def test_right_side_reads_a_relation_only_by_its_id(self):
        # The screen holds a relation as {id, display_name}: the fields behind it are missing
        # while it is picked and stale once it is changed, so the picker would silently stop
        # filtering. The id is always there.
        assert self._check("Q(id=contact__id)") == []
        bad = self._check("Q(email=contact__email)")
        assert [b[0] for b in bad] == ["picker-scope-unfollowable"] and bad[0][4] == "contact"
        # A path that doesn't exist is still reported as a break (and as unfollowable).
        bad = self._check("Q(email=contact__nope)")
        assert {b[0] for b in bad} == {"picker-scope-value", "picker-scope-unfollowable"}

    async def test_literals_and_runtime_globals_are_not_field_refs(self):
        # Each of these would be a false positive that blocks a legitimate commit.
        for expr in ("Q(email='x')", 'Q(email="x")', "Q(email=1)", "Q(email=-1)",
                     "Q(email=True)", "Q(email=None)", "Q(email=uid)",
                     "Q(email__in=['a', 'b'])", "Q(email=D('today'))"):
            assert self._check(expr) == [], expr

    async def test_parent_paths_are_out_of_scope(self):
        # `_parent.x` reads the PARENT form's record — a model this validator is not given,
        # so it is skipped rather than guessed at.
        assert self._check("Q(email=_parent.contact)") == []

    async def test_unknown_model_skips_that_half_only(self):
        # Unknown target → left unchecked, right still checked (and vice versa).
        assert rs.validate_relation_filter("Q(total=1)", None, "SaleOrder", self.s, "w") == []
        bad = rs.validate_relation_filter("Q(total=nope)", None, "SaleOrder", self.s, "w")
        assert len(bad) == 1 and bad[0][4] == "nope"

    async def test_iter_declared_reads_only_relation_fields_with_a_filter(self):
        registry = {
            "SaleOrder": {"fields": {
                "contact": {"type": "ManyToOne", "related_model": "Contact",
                            "filter": "Q(email='x')"},
                "other": {"type": "ManyToOne", "related_model": "Contact"},   # no filter
                "total": {"type": "Float", "filter": "Q(state='Draft')"},     # aggregate, not a picker
            }},
        }
        found = list(rs.iter_declared_relation_filters(registry))
        assert found == [("SaleOrder", "contact", "Contact", "Q(email='x')")]

    async def test_check_declared_flags_a_dangling_scope(self):
        registry = {
            "SaleOrder": {"fields": {
                "contact": {"type": "ManyToOne", "related_model": "Contact",
                            "filter": "Q(no_such_field='x')"},
            }},
            "Contact": {"fields": {"email": {"type": "Char"}}},
        }
        schema = rs.LiveSchema.from_registry(registry)
        violations = rs.check_declared_relation_filters(schema, registry)
        assert len(violations) == 1
        assert "no_such_field" in violations[0] and "SaleOrder.contact" in violations[0]


def _jinja_schema():
    surface = dict(_schema()._surface)
    surface["Company"] = {"name": {"type": "Char", "related_model": None},
                          "street": {"type": "Char", "related_model": None},
                          "__table__": "company", "__module__": "core"}
    surface["User"] = {"email": {"type": "Char", "related_model": None},
                       "__table__": "user", "__module__": "core"}
    return rs.StaticSchema(surface)


class ReferenceJinjaTest(TestCase):
    async def setUp(self):
        self.s = _jinja_schema()

    def _check(self, body, model="SaleOrder"):
        from fullfinity.engine.reference_jinja import validate_jinja_surface
        return validate_jinja_surface(body, model, self.s, "tmpl")

    async def test_bare_field(self):
        assert self._check("<p>{{ total }}</p>") == []
        bad = self._check("<p>{{ grand_total }}</p>")
        assert len(bad) == 1 and bad[0][4] == "grand_total"

    async def test_loop_child_field(self):
        assert self._check("{% for line in lines %}{{ line.amount }}{% endfor %}") == []
        bad = self._check("{% for line in lines %}{{ line.amont }}{% endfor %}")
        assert len(bad) == 1 and bad[0][3:] == ("SaleOrderLine", "amont")

    async def test_config_global_validated(self):
        assert self._check("{% if config.use_lots %}x{% endif %}") == []
        bad = self._check("{% if config.use_widgets %}x{% endif %}")
        assert len(bad) == 1 and bad[0][3:] == ("Configuration", "use_widgets")

    async def test_company_extra_key_and_derived(self):
        assert self._check("{{ company.name }}") == []          # real Company field
        assert self._check("{{ company.currency.symbol }}") == []  # currency is a declared extra_key
        bad = self._check("{{ company.zip_code }}")
        assert len(bad) == 1 and bad[0][4] == "zip_code"

    async def test_computed_and_callable_skipped(self):
        assert self._check("{{ report.tax_lines }}") == []
        assert self._check("{% for t in report_data.rows %}{{ t.x }}{% endfor %}") == []
        assert self._check("{{ t('Hello') }}") == []

    async def test_model_less_report_skips_bare_but_checks_globals(self):
        assert self._check("{{ report_data.anything }}", model=None) == []
        # a global still resolves even with no bound model
        bad = self._check("{% if config.use_widgets %}x{% endif %}", model=None)
        assert len(bad) == 1 and bad[0][4] == "use_widgets"


class ReferenceSaveHookTest(TestCase):
    async def test_windowaction_stale_filter_raises(self):
        """End-to-end: the save hook resolves the FK model (WindowAction.model → ModelRegistry →
        Contact) and raises on a global_filter referencing a field that no longer exists. A
        valid filter passes."""
        from fullfinity.engine.base import get_model, elevate, UserError

        WindowAction = get_model("WindowAction")
        ModelRegistry = get_model("ModelRegistry")
        with elevate():
            contact_mr = await ModelRegistry.filter(model="Contact").first()
            assert contact_mr is not None
            # valid filter → no raise
            await WindowAction.create(
                name="ref ok", model=contact_mr, module="core", global_filter="Q(name='x')",
            )
            # stale filter → raise, naming the broken field
            raised = None
            try:
                await WindowAction.create(
                    name="ref bad", model=contact_mr, module="core",
                    global_filter="Q(zzz_gone_field='x')",
                )
            except UserError as exc:
                raised = str(exc)
            assert raised is not None, "expected a reference-break UserError"
            assert "zzz_gone_field" in raised

    async def test_windowaction_axes_validated(self):
        """A board view's Group-by axes (action_ctx.axes[].field) are `__` field-paths
        validated against the action's model on save — so a typo'd axis breaks the gate /
        upgrade like any other reference. Exercises Surface.extract (many refs per field)."""
        from fullfinity.engine.base import get_model, elevate, UserError

        WindowAction = get_model("WindowAction")
        ModelRegistry = get_model("ModelRegistry")
        with elevate():
            contact_mr = await ModelRegistry.filter(model="Contact").first()
            assert contact_mr is not None
            # a valid axis path → no raise
            await WindowAction.create(
                name="axes ok", model=contact_mr, module="core",
                action_ctx={"axes": [{"field": "name", "label": "Name"}]},
            )
            # a bad axis path → raise, naming the broken field
            raised = None
            try:
                await WindowAction.create(
                    name="axes bad", model=contact_mr, module="core",
                    action_ctx={"axes": [{"field": "zzz_no_such_field", "label": "X"}]},
                )
            except UserError as exc:
                raised = str(exc)
            assert raised is not None, "expected a reference-break UserError for a bad axis"
            assert "zzz_no_such_field" in raised


class ReferenceGateTest(TestCase):
    """The static no-DB gate (engine/reference_gate.py): discover reference records from YAML across
    a module tree, resolve each surface's model from the YAML, validate against a schema. Driven
    against a temp module tree + a hand-built StaticSchema — no DB, no real composition."""

    def _write_module(self, root, rule_field, email_field):
        import os
        mdir = os.path.join(root, "fullfinity", "modules", "refgatetest")
        os.makedirs(os.path.join(mdir, "security"))
        os.makedirs(os.path.join(mdir, "data"))
        with open(os.path.join(mdir, "manifest.yaml"), "w") as fh:
            fh.write("identifier: refgatetest\nname: Ref Gate Test\n")
        # A RecordRule Q-domain (model from the sibling `model:` string) and an EmailTemplate whose
        # subject Jinja reads a model field — the two exercise Field-resolution + Jinja+EMAIL_GLOBALS.
        with open(os.path.join(mdir, "security", "rules.yaml"), "w") as fh:
            fh.write(
                "- data_type: RecordRule\n"
                "  identifier: refgate_rule\n"
                "  model: SaleOrder\n"
                f"  rule: Q({rule_field}__gt=0)\n"
            )
        with open(os.path.join(mdir, "data", "emails.yaml"), "w") as fh:
            fh.write(
                "- data_type: EmailTemplate\n"
                "  identifier: refgate_email\n"
                "  model: SaleOrder\n"
                f"  subject: 'Order {{{{ {email_field} }}}}'\n"
                "  content: 'Hi'\n"
            )
        return mdir

    async def test_gate_passes_clean_and_flags_dangling(self):
        import tempfile
        from fullfinity.engine.reference_gate import check_all_references

        schema = _schema()  # SaleOrder has name/total/contact/lines
        with tempfile.TemporaryDirectory() as root:
            self._write_module(root, rule_field="total", email_field="name")
            clean = check_all_references(root, schema)
            assert clean == [], f"valid references should pass, got {clean}"

        with tempfile.TemporaryDirectory() as root:
            self._write_module(root, rule_field="grand_total", email_field="titl")
            broken = check_all_references(root, schema)
            joined = " | ".join(broken)
            assert any("grand_total" in v for v in broken), f"stale Q ref not caught: {joined}"
            assert any("titl" in v for v in broken), f"stale email Jinja ref not caught: {joined}"

    async def test_gate_only_module_scopes_reporting(self):
        import tempfile
        from fullfinity.engine.reference_gate import check_all_references

        schema = _schema()
        with tempfile.TemporaryDirectory() as root:
            self._write_module(root, rule_field="grand_total", email_field="titl")
            assert check_all_references(root, schema, only_module="refgatetest"), "should report own module"
            assert check_all_references(root, schema, only_module="someone_else") == [], \
                "scoping to another module must suppress these findings"


class ReferenceRegistryIntegrityTest(TestCase):
    async def test_registered_surfaces_point_at_real_fields(self):
        """Every registered surface whose model IS installed here must name a real field on it —
        catches a typo'd registry entry. (Enterprise models absent from a core test are skipped.)"""
        registry = self.env.model_registry
        checked = 0
        for surface in rs.REFERENCE_SURFACES:
            entry = registry.get(surface.model)
            if entry is None:
                continue  # model not installed in this test DB — skip
            fields = entry.get("fields", {})
            assert surface.field in fields, (
                f"reference surface {surface.model}.{surface.field} is registered but "
                f"{surface.field} is not a field on {surface.model}"
            )
            checked += 1
        assert checked > 0, "no reference surfaces were checkable — is core installed?"

    async def test_every_reference_shaped_field_is_registered_or_exempt(self):
        """Forward coverage: statically scan EVERY module's model source for a field whose name is
        a strong reference signal (holds a Q-expression / filter / field-path / Jinja / order-by) and
        fail if it is neither in REFERENCE_SURFACES nor explicitly exempt. This is the guarantee
        that a NEW reference-bearing field can't be added without wiring it into the registry (and
        thus into save-hooks + preview) — the same spirit as test_enterprise_gating. Static (ast,
        no DB) so it covers enterprise/other modules absent from this test DB."""
        import ast
        import os
        import fullfinity

        # Field NAMES that, on a Char/Text/JSON field, mean "this holds a reference expression".
        SIGNALS = {
            "extra_filter", "global_filter", "recipient_filter", "audience_filter", "trigger_condition",
            "visible_setting", "rule", "approver_field", "contact_field", "field_to_set",
            "order_by", "arch", "filename_pattern", "unique_field", "recipient_field",
            "follower_field", "target_name_field",
        }
        REF_FIELD_TYPES = {"Char", "Text", "JSON", "JSONField"}
        # (model, field) that MATCH a signal name but are NOT references — with why. The gate lists
        # every one explicitly so a genuinely-new reference field can't hide behind a blanket skip.
        EXEMPT = {
            ("UiView", "arch"): "the view architecture JSON — validated by the view-stability gate "
                                "(--check-views), not the Q/reference layer",
        }
        registered = {(s.model, s.field) for s in rs.REFERENCE_SURFACES}

        roots = [os.path.dirname(os.path.dirname(fullfinity.__file__))]  # repo root / package parent
        pkg_dir = os.path.dirname(fullfinity.__file__)
        model_dirs = []
        for base in (os.path.join(pkg_dir, "modules"), os.path.join(pkg_dir, "enterprise")):
            if not os.path.isdir(base):
                continue
            for module in os.listdir(base):
                md = os.path.join(base, module, "models")
                if os.path.isdir(md):
                    model_dirs.append(md)

        offenders, scanned = [], 0
        for md in model_dirs:
            for fname in os.listdir(md):
                if not fname.endswith(".py"):
                    continue
                path = os.path.join(md, fname)
                with open(path) as fh:
                    try:
                        tree = ast.parse(fh.read(), filename=path)
                    except SyntaxError:
                        continue
                for node in ast.walk(tree):
                    if not isinstance(node, ast.ClassDef):
                        continue
                    # Resolve the MODEL name: a class extending a base declares __inherit__ = "X";
                    # otherwise the model name is the class name (the framework's convention).
                    model_name = node.name
                    for stmt in node.body:
                        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                                and isinstance(stmt.targets[0], ast.Name)
                                and stmt.targets[0].id == "__inherit__"
                                and isinstance(stmt.value, ast.Constant)
                                and isinstance(stmt.value.value, str)):
                            model_name = stmt.value.value
                    for stmt in node.body:
                        if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                                and isinstance(stmt.targets[0], ast.Name)):
                            continue
                        field = stmt.targets[0].id
                        if field not in SIGNALS:
                            continue
                        if not (isinstance(stmt.value, ast.Call)
                                and isinstance(stmt.value.func, ast.Name)
                                and stmt.value.func.id in REF_FIELD_TYPES):
                            continue  # a relational/other field that merely shares the name
                        scanned += 1
                        key = (model_name, field)
                        if key in registered or key in EXEMPT:
                            continue
                        offenders.append(f"{model_name}.{field} ({fname})")

        assert scanned > 0, "static scan found no candidate fields — did model discovery break?"
        assert not offenders, (
            "reference-shaped field(s) not registered in REFERENCE_SURFACES (nor exempted). Register "
            "each in engine/reference_surfaces.py so it's validated at save + preview, or add it to "
            "this test's EXEMPT map with a reason:\n  - " + "\n  - ".join(sorted(offenders))
        )


class ViewFieldRefPropCompletenessTest(TestCase):
    """The mirror of `test_every_reference_shaped_field_is_registered_or_exempt`, but for
    VIEW arch: every widget property that names a model field must be validated at
    `UiView.save()` — or consciously classified — so a typo can't silently drop the
    avatar / tint / date at runtime. Scans shipped views for `*Field` / `*_field` property
    keys; a NEW one that's neither validated nor exempt fails the build, forcing a decision.
    """

    # Props with save-time field-existence validation — in ui_view.py, or (contact_field)
    # via the REFERENCE_SURFACES reference gate.
    VALIDATED = {
        "avatarField", "color_field", "colorField", "background_field", "currencyField",
        "currency_field", "date_field", "initials_field", "description_field",
        "contact_field", "rowColorField", "row_color_field", "state_field", "targetField",
        "compareField",
    }
    # NOT a model field reference, so nothing to validate against the schema:
    #  - model-config keys / model names surfaced in view YAML (name_field, parent_field, modelField)
    #  - KeyValueList value/label are KEYS into a JSON field (e.g. tax_breakdown), not fields
    #  - FormulaInput variables* name a source of formula variables, not a model field
    #  - suffix_field in a VIEW is only ever `false`: it turns OFF the unit the MODEL's
    #    suffix_field prints, for a view that renders that unit field itself (a UoM column
    #    beside the quantity). It never names a field, so there is nothing to resolve.
    NOT_FIELD_REF = {
        "name_field", "parent_field", "modelField",
        "valueField", "labelField", "variablesFromField", "variableLabelField",
        "suffix_field",
    }
    # Field-ref-shaped but not save-validated — tracked so the debt is VISIBLE and new props
    # still fail.
    #  - FieldDeck capture nodes (timer/meter/list) name fields for the kiosk's own capture
    #    grammar, which is validated at RENDER, not at UiView.save() — consistent with the
    #    `is_fielddeck_list` skip in ui_view.py (the list sub-grammar rows aren't walked against
    #    this view's model either). start_field/end_field are real model Datetimes; current_field/
    #    unit_field are keys into the meter payload (sourced via the equipment relation); label_field
    #    names a field on the list's child model. None resolve against this view's model at save.
    KNOWN_UNGATED = {
        "start_field", "end_field", "current_field", "unit_field", "label_field",
    }

    async def test_all_field_ref_props_are_classified(self):
        import os
        import re
        import glob

        repo = os.path.dirname(os.path.abspath(__file__))
        for _ in range(8):
            if os.path.isdir(os.path.join(repo, "fullfinity", "modules")):
                break
            repo = os.path.dirname(repo)
        pat = re.compile(r"^\s*([A-Za-z_]+(?:Field|_field)):", re.M)
        found = set()
        for base in ("modules", "enterprise"):
            for vf in glob.glob(os.path.join(repo, "fullfinity", base, "*", "views", "*.yaml")):
                with open(vf) as fh:
                    found |= set(pat.findall(fh.read()))

        classified = self.VALIDATED | self.NOT_FIELD_REF | self.KNOWN_UNGATED
        unclassified = found - classified
        assert not unclassified, (
            "Unclassified field-ref-shaped view prop(s): " + ", ".join(sorted(unclassified)) + ".\n"
            "A widget prop that names a model field must be validated at UiView.save() (add it to "
            "VALIDATED) or classified as NOT_FIELD_REF / KNOWN_UNGATED with intent. Otherwise a "
            "renamed/typo'd field silently breaks the widget at runtime."
        )
