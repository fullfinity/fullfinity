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

from fullfinity.engine.base import Model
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

        try:
            ApprovalRequest = get_model("ApprovalRequest")
            model_name = record.__class__.__name__

            # Get pending request
            pending = (
                await ApprovalRequest.filter(model=model_name, record_id=record.id, state="Pending")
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

            # Check for most recent completed request
            latest = (
                await ApprovalRequest.filter(model=model_name, record_id=record.id, state__in=["Approved", "Rejected"])
                .order_by("create_date DESC")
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
            return self._default_approval_data()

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

        try:
            ApprovalRequest = get_model("ApprovalRequest")
            record_ids = list(records)

            # Get all pending requests for these records
            pending_requests = (
                await ApprovalRequest.filter(model=model_name, record_id__in=record_ids, state="Pending")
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
                completed_requests = (
                    await ApprovalRequest.filter(
                        model=model_name, record_id__in=non_pending_ids, state__in=["Approved", "Rejected"]
                    )
                    .order_by("create_date DESC")
                    .all()
                )

            # Map completed requests to record IDs (only keep most recent per record)
            completed_by_record = {}
            for req in completed_requests:
                if req.record_id not in completed_by_record:
                    completed_by_record[req.record_id] = req

            # Build result
            for record_id in record_ids:
                if record_id in pending_by_record:
                    pending = pending_by_record[record_id]
                    can_approve = await self._can_user_approve_request(pending, env.user)
                    can_cancel = await self._can_user_cancel_request(pending, env.user)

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
            pass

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

        try:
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

                    # Check if trigger condition matches
                    if await self.check_rule_applies(rule, rec):
                        # Create approval request
                        created = await ApprovalRequest.create_for_record(rec, rule)
                        break

        except Exception as e:
            logger.warning(f"Error checking approval rules: {e}")

        return created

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
        """
        env = env_ctx.get()

        try:
            ApprovalRequest = get_model("ApprovalRequest")
            model_name = record.__class__.__name__

            # Get pending request
            pending = (
                await ApprovalRequest.filter(model=model_name, record_id=record.id, state="Pending")
                .prefetch_related("rule", "current_level")
                .first()
            )

            if not pending or not pending.rule:
                return {"blocked": False}

            # Check if this action is in the blocking list
            blocking_actions = pending.rule.blocking_actions or []
            if method_name in blocking_actions:
                # Check if current user is an approver at current level
                user = env.user
                if pending.current_level:
                    approvers = await pending.current_level.get_eligible_approvers()
                    if user.id in [a.id for a in approvers]:
                        # User is an approver - not blocked
                        return {"blocked": False}

                # Check if user is approvals admin
                if await self._is_user_approvals_admin(user):
                    return {"blocked": False}

                level_name = pending.current_level.name if pending.current_level else "approval"
                return {
                    "blocked": True,
                    "message": f"This action is blocked pending {level_name}.",
                    "request_id": pending.id,
                }

        except Exception:
            pass

        return {"blocked": False}

    async def check_approval_edit_restriction(self, record, user) -> dict:
        """
        Check if editing is restricted for a record due to pending approval.

        Returns dict with: blocked, message
        """
        env = env_ctx.get()

        try:
            ApprovalRequest = get_model("ApprovalRequest")
            model_name = record.__class__.__name__

            # Get pending request
            pending = (
                await ApprovalRequest.filter(model=model_name, record_id=record.id, state="Pending")
                .prefetch_related("rule", "current_level", "requestor")
                .first()
            )

            if not pending or not pending.rule:
                return {"blocked": False}

            # Check if edit blocking is enabled
            if not pending.rule.block_edit:
                return {"blocked": False}

            # Check if user is an approver at current level (they can edit)
            if pending.current_level:
                approvers = await pending.current_level.get_eligible_approvers()
                if user.id in [a.id for a in approvers]:
                    return {"blocked": False}

            # Check if user is approvals admin
            if await self._is_user_approvals_admin(user):
                return {"blocked": False}

            # Check if requestor can edit
            if pending.rule.allow_requestor_edit and pending.requestor:
                if pending.requestor.id == user.id:
                    return {"blocked": False}

            # Blocked
            level_name = pending.current_level.name if pending.current_level else "approval"
            return {
                "blocked": True,
                "message": f"Editing is blocked pending {level_name}. Only approvers can edit.",
            }

        except Exception:
            pass

        return {"blocked": False}

    async def check_approval_delete_restriction(self, record) -> dict:
        """
        Check if deletion is restricted for a record due to pending approval.

        Returns dict with: blocked, message
        """
        env = env_ctx.get()

        try:
            ApprovalRequest = get_model("ApprovalRequest")
            model_name = record.__class__.__name__

            # Check for pending approval
            pending = await ApprovalRequest.filter(model=model_name, record_id=record.id, state="Pending").exists()

            if pending:
                return {
                    "blocked": True,
                    "message": "Cannot delete record with pending approval. Cancel the approval request first.",
                }

        except Exception:
            pass

        return {"blocked": False}

    async def cleanup_approval_requests(self, record):
        """
        Clean up approval requests when a record is deleted.
        Should be called after checking that deletion is allowed.
        """
        env = env_ctx.get()

        try:
            ApprovalRequest = get_model("ApprovalRequest")
            model_name = record.__class__.__name__

            # Delete all approval requests for this record
            await ApprovalRequest.filter(model=model_name, record_id=record.id).delete()

        except Exception:
            pass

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
        """Check if a user is an approvals administrator."""
        env = env_ctx.get()
        try:
            admin_group = await get_model("Group").filter(module="approvals", name="Administrator").first()

            if admin_group:
                await user.fetch_related("groups")
                return admin_group in (user.groups or [])
        except Exception:
            pass
        return False

    async def _can_user_approve_request(self, request, user) -> bool:
        """Check if a user can approve a specific request."""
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
        # Approvals admin can always cancel
        if await self._is_user_approvals_admin(user):
            return True

        # Check if requestor can cancel
        if request.rule and request.requestor:
            if request.rule.allow_requestor_cancel and request.requestor.id == user.id:
                return True

        return False
