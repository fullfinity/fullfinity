# SPDX-License-Identifier: Apache-2.0
"""The open link's access rule holds on every route under it, and a file answer can only be
an upload made for the survey it answers.

Before: `/survey/upload` took a file from anyone (no link, no limit, read whole into memory);
a file answer could reference ANY attachment id; submit ignored "Logged-in users" and autosave
ignored "Invited only" — the page that renders the form was the only route that asked.
"""

import base64
import uuid

from fullfinity.engine.base import AccessError, UserError, ValidationError, elevate, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase

from fullfinity.modules.surveys.routes import survey as survey_routes


class _Client:
    def __init__(self, host):
        self.host = host


class _Upload:
    def __init__(self, content: bytes, filename="answer.txt"):
        self._content = content
        self._pos = 0
        self.filename = filename

    async def read(self, size=-1):
        if size is None or size < 0:
            size = len(self._content) - self._pos
        chunk = self._content[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk


class _Form(dict):
    async def close(self):
        return None


class _Req:
    """What the survey routes read: json(), form(), headers, client."""

    def __init__(self, body=None, upload=None, content_length=None, ip=None):
        self._body = body or {}
        self._upload = upload
        self.form_read = False
        self.headers = {}
        if content_length is not None:
            self.headers["content-length"] = str(content_length)
        elif upload is not None:
            self.headers["content-length"] = str(len(upload._content) + 300)
        self.client = _Client(ip or f"203.0.113.{uuid.uuid4().int % 250}")

    async def json(self):
        return self._body

    async def form(self, **kwargs):
        self.form_read = True
        return _Form(file=self._upload)


async def _controller():
    """The composed ``web`` controller, as a request gets it — the access helper reads the
    visitor's groups through a method the core web controller contributes, which the bare
    SurveyController class lacks. Composed under a throwaway key so the shared registry is not
    mutated."""
    from fullfinity.engine import controller as controller_mod
    from fullfinity.engine.controller import compose_controllers_for_db

    installed = {m.identifier for m in await get_model("Module").filter(state="Installed").all()}
    probe = f"{env_ctx.get().db_name}__survey_access_{uuid.uuid4().hex[:6]}"
    try:
        composed = compose_controllers_for_db(probe, installed).get("web")
    finally:
        controller_mod._db_controller_registries.pop(probe, None)
        controller_mod._db_route_registries.pop(probe, None)
    return composed()


async def _guest_controller():
    """A controller whose visitor holds no account — what an anonymous request resolves to
    (the guest user's groups are neither staff nor portal)."""
    ctrl = await _controller()

    async def _group_names():
        return ["core_public"]

    ctrl._group_names = _group_names
    return ctrl


class SurveyAccessBase(TestCase):
    async def _survey(self, **kw):
        Survey = get_model("Survey")
        SurveyQuestion = get_model("SurveyQuestion")
        vals = dict(title=f"Access {uuid.uuid4().hex[:4]}", access_mode="Anyone with the link", state="Open")
        vals.update(kw)
        survey = (await Survey.create([vals]))[0]
        q_text = (await SurveyQuestion.create([{"survey": survey.id, "question_type": "Short Text",
                                                "title": "Name", "sequence": 10}]))[0]
        q_file = (await SurveyQuestion.create([{"survey": survey.id, "question_type": "File Upload",
                                                "title": "Your CV", "sequence": 20}]))[0]
        return survey, q_text, q_file


class TestOpenLinkAccessHoldsOnEveryRoute(SurveyAccessBase):
    async def test_logged_in_survey_refuses_a_guest_submit(self):
        survey, q_text, _ = await self._survey(access_mode="Logged-in users")
        with self.assertRaises(AccessError) as caught:
            await (await _guest_controller()).survey_submit_open(
                _Req({"answers": {str(q_text.id): "anon"}}), survey.public_token,
            )
        self.assertIn("Sign in", str(caught.exception))
        self.assertIsNone(await get_model("SurveyResponse").filter(survey=survey.id).first())

    async def test_invited_only_survey_refuses_open_autosave(self):
        survey, q_text, _ = await self._survey(access_mode="Invited only")
        with self.assertRaises(AccessError):
            await (await _controller()).survey_save_open(
                _Req({"answers": {str(q_text.id): "anon"}}), survey.public_token,
            )
        self.assertIsNone(await get_model("SurveyResponse").filter(survey=survey.id).first())

    async def test_open_survey_still_accepts_a_guest_submit(self):
        survey, q_text, _ = await self._survey()
        resp = await (await _guest_controller()).survey_submit_open(
            _Req({"answers": {str(q_text.id): "anon"}}), survey.public_token,
        )
        self.assertEqual(resp.status_code, 200)

    async def test_logged_in_survey_accepts_a_signed_in_submit(self):
        survey, q_text, _ = await self._survey(access_mode="Logged-in users")
        # A staff user is signed in, so the same route lets them through.
        self.act_as(await self.ensure_admin_user())
        resp = await (await _controller()).survey_submit_open(
            _Req({"answers": {str(q_text.id): "member"}}), survey.public_token,
        )
        self.assertEqual(resp.status_code, 200)


class TestSurveyUpload(SurveyAccessBase):
    async def test_upload_needs_a_link_that_opens_the_survey(self):
        survey, *_ = await self._survey(access_mode="Invited only")
        req = _Req(upload=_Upload(b"hello"))
        with self.assertRaises(AccessError):
            await (await _controller()).survey_upload_open(req, survey.public_token)
        self.assertFalse(req.form_read)
        with self.assertRaises(AccessError):
            await (await _controller()).survey_upload_open(_Req(upload=_Upload(b"x")), "no-such-token")

    async def test_oversized_upload_is_refused_before_it_is_read(self):
        survey, *_ = await self._survey()
        req = _Req(upload=_Upload(b"x"), content_length=survey_routes._UPLOAD_MAX_BYTES * 2)
        with self.assertRaises(UserError):
            await (await _controller()).survey_upload_open(req, survey.public_token)
        self.assertFalse(req.form_read)

    async def test_a_body_that_lies_about_its_size_stops_at_the_cap(self):
        survey, *_ = await self._survey()
        big = _Upload(b"\0" * (survey_routes._UPLOAD_MAX_BYTES + 1))
        with self.assertRaises(UserError):
            await (await _controller()).survey_upload_open(_Req(upload=big, content_length=10), survey.public_token)
        # Stopped one chunk past the cap rather than reading to the end.
        self.assertLessEqual(big._pos, survey_routes._UPLOAD_MAX_BYTES + survey_routes._UPLOAD_CHUNK)

    async def test_one_client_cannot_upload_without_limit(self):
        survey, *_ = await self._survey()
        ip = "198.51.100.77"
        for _ in range(survey_routes._UPLOADS_PER_IP):
            resp = await (await _controller()).survey_upload_open(_Req(upload=_Upload(b"ok"), ip=ip), survey.public_token)
            self.assertEqual(resp.status_code, 200)
        with self.assertRaises(UserError):
            await (await _controller()).survey_upload_open(_Req(upload=_Upload(b"ok"), ip=ip), survey.public_token)

    async def test_an_upload_is_filed_against_its_survey_and_accepted_as_an_answer(self):
        survey, q_text, q_file = await self._survey()
        resp = await (await _controller()).survey_upload_open(_Req(upload=_Upload(b"cv")), survey.public_token)
        import json
        attachment_id = json.loads(resp.body)["id"]
        attachment = await get_model("Attachment").filter(id=attachment_id).first()
        self.assertEqual((attachment.model, attachment.record), ("Survey", survey.id))
        with elevate():
            response = await survey.record_response({q_text.id: "Ada", q_file.id: attachment_id})
        answer = await get_model("SurveyAnswer").filter(response=response.id, question=q_file.id).first()
        self.assertEqual(int(answer.file), attachment_id)


class TestFileAnswerOwnership(SurveyAccessBase):
    async def _foreign_attachment(self):
        # Any attachment in the database — here, one filed on some other record.
        return await get_model("Attachment").create_from_file(
            base64.b64encode(b"payslip"), "payslip.pdf", model="Contact", record=1,
        )

    async def test_submit_refuses_an_attachment_not_uploaded_for_this_survey(self):
        survey, q_text, q_file = await self._survey()
        foreign = await self._foreign_attachment()
        with self.assertRaises(ValidationError):
            await survey.record_response({q_text.id: "Eve", q_file.id: foreign})
        self.assertIsNone(await get_model("SurveyAnswer").filter(question=q_file.id).first())

    async def test_another_surveys_upload_is_refused_too(self):
        survey, q_text, q_file = await self._survey()
        other, *_ = await self._survey()
        theirs = await get_model("Attachment").create_from_file(
            base64.b64encode(b"x"), "x.txt", model="Survey", record=other.id,
        )
        with self.assertRaises(ValidationError):
            await survey.record_response({q_text.id: "Eve", q_file.id: theirs})

    async def test_autosave_drops_a_foreign_attachment(self):
        survey, q_text, q_file = await self._survey()
        foreign = await self._foreign_attachment()
        response = await survey.save_partial({q_text.id: "Eve", q_file.id: foreign})
        self.assertIsNone(await get_model("SurveyAnswer").filter(response=response.id, question=q_file.id).first())


class TestUploadUrlFollowsTheLink(SurveyAccessBase):
    async def test_the_taker_uploads_under_the_link_it_submits_to(self):
        survey, *_ = await self._survey()
        config = await survey.to_public_config(submit_url=f"/survey/s/{survey.public_token}/submit")
        self.assertEqual(config["upload_url"], f"/survey/s/{survey.public_token}/upload")
        invited = await survey.to_public_config(submit_url="/survey/abc123/submit")
        self.assertEqual(invited["upload_url"], "/survey/abc123/upload")
