# SPDX-License-Identifier: Apache-2.0
"""Guardrails for the account-role system (Account.resolve_role + AccountRole catalog).

Two contracts, both statically checkable (no DB):

1. **Chart completeness** — the base invoicing chart AND every ``l10n_*`` chart define an
   account for every role's ``default_account_identifier``. This is what makes
   ``resolve_role`` land on step 1 (the explicit mapping) rather than a fuzzy type
   fallback, on every localization. A new role or a new localization that forgets an
   account fails here.
2. **No blank-required regression** — every ``company_scoped`` ``ManyToOne("Account")``
   config field (the "default X account" pattern) ships in a module that also calls
   ``resolve_role`` — i.e. the field is a real optional override with a role fallback, not
   a blank-required trap. A new config account field with no role wiring fails here.
"""
import ast
import glob
import os

import yaml

from fullfinity.engine.base import env_ctx, get_model

# Counted with `company_reveal` rather than `company_scope` so the assertions do not depend
# on the primitive under test. It is not exported from `base` on purpose (display-only).
from fullfinity.engine.models import company_reveal
from fullfinity.engine.testing import TestCase

_FULLFINITY_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_MODULES_DIR = os.path.join(_FULLFINITY_DIR, "modules")
_ENTERPRISE_DIR = os.path.join(_FULLFINITY_DIR, "enterprise")

_ROLES_YAML = os.path.join(_MODULES_DIR, "invoicing", "data", "account_roles.yaml")

# Company-scoped Account fields that are deliberately NOT role-backed may be listed here
# as "module:field" — keep empty; a genuine exception needs a comment justifying it.
_LINT_ALLOWLIST: set[str] = set()


def _load_role_default_identifiers():
    roles = yaml.safe_load(open(_ROLES_YAML)) or []
    return sorted(
        r["default_account_identifier"]
        for r in roles
        if isinstance(r, dict) and r.get("default_account_identifier")
    )


def _chart_files():
    """Every chart a company can adopt: the base chart, each single-chart pack's
    `data/chart_of_accounts.yaml`, and every chart a pack declares as an AccountChart
    (Germany's SKR 03 and SKR 04)."""
    charts = [os.path.join(_MODULES_DIR, "invoicing", "data", "accounts.yaml")]
    for module_dir in sorted(glob.glob(os.path.join(_MODULES_DIR, "l10n_*"))):
        declared = []
        for data_file in sorted(glob.glob(os.path.join(module_dir, "data", "*.yaml"))):
            for entry in yaml.safe_load(open(data_file)) or []:
                if isinstance(entry, dict) and entry.get("data_type") == "AccountChart":
                    declared.append(os.path.join(module_dir, entry["file"]))
        single = os.path.join(module_dir, "data", "chart_of_accounts.yaml")
        charts += declared or ([single] if os.path.exists(single) else [])
    return charts


def _account_identifiers_in(chart_path):
    entries = yaml.safe_load(open(chart_path)) or []
    return {
        e.get("identifier")
        for e in entries
        if isinstance(e, dict) and e.get("data_type") == "Account"
    }


def _iter_module_py_files():
    for base in (_MODULES_DIR, _ENTERPRISE_DIR):
        for module_dir in sorted(glob.glob(os.path.join(base, "*"))):
            if not os.path.isdir(module_dir):
                continue
            module = os.path.basename(module_dir)
            for py in glob.glob(os.path.join(module_dir, "**", "*.py"), recursive=True):
                if os.sep + "tests" + os.sep in py:
                    continue
                yield module, py


