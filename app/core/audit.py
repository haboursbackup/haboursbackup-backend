"""
Immutable audit logging system.
Every significant action writes to audit.logs via the service role connection.
The audit.logs table has a DB-level trigger preventing UPDATE/DELETE.
"""
from __future__ import annotations

from enum import StrEnum
from typing import Any
from uuid import UUID

import asyncpg


class AuditAction(StrEnum):
    # ── Auth ──────────────────────────────────────────────────────────────────
    AUTH_SIGNUP             = "auth.signup"
    AUTH_LOGIN              = "auth.login"
    AUTH_LOGOUT             = "auth.logout"
    AUTH_ROLE_ADDED         = "auth.role_added"
    AUTH_ROLE_CHANGED       = "auth.role_changed"
    AUTH_ACCOUNT_DEACTIVATED  = "auth.account_deactivated"
    AUTH_USER_REACTIVATED     = "auth.user_reactivated"
    AUTH_FAILED_PERMISSION    = "auth.failed_permission_check"
    AUTH_UNAUTHORIZED_ACCESS  = "auth.unauthorized_access"
    AUTH_PASSWORD_CHANGE      = "auth.password_change"
    AUTH_ACCOUNT_APPROVED     = "auth.account_approved"
    AUTH_ACCOUNT_REJECTED     = "auth.account_rejected"
    AUTH_ACCOUNT_BANNED       = "auth.account_banned"

    # ── Products ──────────────────────────────────────────────────────────────
    PRODUCT_CREATED         = "product.created"
    PRODUCT_UPDATED         = "product.updated"
    PRODUCT_SUBMITTED       = "product.submitted_for_verification"
    PRODUCT_RESUBMITTED     = "product.resubmitted"
    PRODUCT_APPROVED        = "product.approved"
    PRODUCT_REJECTED        = "product.rejected"
    PRODUCT_PERMANENTLY_REJECTED = "product.permanently_rejected"
    PRODUCT_DELISTED        = "product.delisted"
    PRODUCT_RELISTED        = "product.relisted"

    # ── Verification ──────────────────────────────────────────────────────────
    VERIFICATION_AGENT_ASSIGNED = "verification.agent_assigned"
    VERIFICATION_STATUS_UPDATED = "verification.status_updated"
    VERIFICATION_REPORT_SUBMITTED = "verification.report_submitted"
    VERIFICATION_EVIDENCE_UPLOADED = "verification.evidence_uploaded"

    # ── KYC ───────────────────────────────────────────────────────────────────
    KYC_SUBMISSION_STARTED      = "kyc.submission_started"
    KYC_DOCUMENT_UPLOADED       = "kyc.document_uploaded"
    KYC_DOCUMENT_DELETED        = "kyc.document_deleted"
    KYC_SUBMITTED               = "kyc.submitted"
    KYC_AGENT_ASSIGNED          = "kyc.agent_assigned"
    KYC_ASSIGNMENT_UPDATED      = "kyc.assignment_updated"
    KYC_AGENT_REVIEW_SUBMITTED  = "kyc.agent_review_submitted"
    KYC_APPROVED                = "kyc.approved"
    KYC_REJECTED                = "kyc.rejected"
    KYC_RESUBMISSION_REQUESTED  = "kyc.resubmission_requested"
    KYC_RESUBMISSION_STARTED    = "kyc.resubmission_started"
    KYC_EXPIRED                 = "kyc.expired"
    KYC_ADMIN_OVERRIDE          = "kyc.admin_override"
    KYC_DOCUMENT_TYPE_CREATED   = "kyc.document_type_created"
    KYC_DOCUMENT_TYPE_UPDATED   = "kyc.document_type_updated"

    # ── Purchase ──────────────────────────────────────────────────────────────
    PURCHASE_REQUEST_CREATED  = "purchase.request_created"
    PURCHASE_AGENT_ASSIGNED   = "purchase.agent_assigned"
    PURCHASE_STATUS_UPDATED   = "purchase.status_updated"
    PURCHASE_CANCELLED        = "purchase.cancelled"

    # ── Auctions ──────────────────────────────────────────────────────────────
    AUCTION_CREATED              = "auction.created"
    AUCTION_SCHEDULED            = "auction.scheduled"
    AUCTION_BID_PLACED           = "auction.bid_placed"
    AUCTION_EXTENDED             = "auction.auto_extended"
    AUCTION_CLOSED               = "auction.closed"
    AUCTION_WINNER_DECLARED      = "auction.winner_declared"
    AUCTION_WINNER_APPROVED      = "auction.winner_approved"
    AUCTION_WINNER_REJECTED      = "auction.winner_rejected"
    AUCTION_CONVERTED            = "auction.converted_to_deal"
    AUCTION_CANCELLED            = "auction.cancelled"
    AUCTION_FAILED_NO_BIDS       = "auction.failed_no_bids"
    AUCTION_FAILED_RESERVE       = "auction.failed_reserve_not_met"

    # ── Finance ───────────────────────────────────────────────────────────────
    FINANCE_REQUEST_CREATED       = "finance.request_created"
    FINANCE_DOCUMENTS_UPLOADED    = "finance.documents_uploaded"
    FINANCE_ADMIN_APPROVED        = "finance.admin_approved"
    FINANCE_ADMIN_REJECTED        = "finance.admin_rejected"
    FINANCE_TERMS_CONFIGURED      = "finance.terms_configured"
    FINANCE_FINANCE_ADMIN_APPROVED= "finance.finance_admin_approved"
    FINANCE_FINANCE_ADMIN_REJECTED= "finance.finance_admin_rejected"
    FINANCE_AGREEMENT_CREATED     = "finance.agreement_created"
    FINANCE_PORTAL_PROVISIONED    = "finance.portal_provisioned"
    FINANCE_PORTAL_ACCESSED       = "finance.portal_accessed"
    FINANCE_PORTAL_UNAUTHORIZED   = "finance.portal_unauthorized_access"
    FINANCE_REQUEST_EXPIRED       = "finance.request_expired"

    # ── Transactions ──────────────────────────────────────────────────────────
    TRANSACTION_RECORDED    = "transaction.recorded"
    TRANSACTION_VERIFIED    = "transaction.verified"
    PAYMENT_RECORDED        = "payment.recorded"
    PAYMENT_VERIFIED        = "payment.verified"
    PAYMENT_DISPUTED        = "payment.disputed"

    # ── Exchange Rates ────────────────────────────────────────────────────────
    EXCHANGE_RATE_UPDATED   = "exchange_rate.updated"

    # ── Audit ─────────────────────────────────────────────────────────────────
    HASH_CHAIN_VERIFIED     = "audit.hash_chain_verified"
    HASH_CHAIN_INTEGRITY_FAILURE = "audit.hash_chain_integrity_failure"

    # ── KYC Document Retention ────────────────────────────────────────────────
    KYC_DOCUMENTS_DELETED   = "kyc.documents_deleted_retention_expired"

    # ── Documents (Phase 10) ──────────────────────────────────────────────────
    DOCUMENT_UPLOADED           = "document.uploaded"
    DOCUMENT_UPDATED            = "document.updated"
    DOCUMENT_DELETED            = "document.deleted"
    DOCUMENT_DOWNLOADED         = "document.downloaded"
    DOCUMENT_ACKNOWLEDGED       = "document.acknowledged"
    INVOICE_GENERATED           = "invoice.generated"
    INVOICE_ISSUED              = "invoice.issued"
    INVOICE_VOIDED              = "invoice.voided"
    INVOICE_DOWNLOADED          = "invoice.downloaded"

    # ── Payment Lifecycle (Phase 9) ───────────────────────────────────────────
    PAYMENT_SCHEDULE_CREATED    = "payment.schedule_created"
    PAYMENT_SCHEDULE_DELETED    = "payment.schedule_deleted"
    PAYMENT_EVIDENCE_SUBMITTED  = "payment.evidence_submitted"
    PAYMENT_EVIDENCE_UPLOADED   = "payment.evidence_file_uploaded"
    PAYMENT_RECORD_VERIFIED     = "payment.record_verified"
    PAYMENT_RECORD_REJECTED     = "payment.record_rejected"
    PAYMENT_ITEM_WAIVED         = "payment.item_waived"
    PAYMENT_DEAL_COMPLETED      = "payment.deal_auto_completed"

    # ── Deal Lifecycle ────────────────────────────────────────────────────────
    DEAL_CREATED                = "deal.created"
    DEAL_TERMS_UPDATED          = "deal.terms_updated"
    DEAL_SECOND_APPROVED        = "deal.second_approved"
    DEAL_OFFER_SENT             = "deal.offer_sent"
    DEAL_OTP_REQUESTED          = "deal.otp_requested"
    DEAL_OTP_FAILED             = "deal.otp_failed"
    DEAL_OTP_LOCKED             = "deal.otp_locked"
    DEAL_ACCEPTED               = "deal.accepted"
    DEAL_PORTAL_VIEWED          = "deal.portal_viewed"
    DEAL_PAYMENT_RECORDED       = "deal.payment_recorded"
    DEAL_PAYMENT_VERIFIED       = "deal.payment_verified"
    DEAL_PAYMENT_DISPUTED       = "deal.payment_disputed"
    DEAL_FINANCING_ACTIVATED    = "deal.financing_activated"
    DEAL_COMPLETED              = "deal.completed"
    DEAL_INSTALLMENT_WAIVED     = "deal.installment_waived"
    DEAL_INSTALLMENT_OVERDUE    = "deal.installment_overdue"
    DEAL_CANCELLED              = "deal.cancelled"
    DEAL_DEFAULTED              = "deal.defaulted"
    DEAL_MANUAL_REMINDER_SENT   = "deal.manual_reminder_sent"
    DEAL_EXPIRED                = "deal.offer_expired"

    # ── Deal Config ───────────────────────────────────────────────────────────
    PAYMENT_ACCOUNT_CREATED     = "deal.payment_account_created"
    PAYMENT_ACCOUNT_UPDATED     = "deal.payment_account_updated"
    PAYMENT_ACCOUNT_DEACTIVATED = "deal.payment_account_deactivated"
    RATE_SCHEDULE_CREATED       = "deal.rate_schedule_created"
    RATE_SCHEDULE_UPDATED       = "deal.rate_schedule_updated"
    CREDIT_PROFILE_SET          = "deal.buyer_credit_profile_set"


