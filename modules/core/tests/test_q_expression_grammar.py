# SPDX-License-Identifier: Apache-2.0
"""Frozen grammar contract for `eval_q` — the single evaluator for Q-strings
authored as data (view filter/visible/readonly/required, security record rules,
name_search).

This is a LOCK: the accepted grammar is part of the public contract that module
and view authors depend on. Additions are fine (a new operator, a new helper), but
anything already accepted here must keep parsing, and anything already rejected must
keep being rejected — eval_q parses with `ast` and walks a strict whitelist, so it
must never grow into "execute arbitrary Python" again (the raw `eval()` it replaced).
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.q_expression_utils import (
    eval_q,
    evaluate_parsed_q,
    extract_fields_from_q_expression,
    _IN_MEMORY_LOOKUPS,
    Q_OPERATORS,
    parse_q_expression,
)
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
        ctx = _Ctx(contact_id=7)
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
            "Q(contact=self.contact_id)",                          # attribute on a context name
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


class TestInMemoryQParserAgreesWithEvalQ(TestCase):
    """The SECOND reader of Q-strings must not disagree with the first.

    `eval_q` turns a Q-string into a real `Q` for the database. `parse_q_expression` +
    `evaluate_parsed_q` evaluate the SAME authored strings in memory against one
    record's data — that is what decides a `_controlled_edits` freeze. A form the two
    read differently is the dangerous kind of bug: `Q(a=1, b=2)` used to parse as a
    single condition whose value was the string `"1, b=2"`, so the condition was never
    true, the freeze never fired, and nothing was logged. A freeze that silently fails
    open is worse than no freeze, so this pins the agreement.
    """

    def _eval(self, expr, data):
        return evaluate_parsed_q(parse_q_expression(expr), lambda f: data.get(f))

    async def test_multiple_kwargs_are_anded(self):
        """`Q(a=1, b=2)` means a AND b — the case that used to fail open."""
        self.assertTrue(self._eval("Q(a=1, b=2)", {"a": 1, "b": 2}))
        self.assertFalse(self._eval("Q(a=1, b=2)", {"a": 1, "b": 99}))
        self.assertFalse(self._eval("Q(a=1, b=2)", {"a": 99, "b": 2}))

    async def test_multiple_kwargs_with_operators(self):
        recalled = {"id": 5, "lot_state": "Recalled"}
        active = {"id": 5, "lot_state": "Active"}
        expr = "Q(id__isnull=False, lot_state__neq='Recalled')"
        self.assertFalse(self._eval(expr, recalled))
        self.assertTrue(self._eval(expr, active))

    async def test_commas_inside_values_do_not_split_kwargs(self):
        """A comma in a list, tuple or call belongs to the value, not the arg list."""
        self.assertTrue(self._eval("Q(state__in=['Draft', 'Sent'])", {"state": "Sent"}))
        self.assertFalse(self._eval("Q(state__in=['Draft', 'Sent'])", {"state": "Done"}))
        # A D() call is EVALUATED into the date rule it names, comma and all. The
        # hand-rolled tokenizer this replaced kept it as the literal text
        # "D('today', days=-30)", so a condition compared a date against a string and
        # could never be true. (A D() rule is each record's company's day, in memory as
        # in a query: see test_dynamic_dates.)
        from fullfinity.engine.Q import D

        parsed = parse_q_expression("Q(due__lt=D('today', days=-30))")
        self.assertEqual(parsed["field"], "due")
        self.assertIsInstance(parsed["value"], D)
        self.assertEqual(parsed["value"].key, D("today", days=-30).key)

    async def test_connectors_and_negation(self):
        data = {"a": 1, "b": 2, "state": "Done"}
        self.assertTrue(self._eval("Q(a=1) & Q(b=2)", data))
        self.assertTrue(self._eval("Q(a=1) | Q(b=99)", data))
        self.assertFalse(self._eval("~Q(state='Done')", data))
        self.assertTrue(self._eval("~Q(state='Draft')", data))

    async def test_positional_nested_q(self):
        """`Q(Q(a=1) | Q(b=2), c=3)` — accepted by eval_q, so accepted here."""
        self.assertTrue(self._eval("Q(Q(a=1) | Q(b=99), c=3)", {"a": 1, "c": 3}))
        self.assertFalse(self._eval("Q(Q(a=99) | Q(b=99), c=3)", {"a": 1, "b": 2, "c": 3}))

    async def test_an_empty_q_is_the_constant_true(self):
        # `Q()` is the shape a filter with no conditions parses to, and it must read as
        # "matches everything" rather than as an empty tree nothing knows what to do with.
        self.assertEqual(parse_q_expression("Q()"), {"type": "literal", "value": True})
        self.assertTrue(self._eval("Q()", {}))

    async def test_a_shape_python_itself_cannot_express_is_rejected(self):
        """`Q(1=1)` is a SyntaxError in Python — so no Q written in code can ever be it.

        The hand-rolled tokenizer this replaced accepted it anyway, because a regex is blind
        to the language it claims to parse. That was not a feature: it meant the in-memory
        reader accepted a condition the SQL compiler could never receive, which is exactly
        the divergence between the two readers that having one parser removes. Nothing in
        the tree authors this shape.
        """
        with self.assertRaises(QParseError):
            parse_q_expression("Q(1=1)")

    async def test_every_accepted_form_parses_in_memory_too(self):
        """Anything eval_q accepts must at least be readable by the in-memory parser.

        Context names (`uid`, `self.contact_id`) resolve to opaque strings here — the
        in-memory evaluator has no request context — but the SHAPE must still parse
        rather than collapsing into one bogus condition.
        """
        for expr in [
            "Q(state='Posted')",
            "Q(state__eq='Posted')",
            "Q(active=True)",
            "Q(applies_on__in=['Sale', 'Both'])",
            "Q(amount__gt=-10)",
            "Q(a=1) & Q(b=2)",
            "Q(a=1) | Q(b=2)",
            "~Q(state='Done')",
            "Q(Q(a=1) | Q(b=2), c=3)",
            "Q(date__lt=D('today')) & Q(state='Confirmed')",
            "Q(date__gte=D('today', days=-30))",
        ]:
            parsed = parse_q_expression(expr)
            self.assertIn(parsed.get("type"), ("condition", "AND", "OR", "NOT", "literal"), expr)
            # No condition may carry a swallowed kwarg — the signature of the old bug.
            # (A D() value is a parsed date rule, so nothing here is a string holding "=".)
            self.assertNotIn("=", str(_values(parsed)), expr)

    async def test_field_extraction_sees_every_kwarg(self):
        """Prefetch paths must cover both sides of `Q(a=1, b=2)`, not just the first."""
        fields = set(extract_fields_from_q_expression("Q(id__isnull=False, lot_state__neq='X')"))
        self.assertEqual(fields, {"id", "lot_state"})
        nested = set(extract_fields_from_q_expression("Q(contact__company__code='X', state='Y')"))
        self.assertEqual(nested, {"contact", "contact__company", "state"})
        # A comma inside a D() call is not a kwarg — `days` is not a field.
        self.assertEqual(
            set(extract_fields_from_q_expression("Q(due__gte=D('today', days=-30))")), {"due"}
        )


def _values(parsed):
    """Every condition value in a parsed tree (test helper)."""
    if not isinstance(parsed, dict):
        return set()
    if parsed.get("type") == "condition":
        from fullfinity.engine.Q import D

        value = parsed.get("value")
        # A D() rule is a parsed object (its repr spells its own arguments), not text.
        return {"<date rule>" if isinstance(value, D) else str(value)}
    return {v for child in parsed.get("children", []) for v in _values(child)}


class TestOneLookupVocabulary(TestCase):
    """Every reader of a Q expression knows the same lookups, and answers all of them.

    A Q string is read in four places — compiled to SQL, evaluated in memory against a
    record, validated by the reference gate, and evaluated in the browser against a form's
    values. Each kept its own operator list, and they drifted in both directions:

      * the in-memory evaluator's if/else chain ended in `else: return False`, so a lookup
        it had not heard of answered "no record matches" for every record. That had already
        shipped once (`ncontains`/`nicontains` were missing, so a rule using either excluded
        everything), and `iexact`, `niexact`, `nstartswith` and `nendswith` were still
        missing. In a `_controlled_edits` condition that direction fails OPEN — the freeze
        simply never applies, silently.
      * `ne` was answered by the in-memory evaluator and by the client but not by the
        compiler, so the same string worked in a view modifier and raised the moment it had
        to reach the database — while the gate, deriving its vocabulary from the compiler,
        reported it as a broken field reference.

    `_LOOKUP_MAPPINGS` is now the single vocabulary: the gate derives from it, the client's
    is generated from it, and this pins the in-memory evaluator to it.
    """

    async def test_the_in_memory_evaluator_answers_every_compiled_lookup(self):
        self.assertEqual(sorted(set(Q_OPERATORS) - set(_IN_MEMORY_LOOKUPS)), [])

    async def test_it_invents_no_lookup_the_compiler_lacks(self):
        self.assertEqual(sorted(set(_IN_MEMORY_LOOKUPS) - set(Q_OPERATORS)), [])

    async def test_an_unanswerable_lookup_raises_instead_of_saying_no(self):
        # The failure this replaces: `return False` reads as "no record matches", which
        # fails a freeze rule open and an access rule closed, in both cases without a word.
        with self.assertRaises(QParseError):
            evaluate_parsed_q(
                {"type": "condition", "field": "name", "operator": "sounds_like", "value": "x"},
                lambda field: "anything",
            )

    async def test_the_four_lookups_that_used_to_answer_no_for_every_record(self):
        row = {"code": "AB-01", "name": "Widget"}
        get = lambda field: row.get(field)  # noqa: E731
        for expression, expected in (
            ("Q(code__iexact='ab-01')", True),
            ("Q(code__iexact='zz-99')", False),
            ("Q(code__niexact='zz-99')", True),
            ("Q(code__nstartswith='AB')", False),
            ("Q(code__nstartswith='ZZ')", True),
            ("Q(code__nendswith='01')", False),
            ("Q(code__nendswith='99')", True),
        ):
            self.assertEqual(evaluate_parsed_q(parse_q_expression(expression), get), expected, expression)

    async def test_iexact_is_equality_not_a_wildcard_pattern(self):
        # Spelled as a LIKE pattern, `_` in the value would match any character — so
        # "a_b" would also match "axb". The compiler spells it lower(col) = lower($n).
        get_ax = lambda field: "axb"  # noqa: E731
        get_au = lambda field: "A_B"  # noqa: E731
        self.assertFalse(evaluate_parsed_q(parse_q_expression("Q(code__iexact='a_b')"), get_ax))
        self.assertTrue(evaluate_parsed_q(parse_q_expression("Q(code__iexact='a_b')"), get_au))

    async def test_ne_is_an_alias_the_compiler_now_accepts_too(self):
        # It was already answered in memory and in the browser; leaving it out of the
        # compiler's table is what made the same string work in one place and raise in
        # the other.
        self.assertIn("ne", Q_OPERATORS)
        Contact = get_model("Contact")
        self.assertEqual(Contact.parse_lookup("name__ne"), ("name", "!="))

    async def test_negation_no_longer_needs_a_second_parser(self):
        # `~Q(...)` was outside the hand-rolled tokenizer's grammar entirely.
        get = lambda field: "Done"  # noqa: E731
        self.assertFalse(evaluate_parsed_q(parse_q_expression("~Q(state='Done')"), get))
        self.assertTrue(evaluate_parsed_q(parse_q_expression("~Q(state='Draft')"), get))
