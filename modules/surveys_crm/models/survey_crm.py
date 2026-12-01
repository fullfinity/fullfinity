# SPDX-License-Identifier: Apache-2.0
"""surveys_crm — turn a completed survey response into a CRM lead.

An additive bridge: it extends the base survey models via ``__inherit__`` and
hooks the base ``Survey._on_response_completed`` seam. Inert unless a survey has
``create_lead`` set and its questions are mapped to lead fields.
"""

from fullfinity.engine.base import *

# Answer → CrmLead field. "Notes" accumulates into the lead's description.
LEAD_FIELD_CHOICES = ["None", "Lead Name", "Contact Name", "Email", "Phone", "Notes"]
_LEAD_FIELD_MAP = {
    "Lead Name": "name",
    "Contact Name": "contact_name",
    "Email": "email_from",
    "Phone": "phone",
    "Notes": "description",
}


class SurveyCrm(Model):
    __inherit__ = "Survey"

    create_lead = Boolean(
        default=False, description="Create CRM Lead",
        hint="Create a CRM lead from each completed response (map questions to lead fields below).",
    )

    async def _on_response_completed(self, response):
        await super()._on_response_completed(response)
        if not self.create_lead:
            return
        await self._create_lead_from_response(response)

    async def _create_lead_from_response(self, response):
        CrmLead = get_model("CrmLead")
        await self.fetch_related("questions")
        await response.fetch_related("answers")
        answers = {a.question_id: a for a in (response.answers or [])}

        vals = {}
        notes = []
        for q in (self.questions or []):
            if q.lead_field == "None":
                continue
            text = await self._answer_text_for_lead(q, answers.get(q.id))
            if not text:
                continue
            field = _LEAD_FIELD_MAP.get(q.lead_field)
            if field == "description":
                notes.append(f"{q.title}: {text}")
            elif field:
                vals[field] = text

        # A completed anonymous response with a captured email still becomes a lead.
        if response.email and "email_from" not in vals:
            vals["email_from"] = response.email
        if notes:
            vals["description"] = "\n".join(notes)
        if not vals.get("name"):
            vals["name"] = vals.get("contact_name") or f"Survey: {self.title}"

        lead = (await CrmLead.create([vals]))[0]
        await response.update(lead=lead.id)
        return lead

    async def _answer_text_for_lead(self, question, answer):
        if answer is None:
            return ""
        if answer.value_text:
            return answer.value_text.strip()
        if answer.value_number is not None and question.question_type in ("Number", "Scale", "NPS"):
            n = answer.value_number
            return str(int(n)) if float(n).is_integer() else str(n)
        await answer.fetch_related("selected_choices")
        if answer.selected_choices:
            return ", ".join(c.label for c in answer.selected_choices)
        return ""


class SurveyQuestionCrm(Model):
    __inherit__ = "SurveyQuestion"

    lead_field = Selection(
        choices=LEAD_FIELD_CHOICES, default="None", description="Maps to CRM Lead",
        hint="Send this answer into the given field of the generated lead.",
    )


class SurveyResponseCrm(Model):
    __inherit__ = "SurveyResponse"

    lead = ManyToOne(
        "CrmLead", related_name="survey_responses", on_delete="SET NULL",
        description="Generated Lead",
    )
