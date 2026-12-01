# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class AppraisalWizard(Model):
    """Walks a participant through their evaluation items **one per screen**. The
    entry field shown is gated by ``item_type`` (a 0–5 rating, or free text);
    ``action_next``/``action_previous`` persist onto the AppraisalAnswer and swap
    the displayed item in place via ``wizard_update`` — the modal never closes.
    Submitting the last item marks the participant Submitted."""

    _transient = True
    _verbose_name = "Evaluation"

    participant_id = Integer(nullable=True, description="Participant Id")
    answer_ids = JSON(default=[], description="Answers")
    current_index = Integer(default=0, description="Index")

    # --- current item (readonly display) ---
    answer_id = Integer(nullable=True, description="Answer")
    section = Char(max_length=255, description="Section", readonly=True)
    title = Char(max_length=512, description="Item", readonly=True)
    item_type = Selection(
        choices=["Rating", "Competency", "Text"],
        default="Rating",
        max_length=20,
        description="Type",
        readonly=True,
    )

    # --- entry (one shows per item_type) ---
    rating = Integer(default=0, description="Rating")
    text_answer = Text(description="Answer")

    is_first = Boolean(default=True, readonly=True, description="First")
    is_last = Boolean(default=False, readonly=True, description="Last")

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        context = context or {}
        answer_ids = context.get("answer_ids") or []
        defaults["participant_id"] = context.get("participant_id")
        defaults["answer_ids"] = answer_ids
        defaults["current_index"] = 0
        if answer_ids:
            instance = cls()
            defaults.update(await instance._load_answer(answer_ids, 0))
            defaults["_progress"] = {"index": 1, "total": len(answer_ids)}
        return defaults

    async def _load_answer(self, answer_ids, index) -> dict:
        Answer = get_model("AppraisalAnswer")
        answer = await Answer.filter(id=answer_ids[index]).prefetch_related("item").first()
        item = answer.item
        total = len(answer_ids)
        return {
            "current_index": index,
            "answer_id": answer.id,
            "section": (item.section if item else "") or "",
            "title": (item.title if item else "") or "",
            "item_type": item.item_type if item else "Rating",
            "rating": answer.rating,
            "text_answer": answer.text_answer or "",
            "is_first": index == 0,
            "is_last": index == total - 1,
        }

    async def _persist_current(self):
        if not self.answer_id:
            return
        Answer = get_model("AppraisalAnswer")
        answer = await Answer.filter(id=self.answer_id).first()
        if not answer:
            return
        if self.item_type == "Text":
            answer.text_answer = self.text_answer or ""
        else:
            answer.rating = self.rating
        await answer.save()

    def _progress(self, index):
        return {"index": index + 1, "total": len(self.answer_ids or [])}

    async def _mark_submitted(self):
        if not self.participant_id:
            return
        Participant = get_model("AppraisalParticipant")
        participant = await Participant.filter(id=self.participant_id).first()
        if not participant:
            return
        vals = {"state": "Submitted"}
        # Structural anonymity: at the moment anonymous feedback becomes final, sever the link to
        # the respondent. The answers stay attached to this participant (so the review can still
        # group one voice's feedback and score it), but there is no longer any identity to trace
        # them to — not by the subject, not by HR, not in the database. Up to here the respondent
        # is kept so we know who still owes feedback; past here the feedback is unlinkable by
        # construction, which is why anonymity needs no record rule or display masking.
        if participant.is_anonymous:
            vals["respondent"] = None
        await Participant.update([participant], **vals)

    async def action_next(self):
        await self._persist_current()
        ids = self.answer_ids or []
        if self.current_index >= len(ids) - 1:
            await self._mark_submitted()
            return {"type": "close", "reload": True}
        nxt = self.current_index + 1
        values = await self._load_answer(ids, nxt)
        return {"type": "wizard_update", "values": values, "progress": self._progress(nxt)}

    async def action_previous(self):
        await self._persist_current()
        ids = self.answer_ids or []
        prev = max(0, self.current_index - 1)
        values = await self._load_answer(ids, prev)
        return {"type": "wizard_update", "values": values, "progress": self._progress(prev)}
