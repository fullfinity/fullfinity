# SPDX-License-Identifier: Apache-2.0
"""Regression: kwarg text lookups (`field__endswith` / `startswith` / `contains` / `iexact`)
must generate the RIGHT wildcards, not always `%value%`.

`QuerySet.build_query` used to wrap every LIKE/ILIKE value as `%value%`, so a kwarg
`field__endswith="l10n_gb"` silently behaved like `contains` and matched `l10n_gb_payroll`
and `l10n_gb_reports` too. With `.first()` (no ORDER BY) that picked the wrong module — which
is how installing an app under a UK company auto-installed the entire payroll suite. The Q-object
path (Q.py) was always correct; this locks the kwarg path to match it.

It also locks the other half of "the right pattern": the VALUE must be escaped, so `%` and `_`
inside it are ordinary characters rather than wildcards — on a direct column AND across a
relation. The negated-relation path (`NOT EXISTS`) built its pattern separately and skipped that,
so `categories__name__nicontains` disagreed with `name__nicontains` on the same data.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate
from fullfinity.engine.Q import Q


class LookupWildcardTest(TestCase):
    async def _names(self, qs):
        rows = await qs.with_fields("name").all()
        return sorted(r.name for r in rows)

    async def test_kwarg_text_lookups_use_correct_wildcards(self):
        with elevate():
            Contact = get_model("Contact")
            # Distinctive shared prefix so contains/startswith/endswith diverge clearly.
            base = await Contact.create(name="zqk_l10n_gb", is_customer=True)
            payroll = await Contact.create(name="zqk_l10n_gb_payroll", is_customer=True)
            reports = await Contact.create(name="zqk_l10n_gb_reports", is_customer=True)

            def only(names):
                return sorted(n for n in names if n.startswith("zqk_"))

            # endswith: exact suffix — ONLY the base, not the two longer siblings.
            got = only(await self._names(Contact.filter(name__endswith="l10n_gb")))
            assert got == ["zqk_l10n_gb"], f"endswith over-matched: {got}"

            # startswith: prefix — all three share the zqk_l10n_gb prefix.
            got = only(await self._names(Contact.filter(name__startswith="zqk_l10n_gb")))
            assert got == ["zqk_l10n_gb", "zqk_l10n_gb_payroll", "zqk_l10n_gb_reports"], f"startswith wrong: {got}"

            # contains: substring — only the one containing 'gb_pay'.
            got = only(await self._names(Contact.filter(name__contains="gb_pay")))
            assert got == ["zqk_l10n_gb_payroll"], f"contains wrong: {got}"

            # iexact: case-insensitive EXACT — no wildcards, so the base only (not siblings).
            got = only(await self._names(Contact.filter(name__iexact="ZQK_L10N_GB")))
            assert got == ["zqk_l10n_gb"], f"iexact over-matched (behaved like contains): {got}"

            # .first() on an endswith must be deterministic-correct, not a longer sibling.
            first = await Contact.filter(name__endswith="l10n_gb").order_by("name ASC").first()
            assert first.name == "zqk_l10n_gb", f"first() picked wrong row: {first.name}"

    async def test_like_metacharacters_in_the_value_match_literally(self):
        """`%` and `_` are wildcards to Postgres; in a VALUE they are ordinary characters."""
        with elevate():
            Contact = get_model("Contact")
            await Contact.create(name="zqm_a_b", is_customer=True)
            await Contact.create(name="zqm_axb", is_customer=True)
            await Contact.create(name="zqm_50%_off", is_customer=True)
            await Contact.create(name="zqm_50pcXoff", is_customer=True)

            def only(names):
                return sorted(n for n in names if n.startswith("zqm_"))

            # `_` must not stand in for the `x`.
            got = only(await self._names(Contact.filter(name__iexact="ZQM_A_B")))
            assert got == ["zqm_a_b"], f"`_` acted as a wildcard: {got}"

            # `%` must not stand in for `pcX`.
            got = only(await self._names(Contact.filter(name__contains="50%_off")))
            assert got == ["zqm_50%_off"], f"`%` acted as a wildcard: {got}"

    async def test_negated_lookups_across_a_relation_escape_the_value(self):
        """The NOT EXISTS branch must escape exactly like a lookup on a direct column.

        A negated text lookup that crosses a ManyToMany/OneToMany compiles to
        `NOT EXISTS (… leaf LIKE $1)` on a path of its own, which used to skip escaping — so
        `categories__name__nicontains` read `_` and `%` in the value as wildcards while the same
        lookup on `name` matched them literally. That over-matches INSIDE a NOT EXISTS, which
        means rows are wrongly EXCLUDED: a silently short answer, never an error.
        """
        with elevate():
            Contact = get_model("Contact")
            Category = get_model("ContactCategory")

            literal = await Category.create(name="zqr_a_b")   # contains a literal underscore
            wildcard = await Category.create(name="zqr_axb")  # what `_` would wrongly also match

            # The keeper's category matches only if `_` is treated as a wildcard.
            await Contact.create(
                name="zqr_keeper", is_customer=True, categories=[["link", [wildcard[0].id]]]
            )
            await Contact.create(
                name="zqr_excluded", is_customer=True, categories=[["link", [literal[0].id]]]
            )

            def only(names):
                return sorted(n for n in names if n.startswith("zqr_"))

            # "has no category containing the literal 'a_b'" — the zqr_axb contact QUALIFIES.
            # Unescaped, `a_b` matched `axb` too and the keeper was wrongly filtered out.
            got = only(await self._names(Contact.filter(Q(categories__name__nicontains="a_b"))))
            assert got == ["zqr_keeper"], f"`_` acted as a wildcard inside NOT EXISTS: {got}"

            # And the direct-column form of the same lookup must agree with it.
            got = only(await self._names(Category.filter(Q(name__nicontains="a_b"))))
            assert got == ["zqr_axb"], f"relation and column paths disagree: {got}"

    async def test_iexact_is_equality_on_every_path(self):
        """`iexact` compiles to `lower(col) = lower($n)`, so it is exact by construction.

        It used to be spelled with ILIKE, which made its value a pattern that behaved exactly
        only because `%` and `_` were escaped at each site that built one. The assertions below
        are the same on both spellings — what they pin is that all three compilers agree, since
        the escaping they replaced was the thing that kept drifting between them.
        """
        with elevate():
            Contact = get_model("Contact")
            Category = get_model("ContactCategory")

            await Contact.create(name="zqe_a_b", is_customer=True)
            await Contact.create(name="zqe_axb", is_customer=True)
            await Contact.create(name="zqe_100%", is_customer=True)
            await Contact.create(name="zqe_100pc", is_customer=True)

            def only(names, prefix="zqe_"):
                return sorted(n for n in names if n.startswith(prefix))

            # Q-object path.
            got = only(await self._names(Contact.filter(Q(name__iexact="ZQE_A_B"))))
            assert got == ["zqe_a_b"], f"Q path: {got}"

            # Kwarg path — a separate compiler that must agree with it.
            got = only(await self._names(Contact.filter(name__iexact="ZQE_A_B")))
            assert got == ["zqe_a_b"], f"kwarg path: {got}"

            # `%` is a character, not "anything".
            got = only(await self._names(Contact.filter(name__iexact="ZQE_100%")))
            assert got == ["zqe_100%"], f"`%` matched as a wildcard: {got}"

            # Case folding still works — that is the whole point of the `i`.
            got = only(await self._names(Contact.filter(name__iexact="zqe_A_B")))
            assert got == ["zqe_a_b"], f"iexact stopped being case-insensitive: {got}"

            # niexact excludes only the exact match, and `_` excludes nothing extra.
            got = only(await self._names(Contact.filter(Q(name__niexact="ZQE_A_B"))))
            assert got == ["zqe_100%", "zqe_100pc", "zqe_axb"], f"niexact: {got}"

            # niexact ACROSS a relation: the engine expresses it as a correlated NOT EXISTS,
            # which flips the operator to its positive form — the polarity must not flip twice.
            literal = await Category.create(name="zqn_a_b")
            other = await Category.create(name="zqn_axb")
            await Contact.create(
                name="zqn_has_literal", is_customer=True, categories=[["link", [literal[0].id]]]
            )
            await Contact.create(
                name="zqn_has_other", is_customer=True, categories=[["link", [other[0].id]]]
            )

            got = only(
                await self._names(Contact.filter(Q(categories__name__niexact="ZQN_A_B"))), "zqn_"
            )
            assert got == ["zqn_has_other"], f"niexact across a relation inverted: {got}"
