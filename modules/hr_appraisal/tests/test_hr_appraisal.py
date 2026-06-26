import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError


class AppraisalBase(TestCase):
    async def _skill_with_levels(self):
        ST = get_model("SkillType")
        SL = get_model("SkillLevel")
        st = await ST.create(name=f"Python {uuid.uuid4().hex[:4]}")
        await SL.create(name="Beginner", skill_type=st.id, level_progress=20)
        await SL.create(name="Intermediate", skill_type=st.id, level_progress=50)
        await SL.create(name="Expert", skill_type=st.id, level_progress=90)
        return st

    async def _template(self, skill_type):
        T = get_model("EvaluationTemplate")
        I = get_model("EvaluationTemplateItem")
        t = await T.create(name=f"Review {uuid.uuid4().hex[:4]}")
        await I.create(template=t.id, title="Python", item_type="Competency", skill_type=skill_type.id, sequence=10)
        await I.create(template=t.id, title="Communication", item_type="Rating", sequence=20)
        await I.create(template=t.id, title="Comments", item_type="Text", sequence=30)
        return t

    async def _emp_with_manager(self):
        E = get_model("Employee")
        boss = await E.create(name=f"Boss {uuid.uuid4().hex[:4]}")
        emp = await E.create(name=f"Emp {uuid.uuid4().hex[:4]}", manager=boss.id)
        return emp, boss

    async def _appraisal(self):
        st = await self._skill_with_levels()
        t = await self._template(st)
        emp, boss = await self._emp_with_manager()
        A = get_model("Appraisal")
        appraisal = await A.create(employee=emp.id, template=t.id)
        return appraisal, emp, boss, st


class TestAppraisalFlow(AppraisalBase):
    async def test_start_generates_participants_and_answers(self):
        appraisal, emp, boss, st = await self._appraisal()
        A = get_model("Appraisal")
        await A.action_start([await A.filter(id=appraisal.id).first()])
        fresh = await A.filter(id=appraisal.id).first()
        self.assertEqual(fresh.state, "Self-Assessment")
        await fresh.fetch_related("participants")
        roles = {p.role for p in fresh.participants}
        self.assertEqual(roles, {"Self", "Manager"})
        # Each participant gets one answer per template item (3 items).
        for p in fresh.participants:
            await p.fetch_related("answers")
            self.assertEqual(len(p.answers), 3)

    async def test_done_aggregates_score_and_writes_back_competency(self):
        appraisal, emp, boss, st = await self._appraisal()
        A = get_model("Appraisal")
        Answer = get_model("AppraisalAnswer")
        await A.action_start([await A.filter(id=appraisal.id).first()])
        fresh = await A.filter(id=appraisal.id).first()
        mgr = await fresh._manager_participant()
        answers = await Answer.filter(participant=mgr.id).prefetch_related("item").all()
        for a in answers:
            if a.item.item_type == "Competency":
                await Answer.update([a], rating=4)   # → 80% → Expert
            elif a.item.item_type == "Rating":
                await Answer.update([a], rating=5)
        await A.action_manager_review([await A.filter(id=appraisal.id).first()])
        await A.action_done([await A.filter(id=appraisal.id).first()])
        done = await A.filter(id=appraisal.id).first()
        self.assertEqual(done.state, "Done")
        self.assertEqual(done.overall_score, 4.5)  # avg(4, 5)
        # Competency rating fed back into the skills matrix at the nearest level.
        es = await get_model("EmployeeSkill").filter(employee=emp.id, skill_type=st.id).first()
        self.assertIsNotNone(es)
        await es.fetch_related("skill_level")
        self.assertEqual(es.skill_level.name, "Expert")


class TestAppraisalWizard(AppraisalBase):
    async def test_wizard_default_loads_first_and_persists(self):
        appraisal, emp, boss, st = await self._appraisal()
        A = get_model("Appraisal")
        await A.action_start([await A.filter(id=appraisal.id).first()])
        fresh = await A.filter(id=appraisal.id).first()
        await fresh.fetch_related("participants")
        participant = next(p for p in fresh.participants if p.role == "Self")
        await participant.fetch_related("answers")
        answer_ids = [a.id for a in participant.answers]

        W = get_model("AppraisalWizard")
        defaults = await W()._default_get({"participant_id": participant.id, "answer_ids": answer_ids})
        self.assertEqual(defaults["answer_id"], answer_ids[0])
        self.assertTrue(defaults["is_first"])

        # Persist a rating onto the first answer through the wizard (transient → in-memory).
        w = W()
        w.participant_id = participant.id
        w.answer_ids = answer_ids
        w.answer_id = answer_ids[0]
        w.item_type = "Competency"
        w.rating = 3
        await w._persist_current()
        first = await get_model("AppraisalAnswer").filter(id=answer_ids[0]).first()
        self.assertEqual(first.rating, 3)

        # Marking submitted flips the participant state.
        await w._mark_submitted()
        self.assertEqual((await get_model("AppraisalParticipant").filter(id=participant.id).first()).state, "Submitted")
