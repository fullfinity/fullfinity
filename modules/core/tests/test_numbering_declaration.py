# SPDX-License-Identifier: Apache-2.0
"""Guard: a `_numbering` declaration is checked when the model LOADS.

Every value in a numbering spec names something on the model, and a name that resolves to
nothing used to read as a legal answer further down rather than as a mistake. The one that
mattered is `date`: it is read with `getattr(record, spec["date"], None)`, and `None` is a
DECLARED, legal value meaning "this series has no period". So a typo did not raise — it
silently stopped the numbering resetting. Numbers kept issuing, nothing logged, and the
earliest anyone could find out was a year boundary that failed to restart.

That is the failure the required-keys rule already existed to prevent, arriving through the
value instead of through the key. It is checked at composition now, where the spec and the
model's fields are both in hand.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k numbering_declaration
"""

from fullfinity.engine.base import ConfigurationError, UserError, get_model
from fullfinity.engine.models import validate_numbering_declaration
from fullfinity.engine.testing import TestCase

FIELDS = {"number": object(), "date": object(), "company": object(), "journal": object()}
GOOD = {"when": "assign", "sequence": "some_seq", "date": "date"}
CONSTRAINT = [("company", "number")]


def _check(spec, fields=None, unique_together=None):
    validate_numbering_declaration(
        "Doc", {"number": spec}, fields or FIELDS,
        CONSTRAINT if unique_together is None else unique_together,
    )


class TestNumberingDeclaration(TestCase):
    async def test_a_good_declaration_composes(self):
        _check(GOOD)
        _check({**GOOD, "date": None})
        _check({"when": "create", "sequence_path": "journal__numbering_sequence", "date": "date"})

    async def test_a_date_naming_no_field_is_refused(self):
        """The silent one. Left alone this reads as `None` — "the series never resets"."""
        with self.assertRaises(ConfigurationError):
            _check({**GOOD, "date": "dat"})

    async def test_a_column_the_model_does_not_have_is_refused(self):
        with self.assertRaises(ConfigurationError):
            validate_numbering_declaration("Doc", {"ref": GOOD}, FIELDS, CONSTRAINT)

    async def test_a_sequence_path_starting_nowhere_is_refused(self):
        with self.assertRaises(ConfigurationError):
            _check({"when": "assign", "sequence_path": "ledger__numbering_sequence", "date": None})

    async def test_naming_both_or_neither_series_key_is_refused(self):
        """One column, one series — there is no rule for which of two would win."""
        with self.assertRaises(ConfigurationError):
            _check({"when": "assign", "sequence": "a", "sequence_path": "journal__x", "date": None})
        with self.assertRaises(ConfigurationError):
            _check({"when": "assign", "date": None})

    async def test_a_missing_when_is_still_refused(self):
        with self.assertRaises(ConfigurationError):
            _check({"sequence": "some_seq", "date": None})
        with self.assertRaises(ConfigurationError):
            _check({**GOOD, "when": "post"})

    async def test_two_constraints_over_one_numbered_column_are_refused(self):
        """Two boundaries is no boundary: the derivation would take whichever sorts first."""
        with self.assertRaises(ConfigurationError):
            _check(GOOD, unique_together=[("company", "number"), ("journal", "number")])


class TestScopeIsDerivedFromTheConstraint(TestCase):
    """The scope is not declared, so there is nothing to keep in sync — and nothing to get
    wrong in the direction that collides (finer than the constraint).

    Read off ordinary core models: `_numbering_scope` asks a model's unique constraints
    what boundary a column lives in, which is a question any model can answer whether or
    not it is numbered.
    """

    async def test_the_scope_is_the_constraints_other_member(self):
        Translation = get_model("Translation")
        self.assertIn(("language", "key"), Translation._unique_together)
        self.assertEqual(Translation._numbering_scope("key"), ("language",))

    async def test_a_boundary_of_several_columns_carries_all_of_them(self):
        """Nothing about the derivation assumes one scope column, and the declaration it
        replaced could only ever name one."""
        CannedResponse = get_model("CannedResponse")
        self.assertIn(("company", "owner", "shortcut"), CannedResponse._unique_together)
        self.assertEqual(
            CannedResponse._numbering_scope("shortcut"), ("company", "owner")
        )

    async def test_a_column_no_constraint_covers_numbers_once_for_the_install(self):
        Translation = get_model("Translation")
        self.assertEqual(Translation._numbering_scope("value"), ())

    async def test_the_predicate_reads_the_scope_off_the_row_being_numbered(self):
        """What the derivation is FOR: the filter handed to the series."""
        Translation = get_model("Translation")
        self.assertEqual(
            Translation._numbering_scope_filter("key", {"language": 7, "key": "x"}),
            {"language": 7},
        )

    async def test_a_row_missing_its_scope_is_refused_by_name(self):
        """The message names the LABEL of the field to fill in, not the column."""
        Translation = get_model("Translation")
        with self.assertRaises(UserError):
            Translation._numbering_scope_filter("key", {"key": "x"})
