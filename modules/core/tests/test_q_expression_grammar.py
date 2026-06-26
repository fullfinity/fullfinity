"""Frozen grammar contract for `eval_q` — the single evaluator for Q-strings
authored as data (view filter/visible/readonly/required, security record rules,
name_search).

This is a LOCK: the accepted grammar is part of the public contract that module
and view authors depend on. Additions are fine (a new operator, a new helper), but
anything already accepted here must keep parsing, and anything already rejected must
keep being rejected — eval_q parses with `ast` and walks a strict whitelist, so it
must never grow into "execute arbitrary Python" again (the raw `eval()` it replaced).
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.Q import Q, QParseError


class _Ctx:
    """Stand-in for a name_search `self` context object (sibling field values)."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


def _qkey(x):
    """Structural key for a Q, treating `field__eq` as `field` (eq is the default)."""
    if isinstance(x, Q):
        conds = tuple(sorted(
            ((k[:-4] if k.endswith("__eq") else k), _qkey(v)) for k, v in x.conditions.items()))
        return ("Q", x.connector, x.negated, conds, tuple(_qkey(c) for c in x.children))
    if isinstance(x, (list, tuple)):
        return ("seq", tuple(_qkey(i) for i in x))
    return ("v", repr(x))


class TestQGrammarAccepts(TestCase):
    """Forms that must always parse to a Q object."""

    async def test_accepted_forms(self):
        ctx = _Ctx(partner_id=7)
        names = {"uid": 42, "cid": 1, "company": 3, "term": "ab", "self": ctx}
        ok = [
            "Q(state='Posted')",                                   # bare equality (canonical)
            "Q(state__eq='Posted')",                               # explicit __eq still accepted
            "Q(active=True)", "Q(active=False)", "Q(parent__isnull=None)",
            "Q(active=true)", "Q(active=false)", "Q(parent=null)",  # lowercase aliases
            "Q(applies_on__in=['Sale', 'Both'])",                  # __in list
            "Q(amount__gt=-10)",                                   # negative literal
            "Q(a=1) & Q(b=2)", "Q(a=1) | Q(b=2)", "~Q(state='Done')",  # connectors
            "Q(Q(a=1) | Q(b=2), c=3)",                             # nested Q positional
            "Q(date__lt=D('today')) & Q(state='Confirmed')",       # D() helper
            "Q(date__gte=D('today', days=-30))",
            "Q(user__id=uid)", "Q(company=company)",               # context names
            "Q(partner=self.partner_id)",                          # attribute on a context name
        ]
        for expr in ok:
            self.assertTrue(isinstance(eval_q(expr, names), Q), f"should parse: {expr}")

    async def test_eq_suffix_is_equivalent_to_bare(self):
        # The normalization invariant: Q(field__eq=v) and Q(field=v) are the same query.
        self.assertEqual(
            _qkey(eval_q("Q(state__eq='Posted')")),
            _qkey(eval_q("Q(state='Posted')")),
        )


class TestQGrammarRejects(TestCase):
    """Out-of-grammar input must raise QParseError and never execute."""

    async def _assert_rejected(self, expr, names=None):
        try:
            eval_q(expr, names or {})
        except QParseError:
            return
        self.fail(f"should have been rejected: {expr}")

    async def test_no_arbitrary_code(self):
        for expr in [
            "__import__('os').system('id')",
            "open('/etc/passwd')",
            "foo(1)",                       # only Q()/D() are callable
            "Q(x=1).__class__",             # attribute on a non-context value
            "Q(x=self.__class__)",          # dunder attribute access
            "[].append(1)",
            "Q(x=[i for i in range(3)])",   # comprehension
            "Q(x=1) + Q(y=2)",              # arithmetic between Q
        ]:
            await self._assert_rejected(expr, {"self": _Ctx()})

    async def test_unknown_name_rejected(self):
        await self._assert_rejected("Q(x=undefined_name)")

    async def test_empty_rejected(self):
        await self._assert_rejected("")