# C9: critical actions must NOT silently lose their audit row.
# For these, audit failure re-raises and the business operation rolls back.
CRITICAL_AUDIT_ACTIONS: frozenset[str] = frozenset({
    "kyc.approved",
    "kyc.rejected",
    "kyc.admin_override",
    "auth.role_added",
    "auth.role_changed",
    "auth.account_deactivated",
    "payment.record_verified",
    "payment.item_waived",
    "payment.schedule_created",
    "payment.deal_auto_completed",
    "deal.created",
    "deal.cancelled",
    "deal.second_approved",
    "deal.accepted",
    "deal.payment_verified",
    "deal.completed",
    "deal.defaulted",
    "auction.winner_approved",
    "auction.winner_rejected",
    "auction.converted_to_deal",
    "deal.buyer_credit_profile_set",
})


async def write_audit_log(
    db: asyncpg.Connection,
    *,
    actor_id: UUID | str | None,
    actor_roles: list[str],
    action: AuditAction | str,
    resource_type: str,
    resource_id: str | None = None,
    old_state: dict[str, Any] | None = None,
    new_state: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """
    Writes a single audit log entry. The DB trigger prevents UPDATE/DELETE.

    C9: For actions in CRITICAL_AUDIT_ACTIONS, a write failure re-raises so the
    caller's transaction rolls back. For non-critical actions, the failure is
    logged + reported to Sentry but does not block the primary operation.
    """
    import logging
    try:
        await db.execute(
            """
            INSERT INTO audit.logs
                (actor_id, actor_roles, action, resource_type, resource_id,
                 old_state, new_state, metadata)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            str(actor_id) if actor_id else None,
            actor_roles,
            str(action),
            resource_type,
            resource_id,
            old_state,
            new_state,
            metadata,
        )
    except Exception as exc:
        action_str = str(action)
        logging.getLogger("audit").error(
            "AUDIT LOG WRITE FAILED: action=%s resource=%s/%s error=%s",
            action_str, resource_type, resource_id, exc,
        )
        # Best-effort Sentry capture if configured
        try:
            import sentry_sdk
            sentry_sdk.capture_message(
                f"Audit log write failed for action={action_str}",
                level="error",
                extras={
                    "action": action_str,
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "actor_id": str(actor_id) if actor_id else None,
                    "error": str(exc),
                },
            )
        except Exception:
            pass

        if action_str in CRITICAL_AUDIT_ACTIONS:
            # Re-raise: caller's transaction will roll back, returning 5xx to the
            # client. Better to 503 than to silently lose a high-value audit row.
            raise
