# SPDX-License-Identifier: Apache-2.0
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError, UserError


class RecruitmentBase(TestCase):
    async def _job(self, name="Engineer", **vals):
        return await get_model("JobPosition").create(name=f"{name} {uuid.uuid4().hex[:4]}", **vals)

    async def _applicant(self, name="Candidate", **vals):
        return await get_model("Applicant").create(name=f"{name} {uuid.uuid4().hex[:4]}", **vals)


class TestApplicant(RecruitmentBase):
    async def test_create_assigns_ref_and_default_stage(self):
        app = await self._applicant()
        self.assertTrue(app.applicant_ref.startswith("APP-"), app.applicant_ref)
        await app.fetch_related("stage")
        self.assertEqual(app.stage.name, "New")  # first stage by sequence

    async def test_hire_creates_and_links_employee(self):
        job = await self._job()
        app = await self._applicant(job_position=job.id, email="cand@x.com")
        App = get_model("Applicant")
        await App.action_create_employee([await App.filter(id=app.id).first()])
        fresh = await App.filter(id=app.id).first()
        self.assertIsNotNone(fresh.linked_employee_id)
        await fresh.fetch_related("stage", "linked_employee")
        self.assertTrue(fresh.stage.is_won)  # moved to the Hired stage
        emp = fresh.linked_employee
        self.assertEqual(emp.name, fresh.name)
        self.assertEqual(emp.work_email, "cand@x.com")
        self.assertEqual(emp.job_position_id, job.id)

    async def test_hire_twice_blocked(self):
        app = await self._applicant()
        App = get_model("Applicant")
        await App.action_create_employee([await App.filter(id=app.id).first()])
        with self.assertRaises(FullfinityError):
            await App.action_create_employee([await App.filter(id=app.id).first()])

    async def test_schedule_interview_creates_meeting_with_panel(self):
        Contact = get_model("Contact")
        Employee = get_model("Employee")
        contact = await Contact.create(name="Interviewer", email="iv@x.com", entity_type="Person")
        interviewer = await Employee.create(name="IV", work_contact=contact.id)
        job = await self._job(interviewers=[["link", interviewer.id]])
        app = await self._applicant(job_position=job.id)
        App = get_model("Applicant")
        await App.action_schedule_interview([await App.filter(id=app.id).first()])
        meeting = await get_model("Meeting").filter(name=f"Interview: {app.name}").first()
        self.assertIsNotNone(meeting)
        await meeting.fetch_related("attendees")
        self.assertIn(contact.id, {c.id for c in (meeting.attendees or [])})


class TestJobPosition(RecruitmentBase):
    async def test_applicant_count(self):
        job = await self._job()
        await self._applicant(job_position=job.id)
        await self._applicant(job_position=job.id)
        fresh = await get_model("JobPosition").filter(id=job.id).first()
        # `applicant_count` is an `aggregate=Count("applicants")` — reading it runs the
        # grouped query; there is no compute method to call.
        self.assertEqual(fresh.applicant_count, 2)


    async def test_the_recruiter_follows_the_position(self):
        """The subscription is declared on this module's `__inherit__` fragment, because
        `recruiter` is this module's field.

        It used to sit on the base `hr` model, which named a field only this add-on
        contributes: installing `hr` without recruitment failed outright ("segment
        'recruiter' is not a relational field on JobPosition"), taking down every module
        that depends on hr. Nothing covered the subscription itself, so moving it needs
        this — otherwise the fix could quietly land as a deletion.
        """
        Employee = get_model("Employee")
        contact = await get_model("Contact").create(name=f"Rec {uuid.uuid4().hex[:4]}")
        recruiter = await Employee.create(name="Recruiter", work_contact=contact.id)

        job = await self._job(recruiter=recruiter.id)
        fresh = await get_model("JobPosition").filter(id=job.id).first()
        await fresh.fetch_related("followers")

        self.assertIn(
            contact.id,
            [follower.id for follower in (fresh.followers or [])],
            "the recruiter was not auto-subscribed, so the follow path is no longer wired",
        )


