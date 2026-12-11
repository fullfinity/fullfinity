# SPDX-License-Identifier: Apache-2.0
"""Live chat — a website visitor conversation backed by a HelpdeskTicket.

Covers: session start (ticket + visitor contact + Chat channel), visitor/agent messages,
the visitor transcript view (is_agent flags, oldest-first), and the hard rule that an
internal Note never appears in the visitor transcript.
"""

import uuid
from datetime import datetime, timedelta, timezone

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class LiveChatBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        Team = get_model("HelpdeskTeam")
        cls.team = await Team.filter(name="Support").first()
        if not cls.team:
            cls.team = (await Team.create(name="Support"))[0]

    async def _widget(self):
        return (await get_model("LiveChatChannel").create(
            name=f"Widget-{uuid.uuid4().hex[:6]}", team=self.team
        ))[0]

    async def _agent(self):
        contact = (await get_model("Contact").create(name="Agent Smith", email=f"a-{uuid.uuid4().hex[:6]}@x.com"))[0]
        user = (await get_model("User").create(name="Agent Smith", email=contact.email, contact=contact))[0]
        return user


class TestWidgetConfig(LiveChatBase):
    async def test_embed_code_carries_channel_and_db(self):
        # The widget's fetches are cookieless, so the embed snippet must carry the channel
        # AND the tenant DB (data-db) or cross-origin requests can't resolve a database.
        widget = await self._widget()
        code = widget.embed_code
        self.assertIn("/livechat/widget.js", code)
        self.assertIn(f'data-channel="{widget.id}"', code)
        self.assertIn("data-db=", code)

    async def test_a_widget_with_no_accent_pins_no_colour_in_the_snippet(self):
        # Blank means "wear whatever accent the page has". Baking today's fallback into a
        # snippet somebody pastes once would freeze it there forever.
        widget = await self._widget()
        self.assertFalse(widget.color)
        self.assertNotIn("data-color", widget.embed_code)

    async def test_a_chosen_accent_travels_with_the_snippet(self):
        widget = await self._widget()
        await widget.update(color="#2563eb")
        self.assertIn('data-color="#2563eb"', widget.embed_code)


class TestWidgetFollowsTheSiteTheme(LiveChatBase):
    """The bubble, header and buttons wear the installed website theme.

    They used to be a baked-in near-black, so a themed site showed a chat launcher that
    matched nothing else on the page. The accent now reads the page's own --theme-primary
    and — the part that matters — pairs it with --theme-primary-foreground rather than a
    contrast colour we compute, which is what previously rendered white on white for a
    theme whose accent is white.
    """

    async def test_the_accent_reads_the_theme_role_pair(self):
        from fullfinity.modules.helpdesk_livechat.routes.livechat import _WIDGET_JS

        self.assertIn("var(--theme-primary, #1a1a1a)", _WIDGET_JS)
        self.assertIn("var(--theme-primary-foreground", _WIDGET_JS)

    async def test_no_hairline_is_hardcoded_black(self):
        # A literal rgba(0,0,0,…) border is invisible on a dark theme. Every one of them is
        # now var(--theme-border, …) — the literal survives only as the fallback.
        import re

        from fullfinity.modules.helpdesk_livechat.routes.livechat import _WIDGET_JS

        borders = re.findall(r"border(?:-top|-bottom|-left|-right)?:[^;']*", _WIDGET_JS)
        offenders = [b for b in borders if "rgba(0,0,0" in b and "var(--theme-border" not in b]
        self.assertFalse(
            offenders,
            "these borders hardcode a black hairline instead of the theme's border role: "
            + ", ".join(offenders),
        )

    async def test_every_hover_state_claims_its_own_colour(self):
        """The widget renders inside the HOST page's stylesheet, and a plain `a:hover{color:…}`
        or `button:hover{color:…}` there (0,1,1) outranks our class (0,1,0). A base colour is
        safe — our class beats a bare element selector — so the gap is exactly the pseudo-class
        states, and a hover rule that changes only a background hands the colour to whoever
        else has an opinion. It shipped as an attachment link that took the site theme's
        near-black link colour on a near-black bubble and disappeared under the cursor.
        """
        import re

        from fullfinity.modules.helpdesk_livechat.routes.livechat import _WIDGET_JS

        rules = re.findall(r"\.flc-[a-z-]+:hover[^{]*\{([^}]*)\}", _WIDGET_JS)
        self.assertTrue(rules, "no hover rules found — the CSS shape changed, fix this scan")
        naked = [body for body in rules if "color:" not in body]
        self.assertEqual(
            naked, [], "these hover rules leave their colour to the host page: " + "; ".join(naked)
        )

    async def test_the_panel_uses_the_theme_typeface(self):
        # --theme-font is not a role and never has been: the widget's font-family silently
        # fell through to the system stack on every themed site.
        from fullfinity.modules.helpdesk_livechat.routes.livechat import _WIDGET_JS

        self.assertNotIn("--theme-font,", _WIDGET_JS)
        self.assertIn("var(--theme-body_font", _WIDGET_JS)


