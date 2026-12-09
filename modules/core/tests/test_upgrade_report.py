# SPDX-License-Identifier: Apache-2.0
"""Tests for the upgrade transparency reporter + changelog (engine/upgrade_report.py).

The reporter turns a base rename/removal into a precise, ledger-linked punch-list for a
partner's CUSTOM modules — before they upgrade. These prove:
  - the ledger index enriches a stale reference with "→ renamed to X (#id)",
  - the view walk finds field-node AND Q-expression breaks and collects ALL of them
    (not just the first) against the real composed model registry,
  - a clean arch produces nothing,
  - the changelog groups/renders reference-affecting entries and cross-links by id.
"""

import os
import tempfile

import yaml

from fullfinity.engine.testing import TestCase
from fullfinity.engine import upgrade_report as ur


def _write_ledger(module_dir, changes):
    with open(os.path.join(module_dir, "schema_changes.yaml"), "w") as fh:
        yaml.safe_dump({"changes": changes}, fh, sort_keys=False)


class UpgradeReportTest(TestCase):
    # A real, always-present model to validate references against the live registry.
    MODEL = "Contact"

    def _contact_fields(self):
        return self.env.model_registry[self.MODEL]["fields"]

    # -- ledger index + enrichment ---------------------------------------------------------

    async def test_ledger_index_and_field_hint(self):
        with tempfile.TemporaryDirectory() as d:
            _write_ledger(d, [
                {"id": 42, "module": "sales", "model": "SaleOrder", "action": "rename",
                 "from": "total", "to": "grand_total"},
                {"id": 39, "module": "hr", "model": "Employee", "action": "delete",
                 "field": "legacy_code"},
                {"id": 7, "module": "inv", "action": "delete_model", "table": "old_stock"},
            ])
            field_index, model_index = ur.build_ledger_index([d])

        assert ("SaleOrder", "total") in field_index
        assert ("Employee", "legacy_code") in field_index
        assert "old_stock" in model_index
        assert ur._field_hint("SaleOrder", "total", field_index) == "→ renamed to SaleOrder.grand_total (#42)"
        assert ur._field_hint("Employee", "legacy_code", field_index) == "→ removed (#39)"
        # A live reference (not in the ledger) gets no hint.
        assert ur._field_hint("SaleOrder", "name", field_index) == ""

    # -- multi-version chains ---------------------------------------------------------------
    # A ledger entry records ONE hop. A customer upgrading across several releases still holds
    # the ORIGINAL name, so a single lookup points them at an intermediate name that is just as
    # gone as the one they have. These pin the walk to the end of the chain.

    async def test_field_hint_follows_a_rename_chain(self):
        with tempfile.TemporaryDirectory() as d:
            _write_ledger(d, [
                {"id": 12, "module": "sales", "model": "SaleOrder", "action": "rename",
                 "from": "total", "to": "grand_total"},
                {"id": 88, "module": "sales", "model": "SaleOrder", "action": "rename",
                 "from": "grand_total", "to": "amount_total"},
            ])
            field_index, _ = ur.build_ledger_index([d])

        # A v1 customer still holds `total`; the useful answer is the LAST name, not `grand_total`.
        hint = ur._field_hint("SaleOrder", "total", field_index)
        assert hint == "→ renamed to SaleOrder.amount_total (#12 → #88)", hint
        # Someone mid-chain gets the remaining hop only.
        assert ur._field_hint("SaleOrder", "grand_total", field_index) == \
            "→ renamed to SaleOrder.amount_total (#88)"

    async def test_field_hint_renamed_then_removed(self):
        with tempfile.TemporaryDirectory() as d:
            _write_ledger(d, [
                {"id": 3, "module": "sales", "model": "SaleOrder", "action": "rename",
                 "from": "total", "to": "grand_total"},
                {"id": 9, "module": "sales", "model": "SaleOrder", "action": "delete",
                 "field": "grand_total"},
            ])
            field_index, _ = ur.build_ledger_index([d])

        assert ur._field_hint("SaleOrder", "total", field_index) == \
            "→ renamed to SaleOrder.grand_total, then removed (#3 → #9)"

    async def test_field_chain_terminates_on_a_cycle(self):
        """A→B→A must stop, not spin. (The field is back to its original name, so preview
        wouldn't report it at all — this pins the walker's termination, not the wording.)"""
        with tempfile.TemporaryDirectory() as d:
            _write_ledger(d, [
                {"id": 1, "module": "sales", "model": "SaleOrder", "action": "rename",
                 "from": "a", "to": "b"},
                {"id": 2, "module": "sales", "model": "SaleOrder", "action": "rename",
                 "from": "b", "to": "a"},
            ])
            field_index, _ = ur.build_ledger_index([d])

        chain = ur.resolve_field_chain("SaleOrder", "a", field_index)
        assert [e["id"] for e in chain] == [1, 2]

    async def test_field_chain_does_not_walk_backwards_into_a_reused_name(self):
        """`x` removed at #5; a different field later renamed INTO `x` at #9. Walking from `y`
        must stop at #9 — the old removal of an unrelated `x` is not the continuation of it."""
        with tempfile.TemporaryDirectory() as d:
            _write_ledger(d, [
                {"id": 5, "module": "sales", "model": "SaleOrder", "action": "delete",
                 "field": "x"},
                {"id": 9, "module": "sales", "model": "SaleOrder", "action": "rename",
                 "from": "y", "to": "x"},
            ])
            field_index, _ = ur.build_ledger_index([d])

        assert ur._field_hint("SaleOrder", "y", field_index) == "→ renamed to SaleOrder.x (#9)"

    async def test_model_hint_matches_the_model_asked_about(self):
        """It used to return the FIRST entry in the index regardless of the model asked about —
        telling a reader their model became something unrelated."""
        with tempfile.TemporaryDirectory() as d:
            _write_ledger(d, [
                {"id": 1, "module": "inv", "model": "NewStock", "action": "rename_model",
                 "from_table": "oldstock", "to_table": "newstock"},
                {"id": 2, "module": "hr", "model": "LegacyShift", "action": "delete_model",
                 "table": "legacyshift"},
            ])
            _, model_index = ur.build_ledger_index([d])

        # `rename_model` stores the NEW model name, so the old one matches via its table.
        assert ur._model_hint("OldStock", self.env, model_index) == \
            "→ table renamed to newstock (#1)"
        # `delete_model` stores the removed model's own name — matched exactly.
        assert ur._model_hint("LegacyShift", self.env, model_index) == \
            "→ model/table legacyshift removed (#2)"
        # An unrelated vanished model gets NO hint rather than someone else's.
        assert ur._model_hint("Unrelated", self.env, model_index) == ""

    async def test_model_hint_follows_a_table_rename_chain(self):
        with tempfile.TemporaryDirectory() as d:
            _write_ledger(d, [
                {"id": 1, "module": "inv", "model": "Mid", "action": "rename_model",
                 "from_table": "oldstock", "to_table": "mid"},
                {"id": 4, "module": "inv", "model": "Final", "action": "rename_model",
                 "from_table": "mid", "to_table": "final"},
            ])
            _, model_index = ur.build_ledger_index([d])

        assert ur._model_hint("OldStock", self.env, model_index) == \
            "→ table renamed to final (#1 → #4)"

    # -- view arch walk --------------------------------------------------------------------

    async def test_field_node_miss_detected_and_clean_passes(self):
        fields = self._contact_fields()
        good_field = "name"
        assert good_field in fields  # sanity

        clean_arch = {"type": "field", "name": good_field}
        assert ur.audit_view_arch(clean_arch, self.MODEL, fields, self.env, "clean_view") == []

        stale_arch = {"type": "field", "name": "zzz_gone"}
        misses = ur.audit_view_arch(stale_arch, self.MODEL, fields, self.env, "stale_view")
        assert len(misses) == 1
        kind, ref, _msg, model, field = misses[0]
        assert kind == "view-field"
        assert (model, field) == (self.MODEL, "zzz_gone")
        assert ref == f"{self.MODEL}.zzz_gone"

    async def test_q_expression_miss_detected(self):
        fields = self._contact_fields()
        arch = {"type": "paper", "content": [
            {"type": "field", "name": "name",
             "properties": {"visible": "Q(zzz_qgone='x')"}},
        ]}
        misses = ur.audit_view_arch(arch, self.MODEL, fields, self.env, "q_view")
        q_misses = [m for m in misses if m[0] == "view-q"]
        assert len(q_misses) == 1
        # The bad field is extracted from the validator's message for enrichment.
        assert q_misses[0][3] == self.MODEL
        assert q_misses[0][4] == "zzz_qgone"

    async def test_collects_all_misses_not_just_first(self):
        """A view with three independent breaks must yield three findings — a punch-list, not
        the first-error-and-stop the save path would give."""
        fields = self._contact_fields()
        arch = {"type": "paper", "content": [
            {"type": "field", "name": "zzz_a"},
            {"type": "field", "name": "zzz_b"},
            {"type": "statusbar", "name": "zzz_c"},
            {"type": "field", "name": "name",
             "properties": {"visible": "Q(zzz_d='x')"}},
        ]}
        misses = ur.audit_view_arch(arch, self.MODEL, fields, self.env, "multi_view")
        refs = {m[4] for m in misses}
        assert {"zzz_a", "zzz_b", "zzz_c", "zzz_d"} <= refs

    async def test_child_view_operation_value_is_walked(self):
        """A child (inheriting) view carries its injected node inside an operation's `value` —
        the walk must descend into it, not just top-level arch nodes."""
        fields = self._contact_fields()
        arch = {"operations": [
            {"action": "add", "target": {"anchor": "x"},
             "value": {"type": "field", "name": "zzz_injected"}},
        ]}
        misses = ur.audit_view_arch(arch, self.MODEL, fields, self.env, "child_view")
        assert any(m[4] == "zzz_injected" for m in misses)

    # -- rendering -------------------------------------------------------------------------

    async def test_report_render_empty_and_grouped(self):
        assert "clear to run" in ur.render_report([]).lower()

        findings = [
            ur.Finding(module="acme_sales", where="acme_order_form", kind="view-field",
                       ref="SaleOrder.total", message="field references field 'total' ...",
                       hint="→ renamed to SaleOrder.grand_total (#42)"),
            ur.Finding(module="acme_hr", where="acme_payslip", kind="view-field",
                       ref="Employee.legacy_code", message="field references field 'legacy_code' ..."),
        ]
        out = ur.render_report(findings)
        assert "## acme_sales" in out and "## acme_hr" in out
        assert "(#42)" in out
        assert "declarative" in out.lower()  # the honest-limits note is present

    async def test_agent_brief_carries_findings_paths_and_guardrails(self):
        """The brief is what `migrate` hands an agent, so it has to be self-contained: the breaks,
        the dirs it may touch, how to verify, and the two rules an agent gets wrong unprompted
        (inventing a replacement name, and reading green gates as proof of behaviour)."""
        findings = [
            ur.Finding(module="acme_sales", where="acme_order_form", kind="view-field",
                       ref="SaleOrder.total", message="field 'total' does not exist",
                       hint="→ renamed to SaleOrder.amount_total (#12 → #88)"),
            ur.Finding(module="acme_hr", where="acme_rule", kind="view-q",
                       ref="Employee.legacy_code", message="unknown field legacy_code"),
        ]
        brief = ur.render_agent_brief(findings, ["/app/addons/acme_sales", "/app/addons/acme_hr"],
                                      "mydb")

        # Every finding, with its chain-resolved hint.
        assert "acme_order_form" in brief and "acme_rule" in brief
        assert "#12 → #88" in brief, "the resolved chain must reach the agent, not just the first hop"
        # The editable surface is bounded.
        assert "/app/addons/acme_sales" in brief and "/app/addons/acme_hr" in brief
        # The two guardrails.
        assert "never infer" in brief.lower()
        assert "behaves" in brief.lower()
        # Verification is spelled out, including the completion signal.
        assert f"preview --db mydb" in brief
        assert "check --only views" in brief
        # And the one thing it must NOT do — code and data are separate steps.
        assert "-u all" in brief and "Do NOT run" in brief

    async def test_changelog_groups_by_module_flat(self):
        with tempfile.TemporaryDirectory() as base:
            sales = os.path.join(base, "sales"); os.mkdir(sales)
            inv = os.path.join(base, "inventory"); os.mkdir(inv)
            _write_ledger(sales, [
                {"id": 1, "module": "sales", "model": "SaleOrder", "action": "rename",
                 "from": "total", "to": "grand_total"},
                {"id": 2, "module": "sales", "model": "SaleOrderLine", "action": "delete",
                 "field": "old_note"},
            ])
            _write_ledger(inv, [
                {"id": 1, "module": "inventory", "action": "delete_model", "table": "old_stock"},
                {"id": 2, "module": "inventory", "model": "Move", "action": "data",
                 "hook": "x:y", "fixture": "f"},
            ])
            module_list = [
                {"identifier": "sales", "name": sales},
                {"identifier": "inventory", "name": inv},
            ]
            # repo_root=None → no git grouping → flat by module.
            md = ur.build_changelog(repo_root=None, module_list=module_list)

        assert "## sales" in md and "## inventory" in md
        assert "`SaleOrder.total` → `SaleOrder.grand_total` (#1)" in md
        assert "`SaleOrderLine.old_note` removed (#2)" in md
        assert "`old_stock` removed (#1)" in md
        # The data-only entry lands under the informational section, not the reference groups.
        assert "Data migrations (no reference impact)" in md

    # -- end-to-end against a real database -------------------------------------------------

    async def test_audit_install_finds_stale_custom_view(self):
        """The full `--report` pipeline on a real DB: a CUSTOM module (path not under the
        product roots) with a persisted stale view is detected; a product module is not.

        A genuinely-broken view can't be created normally (the save-time validator raises —
        that's precisely the break this feature reports at upgrade). We reproduce that state by
        persisting one with the validator bypassed, exactly as a base rename would leave it.
        """
        from fullfinity.engine.base import get_model, elevate

        UiView = get_model("UiView")
        Module = get_model("Module")
        with elevate():
            category = await get_model("ModuleCategory").filter().first()
            await Module.create(
                name="dev_scratch_addon", identifier="dev_scratch_addon",
                path="/tmp/dev_scratch_addon_not_under_product", description="scratch addon",
                category=category, icon="box", state="Installed",
            )
            # A valid custom view — must produce no finding.
            await UiView.create(
                name="Addon OK", identifier="dev_scratch_addon_ok", model=self.MODEL,
                type="Form", module="dev_scratch_addon", arch={"type": "field", "name": "name"},
            )
            # A stale custom view — persist it with validation bypassed (a base rename leaves
            # exactly this: a saved view whose field no longer resolves).
            original = UiView._validate_view

            async def _skip_validation(self):
                return

            UiView._validate_view = _skip_validation
            try:
                await UiView.create(
                    name="Addon Stale", identifier="dev_scratch_addon_stale", model=self.MODEL,
                    type="Form", module="dev_scratch_addon",
                    arch={"type": "field", "name": "zzz_renamed_away"},
                )
            finally:
                UiView._validate_view = original

            findings = await ur.audit_install(self.env)

        modules = {f.module for f in findings}
        assert "dev_scratch_addon" in modules, "the custom module should be audited"
        stale = [f for f in findings if f.ref == f"{self.MODEL}.zzz_renamed_away"]
        assert len(stale) == 1, f"expected the stale field to be reported, got {findings}"
        # The valid view contributed nothing, and no product module was reported.
        assert not any(f.where == "dev_scratch_addon_ok" for f in findings)

    async def test_audit_install_finds_stale_registry_surface(self):
        """preview also walks every non-view reference surface: a custom module's RecordRule whose
        filter references a removed field is reported via the shared reference-surface validators."""
        from fullfinity.engine.base import get_model, elevate

        Module = get_model("Module")
        RecordRule = get_model("RecordRule")
        with elevate():
            category = await get_model("ModuleCategory").filter().first()
            await Module.create(
                name="dev_scratch_addon2", identifier="dev_scratch_addon2",
                path="/tmp/dev_scratch_addon2_not_under_product", description="scratch",
                category=category, icon="box", state="Installed",
            )
            # A rule filter over Contact referencing a field that no longer exists. Create with
            # the save-hook bypassed (a base rename leaves exactly this stale-but-persisted state).
            import fullfinity.engine.reference_surfaces as _rs
            saved = _rs.validate_references_or_raise

            async def _noop(records, env, only_fields=None):
                return
            _rs.validate_references_or_raise = _noop
            try:
                await RecordRule.create(
                    name="stale rule", identifier="dev_scratch_rule_stale",
                    model=self.MODEL, module="dev_scratch_addon2",
                    rule="Q(zzz_rule_gone='x')", read_perm=True,
                )
            finally:
                _rs.validate_references_or_raise = saved

            findings = await ur.audit_install(self.env)

        stale = [f for f in findings if "zzz_rule_gone" in f.ref]
        assert len(stale) == 1, f"expected the stale RecordRule filter field reported, got {findings}"
        assert stale[0].module == "dev_scratch_addon2"

    async def test_audit_install_reads_a_database_the_release_has_not_reached(self):
        """#316: `preview --db` and `migrate` run the NEW code against the database BEFORE the
        upgrade, so a column the release adds is not there yet. The audit read every surface
        model's declared columns, and 0.11.0's new `PortalAction.attention_filter` aborted it on
        every server. Here `recordrule` lacks a column the code declares: the audit still reads
        the custom module's rule and reports its stale filter."""
        from fullfinity.engine.base import get_model, elevate

        Module = get_model("Module")
        RecordRule = get_model("RecordRule")
        with elevate():
            category = await get_model("ModuleCategory").filter().first()
            await Module.create(
                name="dev_scratch_addon3", identifier="dev_scratch_addon3",
                path="/tmp/dev_scratch_addon3_not_under_product", description="scratch",
                category=category, icon="box", state="Installed",
            )
            import fullfinity.engine.reference_surfaces as _rs
            saved = _rs.validate_references_or_raise

            async def _noop(records, env, only_fields=None):
                return
            _rs.validate_references_or_raise = _noop
            try:
                await RecordRule.create(
                    name="stale rule", identifier="dev_scratch_rule_ahead",
                    model=self.MODEL, module="dev_scratch_addon3",
                    rule="Q(zzz_ahead_gone='x')", read_perm=True,
                )
            finally:
                _rs.validate_references_or_raise = saved
            await RecordRule.flush()
            # The database predates a column the code declares (rolled back with the test).
            await self.execute_ddl("ALTER TABLE recordrule DROP COLUMN delete_perm")

            findings = await ur.audit_install(self.env)

        stale = [f for f in findings if "zzz_ahead_gone" in f.ref]
        assert len(stale) == 1, f"expected the stale rule reported, got {findings}"

    async def test_audit_install_finds_stale_report_body(self):
        """preview validates report BODIES soundly (via the Jinja AST validator, not a regex):
        a custom template whose body reads a field that no longer exists on its bound model
        (resolved via the ReportAction) is reported."""
        from fullfinity.engine.base import get_model, elevate

        Module = get_model("Module")
        ReportAction = get_model("ReportAction")
        ReportTemplate = get_model("ReportTemplate")
        ModelRegistry = get_model("ModelRegistry")
        with elevate():
            category = await get_model("ModuleCategory").filter().first()
            await Module.create(
                name="dev_scratch_addon3", identifier="dev_scratch_addon3",
                path="/tmp/dev_scratch_addon3_not_under_product", description="scratch",
                category=category, icon="box", state="Installed",
            )
            tmpl = await ReportTemplate.create(
                name="stale body", identifier="dev_scratch_rt_stale", module="dev_scratch_addon3",
                template_type="Report",
                content="<p>{{ name }}</p><p>{{ zzz_body_gone }}</p>",  # name ok; second is stale
            )
            contact_mr = await ModelRegistry.filter(model=self.MODEL).first()
            # Bypass the report-body save-hook so the intentionally-stale template persists (a base
            # rename leaves exactly this state); preview must then surface it.
            import fullfinity.engine.reference_surfaces as _rs
            saved = _rs.check_report_body_on_save

            async def _noop(actions):
                return
            _rs.check_report_body_on_save = _noop
            try:
                await ReportAction.create(
                    name="scratch report", identifier="dev_scratch_ra", module="dev_scratch_addon3",
                    model=contact_mr, template=tmpl,
                )
            finally:
                _rs.check_report_body_on_save = saved

            findings = await ur.audit_install(self.env)

        stale = [f for f in findings if "zzz_body_gone" in f.ref]
        assert len(stale) == 1, f"expected the stale report-body field reported, got {findings}"
        # The valid `{{ name }}` read produced nothing.
        assert not any("Contact.name" == f.ref for f in findings if f.where == "dev_scratch_rt_stale")

    async def test_report_body_save_hook_raises(self):
        """The save-hook enforces report bodies at ReportAction save — creating an action whose
        template body reads a removed field raises (so install/upgrade rejects it)."""
        from fullfinity.engine.base import get_model, elevate, UserError

        ReportAction = get_model("ReportAction")
        ReportTemplate = get_model("ReportTemplate")
        ModelRegistry = get_model("ModelRegistry")
        with elevate():
            tmpl = await ReportTemplate.create(
                name="hook stale", identifier="dev_scratch_rt_hook", module="core",
                template_type="Report", content="<p>{{ zzz_hook_gone }}</p>",
            )
            contact_mr = await ModelRegistry.filter(model=self.MODEL).first()
            raised = None
            try:
                await ReportAction.create(
                    name="hook report", identifier="dev_scratch_ra_hook", module="core",
                    model=contact_mr, template=tmpl,
                )
            except UserError as exc:
                raised = str(exc)
            assert raised is not None, "the save-hook should reject a stale report body"
            assert "zzz_hook_gone" in raised

    async def test_email_body_save_hook_raises(self):
        """The email save-hook enforces content + subject at EmailTemplate save — a body/subject
        reading a removed field raises (so install/upgrade rejects a stale email template)."""
        from fullfinity.engine.base import get_model, elevate, UserError

        EmailTemplate = get_model("EmailTemplate")
        ModelRegistry = get_model("ModelRegistry")
        with elevate():
            contact_mr = await ModelRegistry.filter(model=self.MODEL).first()
            raised = None
            try:
                await EmailTemplate.create(
                    name="hook stale email", identifier="dev_scratch_et_hook", module="core",
                    model=contact_mr, subject="Hi {{ name }}",
                    content="<p>{{ zzz_email_gone }}</p>",
                )
            except UserError as exc:
                raised = str(exc)
            assert raised is not None, "the save-hook should reject a stale email body"
            assert "zzz_email_gone" in raised

    async def test_email_globals_are_accepted(self):
        """EMAIL_GLOBALS (base_url scalar + company relation) resolve on the email surface — an
        email using base_url + a real company field validates clean; a stale company field is
        still caught. Guards the email globals against both false positives and false negatives."""
        from fullfinity.engine.base import get_model
        from fullfinity.engine.reference_jinja import validate_jinja_surface, EMAIL_GLOBALS
        from fullfinity.engine.reference_surfaces import LiveSchema

        schema = LiveSchema(self.env)
        clean = validate_jinja_surface(
            'Visit {{ base_url }} — {{ name }} at {{ company.name }}',
            self.MODEL, schema, "email.test", self.env, globals_registry=EMAIL_GLOBALS,
        )
        assert clean == [], f"email globals should validate clean, got {clean}"
        stale = validate_jinja_surface(
            "{{ company.zzz_no_such_company_field }}",
            self.MODEL, schema, "email.test", self.env, globals_registry=EMAIL_GLOBALS,
        )
        assert stale, "a stale company field must still be caught"

    async def test_email_globals_lockstep(self):
        """The render side (_email_globals) must provide exactly the globals the validator
        recognizes (EMAIL_GLOBALS) — so an email can't render a global the validator rejects, or
        pass validation on one the renderer never supplies."""
        from fullfinity.engine.base import get_model, elevate
        from fullfinity.engine.reference_jinja import EMAIL_GLOBALS

        EmailTemplate = get_model("EmailTemplate")
        with elevate():
            tmpl = (await EmailTemplate.create(
                name="lockstep", identifier="dev_scratch_et_lockstep", module="core",
                subject="x", content="x",
            ))[0]
        provided = set((await tmpl._email_globals({"company": None}, None)).keys())
        assert provided == set(EMAIL_GLOBALS), \
            f"render globals {provided} != EMAIL_GLOBALS {set(EMAIL_GLOBALS)}"

        # Matching the global NAMES is not enough. Each entry also declares `extra_keys` — keys
        # valid on that global beyond its backing model's own columns — and those were never
        # checked, which is how `company.brand_color`/`company.font_family` came to validate
        # clean and render empty: neither is a Company column and neither was injected.
        company = await get_model("Company").filter().first()
        rendered = await tmpl._email_globals({"company": {"id": company.id, "name": company.name}}, None)
        _model, extra_keys = EMAIL_GLOBALS["company"]
        model_columns = set(get_model("Company")._fields)
        for key in extra_keys:
            if key in model_columns:
                continue  # a real column — the serialized record carries it
            assert key in rendered["company"], (
                f"EMAIL_GLOBALS declares `company.{key}` valid for email bodies, but the render "
                f"side never injects it — a template using it passes validation and renders "
                f"empty. Inject it in email_globals() or drop it from EMAIL_GLOBALS."
            )

    async def test_report_globals_lockstep(self):
        """The report renderer's injected globals (reports.REPORT_RENDER_GLOBALS) must exactly
        match the validator's REPORT_GLOBALS. A validator global the renderer never provides masks
        drift — the template passes validation but renders empty (this is exactly how the removed
        `user` global would have hidden a report reading `user.x` on a model with no user field)."""
        from fullfinity.engine.reference_jinja import REPORT_GLOBALS
        from fullfinity.engine.reports import REPORT_RENDER_GLOBALS

        assert set(REPORT_GLOBALS) == REPORT_RENDER_GLOBALS, (
            f"report globals drift: validator={set(REPORT_GLOBALS)} "
            f"renderer={set(REPORT_RENDER_GLOBALS)}"
        )
