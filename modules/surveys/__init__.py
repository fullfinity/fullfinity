# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """Generate demo responses for the seeded surveys so the results analytics
    and certificates look alive on a fresh demo DB. Gated on demo mode and a
    once-guard param (created_date/completed_at can't be set from seed YAML, so
    responses are made here and back-dated across recent weeks)."""
    from datetime import datetime, timedelta
    from fullfinity.engine.context import env_ctx
    from fullfinity.engine.middleware import get_param, set_param

    try:
        if await get_param("demo") != "true":
            return
    except Exception:
        return
    if await get_param("surveys_demo_seeded") == "true":
        return

    # Recording responses (and rendering demo certificates) needs a user in
    # context; the installer runs userless, so adopt an admin for the hook. In a
    # real demo install an admin already exists (create_database → install); if
    # none exists yet (e.g. the test harness installs before creating one), skip
    # the sample responses gracefully — the surveys themselves are still seeded.
    env = env_ctx.get()
    if env is None:
        return
    if env.user is None or not env.user.id:
        User = get_model("User")
        # The System user (id=1) is archived on a fresh DB, so include_archived();
        # mirrors the scheduler's bot-user adoption.
        admin = await User.filter(id=1).include_archived().first()
        if admin is None:
            admin = await User.filter().include_archived().order_by("id ASC").first()
        if admin is None:
            return  # no user to record responses as — leave the seeded surveys empty
        env.user = admin

    Survey = get_model("Survey")
    SurveyChoice = get_model("SurveyChoice")
    SurveyResponse = get_model("SurveyResponse")

    async def choice_id(identifier):
        c = await SurveyChoice.filter(identifier=identifier).first()
        return c.id if c else None

    feedback = await Survey.filter(identifier="demo_survey_feedback").prefetch_related("questions").first()
    quiz = await Survey.filter(identifier="demo_survey_quiz").prefetch_related("questions").first()
    if not feedback or not quiz:
        await set_param("surveys_demo_seeded", "true")
        return

    fq = {q.title: q for q in feedback.questions}
    channel = fq["How did you first hear about us?"]
    satisfaction = fq["How satisfied are you overall?"]
    nps = fq["How likely are you to recommend us to a friend?"]
    comments = fq["Anything else you'd like us to know?"]

    channels = {c: await choice_id(f"demo_sc_channel_{c}") for c in ["search", "social", "friend", "ad"]}
    now = utc_now()

    # A realistic spread of feedback (channel, stars, nps, comment, days_ago).
    feedback_rows = [
        ("search", 5, 10, "Fantastic support, thank you!", 46),
        ("social", 4, 9, "Great product overall.", 41),
        ("friend", 5, 10, "Recommended it to my whole team.", 37),
        ("ad", 3, 6, "Good but the onboarding could be smoother.", 33),
        ("search", 4, 8, "", 28),
        ("friend", 2, 4, "Ran into a few bugs early on.", 24),
        ("social", 5, 9, "Love the new features.", 19),
        ("search", 4, 7, "Solid value for money.", 14),
        ("ad", 1, 2, "Not what I expected.", 9),
        ("friend", 5, 10, "Best in class.", 4),
    ]
    for ch, stars, score, comment, days_ago in feedback_rows:
        payload = {channel.id: channels.get(ch), satisfaction.id: stars, nps.id: score}
        if comment:
            payload[comments.id] = comment
        resp = await feedback.record_response(payload)
        await resp.update(completed_at=now - timedelta(days=days_ago))

    # One respondent answered the first two questions and left — what the page's autosave
    # keeps, so the results show a response still in progress beside the finished ones.
    await feedback.save_partial({channel.id: channels.get("search"), satisfaction.id: 4})

    # Quiz responses — a mix of passes (get a certificate) and a fail.
    ppe_ok = await choice_id("demo_sc_ppe_correct")
    ppe_bad = await choice_id("demo_sc_ppe_wrong1")
    hazards_all = [await choice_id(x) for x in ("demo_sc_hazard_spill", "demo_sc_hazard_wiring", "demo_sc_hazard_blocked")]
    hazards_partial = [await choice_id("demo_sc_hazard_spill")]
    evac_ok = await choice_id("demo_sc_evac_correct")
    evac_bad = await choice_id("demo_sc_evac_wrong1")

    qq = {q.title: q for q in quiz.questions}
    q_ppe = qq["When must personal protective equipment (PPE) be worn?"]
    q_haz = qq["Which of these are common workplace hazards? (select all)"]
    q_evac = qq["What is the first thing you should do when the fire alarm sounds?"]

    # A certification is earned by a person: the quiz is "Logged-in users", so each response
    # is tied to its respondent (an anonymous survey drops respondent and email by design).
    Contact = get_model("Contact")
    quiz_rows = [
        ("demo_person_priya_nair", ppe_ok, hazards_all, evac_ok, 30),          # full marks — pass
        ("demo_person_kenji_mori", ppe_ok, hazards_partial, evac_ok, 22),      # 66.67% — fail
        ("demo_person_sophie_laurent", ppe_bad, hazards_partial, evac_bad, 12),  # low — fail
        ("demo_person_carlos_rivera", ppe_ok, hazards_all, evac_ok, 5),        # full marks — pass
    ]
    for ident, ppe, haz, evac, days_ago in quiz_rows:
        person = await Contact.filter(identifier=ident).first()
        if person is None:
            continue
        payload = {q_ppe.id: ppe, q_haz.id: [h for h in haz if h], q_evac.id: evac}
        resp = await quiz.record_response(payload, respondent=person, email=person.email)
        await resp.update(completed_at=now - timedelta(days=days_ago))

    await set_param("surveys_demo_seeded", "true")