class TestComposer(LiveChatBase):
    """What the visitor can type, and what survives the trip to the agent.

    The composer's two halves fail in opposite directions, and both were silent: a single-line
    input made a newline unrepresentable (Enter could only send), and a plain-text body written
    into a rich-text field looked right in the widget — which escapes into a `pre-wrap` bubble —
    while the agent, who reads the same content as HTML, saw one run-on paragraph.
    """

    async def test_a_multi_line_message_survives_the_round_trip(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Kim", visitor_email="kim@x.com")
        msg = await session.post_visitor_message("order 4021\nit arrived broken\nwhat now?")

        # Stored as HTML, because that is what the agent's collaboration renders.
        self.assertIn("<br>", msg.content)
        # ...and read back as exactly what was typed.
        transcript = await session.messages_for_visitor(after_id=0)
        self.assertEqual(transcript[0]["body"], "order 4021\nit arrived broken\nwhat now?")

    async def test_visitor_text_is_never_markup(self):
        # "a < b" is a sentence, not the start of a tag. Stored raw it reached the agent's
        # sanitizer as broken markup and was eaten on the way.
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Ash", visitor_email="ash@x.com")
        typed = "is a < b <b>always</b> true?"
        msg = await session.post_visitor_message(typed)

        self.assertNotIn("<b>", msg.content)
        self.assertIn("&lt;b&gt;", msg.content)
        transcript = await session.messages_for_visitor(after_id=0)
        self.assertEqual(transcript[0]["body"], typed)

    async def test_an_emoji_survives_the_round_trip(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Rin", visitor_email="rin@x.com")
        await session.post_visitor_message("thanks! 🎉👍")
        transcript = await session.messages_for_visitor(after_id=0)
        self.assertEqual(transcript[0]["body"], "thanks! 🎉👍")

    async def test_the_composer_is_a_textarea(self):
        # A single-line input has no representation for a line break at all — no keybinding can
        # add one. The element is the fix; nothing else can be.
        from fullfinity.modules.helpdesk_livechat.routes.livechat import _WIDGET_JS

        self.assertIn('<textarea id="flc-input"', _WIDGET_JS)
        self.assertNotIn('<input id="flc-input"', _WIDGET_JS)

    async def test_the_composer_is_never_sized_from_a_hidden_measurement(self):
        """The panel is display:none until the launcher is clicked, and a hidden element
        measures 0. Auto-growing wrote that 0 straight back as an inline height, so the
        composer opened pinned shut — a one-line box collapsed to nothing, its placeholder
        clipped behind the scrollbar the overflow then produced. Nothing automated can see it:
        jsdom has no layout engine, so scrollHeight is 0 there for every element, hidden or
        not. The guard is what there is to pin.
        """
        from fullfinity.modules.helpdesk_livechat.routes.livechat import _WIDGET_JS

        self.assertIn("var wanted = input.scrollHeight;", _WIDGET_JS)
        self.assertIn("if (!wanted) return;", _WIDGET_JS)
        # And a floor under it, so a measurement taken at a bad moment cannot shrink the
        # field below the send button beside it.
        self.assertIn("min-height:42px", _WIDGET_JS)

    async def test_the_composer_is_shown_as_the_stylesheet_declares_it(self):
        """The composer is a block whose single bordered box does the arranging. Showing it
        with an inline `display:flex` — which is what it used to be — silently turns that box
        back into a flex ITEM, sized to its own content, so the composer stops short of the
        panel's right edge. No error, just dead space; the two declarations have to agree.
        """
        from fullfinity.modules.helpdesk_livechat.routes.livechat import _WIDGET_JS

        self.assertIn(".flc-foot{position:relative;display:block;", _WIDGET_JS)
        self.assertNotIn("""getElementById('flc-foot').style.display = 'flex'""", _WIDGET_JS)

    async def test_the_widget_and_the_app_pick_from_ONE_emoji_set(self):
        """The widget can import nothing at runtime (it is served to third-party sites), so its
        emoji set is baked in. That is exactly the shape that drifts, so both readers are pinned
        to the same file here: the backend bakes it, and the app's picker imports it."""
        import json
        import os

        from fullfinity.modules.helpdesk_livechat.routes.livechat import (
            _EMOJI_GROUPS_PATH,
            _WIDGET_JS,
            _load_emoji_groups,
        )

        groups = _load_emoji_groups()
        self.assertTrue(groups)
        # Every emoji the shared file carries is in the script the visitor is served.
        for group in groups:
            self.assertIn(json.dumps(group["icon"], ensure_ascii=False)[1:-1], _WIDGET_JS)
            for emoji in group["emojis"]:
                self.assertIn(emoji, _WIDGET_JS)
        self.assertNotIn("__EMOJI_GROUPS__", _WIDGET_JS)

        # ...and the app's picker reads that same file rather than a copy of it.
        # .../fullfinity/modules/core/static/src/emoji_groups.json -> the repo root
        repo_root = os.path.abspath(
            os.path.join(os.path.dirname(_EMOJI_GROUPS_PATH), "..", "..", "..", "..", "..")
        )
        picker_data = os.path.join(repo_root, "app", "src", "components", "Collaborate", "emojiData.js")
        if os.path.exists(picker_data):   # absent from a compiled-assets-only install
            with open(picker_data, encoding="utf-8") as fh:
                source = fh.read()
            self.assertIn("emoji_groups.json", source)


class TestTranscriptOnClose(LiveChatBase):
    """A visitor's copy of the conversation, and the ways a conversation ends.

    The widget is the only place the chat ever existed for them — closing it clears the session
    token and there is no history view behind it — so if the transcript doesn't go out, the
    record of what they were told is ours alone.
    """

    async def _queued_transcript(self, session):
        return await get_model("Message").filter(
            tracking_identifier=f"livechat_transcript_{session.id}"
        ).first()

    async def _conversation(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(
            widget, visitor_name="Robin", visitor_email="robin@x.com"
        )
        agent = await self._agent()
        await session.post_visitor_message("my order is late")
        await session.post_agent_reply("Checking now — it ships tomorrow.", author=agent)
        return widget, session

    async def test_closing_emails_the_visitor_the_conversation(self):
        _widget, session = await self._conversation()
        await session.close()

        queued = await self._queued_transcript(session)
        self.assertIsNotNone(queued, "closing a chat did not queue the visitor's transcript")
        self.assertEqual(queued.send_state, "Queued")
        self.assertIn("my order is late", queued.content)
        self.assertIn("it ships tomorrow", queued.content)
        # Anchored to the ticket, so a reply threads back onto it rather than landing nowhere.
        self.assertEqual(queued.model, "HelpdeskTicket")
        self.assertEqual(queued.document, session.ticket_id)

        session = await get_model("LiveChatSession").filter(id=session.id).first()
        self.assertEqual(session.status, "Closed")
        self.assertIsNotNone(session.transcript_sent_at)

    async def test_a_shared_file_is_still_reachable_from_the_email(self):
        # The panel signs file links for a day because the panel is open now. A transcript is
        # read on Monday, so its links are signed for a month — the same link with a day's
        # signature is simply dead by the time it is clicked.
        from fullfinity.modules.helpdesk_livechat.models.livechat import (
            _EMAIL_ATTACHMENT_TTL,
            _LIVE_ATTACHMENT_TTL,
        )

        widget = await self._widget()
        session = await get_model("LiveChatSession").start(
            widget, visitor_name="Ari", visitor_email="ari@x.com"
        )
        await session.post_visitor_attachment("receipt.txt", "aGVsbG8=")

        in_panel = await session.messages_for_visitor(after_id=0)
        by_email = await session.messages_for_visitor(after_id=0, attachment_ttl=_EMAIL_ATTACHMENT_TTL)
        self.assertTrue(in_panel[0]["attachments"], "the upload produced no attachment")
        self.assertGreater(_EMAIL_ATTACHMENT_TTL, _LIVE_ATTACHMENT_TTL)
        # Same file, differently-signed link — proof the ttl reached the signer.
        self.assertNotEqual(in_panel[0]["attachments"][0]["url"], by_email[0]["attachments"][0]["url"])

    async def test_a_second_close_never_sends_a_second_transcript(self):
        # The idle sweep and an agent solving the ticket can both reach close() for one
        # conversation; the visitor should not hear about it twice.
        _widget, session = await self._conversation()
        await session.close()
        await session.close()

        sent = await get_model("Message").filter(
            tracking_identifier=f"livechat_transcript_{session.id}"
        ).count()
        self.assertEqual(sent, 1)

    async def test_an_abandoned_bubble_is_not_emailed(self):
        # Opened, never spoken in. There is no conversation to send, and a stranger who typed
        # their address into a form should not get mail for it.
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(
            widget, visitor_name="Nobody", visitor_email="nobody@x.com"
        )
        await session.close()

        self.assertIsNone(await self._queued_transcript(session))
        session = await get_model("LiveChatSession").filter(id=session.id).first()
        self.assertIsNone(session.transcript_sent_at)

    async def test_solving_the_ticket_ends_the_chat(self):
        # An agent who solves the ticket has ended the conversation as definitely as silence
        # does — waiting out the idle window before telling the visitor would send their
        # transcript long after the exchange stopped mattering.
        _widget, session = await self._conversation()
        Stage = get_model("HelpdeskStage")
        close_stage = await Stage.filter(is_close=True).order_by("sequence ASC").first()
        if not close_stage:
            self.skipTest("no closing helpdesk stage is seeded")
        ticket = await get_model("HelpdeskTicket").filter(id=session.ticket_id).first()
        await ticket.update(stage=close_stage.id)

        session = await get_model("LiveChatSession").filter(id=session.id).first()
        self.assertEqual(session.status, "Closed")
        self.assertIsNotNone(await self._queued_transcript(session))


class TestIdleSweep(LiveChatBase):
    """A chat has no natural end event, so silence is the signal — but only silence from a
    visitor who has actually gone, after the team had the last word. Closing under someone
    who is still watching wipes the conversation they are looking at; closing on someone whose
    question is unanswered drops it out of the queue."""

    async def _quiet_conversation(self, minutes_ago=90, last_word="agent"):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(
            widget, visitor_name="Wren", visitor_email="wren@x.com"
        )
        contact = await session.visitor_contact()
        agent = await self._agent()
        await agent.fetch_related("contact")
        when = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        lines = [(contact, "anyone there?")]
        if last_word == "agent":
            lines.append((agent.contact, "Yes — it ships tomorrow."))
        # created_date is accepted on create (the engine only stamps it when absent), which is
        # the one way to age a conversation without waiting for one. Message.create, not
        # create_message: these are history, not replies being sent now.
        for author, text in lines:
            await get_model("Message").create(
                content=text,
                author=author,
                message_type="Message",
                model="HelpdeskTicket",
                document=session.ticket_id,
                created_date=when,
            )
        return widget, session

    async def test_a_quiet_conversation_is_ended_and_sent(self):
        _widget, session = await self._quiet_conversation()
        await session.clear_presence()

        closed = await get_model("LiveChatSession").close_idle_sessions()
        self.assertGreaterEqual(closed, 1)

        session = await get_model("LiveChatSession").filter(id=session.id).first()
        self.assertEqual(session.status, "Closed")
        self.assertIsNotNone(session.transcript_sent_at)

    async def test_an_unanswered_chat_stays_open_however_quiet(self):
        # The visitor had the last word and left. Their question is still ours to answer:
        # ending the chat would take it out of the queue and mail them a transcript with no
        # answer in it.
        _widget, session = await self._quiet_conversation(minutes_ago=600, last_word="visitor")
        await session.clear_presence()

        await get_model("LiveChatSession").close_idle_sessions()

        session = await get_model("LiveChatSession").filter(id=session.id).first()
        self.assertEqual(session.status, "Active")
        self.assertIsNone(session.transcript_sent_at)

    async def test_a_visitor_still_at_the_widget_is_left_alone(self):
        # Quiet for an hour and a half, but present: they are waiting for an answer, not done.
        _widget, session = await self._quiet_conversation()
        await session.touch_seen()

        await get_model("LiveChatSession").close_idle_sessions()

        session = await get_model("LiveChatSession").filter(id=session.id).first()
        self.assertEqual(session.status, "Active")

    async def test_a_recent_conversation_is_left_alone(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(
            widget, visitor_name="Fresh", visitor_email="fresh@x.com"
        )
        await session.post_visitor_message("hello?")
        await session.clear_presence()

        await get_model("LiveChatSession").close_idle_sessions()

        session = await get_model("LiveChatSession").filter(id=session.id).first()
        self.assertEqual(session.status, "Active")

    async def test_zero_minutes_means_never_close_automatically(self):
        # The escape hatch for a widget whose conversations are meant to stay open.
        widget, session = await self._quiet_conversation()
        await widget.update(idle_timeout_minutes=0)
        await session.clear_presence()

        await get_model("LiveChatSession").close_idle_sessions()

        session = await get_model("LiveChatSession").filter(id=session.id).first()
        self.assertEqual(session.status, "Active")


class TestVisitorIdentityRequired(LiveChatBase):
    """A chat cannot open without name AND email.

    Without an address the conversation is unreachable once the visitor closes the tab — the live
    push dies with the session and the email fallback has no recipient — so the agent's reply
    silently goes nowhere. Enforced on the model, not just in the widget, because /livechat/start
    is a public endpoint.
    """

    async def test_missing_name_is_rejected(self):
        widget = await self._widget()
        with self.assertRaises(UserError):
            await get_model("LiveChatSession").start(widget, visitor_email="nameless@x.com")

    async def test_missing_email_is_rejected(self):
        widget = await self._widget()
        with self.assertRaises(UserError):
            await get_model("LiveChatSession").start(widget, visitor_name="No Address")

    async def test_blank_whitespace_is_not_an_identity(self):
        widget = await self._widget()
        with self.assertRaises(UserError):
            await get_model("LiveChatSession").start(widget, visitor_name="   ", visitor_email="  ")

    async def test_malformed_email_is_rejected(self):
        widget = await self._widget()
        with self.assertRaises(UserError):
            await get_model("LiveChatSession").start(widget, visitor_name="Typo", visitor_email="typo@example")

    async def test_returning_visitor_reuses_their_contact(self):
        """Email is now guaranteed, so a repeat visitor threads onto one contact instead of
        minting a duplicate on every chat."""
        widget = await self._widget()
        first = await get_model("LiveChatSession").start(widget, visitor_name="Rea", visitor_email="rea@x.com")
        second = await get_model("LiveChatSession").start(widget, visitor_name="Rea", visitor_email="rea@x.com")

        first_ticket = await get_model("HelpdeskTicket").filter(id=first.ticket_id).first()
        second_ticket = await get_model("HelpdeskTicket").filter(id=second.ticket_id).first()
        self.assertEqual(first_ticket.contact_id, second_ticket.contact_id)


class TestLiveChatFlow(LiveChatBase):
    async def test_start_creates_chat_ticket_and_session(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Jordan", visitor_email="jordan@x.com")
        self.assertTrue(session.token)
        self.assertEqual(session.status, "Active")
        ticket = await get_model("HelpdeskTicket").filter(id=session.ticket_id).first()
        self.assertIsNotNone(ticket)
        self.assertEqual(ticket.channel, "Chat")
        await ticket.fetch_related("team", "contact")
        self.assertEqual(ticket.team_id, self.team.id)
        self.assertEqual(ticket.contact.email, "jordan@x.com")

    async def test_visitor_and_agent_messages_roundtrip(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Pat", visitor_email="pat@x.com")
        agent = await self._agent()

        await session.post_visitor_message("hi, my order is late")
        await session.post_agent_reply("Sorry to hear that — checking now.", author=agent)
        await session.post_visitor_message("thanks!")

        transcript = await session.messages_for_visitor(after_id=0)
        self.assertEqual(len(transcript), 3)
        self.assertEqual(transcript[0]["body"], "hi, my order is late")
        self.assertFalse(transcript[0]["is_agent"])      # visitor
        self.assertTrue(transcript[1]["is_agent"])        # agent
        self.assertFalse(transcript[2]["is_agent"])       # visitor

        # cursor paging: nothing after the last id
        last_id = transcript[-1]["id"]
        self.assertEqual(await session.messages_for_visitor(after_id=last_id), [])

    async def test_visitor_message_reaches_assignee_inbox(self):
        # Auto-follow + notify_record_followers: assigning an agent makes them a follower,
        # so a visitor's message lands in their unread inbox (a FkMessageNotifiedContact
        # row, unread) with no per-message special-casing.
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Lee", visitor_email="lee@x.com")
        agent = await self._agent()
        await agent.fetch_related("contact")
        ticket = await get_model("HelpdeskTicket").filter(id=session.ticket_id).first()
        await ticket.update(assigned_user=agent)   # → auto-follow via _follow_fields

        ticket = await get_model("HelpdeskTicket").filter(id=ticket.id).prefetch_related("followers").first()
        self.assertIn(agent.contact_id, {c.id for c in (ticket.followers or [])})

        await session.post_visitor_message("are you there?")

        Notified = get_model("FkMessageNotifiedContact")
        unread = await Notified.filter(contact=agent.contact_id, read=False).count()
        self.assertGreaterEqual(unread, 1)

    async def test_internal_note_never_in_visitor_transcript(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Sam", visitor_email="sam@x.com")
        agent = await self._agent()
        await session.post_visitor_message("question")
        await agent.fetch_related("contact")
        # An internal note on the backing ticket.
        await get_model("Message").create(
            content="INTERNAL: VIP customer",
            author=agent.contact,
            message_type="Note",
            model="HelpdeskTicket",
            document=session.ticket_id,
        )
        bodies = {m["body"] for m in await session.messages_for_visitor(after_id=0)}
        self.assertIn("question", bodies)
        self.assertNotIn("INTERNAL: VIP customer", bodies)


class TestIdentityResume(LiveChatBase):
    """Logged-in (known-identity) visitors resume by Contact, not by per-browser token."""

    async def _contact(self):
        return (await get_model("Contact").create(
            name="Logged In", email=f"li-{uuid.uuid4().hex[:6]}@x.com"
        ))[0]

    async def test_resume_for_contact_none_when_no_open_chat(self):
        widget = await self._widget()
        contact = await self._contact()
        self.assertIsNone(await get_model("LiveChatSession").resume_for_contact(widget, contact))

    async def test_resume_or_start_reuses_open_chat(self):
        widget = await self._widget()
        contact = await self._contact()
        Session = get_model("LiveChatSession")
        first = await Session.resume_or_start_for_contact(widget, contact)
        again = await Session.resume_or_start_for_contact(widget, contact)
        # Same session/ticket — no second ticket for the same identity on the same widget.
        self.assertEqual(first.id, again.id)
        self.assertEqual(first.ticket_id, again.ticket_id)
        tickets = await get_model("HelpdeskTicket").filter(contact=contact.id, channel="Chat").count()
        self.assertEqual(tickets, 1)

    async def test_closed_chat_starts_fresh(self):
        widget = await self._widget()
        contact = await self._contact()
        Session = get_model("LiveChatSession")
        first = await Session.resume_or_start_for_contact(widget, contact)
        await first.close()
        self.assertIsNone(await Session.resume_for_contact(widget, contact))
        second = await Session.resume_or_start_for_contact(widget, contact)
        self.assertNotEqual(first.id, second.id)  # a new ticket after the old one closed

    async def test_resume_is_scoped_per_widget(self):
        a, b = await self._widget(), await self._widget()
        contact = await self._contact()
        Session = get_model("LiveChatSession")
        on_a = await Session.resume_or_start_for_contact(a, contact)
        # The open chat on widget A must not be resumed for widget B.
        self.assertIsNone(await Session.resume_for_contact(b, contact))
        self.assertNotEqual(on_a.id, (await Session.resume_or_start_for_contact(b, contact)).id)


class TestAttachments(LiveChatBase):
    """Visitor uploads become Message attachments — shown in the agent collaboration and the
    visitor transcript (cookieless signed URLs)."""

    async def test_visitor_attachment_threads_and_shows_in_transcript(self):
        import base64
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Pat", visitor_email="pat@x.com")
        msg = await session.post_visitor_attachment("notes.txt", base64.b64encode(b"hello world").decode())
        # The attachment is linked to the message (M2M) -> the agent's collaboration renders it.
        await msg.fetch_related("attachments")
        self.assertEqual(len(msg.attachments), 1)
        self.assertEqual(msg.attachments[0].name, "notes.txt")
        # The visitor transcript carries it with a cookieless, HMAC-signed view URL.
        att = (await session.messages_for_visitor(after_id=0))[-1]["attachments"]
        self.assertEqual(len(att), 1)
        self.assertEqual(att[0]["name"], "notes.txt")
        self.assertFalse(att[0]["is_image"])
        self.assertIn("/filestore/view/", att[0]["url"])
        self.assertIn("sig=", att[0]["url"])

    async def test_image_attachment_is_flagged(self):
        import base64
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Img", visitor_email="img@x.com")
        await session.post_visitor_attachment("pic.png", base64.b64encode(b"\x89PNG\r\n\x1a\n").decode())
        atts = [a for r in await session.messages_for_visitor(after_id=0) for a in r["attachments"]]
        self.assertEqual(len(atts), 1)
        self.assertTrue(atts[0]["is_image"])


class TestPresence(LiveChatBase):
    async def test_presence_roundtrip(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Pres", visitor_email="pres@x.com")
        self.assertFalse(await session.is_online())  # nothing touched yet
        await session.touch_seen()
        self.assertTrue(await session.is_online())   # seen key set → online
        self.assertFalse(await session.is_typing())
        await session.mark_typing()
        self.assertTrue(await session.is_typing())


class TestWidgetWebSocket(LiveChatBase):
    """The visitor widget receives messages via WS push (no polling). A public message on the
    ticket is pushed to every active session's token through the shared fanout."""

    async def _capture_pushes(self):
        from fullfinity.engine import websocket as ws

        captured = []
        orig = ws.publish_to_token

        async def cap(tok, msg):
            captured.append((tok, msg))

        ws.publish_to_token = cap
        return captured, lambda: setattr(ws, "publish_to_token", orig)

    async def test_agent_reply_pushes_to_visitor(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Ws1", visitor_email="ws1@x.com")
        agent = await self._agent()
        captured, restore = await self._capture_pushes()
        try:
            await session.post_agent_reply("hello there", author=agent)
        finally:
            restore()
        hits = [m for t, m in captured if t == session.token and m.get("type") == "message"]
        self.assertTrue(hits)
        self.assertTrue(hits[0]["message"]["is_agent"])  # agent reply flagged as agent
        self.assertEqual(hits[0]["message"]["body"], "hello there")

    async def test_an_upload_is_pushed_WITH_its_file(self):
        """Creating the Message is what pushes it, so the file has to be linked in that same
        write. Linked a moment later, the visitor was pushed a message with no body and no
        attachment — and an empty bubble is not invisible, it is its own padding in the accent
        colour, sitting in the middle of their conversation like a blob of ink.
        """
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(
            widget, visitor_name="Ws5", visitor_email="ws5@x.com"
        )
        captured, restore = await self._capture_pushes()
        try:
            await session.post_visitor_attachment("receipt.txt", "aGVsbG8=")
        finally:
            restore()

        pushed = [m for t, m in captured if t == session.token and m.get("type") == "message"]
        self.assertTrue(pushed, "the upload was never pushed to the visitor")
        payload = pushed[-1]["message"]
        self.assertTrue(
            payload["attachments"],
            "the upload reached the widget with no file on it — an empty bubble",
        )
        self.assertEqual(payload["attachments"][0]["name"], "receipt.txt")
        self.assertTrue(payload["attachments"][0]["url"])

    async def test_the_widget_never_draws_an_empty_bubble(self):
        # Belt to that brace: whatever produced it, a message with nothing in it is not drawn.
        from fullfinity.modules.helpdesk_livechat.routes.livechat import _WIDGET_JS

        self.assertIn("if (!m.body && !(m.attachments || []).length) return;", _WIDGET_JS)

    async def test_visitor_message_echoes_to_socket(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Ws2", visitor_email="ws2@x.com")
        captured, restore = await self._capture_pushes()
        try:
            await session.post_visitor_message("hi from visitor")
        finally:
            restore()
        hits = [m for t, m in captured if t == session.token and m.get("type") == "message"]
        self.assertTrue(hits)
        self.assertFalse(hits[-1]["message"]["is_agent"])  # the visitor's own echo, "me" side


class TestConversationEndFrame(LiveChatBase):
    """A chat that ends while the visitor is looking at it must say so — and say where their
    copy went. The widget renders that line off this frame, so the frame carries the answer."""

    async def _capture_pushes(self):
        from fullfinity.engine import websocket as ws

        captured = []
        orig = ws.publish_to_token

        async def cap(tok, msg):
            captured.append((tok, msg))

        ws.publish_to_token = cap
        return captured, lambda: setattr(ws, "publish_to_token", orig)

    async def _close_and_capture(self, session):
        captured, restore = await self._capture_pushes()
        try:
            await session.close()
        finally:
            restore()
        return [m for t, m in captured if t == session.token and m.get("type") == "closed"]

    async def test_the_frame_names_the_address_the_transcript_went_to(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(
            widget, visitor_name="Ws3", visitor_email="ws3@x.com"
        )
        await session.post_visitor_message("are you there?")

        frames = await self._close_and_capture(session)
        self.assertTrue(frames)
        self.assertTrue(frames[-1]["transcript_emailed"])
        self.assertEqual(frames[-1]["email"], "ws3@x.com")

    async def test_an_abandoned_bubble_promises_nothing(self):
        # Nothing was sent, so the widget must not claim a copy is on its way.
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(
            widget, visitor_name="Ws4", visitor_email="ws4@x.com"
        )

        frames = await self._close_and_capture(session)
        self.assertTrue(frames)
        self.assertFalse(frames[-1]["transcript_emailed"])
        self.assertIsNone(frames[-1]["email"])

    async def test_the_widget_reads_the_flag(self):
        # The two halves are in different languages and only agree by name.
        from fullfinity.modules.helpdesk_livechat.routes.livechat import _WIDGET_JS

        self.assertIn("transcript_emailed", _WIDGET_JS)

    async def test_an_ended_chat_offers_a_way_to_start_another(self):
        # The composer is gone once a chat ends, so without this the panel is a dead end whose
        # only control is the close button — and starting another conversation means guessing
        # that closing and reopening resets it.
        from fullfinity.modules.helpdesk_livechat.routes.livechat import _WIDGET_JS

        self.assertIn("flc-restart", _WIDGET_JS)
        self.assertIn("Start a new chat", _WIDGET_JS)


class TestOfflineNotice(LiveChatBase):
    """A widget nobody is watching says so, instead of looking synchronous and behaving like a void.

    Only honest because identity is now mandatory — "we'll email you" is a promise the reply path
    can actually keep.
    """

    async def test_offline_when_no_agent_is_connected(self):
        widget = await self._widget()
        self.assertFalse(await widget.has_online_agent())

    async def test_online_once_a_team_member_connects(self):
        from fullfinity.engine.websocket import mark_online
        from fullfinity.engine.context import env_ctx

        widget = await self._widget()
        agent = await self._agent()
        await widget.fetch_related("team")
        await widget.team.update(members=[["link", [agent.id]]])

        self.assertFalse(await widget.has_online_agent(), "a member who never connected is not online")
        await mark_online(agent.id, env_ctx.get().db_name)
        self.assertTrue(await widget.has_online_agent())


class TestAnonymousVisitorIsNeverAnExistingContact(LiveChatBase):
    """An anonymous visitor's email is whatever they typed. Binding the chat to the contact that
    owns that address authored a stranger's messages as the real customer, threaded them into
    that customer's history, and mailed the customer the transcript."""

    async def test_typing_a_customers_email_does_not_become_that_customer(self):
        Contact = get_model("Contact")
        email = f"real-{uuid.uuid4().hex[:6]}@customer.example"
        real = (await Contact.create(name="Real Customer", email=email))[0]
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Impostor", visitor_email=email)
        ticket = await get_model("HelpdeskTicket").filter(id=session.ticket_id).first()
        self.assertNotEqual(ticket.contact_id, real.id)
        visitor = await Contact.filter(id=ticket.contact_id).first()
        self.assertTrue(visitor.livechat_unverified)
        self.assertFalse((await Contact.filter(id=real.id).first()).livechat_unverified)
        # The message is authored by the unverified contact, not the customer.
        msg = await session.post_visitor_message("please change my bank details")
        self.assertEqual(msg.author_id, visitor.id)


class _Client:
    def __init__(self, host):
        self.host = host


class _Req:
    def __init__(self, ip):
        self.client = _Client(ip)
        self.cookies = {}
        self.headers = {}


class TestVisitorEndpointsAreMetered(LiveChatBase):
    """Every anonymous write creates records an agent has to look at — /start a Contact and a
    ticket, /message and /upload a Message in their inbox. Unmetered, one script floods all of it.

    Each test fires well past any sane human rate and asserts the endpoint stopped accepting
    somewhere along the way, and not before the first few legitimate calls."""

    def _ctrl(self):
        from fullfinity.modules.helpdesk_livechat.routes.livechat import LiveChatController
        return LiveChatController()

    async def _accepted_before_refusal(self, attempts, call):
        accepted = 0
        for i in range(attempts):
            try:
                await call(i)
            except UserError:
                return accepted
            accepted += 1
        return None   # never refused

    async def test_one_client_cannot_start_chats_without_limit(self):
        widget = await self._widget()
        ip = f"192.0.2.{uuid.uuid4().int % 250}"

        async def start(i):
            await self._ctrl().start(_Req(ip), {"channel_id": widget.id, "name": "Flood",
                                                "email": f"f{i}@flood.example"})

        accepted = await self._accepted_before_refusal(50, start)
        self.assertIsNotNone(accepted, "50 chats started from one address without a refusal")
        self.assertGreaterEqual(accepted, 3)

    async def test_one_chat_cannot_send_messages_without_limit(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Chatty", visitor_email="chatty@x.com")

        async def send(i):
            # A different address each time — the per-chat meter must hold on its own.
            await self._ctrl().visitor_message(_Req(f"198.51.100.{i % 250}"), session.token, {"body": f"m{i}"})

        accepted = await self._accepted_before_refusal(100, send)
        self.assertIsNotNone(accepted, "100 messages in one chat without a refusal")
        self.assertGreaterEqual(accepted, 10)

    async def test_one_chat_cannot_upload_without_limit(self):
        import base64

        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Uploader", visitor_email="up@x.com")
        content = base64.b64encode(b"hi").decode()

        async def upload(i):
            await self._ctrl().visitor_upload(_Req(f"203.0.113.{i % 250}"), session.token,
                                              {"filename": f"f{i}.txt", "content": content})

        accepted = await self._accepted_before_refusal(40, upload)
        self.assertIsNotNone(accepted, "40 uploads in one chat without a refusal")
        self.assertGreaterEqual(accepted, 3)


class TestTicketMergeKeepsTheChat(LiveChatBase):
    """A chat ticket merged into another keeps its visitor connected to the conversation."""

    async def test_session_moves_with_its_transcript(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Noa", visitor_email="noa@merge.test")
        await session.post_visitor_message("is the order shipped?")
        await session.fetch_related("ticket")
        chat_ticket = session.ticket
        target = (await get_model("HelpdeskTicket").create(
            name="Order 77", team=self.team, contact=chat_ticket.contact_id
        ))[0]

        await target.merge_tickets([chat_ticket])

        session = await get_model("LiveChatSession").filter(id=session.id).first()
        self.assertEqual(session.ticket_id, target.id)
        later = await session.post_visitor_message("still waiting")
        self.assertEqual(later.document, target.id)


class TestReplyToAVisitorWhoLeft(LiveChatBase):
    """How an agent's reply reaches the visitor is decided by the server when it is saved.

    Live while they are at the widget; once they have left, the chat ends shortly and the
    transcript — which includes the reply — is the one email. The screen used to decide from a
    presence poll: a visitor leaving inside the poll's gap got nothing, and one who had left got
    the reply by email and then again in the transcript."""

    async def _chat(self, email="kai@x.com"):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(
            widget, visitor_name="Kai", visitor_email=email
        )
        await session.post_visitor_message("is the blue one in stock?")
        return session, await self._agent()

    async def _ending_jobs(self, session):
        return await get_model("BackgroundJob").filter(
            model_name="LiveChatSession", method="end_after_reply", record_ref=session.id
        ).all()

    async def _reload(self, session):
        return await get_model("LiveChatSession").filter(id=session.id).first()

    async def test_a_reply_while_the_visitor_is_here_is_not_emailed(self):
        session, agent = await self._chat()
        reply = await session.post_agent_reply("Yes, two left.", author=agent)

        self.assertNotEqual(reply.send_state, "Queued", "a live reply was emailed as well")
        self.assertEqual(await self._ending_jobs(session), [])

    async def test_a_reply_to_a_visitor_who_left_arrives_once_in_the_transcript(self):
        session, agent = await self._chat()
        await session.clear_presence()
        reply = await session.post_agent_reply("Yes, two left.", author=agent)

        # Not emailed on its own — the transcript carries it.
        self.assertNotEqual(reply.send_state, "Queued", "the reply was emailed and will be again")
        jobs = await self._ending_jobs(session)
        self.assertEqual(len(jobs), 1, "nothing will end the chat and send the reply")
        self.assertGreater(jobs[0].run_after, datetime.now(timezone.utc).replace(tzinfo=None))

        self.assertTrue(await session.end_after_reply(reply.id))
        session = await self._reload(session)
        self.assertEqual(session.status, "Closed")
        transcript = await get_model("Message").filter(
            tracking_identifier=f"livechat_transcript_{session.id}"
        ).first()
        self.assertIsNotNone(transcript)
        self.assertIn("two left", transcript.content)

    async def test_a_follow_up_line_travels_in_the_same_email(self):
        session, agent = await self._chat()
        await session.clear_presence()
        first = await session.post_agent_reply("Yes, two left.", author=agent)
        second = await session.post_agent_reply("Want me to hold one?", author=agent)

        # The first check stands down for the newer line; the newer one ends the chat.
        self.assertFalse(await session.end_after_reply(first.id))
        self.assertEqual((await self._reload(session)).status, "Active")
        self.assertTrue(await session.end_after_reply(second.id))

    async def test_a_visitor_who_came_back_keeps_their_chat(self):
        session, agent = await self._chat()
        await session.clear_presence()
        reply = await session.post_agent_reply("Yes, two left.", author=agent)
        await session.touch_seen()

        self.assertFalse(await session.end_after_reply(reply.id))
        self.assertEqual((await self._reload(session)).status, "Active")

    async def test_a_visitor_who_answered_keeps_their_chat(self):
        session, agent = await self._chat()
        await session.clear_presence()
        reply = await session.post_agent_reply("Yes, two left.", author=agent)
        await session.post_visitor_message("great, I'll take one")
        await session.clear_presence()

        self.assertFalse(await session.end_after_reply(reply.id))
        self.assertEqual((await self._reload(session)).status, "Active")

    async def test_with_no_address_the_chat_waits_for_them(self):
        # A signed-in visitor whose contact has no email: nothing can carry the reply, so the
        # chat stays open for them to come back to.
        widget = await self._widget()
        contact = (await get_model("Contact").create(name="No Mail"))[0]
        session = await get_model("LiveChatSession").resume_or_start_for_contact(widget, contact)
        await session.post_visitor_message("hello")
        await session.clear_presence()
        agent = await self._agent()

        await session.post_agent_reply("Hi — how can I help?", author=agent)

        self.assertEqual(await self._ending_jobs(session), [])
        self.assertEqual((await self._reload(session)).status, "Active")

    async def test_a_reply_after_the_chat_ended_goes_by_the_tickets_email(self):
        # Once the chat has ended there is no widget to reach: the ticket's ordinary email path
        # (the visitor is its contact, so a follower) carries the reply.
        session, agent = await self._chat()
        await session.close()
        await agent.fetch_related("contact")

        message = await get_model("Message").create_message(
            body="<p>Following up — it shipped today.</p>", subject="", author=agent.contact,
            message_type="Message", model="HelpdeskTicket", document=session.ticket_id,
            contacts=[], attachments=[], send=True,
        )
        self.assertEqual(message.send_state, "Queued")
