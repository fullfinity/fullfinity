# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
ApprovalService - Transient model for approval operations.

This model can be extended by other modules using __inherit__ to customize
approval behavior.

Example extension in another module:
    class ApprovalServiceCustom(Model):
        __inherit__ = "ApprovalService"

        async def check_rule_applies(self, rule, record) -> bool:
            # Custom pre-check
            if await self._skip_for_special_case(record):
                return False
            return await super().check_rule_applies(rule, record)
"""

from fullfinity.engine.base import Model, t
from fullfinity.engine.context import env_ctx, get_model
import logging

logger = logging.getLogger(__name__)


class ApprovalService(Model):
    """
    Transient model for approval-related operations.

    Other modules can extend via __inherit__ = "ApprovalService" to customize behavior.
    All methods can be overridden with super() chaining.
    """

    _transient = True
    _verbose_name = "Approval Service"

    @staticmethod
    def _as_single_record(record):
        """Unwrap a RecordList to the record it holds.

        `create()` always returns a RecordList, whose `__class__.__name__` is
        "RecordList" — not the model. Reading the model name off it silently matches
        no ApprovalRequest, so every lookup reports "None". Model composition via
        `__inherit__` is NOT a hazard here: the per-database composed class keeps the
        base model's name, so `Contact` stays "Contact".
        """
        if isinstance(record, list):
            return record[0] if record else record
        return record

    async def get_approval_data_for_record(self, record) -> dict:
        """
        Get approval-related data for a single record.
        Used for dynamic injection when serializing records.

        Returns a dict with:
            - approval_state: "None" | "Pending" | "Approved" | "Rejected"
            - approval_request_id: int | None
            - awaiting_approval: bool
            - can_current_user_approve: bool
            - can_current_user_reject: bool
            - can_current_user_cancel: bool
            - approval_level_name: str
        """
        env = env_ctx.get()
        # Resolved outside the try so the failure log below can always name the model.
        record = self._as_single_record(record)
        model_name = record.__class__.__name__
        # Held outside the try so a later failure cannot un-know it. See the except.
        pending = None

        try:
            ApprovalRequest = get_model("ApprovalRequest")

            # Get pending request (narrowed to what's read below — see the note on the
            # batch variant for why hydrating everything here is expensive).
            pending = (
                await ApprovalRequest.filter(model=model_name, record_id=record.id, state="Pending")
                .with_fields("id", "record_id", "state", "current_level", "rule", "requestor")
                .prefetch_related("current_level", "rule", "requestor")
                .first()
            )

            if pending:
                can_approve = await self._can_user_approve_request(pending, env.user)
                can_cancel = await self._can_user_cancel_request(pending, env.user)

                return {
                    "approval_state": "Pending",
                    "approval_request_id": pending.id,
                    "awaiting_approval": True,
                    "can_current_user_approve": can_approve,
                    "can_current_user_reject": can_approve,
                    "can_current_user_cancel": can_cancel,
                    "approval_level_name": pending.current_level.name if pending.current_level else "",
                }

            # Check for most recent completed request (only state/id are read off it).
            latest = (
                await ApprovalRequest.filter(model=model_name, record_id=record.id, state__in=["Approved", "Rejected"])
                .with_fields("id", "record_id", "state")
                .order_by("created_date DESC")
                .first()
            )

            state = latest.state if latest else "None"

            return {
                "approval_state": state,
                "approval_request_id": latest.id if latest else None,
                "awaiting_approval": False,
                "can_current_user_approve": False,
                "can_current_user_reject": False,
                "can_current_user_cancel": False,
                "approval_level_name": "",
            }

        except Exception:
            # Never break the caller's read over approval metadata — but NEVER answer
            # "nothing to approve" for a record we already know is blocked.
            #
            # The defaults say `approval_state: "None", awaiting_approval: False` — a
            # confident claim that no approval was ever involved. Returned after a pending
            # request HAD been found, that fails open: a record waiting on someone's
            # sign-off renders as unblocked, and nobody finds out. Losing the permission
            # check is survivable (the buttons stay off); losing "this is blocked" is not.
            #
            # So the pending state, once resolved, survives the failure; only the
            # permissions degrade. A silent swallow here once hid a bad order_by field for
            # the whole completed-request lookup, leaving every record reporting "None".
            logger.exception(
                "Approval data lookup failed for %s; reporting %s with no permissions",
                model_name, "the pending request" if pending else "defaults",
            )
            if pending is None:
                return self._default_approval_data()
            data = self._default_approval_data()
            data.update({
                "approval_state": "Pending",
                "approval_request_id": pending.id,
                "awaiting_approval": True,
            })
            return data

    async def get_approval_data_for_records(self, records: list, model_name: str) -> dict:
        """
        Get approval data for multiple records efficiently (batch query).
        Returns a dict mapping record_id to approval data.
        """
        if not records:
            return {}

        env = env_ctx.get()
        result = {}

        # `records` is a list of record IDs (the sole caller passes IDs).
        for record_id in records:
            result[record_id] = self._default_approval_data()

        # Filled as soon as the pending requests are known, so a failure AFTER that point can
        # still report them pending (see the except below).
        pending_by_record = {}
        try:
            ApprovalRequest = get_model("ApprovalRequest")
            record_ids = list(records)

            # Get all pending requests for these records.
            #
            # with_fields is load-bearing, not a micro-optimisation: ApprovalRequest carries
            # calculated fields that are hydrated on every fetch, and `record_name` resolves
            # the target record (a query per row) to build a label no caller here reads. On a
            # full page that hydration was ~97% of this lookup's cost. Narrow to exactly what
            # the result below needs: state/record_id/id, plus the three relations the
            # can-approve / can-cancel checks walk.
            pending_requests = (
                await ApprovalRequest.filter(model=model_name, record_id__in=record_ids, state="Pending")
                .with_fields("id", "record_id", "state", "current_level", "rule", "requestor")
                .prefetch_related("current_level", "rule", "requestor")
                .all()
            )

            # Map pending requests to record IDs
            pending_by_record = {r.record_id: r for r in pending_requests}

            # Get IDs that don't have pending requests
            non_pending_ids = [rid for rid in record_ids if rid not in pending_by_record]

            # Get latest completed requests for non-pending records
            completed_requests = []
            if non_pending_ids:
                # Only state/record_id/id are read off these — see the note above.
                completed_requests = (
                    await ApprovalRequest.filter(
                        model=model_name, record_id__in=non_pending_ids, state__in=["Approved", "Rejected"]
                    )
                    .with_fields("id", "record_id", "state")
                    .order_by("created_date DESC")
                    .all()
                )

            # Map completed requests to record IDs (only keep most recent per record)
            completed_by_record = {}
            for req in completed_requests:
                if req.record_id not in completed_by_record:
                    completed_by_record[req.record_id] = req

            # Per-batch memos for the can-approve / can-cancel checks. Both were being
            # recomputed for every pending record: `_is_user_approvals_admin` (twice per
            # record, in approve AND cancel) depends only on the user, and eligible-approver
            # resolution walks a level's groups/users M2M — identical for every request
            # sitting at the same level. Compute admin once; cache approvers per level id.
            # (The eligible-approver call here passes no `record`, so its result is a pure
            # function of the level — the per-record `approver_field` branch never runs.)
            is_admin = await self._is_user_approvals_admin(env.user)
            eligible_by_level: dict = {}

            async def _eligible_ids(level):
                if not level:
                    return frozenset()
                if level.id not in eligible_by_level:
                    eligible_by_level[level.id] = frozenset(
                        a.id for a in await level.get_eligible_approvers()
                    )
                return eligible_by_level[level.id]

            # Build result
            for record_id in record_ids:
                if record_id in pending_by_record:
                    pending = pending_by_record[record_id]
                    # Inlines _can_user_approve_request / _can_user_cancel_request using the
                    # memos above — same decisions, without the per-record admin re-check and
                    # per-record approver re-walk. The two helpers stay for the form path.
                    if is_admin:
                        can_approve = True
                        can_cancel = True
                    else:
                        can_approve = env.user.id in await _eligible_ids(pending.current_level)
                        can_cancel = bool(
                            pending.rule
                            and pending.requestor
                            and pending.rule.allow_requestor_cancel
                            and pending.requestor.id == env.user.id
                        )

                    result[record_id] = {
                        "approval_state": "Pending",
                        "approval_request_id": pending.id,
                        "awaiting_approval": True,
                        "can_current_user_approve": can_approve,
                        "can_current_user_reject": can_approve,
                        "can_current_user_cancel": can_cancel,
                        "approval_level_name": pending.current_level.name if pending.current_level else "",
                    }
                elif record_id in completed_by_record:
                    completed = completed_by_record[record_id]
                    result[record_id] = {
                        "approval_state": completed.state,
                        "approval_request_id": completed.id,
                        "awaiting_approval": False,
                        "can_current_user_approve": False,
                        "can_current_user_reject": False,
                        "can_current_user_cancel": False,
                        "approval_level_name": "",
                    }

        except Exception:
            # Same rule as the single-record path: never break the list read over approval
            # metadata, and NEVER answer "nothing to approve" for a record already found
            # pending. Only the permissions degrade (the buttons stay off). This handler used to
            # reset the WHOLE page to defaults, so a failure in the can-approve walk rendered
            # every pending record as unblocked.
            logger.exception(
                "Batch approval data lookup failed for %s; reporting %d pending record(s) with no permissions",
                model_name, len(pending_by_record),
            )
            for record_id in result:
                result[record_id] = self._default_approval_data()
            for record_id, pending in pending_by_record.items():
                result[record_id].update({
                    "approval_state": "Pending",
                    "approval_request_id": pending.id,
                    "awaiting_approval": True,
                })

        return result

    async def check_and_create_approval_request(self, record):
        """
        Check if any approval rules apply to this record and create approval requests.
        Called after record save.

        `record` may be a single instance (update path) or a RecordList — create()
        always returns a RecordList, so the create path hands us one here. A
        RecordList's __class__ is RecordList (not the model), so iterate the
        records and resolve each one's real model name individually.

        Returns the last created ApprovalRequest, or None if none were created.
        """
        env = env_ctx.get()
        records = list(record) if isinstance(record, list) else [record]
        created = None

        # No catch-all: if the rules cannot be evaluated or the request cannot be created, the
        # save fails. It used to log a warning and return — the record was saved with no
        # approval requirement, and the blocking checks then found nothing pending: the control
        # bypassed in silence.
        ApprovalRule = get_model("ApprovalRule")
        ApprovalRequest = get_model("ApprovalRequest")

        for rec in records:
            model_name = rec.__class__.__name__

            # Check if there's already a pending request
            existing = await ApprovalRequest.filter(
                model=model_name, record_id=rec.id, state="Pending"
            ).exists()

            if existing:
                continue

            # Get active rules for this model
            rules = (
                await ApprovalRule.filter(model__model=model_name, active=True)
                .prefetch_related("levels", "company")
                .all()
            )

            for rule in rules:
                # Check company scope
                if rule.company:
                    if "company" in rec._fields:
                        await rec.fetch_related("company")
                        if rec.company and rec.company.id != rule.company.id:
                            continue

                # Check if trigger condition matches. The first rule that applies decides.
                if await self.check_rule_applies(rule, rec):
                    if not await self._approval_stands(rule, rec, model_name):
                        created = await ApprovalRequest.create_for_record(rec, rule)
                    break

        return created

    async def _approval_stands(self, rule, record, model_name) -> bool:
        """Whether the record's latest decision under this rule is an approval that still
        covers it. Saving an approved record asks again only when a field the approval was
        about changed (`ApprovalRule.material_fields`) — fixing a typo in the notes of an
        approved order is not a new decision. A rejected or cancelled request never stands:
        editing the record after a rejection is how it is resubmitted."""
        ApprovalRequest = get_model("ApprovalRequest")
        latest = await (
            ApprovalRequest.filter(
                model=model_name, record_id=record.id, rule=rule.id,
                state__in=["Approved", "Rejected", "Cancelled"],
            )
            .order_by("id DESC")
            .first()
        )
        if latest is None or latest.state != "Approved":
            return False
        return await rule.approval_still_stands(record, latest.approved_values)

    async def check_rule_applies(self, rule, record) -> bool:
        """
        Check if an approval rule's trigger condition matches a record.
        Override this method to add custom logic before/after the standard check.
        """
        return await rule.check_applies(record)

    async def evaluate_filter_group(self, filter_group: dict, record) -> bool:
        """
        Evaluate a FilterGroup JSON structure against a record.
        Override to customize filter evaluation.
        """
        from fullfinity.engine.filter_utils import evaluate_filter_group

        return await evaluate_filter_group(filter_group, record)

    async def is_action_blocked_by_approval(self, record, method_name: str) -> dict:
        """
        Check if an action method is blocked by a pending approval.

        Returns dict with: blocked, message, request_id

        Note: Approvers at the current level are NOT blocked - they can perform
        the action as part of their approval workflow.

        An error here RAISES — it never answers "not blocked". This is the control itself: it
        used to swallow any exception and fall through to `{"blocked": False}`, so a document
        waiting on sign-off could be confirmed or posted by anyone whenever the check broke.
        """
        env = env_ctx.get()
        ApprovalRequest = get_model("ApprovalRequest")
        model_name = record.__class__.__name__

        pending = (
            await ApprovalRequest.filter(model=model_name, record_id=record.id, state="Pending")
            .prefetch_related("rule", "current_level")
            .first()
        )
        if not pending or not pending.rule:
            return {"blocked": False}

        if method_name not in (pending.rule.blocking_actions or []):
            return {"blocked": False}

        if await self._user_may_act_on_pending(pending, env.user, record):
            return {"blocked": False}

        level_name = pending.current_level.name if pending.current_level else "approval"
        return {
            "blocked": True,
            "message": t("This action is blocked pending {level}.", level=level_name),
            "request_id": pending.id,
        }

    async def _user_may_act_on_pending(self, pending, user, record) -> bool:
        """An approver at the request's current level, or an approvals administrator.

        No user (a scheduled job, an install hook) is "not an approver" — answered here rather
        than crashing on `user.id`, which the old catch-all turned into "not blocked". The record
        is passed so a per-record approver (a rule's approver field) is recognised too.
        """
        if not user:
            return False
        if pending.current_level:
            approvers = await pending.current_level.get_eligible_approvers(record)
            if user.id in [a.id for a in approvers]:
                return True
        return await self._is_user_approvals_admin(user)

    async def check_approval_edit_restriction(self, record, user) -> dict:
        """
        Check if editing is restricted for a record due to pending approval.

        Returns dict with: blocked, message

        Raises on error rather than answering "not blocked" (see is_action_blocked_by_approval).
        """
        ApprovalRequest = get_model("ApprovalRequest")
        model_name = record.__class__.__name__

        pending = (
            await ApprovalRequest.filter(model=model_name, record_id=record.id, state="Pending")
            .prefetch_related("rule", "current_level", "requestor")
            .first()
        )
        if not pending or not pending.rule:
            return {"blocked": False}
        if not pending.rule.block_edit:
            return {"blocked": False}

        if await self._user_may_act_on_pending(pending, user, record):
            return {"blocked": False}

        # The requestor may still edit their own request, when the rule allows it.
        if user and pending.rule.allow_requestor_edit and pending.requestor:
            if pending.requestor.id == user.id:
                return {"blocked": False}

        level_name = pending.current_level.name if pending.current_level else "approval"
        return {
            "blocked": True,
            "message": t("Editing is blocked pending {level}. Only approvers can edit.",
                         level=level_name),
        }

    async def check_approval_delete_restriction(self, record) -> dict:
        """
        Check if deletion is restricted for a record due to pending approval.

        Returns dict with: blocked, message

        Raises on error rather than answering "not blocked" (see is_action_blocked_by_approval).
        """
        ApprovalRequest = get_model("ApprovalRequest")
        model_name = record.__class__.__name__

        if await ApprovalRequest.filter(model=model_name, record_id=record.id, state="Pending").exists():
            return {
                "blocked": True,
                "message": t("Cannot delete record with pending approval. Cancel the approval request first."),
            }
        return {"blocked": False}

    async def cleanup_approval_requests(self, record):
        """
        Clean up approval requests when a record is deleted.
        Should be called after checking that deletion is allowed.

        Raises on error: the delete it belongs to fails with it. Swallowed, the record was gone
        and its requests stayed — pending ones sitting in approvers' queues pointing at nothing.
        """
        ApprovalRequest = get_model("ApprovalRequest")
        model_name = record.__class__.__name__
        await ApprovalRequest.filter(model=model_name, record_id=record.id).delete()

    async def has_approval_rules_for_model(self, model_name: str) -> bool:
        """Check if any active approval rules exist for a model."""
        env = env_ctx.get()

        try:
            ApprovalRule = get_model("ApprovalRule")
            return await ApprovalRule.filter(model__model=model_name, active=True).exists()
        except Exception:
            return False

    async def get_model_approval_metadata(self, model_name: str) -> dict:
        """
        Get approval metadata for a model (for action builder).
        Returns info needed by frontend to enable approval features.
        """
        has_rules = await self.has_approval_rules_for_model(model_name)

        return {
            "approvable": has_rules,
            "approval_fields": [
                "approval_state",
                "approval_request_id",
                "awaiting_approval",
                "can_current_user_approve",
                "can_current_user_reject",
                "can_current_user_cancel",
                "approval_level_name",
            ]
            if has_rules
            else [],
        }

    # Private helper methods

    def _default_approval_data(self) -> dict:
        """Return default approval data structure."""
        return {
            "approval_state": "None",
            "approval_request_id": None,
            "awaiting_approval": False,
            "can_current_user_approve": False,
            "can_current_user_reject": False,
            "can_current_user_cancel": False,
            "approval_level_name": "",
        }

    async def _is_user_approvals_admin(self, user) -> bool:
        """Check if a user is an approvals administrator.

        NO USER is a legitimate state, not a failure: a scheduled job, an install hook and a
        public portal request all run with nobody acting. The honest answer is "cannot
        approve" — returned here rather than left to crash on `user.groups` further down.
        """
        if not user:
            return False
        admin_group = await get_model("Group").filter(module="approvals", name="Administrator").first()
        if not admin_group:
            return False
        await user.fetch_related("groups")
        return admin_group in (user.groups or [])

    async def _can_user_approve_request(self, request, user) -> bool:
        """Check if a user can approve a specific request."""
        if not user:
            return False  # nobody is acting — see _is_user_approvals_admin
        # Check if user is approvals admin
        if await self._is_user_approvals_admin(user):
            return True

        # Check if user is eligible approver at current level
        if request.current_level:
            approvers = await request.current_level.get_eligible_approvers()
            return user.id in [a.id for a in approvers]

        return False

    async def _can_user_cancel_request(self, request, user) -> bool:
        """Check if a user can cancel a specific request."""
        if not user:
            return False  # nobody is acting — see _is_user_approvals_admin
        # Approvals admin can always cancel
        if await self._is_user_approvals_admin(user):
            return True

        # Check if requestor can cancel
        if request.rule and request.requestor:
            if request.rule.allow_requestor_cancel and request.requestor.id == user.id:
                return True

        return False