def _is_company_scoped_account_m2o(node):
    """True if an assignment RHS is ``ManyToOne("Account", ..., company_scoped=True)``."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    if name != "ManyToOne":
        return False
    if not node.args:
        return False
    first = node.args[0]
    if not (isinstance(first, ast.Constant) and first.value == "Account"):
        return False
    for kw in node.keywords:
        if kw.arg == "company_scoped" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return True
    return False


class AccountRoleChartCompletenessTest(TestCase):
    async def test_every_chart_defines_every_role_default_account(self):
        required = _load_role_default_identifiers()
        assert required, "account_roles.yaml defines no default_account_identifiers"
        problems = []
        for chart in _chart_files():
            have = _account_identifiers_in(chart)
            missing = [ident for ident in required if ident not in have]
            if missing:
                rel = os.path.relpath(chart, _FULLFINITY_DIR)
                problems.append(f"{rel} is missing role accounts: {missing}")
        assert not problems, "Charts missing role accounts:\n" + "\n".join(problems)

    async def test_required_roles_have_default_account(self):
        roles = yaml.safe_load(open(_ROLES_YAML)) or []
        missing = [
            r.get("identifier")
            for r in roles
            if isinstance(r, dict) and r.get("required") and not r.get("default_account_identifier")
        ]
        assert not missing, f"Required roles with no default_account_identifier: {missing}"


class AccountRoleConfigLintTest(TestCase):
    async def test_company_scoped_account_fields_have_role_fallback(self):
        # module -> {field names} of company_scoped Account config fields
        config_fields: dict[str, set[str]] = {}
        # module -> whether any file in it calls resolve_role(
        has_resolver: dict[str, bool] = {}

        for module, py in _iter_module_py_files():
            src = open(py, encoding="utf-8").read()
            if "resolve_role(" in src:
                has_resolver[module] = True
            try:
                tree = ast.parse(src)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and _is_company_scoped_account_m2o(node.value):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            config_fields.setdefault(module, set()).add(target.id)

        offenders = []
        for module, fields in sorted(config_fields.items()):
            if has_resolver.get(module):
                continue
            unallowed = {f for f in fields if f"{module}:{f}" not in _LINT_ALLOWLIST}
            if unallowed:
                offenders.append(f"{module}: {sorted(unallowed)} — no resolve_role() call in the module")

        assert not offenders, (
            "Company-scoped Account config fields with no role fallback:\n"
            + "\n".join(offenders)
        )


class AccountRoleUnselectedCompanyTest(TestCase):
    """Role materialization and resolution must work for a company the caller has NOT
    selected in the company switcher.

    The automatic multi-company read filter keys on the `env.active_company_ids` SELECTION
    (which companies are ticked in the switcher — not "the current company"), and
    `elevate()` does not lift it. So both entry points below routinely run for a company
    outside that selection — a module post_update loops every company, a payslip/subsidiary
    resolves against its OWN company — and an unnarrowed read there returns nothing. That
    produced two live bugs:

      - `materialize_mappings` saw no existing mapping, so its idempotency guard fell
        through and the elevated create hit the (company, role) unique constraint. This
        crashed a module update, which in turn aborted an unrelated uninstall.
      - `resolve_role` saw no mapping and silently fell through to the type fallback,
        returning a DIFFERENT account instead of the company's configured one.

    Both are now scoped with `as_company(...)`.
    """

    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Account = get_model("Account")

        currency = await Currency.filter(name__eq="USD").first()
        if not currency:
            currency = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.home = await Company.create(name="Role Scope Home", currency=currency.id)
        cls.foreign = await Company.create(name="Role Scope Foreign", currency=currency.id)

        # An account owned only by the foreign company, to bind a role to.
        cls.foreign_account = await Account.create(
            name="Foreign Bank", code="1010-RS-F", type="Bank and Cash"
        )
        await cls.foreign_account.update(companies=[["link", cls.foreign.id]])

    async def test_materialize_is_idempotent_for_an_unselected_company(self):
        """Second materialization of a foreign company must not duplicate rows.

        This is the exact reproduction of the crash: mappings already exist for the
        foreign company, but we run scoped to the home company.
        """
        AccountRole = get_model("AccountRole")
        Mapping = get_model("AccountRoleMapping")
        env = env_ctx.get()

        original = env.active_company_ids
        try:
            env.active_company_ids = [self.foreign.id]
            await AccountRole.materialize_mappings(self.foreign.id)
            with company_reveal():
                first_pass = await Mapping.filter(company__id=self.foreign.id).count()

            # Now the failing condition: scoped to HOME, materialize FOREIGN again.
            env.active_company_ids = [self.home.id]
            await AccountRole.materialize_mappings(self.foreign.id)
            with company_reveal():
                second_pass = await Mapping.filter(company__id=self.foreign.id).count()
        finally:
            env.active_company_ids = original

        assert first_pass > 0, "materialization produced no mappings to begin with"
        assert second_pass == first_pass, (
            f"re-materializing an unselected company duplicated mappings: "
            f"{first_pass} -> {second_pass}"
        )

    async def test_resolve_role_reads_the_mapping_of_an_unselected_company(self):
        """An explicit company_id must win over the caller's switcher selection.

        Without `company_scope`, the mapping read is filtered away and resolution falls
        through to the type fallback — silently returning the wrong account.
        """
        AccountRole = get_model("AccountRole")
        Account = get_model("Account")
        Mapping = get_model("AccountRoleMapping")
        env = env_ctx.get()

        role = await AccountRole.filter(fallback_type="Bank and Cash").first()
        if not role:
            role = await AccountRole.filter().first()
        assert role, "no account roles in the catalog"

        original = env.active_company_ids
        try:
            # Bind the role to the foreign company's own account.
            env.active_company_ids = [self.foreign.id]
            existing = await Mapping.filter(
                company__id=self.foreign.id, role__id=role.id
            ).first()
            if existing:
                await existing.update(account=self.foreign_account.id)
            else:
                await Mapping.create(
                    company=self.foreign.id,
                    role=role.id,
                    account=self.foreign_account.id,
                )

            # Resolve it while scoped to the HOME company.
            env.active_company_ids = [self.home.id]
            resolved = await Account.resolve_role(
                role.identifier, company_id=self.foreign.id, required=False
            )
        finally:
            env.active_company_ids = original

        assert resolved is not None, "role did not resolve for an unselected company"
        assert resolved.id == self.foreign_account.id, (
            f"resolve_role ignored the foreign company's mapping and fell through to a "
            f"fallback account (got {resolved.code!r}, expected "
            f"{self.foreign_account.code!r})"
        )
