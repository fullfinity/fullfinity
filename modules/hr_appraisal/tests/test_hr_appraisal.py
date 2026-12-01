# SPDX-License-Identifier: Apache-2.0
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError, UserError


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


class TestAppraisalAnonymity(AppraisalBase):
    async def _submit_peer(self, is_anonymous):
        appraisal, emp, boss, st = await self._appraisal()
        A = get_model("Appraisal")
        appraisal = await A.filter(id=appraisal.id).first()
        peer = await get_model("Employee").create(name=f"Peer {uuid.uuid4().hex[:4]}")
        participant = await appraisal._add_participant(peer, "Peer", is_anonymous=is_anonymous)
        await participant.fetch_related("answers")
        answer_ids = [a.id for a in participant.answers]
        self.assertTrue(answer_ids)
        W = get_model("AppraisalWizard")
        w = W()
        w.participant_id = participant.id
        w.answer_ids = answer_ids
        w.current_index = len(answer_ids) - 1   # jump to the last item and submit
        w.answer_id = answer_ids[-1]
        w.item_type = "Text"
        w.text_answer = "Great teammate"
        await w.action_next()                    # last item → _mark_submitted
        return participant, peer, answer_ids

    async def test_anonymous_respondent_is_severed_on_submit(self):
        """Anonymity is structural: once an anonymous respondent submits, the identity link is
        gone — the answers stay grouped under the participant but trace to no one."""
        participant, peer, answer_ids = await self._submit_peer(is_anonymous=True)
        fresh = await get_model("AppraisalParticipant").filter(id=participant.id).first()
        self.assertEqual(fresh.state, "Submitted")
        self.assertIsNone(fresh.respondent_id)          # severed — nothing to de-anonymize
        await fresh.fetch_related("answers")
        self.assertEqual(len(fresh.answers), len(answer_ids))  # feedback still intact & grouped

    async def test_named_respondent_is_retained_on_submit(self):
        """A named respondent keeps their identity after submitting — only anonymous ones sever."""
        participant, peer, answer_ids = await self._submit_peer(is_anonymous=False)
        fresh = await get_model("AppraisalParticipant").filter(id=participant.id).first()
        self.assertEqual(fresh.state, "Submitted")
        self.assertEqual(fresh.respondent_id, peer.id)  # retained


