# SPDX-License-Identifier: Apache-2.0
"""Cloning follows composition all the way down.

A survey exercises both behaviours in one record:

1. Depth — a survey owns questions, a question owns its answer choices. Cloning used to
   stop after one level, so a duplicated survey came back with questions that had no
   choices: a survey nobody could answer.
2. Sibling remapping — copied records that reference each other must point at the copies,
   not back at the originals.

Unique-scalar handling on clone is covered in the elearning and projects suites, where the
models carrying those constraints live.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestSurveyCloneDepth(TestCase):
    async def _survey_with_choices(self):
        Survey = get_model("Survey")
        Question = get_model("SurveyQuestion")
        Choice = get_model("SurveyChoice")

        survey = await Survey.create(title="Clone Depth Survey")
        q1 = await Question.create(
            survey=survey.id, title="Favourite colour?", question_type="Single Choice"
        )
        q2 = await Question.create(
            survey=survey.id, title="Rate us", question_type="Single Choice"
        )
        for label in ("Red", "Green", "Blue"):
            await Choice.create(question=q1.id, label=label)
        for label in ("Good", "Bad"):
            await Choice.create(question=q2.id, label=label)
        return await Survey.filter(id=survey.id).first()

    async def test_clone_copies_questions_and_their_choices(self):
        """The second level (choices) must come along, not just the first."""
        Survey = get_model("Survey")
        Choice = get_model("SurveyChoice")

        survey = await self._survey_with_choices()
        clone = await survey.clone()

        await clone.fetch_related("questions")
        self.assertEqual(len(clone.questions), 2, "clone lost its questions")

        total_choices = 0
        for question in clone.questions:
            await question.fetch_related("choices")
            self.assertTrue(
                question.choices,
                f"cloned question {question.title!r} came back with no answer choices",
            )
            total_choices += len(question.choices)
        self.assertEqual(total_choices, 5)

        # The copies are new rows, not the originals re-parented.
        original = await Survey.filter(id=survey.id).first()
        await original.fetch_related("questions")
        self.assertEqual(len(original.questions), 2, "cloning mutated the source survey")

        original_choice_ids = set()
        for question in original.questions:
            await question.fetch_related("choices")
            original_choice_ids.update(c.id for c in question.choices)
        clone_choice_ids = set()
        for question in clone.questions:
            await question.fetch_related("choices")
            clone_choice_ids.update(c.id for c in question.choices)
        self.assertFalse(
            original_choice_ids & clone_choice_ids,
            "cloned choices are the SAME rows as the original's",
        )
        self.assertEqual(await Choice.filter(id__in=list(original_choice_ids)).count(), 5)

    async def test_cloned_choices_point_at_cloned_questions(self):
        """Sibling remapping: a copied choice belongs to the copied question."""
        survey = await self._survey_with_choices()
        clone = await survey.clone()

        await clone.fetch_related("questions")
        cloned_question_ids = {q.id for q in clone.questions}
        for question in clone.questions:
            await question.fetch_related("choices")
            for choice in question.choices:
                self.assertIn(
                    choice.question_id,
                    cloned_question_ids,
                    "a cloned choice still points at the ORIGINAL survey's question",
                )
