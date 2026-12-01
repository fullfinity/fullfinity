# SPDX-License-Identifier: Apache-2.0
"""Transient eLearning overview dashboard — KPIs + an interactive enrollment
cross-filter for the whole app (not one course).

Opened from the Learning root menu. Shapes enrollments into a dimension/row
dataset the reusable ``ChartList`` widget aggregates and cross-filters entirely
client-side (click a course or a state → every chart recomputes), so there is no
server round-trip per click.

Certificates earned are activity, so that figure is for the chosen period and compared with
the period before. The rest is the state of things now — including the completion rate over
every enrollment: a rate over a recent period's enrollments would always read lower than the
period before, whose learners have had longer to finish.
"""

from fullfinity.engine.base import *
from fullfinity.engine.periods import compared


class CourseOverview(Model):
    _verbose_name = "Learning Overview"
    _transient = True
    _compared_figures = ("certified",)

    active_learners = Integer(default=0, store=False, description="Active Learners")
    published_courses = Integer(default=0, store=False, description="Published Courses")
    completion_rate = Float(default=0.0, store=False, description="Completion Rate")
    certified = Integer(default=0, store=False, description="Certified",
                        hint="Enrollments that earned their certificate in the period.")
    expiring_soon = Integer(default=0, store=False, description="Expiring Soon")

    analysis = JSON(store=False, description="Analysis")   # {dimensions, rows}

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        defaults.update(await cls._compute(defaults.get("period") or cls._default_period))
        return defaults

    @Model.ui_effect("period")
    async def on_period_change(self):
        for key, value in (await self._compute(self.period or self._default_period)).items():
            setattr(self, key, value)

    async def _compute(cls, period="Last 30 Days"):
        from datetime import datetime, timedelta

        Course = get_model("Course")
        Enrollment = get_model("Enrollment")

        published = await Course.filter(state="Published").count()
        enrollments = await Enrollment.filter().prefetch_related("course", "student", "partner_org").all()

        total = len(enrollments)
        done = sum(1 for e in enrollments if e.state in ("Completed", "Certified", "Expired"))
        active = len({e.student_id for e in enrollments if e.state in ("Enrolled", "In Progress")})

        async def figures(window):
            earned = Q(certified_on__gte=window.start) & Q(certified_on__lt=window.end)
            return {"certified": await Enrollment.filter(earned).count()}

        soon_cutoff = utc_now() + timedelta(days=30)
        expiring = sum(
            1 for e in enrollments
            if e.state == "Certified" and e.certificate_expires_on and e.certificate_expires_on <= soon_cutoff
        )

        rows = []
        for e in enrollments:
            rows.append({
                "course": e.course.title if e.course else "—",
                "state": e.state,
                "org": (e.partner_org.name if e.partner_org else (e.student.name if e.student else "—")),
            })

        # A category dimension needs its options enumerated for ChartList to draw
        # bars; derive course/org options from the actual data (state is fixed).
        def distinct(key):
            seen = []
            for r in rows:
                if r[key] not in seen:
                    seen.append(r[key])
            return seen

        dimensions = [
            {"key": "course", "title": "Course", "kind": "category", "options": distinct("course")},
            {"key": "state", "title": "Status", "kind": "category",
             "options": ["Enrolled", "In Progress", "Completed", "Certified", "Expired"]},
            {"key": "org", "title": "Organization", "kind": "category", "options": distinct("org")},
        ]

        return {
            "active_learners": active,
            "published_courses": published,
            "completion_rate": (done / total * 100.0) if total else 0.0,
            **await compared(period, figures),
            "expiring_soon": expiring,
            "analysis": {"dimensions": dimensions, "rows": rows},
        }