class AppraisalFollowsEmployeeCompanyTest(TestCase):
    """An appraisal and a goal belong to the employee's company, not the creator's."""

    async def test_appraisal_and_goal_take_the_employees_company(self):
        currency = await get_model("Currency").filter(name="EUR").include_archived().first()
        other = (await get_model("Company").create(name=f"Other Co {uuid.uuid4().hex[:4]}", currency=currency.id))[0]
        employee = (await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", company=other.id))[0]
        template = (await get_model("EvaluationTemplate").create(name=f"Template {uuid.uuid4().hex[:4]}"))[0]
        appraisal = (await get_model("Appraisal").create(employee=employee.id, template=template.id))[0]
        goal = (await get_model("Goal").create(name="Ship it", employee=employee.id))[0]
        for record in (appraisal, goal):
            record = await type(record).filter(id=record.id).first()
            self.assertEqual(record.company_id, other.id)



class TestAppraisalCampaign(AppraisalBase):
    """A campaign's status used to stay Draft forever (nothing moved it) and its template was
    read by nothing — an appraisal raised under the campaign still had to be given one."""

    async def test_campaign_starts_and_closes(self):
        C = get_model("AppraisalCampaign")
        campaign = await C.create(name=f"Cycle {uuid.uuid4().hex[:4]}")
        await campaign.action_start()
        campaign = await C.filter(id=campaign.id).first()
        self.assertEqual(campaign.state, "Running")
        with self.assertRaises(FullfinityError):
            await campaign.action_start()
        await campaign.action_close()
        campaign = await C.filter(id=campaign.id).first()
        self.assertEqual(campaign.state, "Closed")

    async def test_appraisal_takes_the_campaigns_template(self):
        st = await self._skill_with_levels()
        template = await self._template(st)
        other = await self._template(st)
        emp, _boss = await self._emp_with_manager()
        campaign = await get_model("AppraisalCampaign").create(
            name=f"Cycle {uuid.uuid4().hex[:4]}", template=template.id)
        A = get_model("Appraisal")
        appraisal = await A.create(employee=emp.id, campaign=campaign.id)
        self.assertEqual(appraisal.template_id, template.id)
        chosen = await A.create(employee=emp.id, campaign=campaign.id, template=other.id)
        self.assertEqual(chosen.template_id, other.id, "an explicit template stands")


class TestGoalStatusIsReachable(TestCase):
    """A goal has no buttons; its status is changed on the ribbon. When that ribbon was
    read-only nothing could move a goal out of Draft."""

    async def test_goal_form_status_ribbon_is_editable(self):
        import os
        import yaml

        path = os.path.join(os.path.dirname(__file__), "..", "views", "goal_views.yaml")
        views = yaml.safe_load(open(path, encoding="utf-8"))
        form = next(v for v in views if v.get("identifier") == "goal_form_view")
        bar = next(n for n in form["arch"] if n.get("type") == "statusbar" and n.get("name") == "state")
        self.assertTrue((bar.get("properties") or {}).get("editable"))


# --- Freezes (`_controlled_edits`), checked as a real HR Manager: the harness's ambient
# elevate() bypasses the freeze, so a refused edit is only proven refused under a role.
APPRAISAL_ROLE = "hr_manager"


class TestAppraisalControlledEdits(AppraisalBase):
    async def _done(self):
        """An appraisal walked through its whole workflow AS THE ROLE — every transition
        (including Done, which writes the score alongside the status) must pass."""
        appraisal, emp, boss, st = await self._appraisal()
        A = get_model("Appraisal")
        async with self.act_as_role(APPRAISAL_ROLE):
            await A.action_start([await A.filter(id=appraisal.id).first()])
            await A.action_manager_review([await A.filter(id=appraisal.id).first()])
            await A.action_done([await A.filter(id=appraisal.id).first()])
        done = await A.filter(id=appraisal.id).first()
        self.assertEqual(done.state, "Done")
        return done, emp

    async def test_done_appraisal_refuses_edits_and_delete(self):
        done, _emp = await self._done()
        A = get_model("Appraisal")
        async with self.act_as_role(APPRAISAL_ROLE):
            with self.assertRaises(UserError):
                await A.update([done], appraisal_date=date(2030, 1, 1))
            with self.assertRaises(UserError):
                await A.delete([await A.filter(id=done.id).first()])
        self.assertNotEqual((await A.filter(id=done.id).first()).appraisal_date, date(2030, 1, 1))


class TestParticipantControlledEdits(AppraisalBase):
    async def test_submitted_feedback_is_frozen(self):
        appraisal, emp, boss, st = await self._appraisal()
        appraisal = await get_model("Appraisal").filter(id=appraisal.id).first()
        peer = await get_model("Employee").create(name=f"Peer {uuid.uuid4().hex[:4]}")
        participant = await appraisal._add_participant(peer, "Peer", is_anonymous=True)
        await participant.fetch_related("answers")
        answer_ids = [a.id for a in participant.answers]
        P = get_model("AppraisalParticipant")
        W = get_model("AppraisalWizard")
        async with self.act_as_role(APPRAISAL_ROLE):
            # Submitting (status + the anonymous respondent severed in one write) goes through.
            w = W()
            w.participant_id = participant.id
            w.answer_ids = answer_ids
            w.current_index = len(answer_ids) - 1
            w.answer_id = answer_ids[-1]
            w.item_type = "Text"
            w.text_answer = "Solid"
            await w.action_next()
            submitted = await P.filter(id=participant.id).first()
            self.assertEqual(submitted.state, "Submitted")
            self.assertIsNone(submitted.respondent_id)
            # ...but the identity cannot be re-attached afterwards.
            with self.assertRaises(UserError):
                await P.update([submitted], respondent=peer.id)
        self.assertIsNone((await P.filter(id=participant.id).first()).respondent_id)


class TestCampaignControlledEdits(AppraisalBase):
    async def test_closed_campaign_is_frozen(self):
        C = get_model("AppraisalCampaign")
        campaign = await C.create(name=f"Cycle {uuid.uuid4().hex[:4]}")
        async with self.act_as_role(APPRAISAL_ROLE):
            await C.action_start([await C.filter(id=campaign.id).first()])
            await C.action_close([await C.filter(id=campaign.id).first()])
            closed = await C.filter(id=campaign.id).first()
            self.assertEqual(closed.state, "Closed")
            with self.assertRaises(UserError):
                await C.update([closed], name="Renamed")


class TestGoalControlledEdits(AppraisalBase):
    async def test_closed_goal_is_frozen_until_reopened(self):
        emp, _boss = await self._emp_with_manager()
        G = get_model("Goal")
        goal = await G.create(name=f"Goal {uuid.uuid4().hex[:4]}", employee=emp.id, state="Done")
        async with self.act_as_role(APPRAISAL_ROLE):
            with self.assertRaises(UserError):
                await G.update([await G.filter(id=goal.id).first()], progress=50)
            # Reopening on the ribbon is the way back.
            await G.update([await G.filter(id=goal.id).first()], state="In Progress")
            await G.update([await G.filter(id=goal.id).first()], progress=50)
        fresh = await G.filter(id=goal.id).first()
        self.assertEqual((fresh.state, fresh.progress), ("In Progress", 50))


class TestGoalsAddedFromAppraisal(AppraisalBase):
    """A goal added through an appraisal's Goals tab belongs to THAT appraisal.

    `Goal` points at three parents under one collection name — `employee`, `appraisal` and
    `company` are all `related_name="goals"`. The O2M command paths used to pick the child's
    foreign key by that name alone and took the first match, so a goal created from an
    appraisal had the appraisal written into `Goal.employee` (and a linked one raised "The
    Employee you selected no longer exists"). Pins both commands.
    """

    async def test_create_from_appraisal_sets_the_appraisal(self):
        appraisal, emp, _boss, _st = await self._appraisal()
        await appraisal.update(goals=[["create", {"name": "Ship the report", "employee": emp.id}]])
        goal = await get_model("Goal").filter(name="Ship the report").first()
        self.assertEqual(goal.appraisal_id, appraisal.id)
        self.assertEqual(goal.employee_id, emp.id)

    async def test_link_from_appraisal_sets_the_appraisal(self):
        appraisal, emp, _boss, _st = await self._appraisal()
        goal = await get_model("Goal").create(name="Mentor a junior", employee=emp.id)
        await appraisal.update(goals=[["link", [goal.id]]])
        goal = await get_model("Goal").filter(id=goal.id).first()
        self.assertEqual(goal.appraisal_id, appraisal.id)
        self.assertEqual(goal.employee_id, emp.id)