class TestInterviewScorecards(RecruitmentBase):
    async def _template(self):
        T = get_model("EvaluationTemplate")
        I = get_model("EvaluationTemplateItem")
        st = await get_model("SkillType").create(name=f"Skill {uuid.uuid4().hex[:4]}")
        t = await T.create(name=f"Scorecard {uuid.uuid4().hex[:4]}")
        await I.create(template=t.id, title="Technical", item_type="Competency", skill_type=st.id, sequence=10)
        await I.create(template=t.id, title="Culture", item_type="Rating", sequence=20)
        await I.create(template=t.id, title="Notes", item_type="Text", sequence=30)
        return t

    async def test_request_creates_a_scorecard_per_interviewer(self):
        E = get_model("Employee")
        iv1 = await E.create(name="IV1")
        iv2 = await E.create(name="IV2")
        t = await self._template()
        job = await self._job(interviewers=[["link", iv1.id], ["link", iv2.id]], interview_template=t.id)
        app = await self._applicant(job_position=job.id)
        App = get_model("Applicant")
        await App.action_request_scorecards([await App.filter(id=app.id).first()])
        Scorecard = get_model("InterviewScorecard")
        cards = await Scorecard.filter(applicant=app.id).all()
        self.assertEqual(len(cards), 2)
        for c in cards:
            await c.fetch_related("answers")
            self.assertEqual(len(c.answers), 3)
        # Idempotent — requesting again doesn't duplicate.
        await App.action_request_scorecards([await App.filter(id=app.id).first()])
        self.assertEqual(await Scorecard.filter(applicant=app.id).count(), 2)

    async def test_submit_aggregates_and_feeds_applicant_avg(self):
        E = get_model("Employee")
        iv = await E.create(name="IV")
        t = await self._template()
        job = await self._job(interviewers=[["link", iv.id]], interview_template=t.id)
        app = await self._applicant(job_position=job.id)
        App = get_model("Applicant")
        await App.action_request_scorecards([await App.filter(id=app.id).first()])
        Scorecard = get_model("InterviewScorecard")
        Answer = get_model("InterviewScorecardAnswer")
        card = await Scorecard.filter(applicant=app.id).first()
        answers = await Answer.filter(scorecard=card.id).prefetch_related("item").all()
        for a in answers:
            if a.item.item_type == "Competency":
                await Answer.update([a], rating=4)
            elif a.item.item_type == "Rating":
                await Answer.update([a], rating=2)
        await Scorecard._submit(await Scorecard.filter(id=card.id).first())
        fresh = await Scorecard.filter(id=card.id).first()
        self.assertEqual(fresh.state, "Submitted")
        self.assertEqual(fresh.overall_score, 3.0)  # avg(4, 2); Text ignored
        # Applicant average reflects the submitted scorecard.
        fresh_app = await App.filter(id=app.id).first()
        await fresh_app.compute_avg_score()
        self.assertEqual(fresh_app.avg_score, 3.0)

    async def test_wizard_persists_and_finalizes(self):
        E = get_model("Employee")
        iv = await E.create(name="IV")
        t = await self._template()
        job = await self._job(interviewers=[["link", iv.id]], interview_template=t.id)
        app = await self._applicant(job_position=job.id)
        App = get_model("Applicant")
        await App.action_request_scorecards([await App.filter(id=app.id).first()])
        Scorecard = get_model("InterviewScorecard")
        card = await Scorecard.filter(applicant=app.id).first()
        await card.fetch_related("answers")
        answer_ids = [a.id for a in card.answers]

        W = get_model("InterviewScorecardWizard")
        w = W()
        w.scorecard_id = card.id
        w.answer_ids = answer_ids
        w.answer_id = answer_ids[0]
        w.item_type = "Competency"
        w.rating = 5
        await w._persist_current()
        self.assertEqual((await get_model("InterviewScorecardAnswer").filter(id=answer_ids[0]).first()).rating, 5)
        await w._finalize()
        self.assertEqual((await Scorecard.filter(id=card.id).first()).state, "Submitted")


class TestActionsOpenWhatTheyMade(RecruitmentBase):
    """Schedule Interview and Hire used to create a record and return nothing — a click with
    no visible effect. Each now opens what it made."""

    async def test_schedule_interview_opens_the_meeting(self):
        app = await self._applicant(email="iv@cand.example", phone="+1 555 0100")
        App = get_model("Applicant")
        result = await App.action_schedule_interview([await App.filter(id=app.id).first()])
        meeting = await get_model("Meeting").filter(id=result["record_id"]).first()
        self.assertIsNotNone(meeting)
        self.assertEqual(meeting.name, f"Interview: {app.name}")
        self.assertIn("iv@cand.example", meeting.description)

    async def test_hire_opens_the_employee_in_the_positions_department(self):
        dept = await get_model("Department").create(name=f"Dept {uuid.uuid4().hex[:4]}")
        job = await self._job(department=dept.id)
        app = await self._applicant(job_position=job.id)
        App = get_model("Applicant")
        result = await App.action_create_employee([await App.filter(id=app.id).first()])
        emp = await get_model("Employee").filter(id=result["record_id"]).first()
        self.assertEqual(emp.name, app.name)
        self.assertEqual(emp.department_id, dept.id)


class TestScorecardControlledEdits(RecruitmentBase):
    """A submitted scorecard is frozen (`_controlled_edits`). Checked as the interviewer
    themselves — a real hr_user, since the harness's ambient elevate() bypasses the freeze —
    so submitting through the wizard is shown to go through and a later edit to be refused."""

    async def test_interviewer_submits_then_scorecard_is_frozen(self):
        interviewer_user = await self.role_user("hr_user")
        iv = await get_model("Employee").create(name="IV", user=interviewer_user.id)
        t = await TestInterviewScorecards._template(self)
        job = await self._job(interviewers=[["link", iv.id]], interview_template=t.id)
        app = await self._applicant(job_position=job.id)
        App = get_model("Applicant")
        await App.action_request_scorecards([await App.filter(id=app.id).first()])
        Scorecard = get_model("InterviewScorecard")
        card = await Scorecard.filter(applicant=app.id).first()
        await card.fetch_related("answers")
        answer_ids = [a.id for a in card.answers]
        W = get_model("InterviewScorecardWizard")
        async with self.act_as_role("hr_user"):
            w = W()
            w.scorecard_id = card.id
            w.answer_ids = answer_ids
            w.current_index = len(answer_ids) - 1
            w.answer_id = answer_ids[-1]
            w.item_type = "Text"
            w.text_answer = "Strong candidate"
            await w.action_next()
            submitted = await Scorecard.filter(id=card.id).first()
            self.assertEqual(submitted.state, "Submitted")
            with self.assertRaises(UserError):
                await Scorecard.update([submitted], overall_score=5.0)
        async with self.act_as_role("hr_manager"):
            with self.assertRaises(UserError):
                await Scorecard.delete([await Scorecard.filter(id=card.id).first()])
