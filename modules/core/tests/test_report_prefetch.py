# SPDX-License-Identifier: Apache-2.0
"""Tests for template-scoped report prefetch planning (engine/report_prefetch.py).

Layer 1 (extract_chains) is pure Jinja parsing — asserted directly on snippets,
including loop-variable resolution, `{% set %}` aliasing, nested loops and dynamic
subscripts. Layer 2 (build_plan) is asserted against the live model registry in a
schema-agnostic way (pick a model that has the shape each test needs), so the tests
don't rot when a specific model's fields change.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, ManyToOne, OneToOne, OneToMany, ManyToMany
from fullfinity.engine import report_prefetch as rp
from fullfinity.engine.reports import _fetch_report_instances

_RELATION = (ManyToOne, OneToOne, OneToMany, ManyToMany)


class BatchFetchTest(TestCase):
    async def test_fetch_preserves_instance_id_order(self):
        # Bulk prints fetch in one pass but must render in the caller's order.
        Contact = get_model("Contact")
        a = (await Contact.create(name="RPFX Alpha")).id
        b = (await Contact.create(name="RPFX Beta")).id
        c = (await Contact.create(name="RPFX Gamma")).id
        order = [b, c, a]
        got = await _fetch_report_instances("Contact", order, plan=None)
        self.assertEqual([inst.id for inst in got], order)

    async def test_missing_id_raises(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException):
            await _fetch_report_instances("Contact", [999_999_999], plan=None)


class ContentDispositionTest(TestCase):
    async def test_non_ascii_filename_is_header_safe(self):
        # HTTP headers are Latin-1; a report filename can carry an em dash or accent (from a
        # record's display name). The Content-Disposition value must always encode.
        from fullfinity.engine.reports import content_disposition

        for filename in ["Tanaka — Enterprise Support Pack.pdf", "Facturé Café.pdf", "SO 2026 001.pdf"]:
            header = content_disposition(filename, "inline")
            header.encode("latin-1")  # raises if unsafe
            self.assertIn("filename*=UTF-8''", header)  # real name preserved for modern browsers


class ExtractChainsTest(TestCase):
    async def test_loop_variable_resolves_to_source(self):
        chains = rp.extract_chains("{% for l in lines %}{{ l.product.name }}{% endfor %}")
        self.assertIn(("lines", "product", "name"), chains)
        self.assertIn(("lines",), chains)  # the iterable itself is recorded

    async def test_set_alias_resolves(self):
        chains = rp.extract_chains("{% set c = order.customer %}{{ c.email }}")
        self.assertIn(("order", "customer", "email"), chains)

    async def test_nested_loops_resolve_deeply(self):
        src = "{% for p in parts %}{% for a in p.answers %}{{ a.item.title }}{% endfor %}{% endfor %}"
        chains = rp.extract_chains(src)
        self.assertIn(("parts", "answers", "item", "title"), chains)

    async def test_dynamic_subscript_keeps_prefix(self):
        # x[var].y can't resolve the key statically; the prefix is kept (safe over-approx).
        chains = rp.extract_chains("{{ rec[key].y }}")
        self.assertIn(("rec", "y"), chains)

    async def test_local_set_not_treated_as_context_var(self):
        chains = rp.extract_chains("{% set title = 'Hi' %}{{ title }}")
        # a constant-bound local must not surface as a context path
        self.assertNotIn(("title",), chains)

    async def test_a_tuple_set_binds_locals_too(self):
        """`{% set heading, detail = … %}` — the quote template's line text. Read as fields
        of the order, they failed the template reference check and the module's install."""
        chains = rp.extract_chains(
            "{% set heading, detail = line.description | line_text(line.name) %}"
            "{{ heading }}{{ detail }}"
        )
        self.assertNotIn(("heading",), chains)
        self.assertNotIn(("detail",), chains)
        self.assertIn(("line", "description"), chains)


