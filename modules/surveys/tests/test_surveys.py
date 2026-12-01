# SPDX-License-Identifier: Apache-2.0
"""Surveys engine tests (headless — no HTTP, no browser).

Covers the load-bearing engine concerns from SURVEYS_SCOPE.md:
- per-type answer normalisation + validation
- server-side conditional branching re-validation (required-ness derived from
  the *actual* answers, hidden-question answers dropped)
- quiz grading: single/multi choice partial credit, weighted per-choice points,
  text/number correctness, pass/fail threshold, idempotency
- anonymity (anonymous surveys store no PII) vs invited (tied to a person)
- one-response-per limits
- invitation token validate/expiry
- branching cycle / forward-reference guards
"""

from datetime import datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.utils import utc_now


class SurveyTestBase(TestCase):
    async def _survey(self, **kw):
        Survey = get_model("Survey")
        defaults = dict(title="Test Survey", access_mode="Anyone with the link", state="Open")
        defaults.update(kw)
        return (await Survey.create([defaults]))[0]

    async def _question(self, survey, qtype, title, **kw):
        SurveyQuestion = get_model("SurveyQuestion")
        vals = dict(survey=survey.id, question_type=qtype, title=title)
        vals.update(kw)
        return (await SurveyQuestion.create([vals]))[0]

    async def _choice(self, question, label, **kw):
        SurveyChoice = get_model("SurveyChoice")
        vals = dict(question=question.id, label=label)
        vals.update(kw)
        return (await SurveyChoice.create([vals]))[0]


class TestBasicResponse(SurveyTestBase):
    async def test_records_a_simple_response(self):
        survey = await self._survey()
        q1 = await self._question(survey, "Short Text", "Your name?")
        q2 = await self._question(survey, "Single Choice", "Pick one", required=True)
        a = await self._choice(q2, "Alpha")
        await self._choice(q2, "Beta")

        response = await survey.record_response({q1.id: "Ada", q2.id: a.id})
        self.assertEqual(response.state, "Completed")
        self.assertIsNotNone(response.completed_at)

        await response.fetch_related("answers")
        self.assertEqual(len(response.answers), 2)
        text_answer = next(x for x in response.answers if x.question_id == q1.id)
        self.assertEqual(text_answer.value_text, "Ada")

    async def test_required_question_blocks_submission(self):
        survey = await self._survey()
        await self._question(survey, "Short Text", "Required field", required=True)
        with self.assertRaises(UserError):
            await survey.record_response({})

    async def test_closed_survey_rejects_response(self):
        survey = await self._survey(state="Closed")
        await self._question(survey, "Short Text", "Q")
        with self.assertRaises(UserError):
            await survey.record_response({})

    async def test_number_validation_bounds(self):
        survey = await self._survey()
        q = await self._question(survey, "Number", "Age", validation_min=0, validation_max=120)
        with self.assertRaises(ValidationError):
            await survey.record_response({q.id: 200})
        r = await survey.record_response({q.id: 42})
        await r.fetch_related("answers")
        self.assertEqual(response_num(r, q.id), 42.0)

    async def test_scale_and_nps_bounds(self):
        survey = await self._survey()
        scale = await self._question(survey, "Scale", "Rate", scale_min=1, scale_max=5)
        nps = await self._question(survey, "NPS", "Recommend?")
        with self.assertRaises(ValidationError):
            await survey.record_response({scale.id: 9})
        with self.assertRaises(ValidationError):
            await survey.record_response({nps.id: 11})
        r = await survey.record_response({scale.id: 4, nps.id: 9})
        self.assertEqual(r.state, "Completed")


