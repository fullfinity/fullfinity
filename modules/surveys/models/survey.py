# SPDX-License-Identifier: Apache-2.0
import random
import re
import secrets
from datetime import date, datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ._constants import (
    ACCESS_MODES, ONE_RESPONSE_MODES, SCORING_MODES, SURVEY_STATES,
    DISPLAY_TYPE_SECTION, CHOICE_TYPES, SINGLE_SELECT_TYPES, MULTI_SELECT_TYPES,
    USES_CHOICES, TEXT_TYPES, NUMBER_TYPES, DATE_TYPES, SCORABLE_TYPES,
    MATRIX, RANKING, NPS, SCALE, NUMBER, FILE_UPLOAD, DATE as DATE_TYPE, DATETIME,
    SITTING_GRACE_SECONDS,
)


def _is_section(row):
    """A structural Section row (heading / page break), not an answerable question."""
    return row.display_type == DISPLAY_TYPE_SECTION


class Survey(Model):
    """A survey / quiz / form: an ordered set of questions collected from many
    respondents, optionally paged, branched, scored and certified.

    The public taking flow (open link, personal invite, or logged-in) funnels
    into a single reusable entry point — ``record_response`` — which re-validates
    every answer server-side (required-ness derived from the *actual* branching,
    never trusting the client), persists the submission, and grades quizzes
    idempotently.
    """

    _verbose_name = "Survey"
    _name_field = "title"
    _collaborate = True
    _track = True
    _order_by = ["created_date DESC"]
    # Nothing locks: Draft/Open/Closed is availability — a closed survey is reopened or reset
    # to Draft, and while it runs its settings (sharing, links, limits) are still adjusted.
    # What a respondent submitted is protected on SurveyResponse, not here.
    _controlled_edits = []

    title = Char(max_length=255, required=True, description="Title")
    description = Text(description="Description")
    intro_text = Text(description="Introduction", hint="Shown before the first question.")
    thank_you_text = Text(description="Thank-You Message", hint="Shown after submission.")

    access_mode = Selection(
        choices=ACCESS_MODES, default=lambda self: self._default_access_mode(), required=True,
        description="Access",
        hint="Who can respond: an open link, only invited people, or logged-in users.",
    )
    one_response_per = Selection(
        choices=ONE_RESPONSE_MODES, default="Unlimited", required=True,
        description="Response Limit",
    )

    is_quiz = Boolean(default=False, description="Is a Quiz", hint="Grade answers and show a score.")
    scoring_mode = Selection(choices=SCORING_MODES, default="No scoring", description="Scoring")
    passing_score = Float(default=0.0, description="Passing Score", hint="Threshold to pass (points, or % in percentage mode).")
    is_certification = Boolean(default=False, description="Certification", hint="Issue a certificate PDF on a pass.")
    certificate_report = ManyToOne(
        "ReportAction", related_name="certification_surveys", on_delete="SET NULL",
        description="Certificate Template",
        default=lambda self: self._default_certificate(),
        # A certificate is rendered against the response that passed — respondent, score
        # and date all come off it. Any other report renders blank here.
        filter="Q(model__model='SurveyResponse')",
    )

    async def _default_access_mode(self):
        # Settings → Surveys → Default Access Mode is what a new survey starts with.
        return await get_model("Configuration").get_config("surveys_default_access_mode") \
            or "Anyone with the link"

    async def _respondent_ip(self, ip_address):
        """The IP to keep on a response: only for an identified respondent, and only when
        Settings → Surveys → Store Respondent IP is on. An open-link survey never keeps one."""
        if not ip_address or self.access_mode == "Anyone with the link":
            return None
        return ip_address if await get_model("Configuration").get_config(
            "surveys_store_respondent_ip") else None

    async def _default_certificate(self):
        # New certification surveys start with a working certificate template (editable per
        # survey). Resolve: the company-wide override (Settings → Surveys) → the certificate
        # template the module ships in templates/, by its stable identifier. Never "first
        # ReportAction" — that would grab an unrelated report.
        ReportAction = get_model("ReportAction")
        company = await get_user_company(self)
        rid = await get_model("Configuration").get_config(
            "surveys_default_certificate", company.id if company else None
        )
        if rid:
            report = await ReportAction.filter(id=rid).first()
            if report:
                return report
        return await ReportAction.filter(identifier="survey_certificate_report").first()

    time_limit = Integer(
        default=0, description="Time Limit (min)",
        hint="0 = no limit. The clock starts when the respondent opens the survey, and answers "
             "saved before it runs out are what is graded.",
    )
    question_count = Integer(
        nullable=True, description="Questions per Response",
        hint="Draw this many questions at random for each respondent. Blank asks every question.",
    )
    randomize_questions = Boolean(default=False, description="Randomize Questions")
    show_progress = Boolean(default=True, description="Show Progress Bar")
    paginate_by_section = Boolean(
        default=False, description="Show each section as its own page",
        hint="Split the survey into pages at every section heading (with Next/Back navigation).",
    )

    state = Selection(choices=SURVEY_STATES, default="Draft", required=True, description="Status")
    public_token = Char(max_length=64, index=True, description="Public Link Token")
    results_shared = Boolean(
        default=False, description="Share Results Publicly",
        hint="Expose an anonymized, read-only results page at a public link.",
    )

    # Created for the author's company; cleared, the survey is SHARED with every company — an
    # exam that belongs to a programme rather than to one entity of the group.
    company = ManyToOne(
        "Company", related_name="surveys", on_delete="CASCADE",
        default=lambda self: get_user_company(self), description="Company",
        hint="Leave blank to run the survey in every company.",
    )

    questions = OneToMany(related_model="SurveyQuestion", related_name="survey", description="Questions", clone=True)
    responses = OneToMany(related_model="SurveyResponse", related_name="survey", description="Responses")
    invites = OneToMany(related_model="SurveyInvite", related_name="survey", description="Invitations")

    # Rolled-up stats (kept stored so List/Kanban/dashboards read them cheaply).
    response_count = Integer(default=0, calculate="_compute_stats", store=True, description="Responses")
    completed_count = Integer(default=0, calculate="_compute_stats", store=True, description="Completed")
    completion_rate = Float(default=0.0, calculate="_compute_stats", store=True, description="Completion Rate")
    average_score = Float(default=0.0, calculate="_compute_stats", store=True, description="Average Score")
    # Daily response counts for the last 14 days (oldest→newest) — a card sparkline.
    # Stored, so it reflects the last recompute (when a response last arrived).
    response_trend = JSON(store=True, calculate="_compute_stats", description="Response Trend")

    # ------------------------------------------------------------------ lifecycle
    async def create(cls, records):
        for record in records:
            if not record.get("public_token"):
                record["public_token"] = secrets.token_urlsafe(24)
        return await super().create(records)

    @Model.calculate("responses", "responses__state", "responses__score_percentage",
                     "responses__is_test")
    async def _compute_stats(self):
        for survey in self:
            responses = [r for r in (survey.responses or []) if not r.is_test]
            completed = [r for r in responses if r.state == "Completed"]
            survey.response_count = len(responses)
            survey.completed_count = len(completed)
            survey.completion_rate = (len(completed) / len(responses) * 100.0) if responses else 0.0
            scored = [r.score_percentage for r in completed if r.score_percentage is not None]
            survey.average_score = (sum(scored) / len(scored)) if scored else 0.0

            # Last 14 days of daily response counts (oldest→newest), for the card sparkline.
            # Each day on the company's calendar: a response's day is the company's date of
            # the instant it was created.
            days = 14
            today = await company_today()
            buckets = [0] * days
            for r in responses:
                created = r.created_date
                d = await company_date(created) if isinstance(created, datetime) else created
                if not d:
                    continue
                delta = (today - d).days
                if 0 <= delta < days:
                    buckets[days - 1 - delta] += 1
            survey.response_trend = buckets

    async def action_open(self):
        """Publish the survey. Validates branching so a live survey can never
        reference a later/own/cyclic answer."""
        for survey in self:
            await survey._assert_valid_branching()
            await survey._assert_valid_draw()
            await survey._assert_gradable()
            vals = {"state": "Open"}
            if not survey.public_token:
                vals["public_token"] = secrets.token_urlsafe(24)
            await survey.update(**vals)

    async def action_close(self):
        for survey in self:
            await survey.update(state="Closed")

    async def action_reset_to_draft(self):
        for survey in self:
            await survey.update(state="Draft")

    async def action_open_public_link(self):
        """Open the public taking page (a live open link, or a preview in Draft)."""
        if not self.public_token:
            await self.update(public_token=secrets.token_urlsafe(24))
        return {"type": "url", "url": f"/survey/s/{self.public_token}", "target": "new"}

    async def action_test_run(self):
        """Take the survey yourself, as a test run: in any state, past its access mode, its
        one-response rule and any module's attempt rules (a course's enrollment and attempt
        limit), and counted nowhere — see `SurveyResponse.is_test`."""
        if not self.public_token:
            await self.update(public_token=secrets.token_urlsafe(24))
        return {"type": "url", "url": f"/survey/test/{self.public_token}", "target": "new"}

    async def discard_finished_test_runs(self, respondent):
        """Delete this person's submitted test runs of this survey, so each new test run starts
        clean and old ones do not pile up. One still in progress is kept: reloading the page
        resumes it, with its clock and its drawn questions."""
        if respondent is None:
            return
        await get_model("SurveyResponse").filter(
            survey=self.id, respondent=respondent.id, is_test=True, state__ne="In Progress",
        ).delete()

    async def action_send_invites(self):
        """Queue an invitation email (with a personal link) for every unsent
        invitation. Reuses the platform's one email queue + per-invite tracking."""
        if self.access_mode != "Invited only":
            raise UserError("Invitations are only used by 'Invited only' surveys.")

        SurveyInvite = get_model("SurveyInvite")
        Message = get_model("Message")
        env = env_ctx.get()
        author = env.user if env else None
        company = await get_user_company(env.user) if (env and env.user) else None
        base_url = await get_base_url()

        invites = await SurveyInvite.filter(
            survey=self.id, active=True, state="Draft",
        ).prefetch_related("contact").all()
        if not invites:
            raise UserError("There are no unsent invitations to send. Add recipients first.")

        # The shipped, translatable template — rendered per invitation in the recipient's
        # language (their contact's, else the sender's). Editable like any email template.
        template = await get_model("EmailTemplate").filter(identifier="survey_invitation_template").first()
        if not template:
            raise UserError(t("The Survey Invitation email template is missing. Update the Surveys app to restore it."))

        sent = 0
        for invite in invites:
            email = invite.email or (invite.contact.email if invite.contact else None)
            if not email:
                continue
            token = invite.tracking_identifier or invite.token
            rendered = await template.render_template(template, "SurveyInvite", invite.id, extra_context={
                "invitee_name": invite.contact.name if invite.contact else "",
                "survey_title": self.title,
                "survey_url": f"{base_url}/survey/{invite.token}",
            })
            await Message.queue_email(
                author=author, contact_emails=[email], subject=rendered["subject"], body=rendered["content"],
                tracking_identifier=token, layout="Branded", company=company,
            )
            await invite.update(state="Sent", sent_at=utc_now(), tracking_identifier=token)
            sent += 1

        return {"type": "notify", "message": t_plural("Queued {count} invitation email.",
                                     "Queued {count} invitation emails.", count=sent)}

    async def action_export_responses_csv(self):
        """Export every completed response as a CSV — one row per response, one
        column per question (plus score/meta). Returns a file_download action."""
        import base64
        import csv
        import io

        await self.fetch_related("questions")
        questions = sorted(
            [q for q in (self.questions or []) if not _is_section(q)],
            key=lambda q: (q.sequence, q.id),
        )
        for q in questions:
            await q.fetch_related("choices", "matrix_rows")
        choice_label = {c.id: c.label for q in questions for c in (q.choices or [])}
        row_label = {r.id: r.label for q in questions for r in (q.matrix_rows or [])}

        SurveyResponse = get_model("SurveyResponse")
        responses = await SurveyResponse.filter(
            survey=self.id, state="Completed", is_test=False,
        ).order_by("completed_at ASC").prefetch_related(
            "answers", "answers__selected_choices", "respondent",
        ).all()

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            ["Response ID", "Respondent", "Email", "Completed", "Score %", "Passed"]
            + [q.title for q in questions]
        )
        for resp in responses:
            answers = {a.question_id: a for a in (resp.answers or [])}
            row = [
                resp.id,
                resp.respondent.name if resp.respondent else "",
                resp.email or "",
                resp.completed_at.isoformat() if resp.completed_at else "",
                resp.score_percentage if self.is_quiz else "",
                ("Yes" if resp.is_passed else "No") if self.is_quiz else "",
            ]
            for q in questions:
                row.append(_answer_to_text(q, answers.get(q.id), choice_label, row_label))
            writer.writerow(row)

        content = output.getvalue()
        output.close()
        return {
            "type": "file_download",
            "filename": f"{self.title or 'survey'} responses.csv",
            "content": base64.b64encode(content.encode("utf-8")).decode("utf-8"),
            "mimetype": "text/csv",
        }

    async def action_view_responses(self):
        return await get_action(
            identifier="survey_responses_action",
            global_filter=f"Q(survey={self.id}) & Q(is_test=False)",
        )

    async def action_view_invites(self):
        return await get_action(
            identifier="survey_invites_action",
            global_filter=f"Q(survey={self.id})",
        )

    async def action_analyze_responses(self):
        """Open the interactive analysis workspace (library charts + click-to-
        cross-filter) for this survey. The read-only public results page lives
        separately behind the 'Share results' toggle."""
        return await get_action(identifier="survey_overview_action", ctx={"survey_id": self.id})

    async def action_open_public_results(self):
        """Open the read-only public results page (also the Share-results link)."""
        if not self.public_token:
            await self.update(public_token=secrets.token_urlsafe(24))
        return {"type": "url", "url": f"/survey/results/{self.public_token}", "target": "new"}

    # -------------------------------------------------------------------- results
    async def results_data(self, shared=False):
        """Aggregate responses into a per-question results payload for the
        SurveyResults page: survey KPIs, a drop-off funnel, and one entry per
        question with a type-appropriate breakdown. When ``shared`` (the public
        link), free-text answers are redacted to a count so no PII leaks."""
        questions, choice_labels = await self._load_graph()
        real_questions = [q for q in questions if not _is_section(q)]

        SurveyResponse = get_model("SurveyResponse")
        responses = await SurveyResponse.filter(survey=self.id, is_test=False).prefetch_related(
            "answers", "answers__selected_choices",
        ).all()
        completed = [r for r in responses if r.state == "Completed"]

        answered_all = {}       # question_id -> answered count across ALL responses (funnel)
        by_question = {}        # question_id -> [answer] over COMPLETED (distributions)
        for r in responses:
            for a in (r.answers or []):
                answered_all[a.question_id] = answered_all.get(a.question_id, 0) + 1
        for r in completed:
            for a in (r.answers or []):
                by_question.setdefault(a.question_id, []).append(a)

        total = len(responses)
        ncompleted = len(completed)
        kpis = {
            "responses": total,
            "completed": ncompleted,
            "completion_rate": round(ncompleted / total * 100, 1) if total else 0.0,
            "is_quiz": self.is_quiz,
        }
        if self.is_quiz:
            scores = [r.score_percentage for r in completed]
            passed = sum(1 for r in completed if r.is_passed)
            kpis["avg_score"] = round(sum(scores) / len(scores), 1) if scores else 0.0
            kpis["pass_rate"] = round(passed / ncompleted * 100, 1) if ncompleted else 0.0

        # Drop-off funnel — answered count per question in order (over ALL responses,
        # so partial/abandoned responses reveal where people stopped).
        funnel = [{"title": q.title, "answered": answered_all.get(q.id, 0)} for q in real_questions]

        out = []
        for q in real_questions:
            answers = by_question.get(q.id, [])
            entry = {
                "id": q.id, "title": q.title, "type": q.question_type,
                "answered": len(answers), "skipped": max(0, ncompleted - len(answers)),
            }
            entry.update(self._question_result(q, answers, shared))
            out.append(entry)

        return {"title": self.title, "kpis": kpis, "funnel": funnel, "questions": out}

    def _question_result(self, q, answers, shared):
        qt = q.question_type
        base = len(answers) or 1
        if qt in CHOICE_TYPES:
            counts = {c.id: 0 for c in (q.choices or [])}
            for a in answers:
                for c in (a.selected_choices or []):
                    if c.id in counts:
                        counts[c.id] += 1  # multi-select counts each option
            options = [{"label": c.label, "count": counts[c.id],
                        "pct": round(counts[c.id] / base * 100, 1)} for c in (q.choices or [])]
            return {"kind": "bar", "data": {"options": options}}
        if qt == NPS:
            dist = [0] * 11
            for a in answers:
                v = a.value_number
                if v is not None and 0 <= int(v) <= 10:
                    dist[int(v)] += 1
            n = sum(dist) or 1
            detractors, passives, promoters = sum(dist[0:7]), sum(dist[7:9]), sum(dist[9:11])
            return {"kind": "nps", "data": {
                "score": round((promoters - detractors) / n * 100),
                "promoters": promoters, "passives": passives, "detractors": detractors,
                "distribution": dist, "total": sum(dist)}}
        if qt == SCALE:
            counts = {}
            vals = []
            for a in answers:
                if a.value_number is not None:
                    iv = int(a.value_number)
                    vals.append(iv)
                    counts[iv] = counts.get(iv, 0) + 1
            distribution = [{"value": v, "count": counts.get(v, 0)}
                            for v in range(q.scale_min, q.scale_max + 1)]
            return {"kind": "scale", "data": {
                "avg": round(sum(vals) / len(vals), 2) if vals else 0,
                "min": q.scale_min, "max": q.scale_max, "style": q.scale_style,
                "distribution": distribution}}
        if qt == NUMBER:
            vals = sorted(a.value_number for a in answers if a.value_number is not None)
            if vals:
                n = len(vals)
                median = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
                data = {"avg": round(sum(vals) / n, 2), "min": vals[0], "max": vals[-1],
                        "median": round(median, 2), "count": n}
            else:
                data = {"avg": 0, "min": 0, "max": 0, "median": 0, "count": 0}
            return {"kind": "stat", "data": data}
        if qt == MATRIX:
            choices = q.choices or []
            rows = []
            for r in (q.matrix_rows or []):
                cells = {c.id: 0 for c in choices}
                for a in answers:
                    sel = (a.matrix_value or {}).get(str(r.id)) or (a.matrix_value or {}).get(r.id) or []
                    if not isinstance(sel, list):
                        sel = [sel]
                    for cid in sel:
                        if cid in cells:
                            cells[cid] += 1
                rows.append({"label": r.label, "cells": [cells[c.id] for c in choices]})
            return {"kind": "matrix", "data": {"columns": [c.label for c in choices], "rows": rows}}
        if qt == RANKING:
            sums = {c.id: 0 for c in (q.choices or [])}
            cnts = {c.id: 0 for c in (q.choices or [])}
            for a in answers:
                order = a.ranking_value or [c.id for c in (a.selected_choices or [])]
                for rank, cid in enumerate(order, 1):
                    if cid in sums:
                        sums[cid] += rank
                        cnts[cid] += 1
            options = [{"label": c.label, "avg_rank": round(sums[c.id] / cnts[c.id], 2) if cnts[c.id] else None}
                       for c in (q.choices or [])]
            options.sort(key=lambda o: (o["avg_rank"] is None, o["avg_rank"] or 0))
            return {"kind": "ranking", "data": {"options": options}}
        if qt in TEXT_TYPES:
            texts = [a.value_text for a in answers if a.value_text]
            if shared:
                # Public page: never leak free text (may contain PII).
                return {"kind": "list", "data": {"answers": [], "total": len(texts), "redacted": True}}
            return {"kind": "list", "data": {"answers": texts[:200], "total": len(texts)}}
        if qt in DATE_TYPES:
            from collections import Counter
            counter = Counter()
            for a in answers:
                if a.value_date:
                    counter[a.value_date.date().isoformat()] += 1
            options = [{"label": d, "count": n} for d, n in sorted(counter.items())]
            return {"kind": "bar", "data": {"options": options}}
        if qt == FILE_UPLOAD:
            return {"kind": "stat", "data": {"count": sum(1 for a in answers if a.file), "label": "files uploaded"}}
        return {"kind": "none", "data": {}}

    # ------------------------------------------------------------- public config
    async def to_public_config(self, submit_url, autosave_url=None, is_open=True,
                               resume_token=None, respondent_name=None, sitting=None):
        """Serialize the survey into a JSON-safe config the SurveyTaker island
        renders and branches on. Rows include Section headings (``display_type``);
        the island groups them into pages when ``paginate_by_section`` is set.
        Question/choice order can be randomised for display; storage never
        depends on order."""
        rows, _ = await self._load_graph()
        if sitting is not None:
            rows = sitting.asked(rows)
            resume_token = sitting.response_token

        out = []
        for q in rows:
            section = _is_section(q)
            choices = list(q.choices or [])
            if q.randomize_choices and not section:
                random.shuffle(choices)
            out.append({
                "id": q.id,
                "display_type": q.display_type,
                "title": q.title,
                "description": q.description or "",
                "hint": q.hint or "",
                "type": q.question_type,
                "required": bool(q.required) and not section,
                "placeholder": q.placeholder or "",
                "scale_min": q.scale_min,
                "scale_max": q.scale_max,
                "scale_style": q.scale_style,
                "scale_labels": q.scale_labels or {},
                "conditional": q.conditional,
                "trigger": ({"question": q.trigger_question_id,
                             "operator": q.trigger_operator,
                             "value": q.trigger_value or ""} if q.conditional and q.trigger_question_id else None),
                "choices": [] if section else [{"id": c.id, "label": c.label} for c in choices],
                "matrix_rows": [] if section else [{"id": r.id, "label": r.label} for r in (q.matrix_rows or [])],
            })

        if self.randomize_questions and not (sitting and sitting.question_ids):
            # A drawn set is already in a random order — the draw's own.
            # Shuffle questions *within* each section group; sections stay put.
            result, buffer = [], []
            for row in out:
                if row["display_type"] == "Section":
                    random.shuffle(buffer)
                    result.extend(buffer)
                    buffer = []
                    result.append(row)
                else:
                    buffer.append(row)
            random.shuffle(buffer)
            result.extend(buffer)
            out = result

        return {
            "id": self.id,
            "title": self.title,
            "description": self.description or "",
            "intro_text": self.intro_text or "",
            "thank_you_text": self.thank_you_text or "Thank you for your response.",
            "show_progress": self.show_progress,
            "is_quiz": self.is_quiz,
            "paginate_by_section": self.paginate_by_section,
            "is_open": is_open,
            "submit_url": submit_url,
            "autosave_url": autosave_url,
            # Where a file answer is posted: beside `submit` under the same link, so it carries
            # that link's access check and is filed against this survey. Derived rather than
            # passed, so every surface embedding the taker (the course player too) gets it.
            "upload_url": (submit_url[: -len("/submit")] + "/upload") if submit_url.endswith("/submit") else None,
            "resume_token": resume_token,
            "seconds_left": sitting.seconds_left() if sitting is not None and sitting.deadline else None,
            "respondent_name": respondent_name or "",
            "questions": out,
        }

    # --------------------------------------------------------------------- sittings
    async def needs_sitting(self):
        """Whether a response must be started on the server before it can be answered.

        A time limit needs a clock the respondent cannot reset, and a per-respondent draw needs
        the drawn questions remembered between the page and the submission — neither can live in
        the browser. Such a survey is answered only through a sitting: a response opened by
        `start_sitting`, which every save and submit must name. Modules that limit attempts
        extend it: an attempt that is only counted when it is submitted is one a respondent can
        start, look at, and abandon for free.
        """
        return bool(self.time_limit) or bool(self.question_count)

    async def start_sitting(self, respondent=None, invite=None, email=None, ip_address=None,
                            test=False):
        """Open (or resume) this respondent's sitting and return its response.

        A respondent with a sitting still running gets it back — reloading the page neither
        restarts the clock nor draws a new set of questions. One whose time ran out has it
        graded first, on what they saved. Raises `UserError` when the survey is closed or a
        module refuses the attempt (see `_sitting_refusal`).

        A `test` sitting is a test run (`SurveyResponse.is_test`): it starts in any state, no
        module is asked whether it may, and none is told it started.
        """
        if self.state != "Open" and not test:
            raise UserError(t("This survey is not currently accepting responses."))
        SurveyResponse = get_model("SurveyResponse")
        identified = test or self.access_mode != "Anyone with the link"
        running = await self.running_sitting(respondent=respondent, invite=invite, test=test)
        if running is not None:
            return running

        refusal = None if test else await self._sitting_refusal(respondent)
        if refusal:
            raise UserError(refusal)

        rows, _ = await self._load_graph()
        pool = [q for q in rows if not _is_section(q)]
        drawn = None
        if self.question_count and self.question_count < len(pool):
            drawn = [q.id for q in random.sample(pool, self.question_count)]
        now = utc_now()
        response = (await SurveyResponse.create([{
            "survey": self.id,
            "respondent": respondent.id if respondent and identified else None,
            "invite": invite.id if invite else None,
            "email": email if identified and not test else None,
            "ip_address": None if test else await self._respondent_ip(ip_address),
            "response_token": secrets.token_urlsafe(24),
            "state": "In Progress",
            "started_at": now,
            "question_ids": drawn,
            "deadline": now + timedelta(minutes=self.time_limit) if self.time_limit else None,
            "is_test": test,
        }]))[0]
        if not test:
            await self._on_sitting_started(response)
        return response

    async def _on_sitting_started(self, response):
        """Called once a new sitting has started (never for one resumed). A base no-op; a module
        that charges for an attempt takes its payment here — at the start, which is what an
        attempt is."""
        return None

    async def running_sitting(self, respondent=None, invite=None, test=False):
        """The respondent's sitting still within its time, or None — grading, on the way, any
        whose time ran out. Never starts one: a page can ask this without spending an attempt.
        A test run and a real attempt are never each other's sitting."""
        SurveyResponse = get_model("SurveyResponse")
        if respondent and (test or self.access_mode != "Anyone with the link"):
            owner = Q(respondent=respondent.id)
        elif invite:
            owner = Q(invite=invite.id)
        else:
            return None
        for running in await SurveyResponse.filter(
            Q(survey=self.id) & Q(state="In Progress") & Q(is_test=test) & owner
        ).order_by("id DESC").all():
            if running.is_past_deadline():
                await self.finish_sitting(running)
                continue
            return running
        return None

    async def _sitting_refusal(self, respondent):
        """Why this respondent may not start a sitting now, or None.

        A base no-op; modules that limit attempts extend it (a course's attempt limit and the
        wait after a failed attempt — see the eLearning bridge). It is asked at the one place a
        sitting starts, so no route can skip it.
        """
        return None

    async def finish_sitting(self, response):
        """Grade a sitting whose time ran out, on the answers saved before it did."""
        return await self.record_response(
            {}, response_token=response.response_token, test=response.is_test)

    async def cron_finish_expired_sittings(cls):
        """Grade the sittings abandoned after their time ran out.

        A respondent who closes the tab never submits, and their attempt must still end — with
        the score their saved answers earn — rather than stay open for ever.
        """
        import logging
        SurveyResponse = get_model("SurveyResponse")
        cutoff = utc_now() - timedelta(seconds=SITTING_GRACE_SECONDS)
        expired = await SurveyResponse.filter(
            Q(state="In Progress") & Q(deadline__lt=cutoff)
        ).prefetch_related("survey").all()
        finished = 0
        for response in expired:
            try:
                async with savepoint():
                    await response.survey.finish_sitting(response)
                    finished += 1
            except FullfinityError:
                logging.getLogger(__name__).exception(
                    "surveys: could not grade the expired sitting %s", response.id)
        return finished

    async def _assert_gradable(self):
        """A graded quiz needs a question that is graded. Only a question marked "Score this
        question" earns points, so a quiz without one scored every respondent 0% — and, at a
        passing score of 0, passed every one of them — without a word."""
        if not self.is_quiz or self.scoring_mode == "No scoring":
            return
        rows, _ = await self._load_graph()
        if not any(q.is_scored and not _is_section(q) for q in rows):
            raise ValidationError(t(
                "This quiz has no scored question. Open a question, go to its Scoring tab and "
                "switch on Score this question."))

    async def _assert_valid_draw(self):
        """A per-respondent draw needs questions that stand on their own: a drawn question
        branching on one that was not drawn would never show, and a section heading has nothing
        under it once its questions are scattered."""
        if not self.question_count:
            return
        rows, _ = await self._load_graph()
        if any(_is_section(q) for q in rows) or any(q.conditional for q in rows):
            raise ValidationError(t(
                "A survey that draws its questions cannot have sections or conditional questions."))
        if self.question_count > len(rows):
            raise ValidationError(t_plural(
                "This survey draws {count} question but has only {available}.",
                "This survey draws {count} questions but has only {available}.",
                count=self.question_count, available=len(rows),
            ))

    # ------------------------------------------------------------- branching graph
    async def _load_graph(self):
        """Return rows (questions + section headings) in display order, each
        answerable question with choices/matrix_rows prefetched, plus a
        {choice_id: label} map for branching comparisons."""
        await self.fetch_related("questions")
        rows = list(self.questions or [])
        for q in rows:
            if not _is_section(q):
                await q.fetch_related("choices", "matrix_rows")
        rows.sort(key=lambda q: (q.sequence, q.id))
        choice_labels = {}
        for q in rows:
            for c in (q.choices or []):
                choice_labels[c.id] = (c.label or "").strip().lower()
        return rows, choice_labels

    async def _assert_valid_branching(self):
        """A trigger must reference an *earlier* row (no forward refs, no
        cycles). Cheap and exact given the display ordering."""
        rows, _ = await self._load_graph()
        position = {q.id: i for i, q in enumerate(rows)}
        for i, q in enumerate(rows):
            if q.conditional and q.trigger_question_id:
                tpos = position.get(q.trigger_question_id)
                if tpos is None:
                    raise ValidationError(t("'{title}' branches on a question that is not in this survey.", title=q.title))
                if tpos >= i:
                    raise ValidationError(
                        t("'{title}' branches on a question that comes after it — a trigger must be answered first.", title=q.title)
                    )

    def _visible_question_ids(self, rows, answers, choice_labels):
        """Given the submitted ``answers`` (normalised), derive which questions
        are actually shown — the authoritative set the server enforces
        required-ness against and the only questions whose answers it keeps.

        A Section groups the questions that follow it: a hidden (conditional)
        section hides its whole group. A question is shown only when both its
        owning section and its own branching rule pass."""
        by_id = {q.id: q for q in rows}
        memo = {}

        def row_visible(rid, stack):
            if rid in memo:
                return memo[rid]
            if rid in stack:  # defensive: a cycle slipped through → hide
                return False
            r = by_id.get(rid)
            if r is None:
                return False
            if not r.conditional or not r.trigger_question_id:
                memo[rid] = True
                return True
            visible = (
                row_visible(r.trigger_question_id, stack | {rid})
                and self._trigger_matches(by_id.get(r.trigger_question_id), answers.get(r.trigger_question_id),
                                          r.trigger_operator, r.trigger_value, choice_labels)
            )
            memo[rid] = visible
            return visible

        visible = set()
        current_section_ok = True
        for r in rows:  # display order
            if _is_section(r):
                current_section_ok = row_visible(r.id, frozenset())
                continue
            if current_section_ok and row_visible(r.id, frozenset()):
                visible.add(r.id)
        return visible

    def _trigger_matches(self, question, answer, operator, value, choice_labels):
        """Does ``answer`` to ``question`` satisfy (operator, value)?"""
        if question is None:
            return False
        target = (value or "").strip().lower()
        comparables = self._answer_comparables(question, answer, choice_labels)
        if operator == "Is Empty":
            return len(comparables) == 0
        if operator == "Is":
            return target in comparables
        if operator == "Is Not":
            return target not in comparables
        if operator == "Contains":
            return any(target in c for c in comparables)
        return False

    def _answer_comparables(self, question, answer, choice_labels):
        """Lowercased comparable string values for a question's answer."""
        if not answer or answer.get("empty"):
            return set()
        qt = question.question_type
        if qt in USES_CHOICES:
            return {choice_labels.get(cid, "") for cid in answer.get("choice_ids", []) if choice_labels.get(cid)}
        if qt in TEXT_TYPES:
            return {(answer.get("text") or "").strip().lower()} - {""}
        if qt in NUMBER_TYPES:
            n = answer.get("number")
            return {_num_str(n)} if n is not None else set()
        if qt in DATE_TYPES:
            d = answer.get("date")
            return {d.isoformat()} if d else set()
        return set()

    # --------------------------------------------------------- answer normalising
    def _normalize_answer(self, question, raw):
        """Coerce a raw posted value into a normalised answer dict, discarding
        anything that doesn't belong to the question (e.g. choice ids from a
        different question). ``empty`` marks a non-answer."""
        qt = question.question_type
        valid_choice_ids = {c.id for c in (question.choices or [])}
        valid_row_ids = {r.id for r in (question.matrix_rows or [])}
        ans = {"text": None, "number": None, "date": None, "choice_ids": [],
               "matrix": {}, "file_id": None, "empty": True}

        if _is_section(question):
            return ans
        if raw is None or raw == "" or raw == [] or raw == {}:
            return ans

        if qt in SINGLE_SELECT_TYPES:
            # Keep every posted id (so a malformed multi-post is *rejected* by
            # validation, not silently truncated to the first).
            ids = [_as_int(x) for x in (raw if isinstance(raw, list) else [raw])]
            ids = [i for i in ids if i in valid_choice_ids]
            ans["choice_ids"] = ids
            ans["empty"] = not ids
        elif qt in MULTI_SELECT_TYPES:
            ids = [_as_int(x) for x in (raw if isinstance(raw, list) else [raw])]
            ids = [i for i in ids if i in valid_choice_ids]
            ans["choice_ids"] = ids
            ans["empty"] = not ids
        elif qt == RANKING:
            ids = [_as_int(x) for x in (raw if isinstance(raw, list) else [raw])]
            ids = [i for i in ids if i in valid_choice_ids]
            ans["choice_ids"] = ids  # order = ranking
            ans["empty"] = not ids
        elif qt == MATRIX:
            matrix = {}
            if isinstance(raw, dict):
                for row_key, col_val in raw.items():
                    rid = _as_int(row_key)
                    if rid not in valid_row_ids:
                        continue
                    cols = [_as_int(x) for x in (col_val if isinstance(col_val, list) else [col_val])]
                    cols = [c for c in cols if c in valid_choice_ids]
                    if cols:
                        matrix[rid] = cols
            ans["matrix"] = matrix
            ans["empty"] = not matrix
        elif qt in TEXT_TYPES:
            text = str(raw).strip()
            ans["text"] = text or None
            ans["empty"] = not text
        elif qt in NUMBER_TYPES:
            n = _as_float(raw)
            ans["number"] = n
            ans["empty"] = n is None
        elif qt in DATE_TYPES:
            d = _as_datetime(raw)
            ans["date"] = d
            ans["empty"] = d is None
        elif qt == FILE_UPLOAD:
            fid = _as_int(raw)
            ans["file_id"] = fid
            ans["empty"] = fid is None
        return ans

    def _validate_answer(self, question, ans):
        """Type/format validation for a *provided* answer (required-ness is
        checked separately against the visible set)."""
        if ans.get("empty"):
            return
        qt = question.question_type
        if qt in SINGLE_SELECT_TYPES and len(ans["choice_ids"]) > 1:
            raise ValidationError(t("'{title}' accepts a single answer.", title=question.title))
        if qt in TEXT_TYPES:
            text = ans["text"] or ""
            if question.validation_min and len(text) < question.validation_min:
                minimum = int(question.validation_min)
                raise ValidationError(t_plural(
                    "'{title}' must be at least {n} character.",
                    "'{title}' must be at least {n} characters.",
                    count=minimum, title=question.title, n=minimum,
                ))
            if question.validation_max and len(text) > question.validation_max:
                maximum = int(question.validation_max)
                raise ValidationError(t_plural(
                    "'{title}' must be at most {n} character.",
                    "'{title}' must be at most {n} characters.",
                    count=maximum, title=question.title, n=maximum,
                ))
            if question.validation_regex and not re.fullmatch(question.validation_regex, text):
                raise ValidationError(t("'{title}' is not in the expected format.", title=question.title))
        if qt == NUMBER:
            # 0 = unset (Float can't represent None in this ORM), so a bound only
            # applies when configured to a non-zero value.
            n = ans["number"]
            if question.validation_min and n < question.validation_min:
                raise ValidationError(t("'{title}' must be at least {n}.", title=question.title, n=question.validation_min))
            if question.validation_max and n > question.validation_max:
                raise ValidationError(t("'{title}' must be at most {n}.", title=question.title, n=question.validation_max))
        if qt == SCALE:
            n = ans["number"]
            if n < question.scale_min or n > question.scale_max:
                raise ValidationError(t("'{title}' must be between {lo} and {hi}.", title=question.title, lo=question.scale_min, hi=question.scale_max))
        if qt == NPS:
            n = ans["number"]
            if n < 0 or n > 10:
                raise ValidationError(t("'{title}' must be between 0 and 10.", title=question.title))

    # ------------------------------------------------------------------ recording
    async def record_response(self, payload, respondent=None, invite=None,
                              email=None, response_token=None, ip_address=None, test=False):
        """The single, authoritative submission entry point (reused by every
        public route and by tests).

        ``payload`` maps ``question_id -> raw value`` (shape depends on the
        question type — see ``_normalize_answer``). Returns the completed
        ``SurveyResponse``. Raises ``UserError``/``ValidationError`` on any
        server-side violation; the client is never trusted for branching.

        A `test` submission is a test run (`SurveyResponse.is_test`): accepted in any state,
        past the one-response rule, graded, and then counted nowhere — no certificate is
        issued and no module's completion hook runs. A test token never resumes a real
        response, nor a real token a test run.
        """
        SurveyResponse = get_model("SurveyResponse")
        SurveyAnswer = get_model("SurveyAnswer")

        questions, choice_labels = await self._load_graph()
        # 0. A timed or drawn survey is answered only through its sitting, and only its own
        #    questions count. Past the deadline, the answers saved before it are what is graded —
        #    whatever arrives now — and nothing is required, because time ran out.
        late = False
        if await self.needs_sitting():
            sitting = await SurveyResponse.filter(
                response_token=response_token, survey=self.id, state="In Progress", is_test=test,
            ).first() if response_token else None
            if sitting is None:
                raise UserError(t("Open this survey from its page to answer it."))
            questions = sitting.asked(questions)
            if sitting.is_past_deadline():
                late = True
                payload = await sitting.saved_payload()
        # A sitting whose time ran out is graded even if the survey closed meanwhile: the
        # attempt happened, and leaving it open would leave it ungraded for ever.
        if self.state == "Closed" and not late and not test:
            raise UserError(t("This survey is closed and no longer accepting responses."))
        payload = {int(k): v for k, v in (payload or {}).items()}

        # 1. Normalise every answer.
        norm = {}
        for q in questions:
            if _is_section(q):
                continue
            norm[q.id] = self._normalize_answer(q, payload.get(q.id))

        # 2. Derive the authoritative visible set from the actual answers.
        visible = self._visible_question_ids(questions, norm, choice_labels)

        # 3. Enforce required-ness on visible questions; validate provided answers.
        for q in questions:
            if _is_section(q) or q.id not in visible:
                continue
            ans = norm[q.id]
            if q.required and ans["empty"] and not late:
                raise UserError(t("'{title}' is required.", title=q.title))
            self._validate_answer(q, ans)
        foreign = await self._foreign_file_answers(questions, norm)
        if foreign:
            raise ValidationError(t(
                "'{title}': the uploaded file could not be found. Please upload it again.",
                title=foreign[0].title,
            ))

        # 4. A resume token resumes only a response still being written. One that names a
        #    submitted response used to reopen it: re-graded (a certification retaken until
        #    it passed, past "One per email"/"One per invitation") and its completion
        #    effects run again.
        if response_token and await SurveyResponse.filter(
            response_token=response_token, survey=self.id, state__ne="In Progress",
        ).exists():
            raise UserError(t("This response has already been submitted."))

        # 5. Enforce the one-response rule (a test run is not a response it counts).
        if not test:
            await self._enforce_response_limit(invite=invite, email=email)

        # 6. Resume an in-progress response by token, or open a new one.
        response = None
        if response_token:
            response = await SurveyResponse.filter(
                response_token=response_token, survey=self.id, state="In Progress", is_test=test,
            ).first()
        if response is None:
            response = (await SurveyResponse.create([self._new_response_vals(
                respondent, invite, email, await self._respondent_ip(ip_address), test)]))[0]
        else:
            # Resuming: drop any prior partial answers and re-persist cleanly.
            await SurveyAnswer.filter(response=response.id).delete()

        # 7. Persist one answer line per visible, answered question.
        answer_records = await self._write_answers(response, questions, norm, allowed=visible)

        # 8. Grade a quiz (idempotent — pure function of the answers).
        completion = {"state": "Completed", "completed_at": utc_now()}
        if self.is_quiz and self.scoring_mode != "No scoring":
            score, percentage, is_passed, per_q = self._grade(questions, norm, visible)
            completion.update({"score": score, "score_percentage": percentage, "is_passed": is_passed})
            for qid, earned in per_q.items():
                rec = answer_records.get(qid)
                if rec is not None:
                    q = next((x for x in questions if x.id == qid), None)
                    await rec.update(points_earned=earned, is_correct=bool(q and earned >= q.points))

        await response.update(**completion)

        # 9. Certification + invite bookkeeping.
        if invite:
            await invite.mark_completed(response)
        if test:
            # Graded, and nothing more: a certificate is a credential and the hooks act on real
            # results (a lead, course progress, an exam credit).
            return response
        if self.is_certification and completion.get("is_passed") and self.certificate_report_id:
            await response.issue_certificate()

        # 9. Extension seam — bridges (e.g. surveys_crm) act on a completed
        # response via __inherit__ without patching this method.
        await self._on_response_completed(response)
        return response

    def _new_response_vals(self, respondent, invite, email, ip_address, test):
        """The values a response opened by a submission or an autosave starts with. A test run
        always names who is testing (to resume it and to clear it away) and keeps nothing
        else about them."""
        identified = self.access_mode != "Anyone with the link"
        return {
            "survey": self.id,
            "respondent": respondent.id if respondent and (identified or test) else None,
            "invite": invite.id if invite else None,
            "email": email if identified and not test else None,
            "ip_address": None if test else ip_address,
            "response_token": secrets.token_urlsafe(24),
            "state": "In Progress",
            "started_at": utc_now(),
            "is_test": test,
        }

    async def _foreign_file_answers(self, questions, norm):
        """The file-upload questions whose answer references an attachment that was NOT
        uploaded for this survey.

        A file answer is an attachment id, and the id comes from the client. Unchecked, any
        respondent could point an answer at any attachment in the database — an invoice, a
        payslip — and have it filed on their response for staff to open. The survey upload
        routes file every upload against its survey (`model="Survey"`, `record=<id>`), so that
        is the test.
        """
        file_ids = {
            q.id: norm[q.id]["file_id"]
            for q in questions
            if not _is_section(q) and q.question_type == FILE_UPLOAD
            and norm.get(q.id) and norm[q.id]["file_id"] is not None
        }
        if not file_ids:
            return []
        owned = await get_model("Attachment").filter(
            id__in=list(set(file_ids.values())), model="Survey", record=self.id,
        ).all()
        owned_ids = {a.id for a in owned}
        return [q for q in questions if q.id in file_ids and file_ids[q.id] not in owned_ids]

    async def _on_response_completed(self, response):
        """Called once a response is completed. A base no-op; bridge modules
        override it via ``__inherit__`` (e.g. surveys_crm creates a CRM lead)."""
        return None

    async def _write_answers(self, response, questions, norm, allowed=None):
        """Persist one SurveyAnswer per answered question (restricted to
        ``allowed`` ids when given). Returns {question_id: answer_record}."""
        SurveyAnswer = get_model("SurveyAnswer")
        records = {}
        for q in questions:
            if _is_section(q):
                continue
            if allowed is not None and q.id not in allowed:
                continue
            ans = norm.get(q.id)
            if not ans or ans["empty"]:
                continue
            vals = {
                "response": response.id,
                "question": q.id,
                "value_text": ans["text"],
                "value_number": ans["number"],
                "value_date": ans["date"],
                "matrix_value": {str(k): v for k, v in ans["matrix"].items()} if ans["matrix"] else None,
                "skipped": False,
            }
            if ans["choice_ids"]:
                vals["selected_choices"] = [["link", cid] for cid in ans["choice_ids"]]
                if q.question_type == RANKING:
                    vals["ranking_value"] = ans["choice_ids"]
            if q.question_type == FILE_UPLOAD and ans["file_id"]:
                vals["file"] = ans["file_id"]  # File field stores an attachment id directly
            rec = await SurveyAnswer.create([vals])
            records[q.id] = rec[0]  # create() returns a RecordList
        return records

    async def save_partial(self, payload, respondent=None, invite=None,
                           email=None, response_token=None, ip_address=None, test=False):
        """Autosave an in-progress response (no required-validation, no grading)
        so a respondent can resume later. Returns the SurveyResponse (its
        ``response_token`` is the resume handle), or None if not open. A `test` save belongs
        to a test run, which is saved in any state."""
        if self.state != "Open" and not test:
            return None
        SurveyResponse = get_model("SurveyResponse")
        SurveyAnswer = get_model("SurveyAnswer")
        questions, _ = await self._load_graph()
        if await self.needs_sitting():
            # Only into the respondent's own running sitting, and never after its time is up —
            # a save that arrives late must not change what is graded.
            sitting = await SurveyResponse.filter(
                response_token=response_token, survey=self.id, state="In Progress", is_test=test,
            ).first() if response_token else None
            if sitting is None or sitting.is_past_deadline():
                return sitting
            questions = sitting.asked(questions)
        payload = {int(k): v for k, v in (payload or {}).items()}
        norm = {q.id: self._normalize_answer(q, payload.get(q.id))
                for q in questions if not _is_section(q)}
        # An autosave is a draft: a file answer that is not this survey's upload is dropped
        # rather than stored (the final submit refuses it outright).
        for q in await self._foreign_file_answers(questions, norm):
            norm[q.id] = self._normalize_answer(q, None)

        # A submitted response is never a draft again: a save naming one changes nothing.
        if response_token and await SurveyResponse.filter(
            response_token=response_token, survey=self.id, state__ne="In Progress",
        ).exists():
            return None

        response = None
        if response_token:
            response = await SurveyResponse.filter(
                response_token=response_token, survey=self.id, state="In Progress", is_test=test,
            ).first()
        if response is None:
            response = (await SurveyResponse.create([self._new_response_vals(
                respondent, invite, email, await self._respondent_ip(ip_address), test)]))[0]
        else:
            await SurveyAnswer.filter(response=response.id).delete()
        await self._write_answers(response, questions, norm, allowed=None)
        if invite:
            await invite.mark_started()
        return response

    async def _enforce_response_limit(self, invite=None, email=None):
        SurveyResponse = get_model("SurveyResponse")
        mode = self.one_response_per
        if mode == "Unlimited":
            return
        if mode == "One per invitation" and invite is not None:
            existing = await SurveyResponse.filter(
                Q(invite=invite.id) & Q(state="Completed") & Q(is_test=False),
                survey=self.id,
            ).first()
            if existing:
                raise UserError(t("This invitation has already been used to respond."))
        if mode == "One per email" and email:
            existing = await SurveyResponse.filter(
                Q(email__iexact=email) & Q(state="Completed") & Q(is_test=False),
                survey=self.id,
            ).first()
            if existing:
                raise UserError(t("A response from this email address has already been recorded."))

    # -------------------------------------------------------------------- grading
    def _grade(self, questions, norm, visible):
        """Pure grading over the in-memory answers. Returns
        ``(score, percentage, is_passed, {question_id: points_earned})``."""
        by_id = {q.id: q for q in questions}
        per_q = {}
        score = 0.0
        total_possible = 0.0
        for qid in visible:
            q = by_id.get(qid)
            if not q or not q.is_scored or q.question_type not in SCORABLE_TYPES:
                continue
            total_possible += q.points
            earned = self._grade_question(q, norm.get(qid) or {})
            per_q[qid] = earned
            score += earned
        percentage = (score / total_possible * 100.0) if total_possible else 0.0
        if self.scoring_mode == "Percentage":
            is_passed = percentage >= self.passing_score
        else:
            is_passed = score >= self.passing_score
        return round(score, 4), round(percentage, 2), is_passed, per_q

    def _grade_question(self, question, ans):
        if ans.get("empty"):
            return 0.0
        qt = question.question_type
        if qt in CHOICE_TYPES:
            selected = set(ans["choice_ids"])
            choices = question.choices or []
            correct_ids = {c.id for c in choices if c.is_correct}
            has_explicit_points = any(c.points for c in choices)
            if has_explicit_points:
                earned = sum(c.points for c in choices if c.id in selected)
                return max(0.0, min(earned, question.points)) if question.points else max(0.0, earned)
            if qt in SINGLE_SELECT_TYPES:
                return question.points if (len(selected) == 1 and selected <= correct_ids) else 0.0
            # Multiple choice partial credit: (right − wrong) / total_right.
            if not correct_ids:
                return 0.0
            frac = (len(selected & correct_ids) - len(selected - correct_ids)) / len(correct_ids)
            return max(0.0, frac) * question.points
        if qt in TEXT_TYPES:
            if question.correct_answer and ans["text"]:
                if ans["text"].strip().lower() == question.correct_answer.strip().lower():
                    return question.points
            return 0.0
        if qt in (NUMBER, SCALE):
            expected = _as_float(question.correct_answer)
            if expected is not None and ans["number"] is not None and ans["number"] == expected:
                return question.points
            return 0.0
        return 0.0