class BuildPlanTest(TestCase):
    """Plan-building over whatever models this install happens to have.

    These tests discover their own subject rather than hardcoding a model, which keeps them
    honest as modules come and go — but discovery MUST be deterministic. `model_registry` is
    a dict whose iteration order varies between runs, so picking "the first match" silently
    tested a different model each time: the suite went green or red depending on ordering,
    and a genuine defect could hide for runs at a stretch. Iterate sorted, and where it's
    affordable assert over EVERY match instead of one arbitrary winner.
    """

    def _find_models(self, predicate):
        """All models matching `predicate`, in a stable (sorted) order."""
        found = []
        for name in sorted(self.env.model_registry):
            try:
                model = get_model(name)
            except Exception:
                continue
            if not hasattr(model, "_fields"):
                continue
            hit = predicate(model)
            if hit:
                found.append((name, model, hit))
        return found

    def _find_model(self, predicate):
        """The first match in sorted order — stable across runs."""
        found = self._find_models(predicate)
        return found[0] if found else (None, None, None)

    async def test_relation_captured_scalar_not_prefetched(self):
        # a model with a ManyToOne and a plain scalar field
        def pred(m):
            rel = next((n for n, f in m._fields.items() if isinstance(f, ManyToOne)), None)
            scalar = next((n for n, f in m._fields.items() if not isinstance(f, _RELATION) and n != "id"), None)
            return (rel, scalar) if rel and scalar else None

        name, model, (rel, scalar) = self._find_model(pred)
        self.assertIsNotNone(name, "no core model with a M2O + scalar found")
        plan = rp.build_plan(name, ["{{ %s }} {{ %s.display_name }}" % (scalar, rel)])
        self.assertIsNotNone(plan)
        self.assertIn(rel, plan["prefetch"])            # the relation is fetched
        self.assertNotIn(scalar, plan["prefetch"])      # a scalar is never a prefetch path
        self.assertIn(scalar, plan["serialize"])        # but it is serialized
        self.assertIn(rel, plan["serialize"])

    async def test_unreferenced_relations_excluded(self):
        def pred(m):
            rels = [n for n, f in m._fields.items() if isinstance(f, ManyToOne)]
            return rels if len(rels) >= 2 else None

        name, model, rels = self._find_model(pred)
        self.assertIsNotNone(name)
        used, unused = rels[0], rels[1]
        plan = rp.build_plan(name, ["{{ %s.display_name }}" % used])
        self.assertIn(used, plan["prefetch"])
        self.assertNotIn(unused, plan["prefetch"])      # relations the template ignores aren't fetched

    async def test_deep_o2m_path_recovered(self):
        # a model whose O2M relates to a model that itself has a M2O -> path a__b
        def pred(m):
            for n, f in m._fields.items():
                if isinstance(f, OneToMany):
                    child = get_model(f.related_model)
                    inner = next((cn for cn, cf in child._fields.items() if isinstance(cf, ManyToOne)), None)
                    if inner:
                        return (n, inner)
            return None

        matches = self._find_models(pred)
        self.assertTrue(matches, "no model with an O2M-to-M2O shape found")

        # Every match, not just the first: this test used to check one arbitrary model per
        # run, so a model whose plan came back None only failed when dict ordering put it
        # first. Checking all of them makes such a model fail every run, immediately.
        failures = []
        for name, _model, (outer, inner) in matches:
            template = "{%% for x in %s %%}{{ x.%s.display_name }}{%% endfor %%}" % (outer, inner)
            plan = rp.build_plan(name, [template])
            if plan is None:
                failures.append("%s: build_plan returned None for %s__%s" % (name, outer, inner))
            elif "%s__%s" % (outer, inner) not in plan["prefetch"]:
                failures.append("%s: %s__%s missing from prefetch" % (name, outer, inner))
        self.assertFalse(failures, "deep O2M path not recovered:\n  " + "\n  ".join(failures))

    async def test_company_field_is_fetched_not_treated_as_chrome(self):
        # regression: `company` looks like report chrome but is a real relation on many
        # models; build_plan must fetch it, not drop it.
        def pred(m):
            f = m._fields.get("company")
            return True if isinstance(f, _RELATION) else None

        name, model, _ = self._find_model(pred)
        if not name:
            return
        plan = rp.build_plan(name, ["{{ company.display_name }}"])
        self.assertIn("company", plan["prefetch"])

    async def test_unparseable_template_falls_back_to_none(self):
        name, _, _ = self._find_model(lambda m: True)
        self.assertIsNone(rp.build_plan(name, ["{{ broken syntax %}{% for %}"]))