class TestQuestionTypes(SurveyTestBase):
    async def test_multiple_choice_stores_all_selected(self):
        survey = await self._survey()
        q = await self._question(survey, "Multiple Choice", "Pick many")
        c1 = await self._choice(q, "One")
        c2 = await self._choice(q, "Two")
        c3 = await self._choice(q, "Three")
        r = await survey.record_response({q.id: [c1.id, c3.id]})
        answer = await first_answer(r, q.id)
        await answer.fetch_related("selected_choices")
        self.assertEqual({c.id for c in answer.selected_choices}, {c1.id, c3.id})

    async def test_single_choice_rejects_multiple(self):
        survey = await self._survey()
        q = await self._question(survey, "Single Choice", "One only")
        c1 = await self._choice(q, "A")
        c2 = await self._choice(q, "B")
        with self.assertRaises(ValidationError):
            await survey.record_response({q.id: [c1.id, c2.id]})

    async def test_foreign_choice_id_is_discarded(self):
        survey = await self._survey()
        q = await self._question(survey, "Single Choice", "Q")
        good = await self._choice(q, "Good")
        other_q = await self._question(survey, "Single Choice", "Other")
        stray = await self._choice(other_q, "Stray")
        # Posting the stray choice id to q must not persist it.
        r = await survey.record_response({q.id: stray.id, other_q.id: stray.id})
        answer = await maybe_first_answer(r, q.id)
        self.assertIsNone(answer)  # q got no valid answer

    async def test_matrix_stores_row_to_columns(self):
        survey = await self._survey()
        SurveyMatrixRow = get_model("SurveyMatrixRow")
        q = await self._question(survey, "Matrix", "Grid")
        col1 = await self._choice(q, "Agree")
        col2 = await self._choice(q, "Disagree")
        row1 = (await SurveyMatrixRow.create([{"question": q.id, "label": "Speed"}]))[0]
        row2 = (await SurveyMatrixRow.create([{"question": q.id, "label": "Price"}]))[0]
        r = await survey.record_response({q.id: {row1.id: col1.id, row2.id: col2.id}})
        answer = await first_answer(r, q.id)
        self.assertEqual(answer.matrix_value, {str(row1.id): [col1.id], str(row2.id): [col2.id]})

    async def test_ranking_preserves_order(self):
        survey = await self._survey()
        q = await self._question(survey, "Ranking", "Order these")
        a = await self._choice(q, "A")
        b = await self._choice(q, "B")
        c = await self._choice(q, "C")
        r = await survey.record_response({q.id: [c.id, a.id, b.id]})
        answer = await first_answer(r, q.id)
        self.assertEqual(answer.ranking_value, [c.id, a.id, b.id])


class TestSections(SurveyTestBase):
    async def _section(self, survey, title, **kw):
        return await self._question(survey, "Single Choice", title, display_type="Section", **kw)

    async def test_section_collects_no_answer(self):
        survey = await self._survey()
        sec = await self._section(survey, "About You", sequence=10)
        q = await self._question(survey, "Short Text", "Name", sequence=20)
        r = await survey.record_response({q.id: "Ada", sec.id: "ignored"})
        await r.fetch_related("answers")
        self.assertEqual(len(r.answers), 1)  # only the real question
        self.assertIsNone(await maybe_first_answer(r, sec.id))

    async def test_hidden_section_hides_its_group(self):
        survey = await self._survey()
        gate = await self._question(survey, "Single Choice", "Proceed?", sequence=10)
        yes = await self._choice(gate, "Yes")
        no = await self._choice(gate, "No")
        await self._section(survey, "Extra details", sequence=20, conditional=True,
                            trigger_question=gate.id, trigger_operator="Is", trigger_value="Yes")
        inner = await self._question(survey, "Short Text", "Detail", sequence=30, required=True)
        # gate=No → the section (and its group) is hidden → inner's required-ness is
        # not enforced, and a stray answer to it is dropped.
        r = await survey.record_response({gate.id: no.id, inner.id: "sneaky"})
        self.assertEqual(r.state, "Completed")
        self.assertIsNone(await maybe_first_answer(r, inner.id))
        # gate=Yes → the section is shown → inner is required.
        with self.assertRaises(UserError):
            await survey.record_response({gate.id: yes.id})

    async def test_config_serializes_sections_and_pagination(self):
        survey = await self._survey(paginate_by_section=True)
        await self._section(survey, "Part One", sequence=10)
        q = await self._question(survey, "Short Text", "Name", sequence=20)
        config = await survey.to_public_config(submit_url="/x")
        self.assertTrue(config["paginate_by_section"])
        kinds = [row["display_type"] for row in config["questions"]]
        self.assertIn("Section", kinds)
        self.assertIn("Question", kinds)


