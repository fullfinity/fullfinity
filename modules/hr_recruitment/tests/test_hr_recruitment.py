import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError


class RecruitmentBase(TestCase):
    async def _job(self, name="Engineer", **vals):
        return await get_model("JobPosition").create(name=f"{name} {uuid.uuid4().hex[:4]}", **vals)

    async def _applicant(self, name="Candidate", **vals):
        return await get_model("Applicant").create(name=f"{name} {uuid.uuid4().hex[:4]}", **vals)


class TestApplicant(RecruitmentBase):
    async def test_create_assigns_ref_and_default_stage(self):
        app = await self._applicant()
        self.assertTrue(app.applicant_ref.startswith("APP/"), app.applicant_ref)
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
        job = await self._job(interviewers=[["L", interviewer.id]])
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
        await fresh.compute_applicant_count()
        self.assertEqual(fresh.applicant_count, 2)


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
        job = await self._job(interviewers=[["L", iv1.id], ["L", iv2.id]], interview_template=t.id)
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
        job = await self._job(interviewers=[["L", iv.id]], interview_template=t.id)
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
        job = await self._job(interviewers=[["L", iv.id]], interview_template=t.id)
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
