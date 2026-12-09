# SPDX-License-Identifier: Apache-2.0
"""Transient analysis workspace for one survey — the interactive admin
counterpart to the read-only public results page.

Opened by the 'Analyze Responses' button (which passes the survey id in the
action context). It shapes completed responses into a dimension/row dataset that
the reusable ``ChartList`` widget aggregates and CROSS-FILTERS entirely
client-side (click an option → every chart recomputes for that segment), so
there is no server round-trip per click.
"""

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ._constants import (
    DISPLAY_TYPE_SECTION, CHOICE_TYPES, USES_CHOICES, NPS, SCALE, NUMBER,
    MATRIX, RANKING, TEXT_TYPES, DATE_TYPES,
)


class SurveyOverview(Model):
    _verbose_name = "Survey Analysis"
    _transient = True

    survey = ManyToOne("Survey", on_delete="CASCADE", store=False, description="Survey")
    title = Char(max_length=255, store=False, description="Title")

    response_count = Integer(default=0, store=False, description="Responses")
    completed_count = Integer(default=0, store=False, description="Completed")
    completion_rate = Float(default=0.0, store=False, description="Completion Rate")
    is_quiz = Boolean(default=False, store=False, description="Quiz")
    avg_score = Float(default=0.0, store=False, description="Average Score")
    pass_rate = Float(default=0.0, store=False, description="Pass Rate")

    analysis = JSON(store=False, description="Analysis")   # {dimensions, rows}
    funnel = JSON(store=False, description="Drop-off")

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        context = context or {}
        survey_id = context.get("survey_id") or context.get("default_survey")
        if not survey_id:
            return defaults
        survey = await get_model("Survey").filter(id=survey_id).first()
        if not survey:
            return defaults
        defaults["survey"] = survey_id
        defaults.update(await cls._compute(survey))
        return defaults

    async def _compute(cls, survey):
        results = await survey.results_data(shared=False)  # tested aggregation for KPIs + funnel
        kpis = results["kpis"]
        return {
            "title": survey.title,
            "response_count": kpis["responses"],
            "completed_count": kpis["completed"],
            "completion_rate": kpis["completion_rate"],
            "is_quiz": kpis["is_quiz"],
            "avg_score": kpis.get("avg_score", 0.0),
            "pass_rate": kpis.get("pass_rate", 0.0),
            "funnel": results["funnel"],
            "analysis": await cls._analysis(survey),
        }

    async def _analysis(cls, survey):
        """A generic {dimensions, rows} dataset for ChartList: one dimension per
        analysable question, one row per completed response."""
        questions, _ = await survey._load_graph()
        real_qs = [q for q in questions if q.display_type != DISPLAY_TYPE_SECTION]

        dimensions = []
        for q in real_qs:
            qt = q.question_type
            if qt in USES_CHOICES and qt != MATRIX:      # choice / dropdown / ranking
                kind, options = "category", [c.label for c in (q.choices or [])]
            elif qt == NPS:
                kind, options = "nps", []
            elif qt == SCALE:
                kind, options = "scale", [str(v) for v in range(q.scale_min, q.scale_max + 1)]
            elif qt == NUMBER:
                kind, options = "number", []
            elif qt in TEXT_TYPES:
                kind, options = "text", []
            elif qt in DATE_TYPES:
                kind, options = "date", []
            else:
                continue  # matrix / file — not part of the interactive cross-filter set
            dimensions.append({"key": f"q{q.id}", "id": q.id, "title": q.title, "kind": kind, "options": options})

        qmap = {q.id: q for q in real_qs}
        SurveyResponse = get_model("SurveyResponse")
        responses = await SurveyResponse.filter(
            survey=survey.id, state="Completed", is_test=False,
        ).prefetch_related("answers", "answers__selected_choices").all()

        rows = []
        for r in responses:
            row = {}
            for a in (r.answers or []):
                q = qmap.get(a.question_id)
                if not q:
                    continue
                qt = q.question_type
                key = f"q{q.id}"
                if qt in CHOICE_TYPES or qt == RANKING:
                    labels = [c.label for c in (a.selected_choices or [])]
                    if labels:
                        row[key] = labels                 # list → multi-select counts each / cross-filters on membership
                elif qt in (NPS, SCALE, NUMBER):
                    if a.value_number is not None:
                        row[key] = a.value_number
                elif qt in DATE_TYPES:
                    if a.value_date:
                        row[key] = a.value_date.date().isoformat()
                elif qt in TEXT_TYPES:
                    if a.value_text:
                        row[key] = a.value_text
            rows.append(row)

        return {"dimensions": dimensions, "rows": rows}

    async def action_open_public_results(self):
        await self.fetch_related("survey")
        token = self.survey.public_token if self.survey else None
        return {"type": "url", "url": f"/survey/results/{token}", "target": "new"}