class TestBranching(SurveyTestBase):
    async def _branching_survey(self):
        survey = await self._survey()
        gate = await self._question(survey, "Single Choice", "Own a car?", sequence=10)
        yes = await self._choice(gate, "Yes")
        no = await self._choice(gate, "No")
        follow = await self._question(
            survey, "Short Text", "Which model?", sequence=20, required=True,
            conditional=True, trigger_question=gate.id, trigger_operator="Is", trigger_value="Yes",
        )
        return survey, gate, yes, no, follow

    async def test_hidden_required_question_is_not_enforced(self):
        survey, gate, yes, no, follow = await self._branching_survey()
        # Answer "No" → the follow-up is hidden, so its required-ness must NOT block.
        r = await survey.record_response({gate.id: no.id})
        self.assertEqual(r.state, "Completed")
        self.assertIsNone(await maybe_first_answer(r, follow.id))

    async def test_shown_required_question_is_enforced(self):
        survey, gate, yes, no, follow = await self._branching_survey()
        with self.assertRaises(UserError):
            await survey.record_response({gate.id: yes.id})  # follow-up now required

    async def test_answer_to_hidden_question_is_dropped(self):
        survey, gate, yes, no, follow = await self._branching_survey()
        # Client posts an answer to the follow-up even though the gate says No.
        r = await survey.record_response({gate.id: no.id, follow.id: "Sneaky"})
        self.assertIsNone(await maybe_first_answer(r, follow.id))

    async def test_forward_reference_rejected_on_open(self):
        Survey = get_model("Survey")
        survey = await self._survey(state="Draft")
        first = await self._question(survey, "Single Choice", "First", sequence=10,
                                     conditional=True, trigger_operator="Is", trigger_value="x")
        second = await self._question(survey, "Short Text", "Second", sequence=20)
        # first depends on second (which comes AFTER it) → invalid.
        await first.update(trigger_question=second.id)
        with self.assertRaises(ValidationError):
            await survey.action_open()

    async def test_self_reference_rejected(self):
        survey = await self._survey(state="Draft")
        q = await self._question(survey, "Single Choice", "Self")
        with self.assertRaises(ValidationError):
            await q.update(conditional=True, trigger_question=q.id, trigger_value="x")


class TestGrading(SurveyTestBase):
    async def _quiz(self, **kw):
        defaults = dict(is_quiz=True, scoring_mode="Percentage", passing_score=50.0)
        defaults.update(kw)
        return await self._survey(**defaults)

    async def test_single_choice_scoring(self):
        survey = await self._quiz()
        q = await self._question(survey, "Single Choice", "2+2?", is_scored=True, points=1.0)
        right = await self._choice(q, "4", is_correct=True)
        wrong = await self._choice(q, "5")
        r_ok = await survey.record_response({q.id: right.id})
        self.assertEqual(r_ok.score, 1.0)
        self.assertEqual(r_ok.score_percentage, 100.0)
        self.assertTrue(r_ok.is_passed)
        r_bad = await survey.record_response({q.id: wrong.id})
        self.assertEqual(r_bad.score, 0.0)
        self.assertFalse(r_bad.is_passed)

    async def test_multiple_choice_partial_credit(self):
        survey = await self._quiz(passing_score=1.0)
        q = await self._question(survey, "Multiple Choice", "Pick the primes", is_scored=True, points=3.0)
        two = await self._choice(q, "2", is_correct=True)
        three = await self._choice(q, "3", is_correct=True)
        four = await self._choice(q, "4")
        five = await self._choice(q, "5", is_correct=True)
        # 2 of 3 correct, no wrong → 2/3 * 3 = 2.0
        r = await survey.record_response({q.id: [two.id, three.id]})
        self.assertAlmostEqual(r.score, 2.0, places=3)
        # 3 correct but 1 wrong → (3-1)/3 * 3 = 2.0
        r2 = await survey.record_response({q.id: [two.id, three.id, five.id, four.id]})
        self.assertAlmostEqual(r2.score, 2.0, places=3)

    async def test_weighted_per_choice_points(self):
        survey = await self._quiz(scoring_mode="Total points", passing_score=2.0)
        q = await self._question(survey, "Multiple Choice", "Weighted", is_scored=True, points=5.0)
        a = await self._choice(q, "Big", points=3.0, is_correct=True)
        b = await self._choice(q, "Small", points=1.0, is_correct=True)
        penalty = await self._choice(q, "Trap", points=-2.0)
        r = await survey.record_response({q.id: [a.id, b.id]})
        self.assertAlmostEqual(r.score, 4.0, places=3)
        # Selecting the trap subtracts; floor at 0.
        r2 = await survey.record_response({q.id: [penalty.id]})
        self.assertEqual(r2.score, 0.0)

    async def test_text_and_number_correctness(self):
        survey = await self._quiz(scoring_mode="Total points", passing_score=2.0)
        qt = await self._question(survey, "Short Text", "Capital of France?", is_scored=True,
                                  points=1.0, correct_answer="Paris")
        qn = await self._question(survey, "Number", "7*6?", is_scored=True, points=1.0, correct_answer="42")
        r = await survey.record_response({qt.id: "  paris ", qn.id: 42})  # case/space-insensitive
        self.assertAlmostEqual(r.score, 2.0, places=3)
        self.assertTrue(r.is_passed)

    async def test_grading_is_idempotent(self):
        survey = await self._quiz()
        q = await self._question(survey, "Single Choice", "Q", is_scored=True, points=1.0)
        right = await self._choice(q, "Right", is_correct=True)
        scores = set()
        for _ in range(3):
            r = await survey.record_response({q.id: right.id})
            scores.add(r.score)
        self.assertEqual(scores, {1.0})


