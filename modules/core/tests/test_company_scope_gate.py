# SPDX-License-Identifier: Apache-2.0
"""`active_company_ids[0]` is not a company, and the TYPE keeps it that way now.

The rule was in the project guide for a long time and the mistake kept coming back — in the
engine, in modules, in tests — because it reads as obviously fine and is invisible to anyone
with one company. A static gate held it for a while; the selection is now a frozenset, so the
line cannot be written at all: it raises. Pinned here: the type refuses, the selection still
behaves as a collection everywhere it is used, and the resolvers everything depends on prefer
the user's DEFAULT company over the selection.

The remaining gate pins who may open an `any_company()` block — the verb that lifts the
company read filter for the one lookup that decides which company is acting. It shipped
because the opposite failed silently: a public request resolved its website against the
visitor's own company selection, so a second company's site was unreachable and the first
company's homepage was served on its domain instead.
"""

import ast
import os
import tempfile

import fullfinity
from fullfinity.engine.base import as_company, env_ctx, get_model
from fullfinity.engine.company_scope_gate import check_company_scope, _ANY_COMPANY_ALLOWED
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


class TestSelectionHasNoFirst(TestCase):
    async def test_indexing_the_selection_raises(self):
        env = env_ctx.get()
        original = env.active_company_ids
        try:
            env.active_company_ids = [7, 3]
            with self.assertRaises(TypeError):
                env.active_company_ids[0]
            self.assertIsInstance(env.active_company_ids, frozenset)
        finally:
            env.active_company_ids = original

    async def test_the_selection_filters_like_a_list(self):
        """`__in` takes the set, on both filter paths."""
        Company = get_model("Company")
        env = env_ctx.get()
        ids = frozenset(c.id for c in await Company.filter().all())
        by_kwargs = await Company.filter(id__in=ids).all()
        from fullfinity.engine.Q import Q

        by_q = await Company.filter(Q(id__in=ids)).all()
        self.assertEqual({c.id for c in by_kwargs}, set(ids))
        self.assertEqual({c.id for c in by_q}, set(ids))


class TestCompanyScopeGate(TestCase):
    async def test_tree_is_clean(self):
        violations = check_company_scope(REPO_ROOT)
        self.assertEqual(violations, [], "any_company() opened outside its sites:\n" + "\n".join(violations))

    async def test_gate_detects_an_unlisted_any_company(self):
        """`any_company()` lifts the company filter outright, so who may open one is pinned.

        Every spelling, because a context manager reached through its module
        (`base.any_company()`) parses as an Attribute rather than a Name, and `async with`
        is a different node type again — a gate matching only the bare `with any_company():`
        waves both of those through while looking like it works.
        """
        for label, opener in {
            "bare": "with any_company():",
            "qualified": "with base.any_company():",
            "async": "async with any_company():",
        }.items():
            with tempfile.TemporaryDirectory() as tmp:
                pkg = os.path.join(tmp, "fullfinity", "modules", "gate_probe_any")
                os.makedirs(pkg)
                with open(os.path.join(pkg, "thing.py"), "w", encoding="utf-8") as fh:
                    fh.write(
                        "async def sneaky(Model):\n"
                        f"    {opener}\n"
                        "        return await Model.filter().all()\n"
                    )
                violations = check_company_scope(tmp)
            self.assertEqual(
                len(violations), 1, f"gate missed the {label} spelling -> {violations}"
            )
            self.assertIn("as_company", violations[0], "the message must name the alternative")

    async def test_allowlist_entries_still_exist(self):
        """An allowlisted function that gets renamed silently stops being exempt — and, worse,
        a NEW function inheriting the old name would inherit the exemption."""
        for rel, func in _ANY_COMPANY_ALLOWED:
            path = os.path.join(REPO_ROOT, rel)
            self.assertTrue(os.path.exists(path), f"allowlisted file is gone: {rel}")
            tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
            names = {
                n.name for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            self.assertIn(func, names, f"allowlisted function {func} no longer exists in {rel}")


class TestCurrentCompanyResolves(TestCase):
    """The resolvers, against a selection whose first entry is NOT the current company."""

    async def test_company_id_prefers_the_default_over_the_selection(self):
        """The whole bug in one assertion: two companies ticked, the other one first."""
        env = env_ctx.get()
        Company = get_model("Company")
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        await admin.fetch_related("default_company")
        default_company = admin.default_company
        assert default_company, "the admin fixture needs a default company for this to mean anything"

        other = (await Company.create(name="Scope Key Other Co"))[0]
        original = env.active_company_ids
        try:
            # `other` sorted first — exactly the shape that used to decide everything.
            env.active_company_ids = [other.id, default_company.id]
            assert env.company_id == default_company.id, (
                "env.company_id followed the checkbox order instead of the stored default company"
            )
            assert env.company_scope_key == default_company.id, (
                "company_scoped storage keyed on the selection instead of the current company"
            )
            assert env.company_scope_json_key == str(default_company.id)
        finally:
            env.active_company_ids = original

    async def test_as_company_wins_over_both(self):
        env = env_ctx.get()
        Company = get_model("Company")
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        other = (await Company.create(name="Scope Key Acting Co"))[0]

        original = env.active_company_ids
        try:
            env.active_company_ids = list(original) + [other.id]
            with as_company(other.id):
                assert env.company_id == other.id
                assert env.company_scope_key == other.id
                assert env.company_scope_json_key == str(other.id)
        finally:
            env.active_company_ids = original

    async def test_json_key_is_the_string_of_the_current_company(self):
        """The JSONB key and the int key can never disagree — they are one resolution."""
        env = env_ctx.get()
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        assert env.company_scope_json_key == str(env.company_scope_key), (
            "the JSONB key a value is written under must be the key it is read back with"
        )