# ----------------------------------------------------------------- csv display
def _answer_to_text(question, answer, choice_label, row_label):
    """Human-readable one-cell rendering of an answer for CSV export."""
    if answer is None:
        return ""
    qt = question.question_type
    if qt in USES_CHOICES and qt != MATRIX:
        ids = (answer.ranking_value if qt == RANKING and answer.ranking_value
               else [c.id for c in (answer.selected_choices or [])])
        return ", ".join(choice_label.get(cid, "") for cid in ids)
    if qt == MATRIX:
        parts = []
        for rid, cols in (answer.matrix_value or {}).items():
            cols = cols if isinstance(cols, list) else [cols]
            labels = ", ".join(choice_label.get(int(c), "") for c in cols)
            parts.append(f"{row_label.get(int(rid), rid)}: {labels}")
        return "; ".join(parts)
    if qt in TEXT_TYPES:
        return answer.value_text or ""
    if qt in NUMBER_TYPES:
        return _num_str(answer.value_number)
    if qt in DATE_TYPES:
        return answer.value_date.isoformat() if answer.value_date else ""
    if qt == FILE_UPLOAD:
        return "file attached" if answer.file else ""
    return answer.value_text or ""


# --------------------------------------------------------------------- coercion
def _as_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _as_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _num_str(n):
    """Comparable string for a number: drop a trailing ``.0`` so "5" matches 5.0."""
    if n is None:
        return ""
    if isinstance(n, float) and n.is_integer():
        return str(int(n))
    return str(n)


def _as_datetime(v):
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    if not v:
        return None
    text = str(v).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.fromisoformat(text + "T00:00:00")
        except ValueError:
            return None