class TestAnonymityAndLimits(SurveyTestBase):
    async def test_anonymous_survey_stores_no_pii(self):
        Contact = get_model("Contact")
        contact = (await Contact.create([{"name": "Jo Public"}]))[0]
        survey = await self._survey(access_mode="Anyone with the link")
        await self._question(survey, "Short Text", "Feedback")
        r = await survey.record_response(
            {}, respondent=contact, email="jo@example.com", ip_address="1.2.3.4",
        )
        self.assertIsNone(r.respondent_id)
        self.assertFalse(r.email)       # no PII stored (empty, not the passed-in value)
        self.assertFalse(r.ip_address)

    async def test_invited_survey_ties_response_to_person(self):
        Contact = get_model("Contact")
        SurveyInvite = get_model("SurveyInvite")
        contact = (await Contact.create([{"name": "Named Person"}]))[0]
        survey = await self._survey(access_mode="Invited only")
        await self._question(survey, "Short Text", "Feedback")
        invite = (await SurveyInvite.create([{"survey": survey.id, "contact": contact.id, "email": "n@x.com"}]))[0]
        r = await survey.record_response({}, respondent=contact, invite=invite, email="n@x.com")
        self.assertEqual(r.respondent_id, contact.id)
        self.assertEqual(r.email, "n@x.com")
        await invite.fetch_related("survey")
        invite_after = await SurveyInvite.filter(id=invite.id).first()
        self.assertEqual(invite_after.state, "Completed")

    async def test_one_response_per_email(self):
        survey = await self._survey(access_mode="Invited only", one_response_per="One per email")
        await self._question(survey, "Short Text", "Q")
        await survey.record_response({}, email="dup@example.com")
        with self.assertRaises(UserError):
            await survey.record_response({}, email="dup@example.com")

    async def test_one_response_per_invitation(self):
        SurveyInvite = get_model("SurveyInvite")
        survey = await self._survey(access_mode="Invited only", one_response_per="One per invitation")
        await self._question(survey, "Short Text", "Q")
        invite = (await SurveyInvite.create([{"survey": survey.id, "email": "i@x.com"}]))[0]
        await survey.record_response({}, invite=invite, email="i@x.com")
        with self.assertRaises(UserError):
            await survey.record_response({}, invite=invite, email="i@x.com")


class TestInviteToken(SurveyTestBase):
    async def test_token_generated_and_validates(self):
        SurveyInvite = get_model("SurveyInvite")
        survey = await self._survey()
        invite = (await SurveyInvite.create([{"survey": survey.id, "email": "t@x.com"}]))[0]
        self.assertTrue(invite.token)
        found = await SurveyInvite.validate_token(invite.token)
        self.assertIsNotNone(found)
        self.assertEqual(found.id, invite.id)

    async def test_expired_token_rejected(self):
        SurveyInvite = get_model("SurveyInvite")
        survey = await self._survey()
        invite = (await SurveyInvite.create([{
            "survey": survey.id, "email": "e@x.com",
            "expires_at": utc_now() - timedelta(days=1),
        }]))[0]
        self.assertIsNone(await SurveyInvite.validate_token(invite.token))

    async def test_inactive_token_rejected(self):
        SurveyInvite = get_model("SurveyInvite")
        survey = await self._survey()
        invite = (await SurveyInvite.create([{"survey": survey.id, "email": "x@x.com", "active": False}]))[0]
        self.assertIsNone(await SurveyInvite.validate_token(invite.token))

    async def test_public_token_autogenerated(self):
        survey = await self._survey()
        self.assertTrue(survey.public_token)


class TestResults(SurveyTestBase):
    async def test_per_question_aggregates(self):
        survey = await self._survey()
        multi = await self._question(survey, "Multiple Choice", "Pick tools", sequence=10)
        a = await self._choice(multi, "A")
        b = await self._choice(multi, "B")
        c = await self._choice(multi, "C")
        nps = await self._question(survey, "NPS", "Recommend?", sequence=20)
        comment = await self._question(survey, "Long Text", "Comments", sequence=30)

        await survey.record_response({multi.id: [a.id, b.id], nps.id: 10, comment.id: "Loved it"})
        await survey.record_response({multi.id: [a.id], nps.id: 3, comment.id: "Meh"})
        await survey.record_response({multi.id: [a.id, c.id], nps.id: 9})

        results = await survey.results_data()
        self.assertEqual(results["kpis"]["responses"], 3)
        self.assertEqual(results["kpis"]["completed"], 3)

        by_id = {q["id"]: q for q in results["questions"]}
        # Multiple choice counts each option across responses (A×3, B×1, C×1).
        opts = {o["label"]: o["count"] for o in by_id[multi.id]["data"]["options"]}
        self.assertEqual(opts, {"A": 3, "B": 1, "C": 1})
        # NPS: 2 promoters (9,10), 1 detractor (3) → score = (2-1)/3*100 ≈ 33.
        nps_data = by_id[nps.id]["data"]
        self.assertEqual(nps_data["promoters"], 2)
        self.assertEqual(nps_data["detractors"], 1)
        self.assertEqual(nps_data["score"], 33)
        # Text answers listed for staff.
        self.assertEqual(set(by_id[comment.id]["data"]["answers"]), {"Loved it", "Meh"})
        self.assertEqual(by_id[comment.id]["answered"], 2)

    async def test_shared_redacts_free_text(self):
        survey = await self._survey()
        comment = await self._question(survey, "Long Text", "Feedback")
        await survey.record_response({comment.id: "my email is a@b.com"})
        shared = await survey.results_data(shared=True)
        text = next(q for q in shared["questions"] if q["id"] == comment.id)
        self.assertTrue(text["data"]["redacted"])
        self.assertEqual(text["data"]["answers"], [])
        self.assertEqual(text["data"]["total"], 1)


class TestOverview(SurveyTestBase):
    async def test_analysis_dataset(self):
        survey = await self._survey()
        q = await self._question(survey, "Single Choice", "Channel", sequence=10)
        a = await self._choice(q, "Search")
        b = await self._choice(q, "Friend")
        nps = await self._question(survey, "NPS", "Recommend?", sequence=20)
        await survey.record_response({q.id: a.id, nps.id: 9})
        await survey.record_response({q.id: b.id, nps.id: 3})

        SurveyOverview = get_model("SurveyOverview")
        analysis = await SurveyOverview._analysis(survey)
        kinds = {d["kind"] for d in analysis["dimensions"]}
        self.assertEqual(kinds, {"category", "nps"})
        self.assertEqual(len(analysis["rows"]), 2)  # one row per completed response
        cat_key = next(d["key"] for d in analysis["dimensions"] if d["kind"] == "category")
        self.assertEqual(sorted(r[cat_key] for r in analysis["rows"]), [["Friend"], ["Search"]])

    async def test_compute_kpis(self):
        survey = await self._survey()
        q = await self._question(survey, "Short Text", "Q")
        await survey.record_response({q.id: "hi"})
        SurveyOverview = get_model("SurveyOverview")
        computed = await SurveyOverview._compute(survey)
        self.assertEqual(computed["response_count"], 1)
        self.assertEqual(computed["completed_count"], 1)
        self.assertEqual(computed["title"], survey.title)


class TestStats(SurveyTestBase):
    async def test_completion_stats(self):
        Survey = get_model("Survey")
        survey = await self._survey()
        await self._question(survey, "Short Text", "Q")
        await survey.record_response({})
        await survey.record_response({})
        refreshed = await Survey.filter(id=survey.id).first()
        self.assertEqual(refreshed.response_count, 2)
        self.assertEqual(refreshed.completed_count, 2)
        self.assertEqual(refreshed.completion_rate, 100.0)


# --------------------------------------------------------------------- helpers
async def first_answer(response, question_id):
    await response.fetch_related("answers")
    return next(x for x in response.answers if x.question_id == question_id)


async def maybe_first_answer(response, question_id):
    await response.fetch_related("answers")
    return next((x for x in response.answers if x.question_id == question_id), None)


def response_num(response, question_id):
    return next(x for x in response.answers if x.question_id == question_id).value_number
