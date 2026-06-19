"""
Tests for the C1-C9 pre-launch hardening work.

These exercise pure logic (signatures, hashing, schema rejection, audit
re-raise) — no live DB or Supabase calls required. Database-touching paths
are exercised with an asyncpg connection stub.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

# C1 ── AT webhook signature ─────────────────────────────────────────────────


class TestWebhookSignature:
    def setup_method(self):
        self._prev_secret = os.environ.get("AT_WEBHOOK_SECRET")
        os.environ["AT_WEBHOOK_SECRET"] = "test-secret-deadbeef" * 2
        import importlib
        import app.config
        importlib.reload(app.config)
        import app.core.webhook_sig
        importlib.reload(app.core.webhook_sig)
        self.mod = app.core.webhook_sig

    def teardown_method(self):
        # Restore the prior value rather than wiping — other test files rely on
        # the secret being set so their HTTP-level webhook attacks return 401
        # instead of 503 fail-closed.
        if self._prev_secret is None:
            os.environ.pop("AT_WEBHOOK_SECRET", None)
        else:
            os.environ["AT_WEBHOOK_SECRET"] = self._prev_secret
        import importlib
        import app.config
        importlib.reload(app.config)
        import app.core.webhook_sig
        importlib.reload(app.core.webhook_sig)

    def test_matching_sig_passes(self):
        payload = self.mod.build_signed_params([("call_id", "abc"), ("buyer_phone", "+234800")])
        sig = self.mod.sign_callback(payload)
        # Must not raise
        self.mod.verify_callback_sig(payload, sig)

    def test_tampered_sig_rejected(self):
        payload = self.mod.build_signed_params([("call_id", "abc")])
        sig = self.mod.sign_callback(payload)
        tampered = sig[:-1] + ("0" if sig[-1] != "0" else "1")
        with pytest.raises(HTTPException) as exc:
            self.mod.verify_callback_sig(payload, tampered)
        assert exc.value.status_code == 401

    def test_missing_sig_rejected(self):
        payload = self.mod.build_signed_params([("call_id", "abc")])
        with pytest.raises(HTTPException) as exc:
            self.mod.verify_callback_sig(payload, None)
        assert exc.value.status_code == 401

    def test_different_payload_rejected(self):
        sig = self.mod.sign_callback("call_id=abc")
        with pytest.raises(HTTPException) as exc:
            self.mod.verify_callback_sig("call_id=xyz", sig)
        assert exc.value.status_code == 401

    def test_build_signed_params_is_canonical(self):
        a = self.mod.build_signed_params([("k1", "v1"), ("k2", "v2")])
        assert a == "k1=v1|k2=v2"

    def test_fail_closed_in_production(self):
        # Wipe the secret and force prod mode → verifier must refuse
        os.environ["AT_WEBHOOK_SECRET"] = ""
        os.environ["ENVIRONMENT"] = "production"
        import importlib
        import app.config
        importlib.reload(app.config)
        import app.core.webhook_sig
        importlib.reload(app.core.webhook_sig)
        with pytest.raises(HTTPException) as exc:
            app.core.webhook_sig.verify_callback_sig("x=1", "any")
        assert exc.value.status_code == 503
        # Restore dev mode for subsequent tests
        os.environ["ENVIRONMENT"] = "development"


# C2 ── InitiateCallRequest forbids buyer_phone ─────────────────────────────


class TestKycInitiateCallSchema:
    def test_rejects_buyer_phone_in_body(self):
        from app.routers.kyc.agent import InitiateCallRequest

        with pytest.raises(Exception) as exc:
            InitiateCallRequest(buyer_phone="+2348012345678")
        # Pydantic v2 ValidationError; message contains 'extra' or 'forbidden'
        assert "extra" in str(exc.value).lower() or "forbidden" in str(exc.value).lower()

    def test_empty_body_accepted(self):
        from app.routers.kyc.agent import InitiateCallRequest
        # Must be constructable with no fields
        InitiateCallRequest()


# C3 ── Buyer payment validation ────────────────────────────────────────────


@pytest.mark.asyncio
class TestPaymentValidation:
    """
    Drives buyer_submit_payment directly with a stubbed DB connection.
    Asserts: currency mismatch, underpayment, and duplicate bank_reference
    all raise HTTP 4xx before any INSERT runs.
    """

    @pytest.fixture
    def stub_db_and_body(self):
        from app.schemas.payments import SubmitPaymentRecord

        deal_row = {
            "id": "11111111-1111-1111-1111-111111111111",
            "status": "payment_pending",
            "total_price": Decimal("1000.00"),
            "currency": "USD",
            "buyer_id": "22222222-2222-2222-2222-222222222222",
        }
        item_row = {
            "id": "33333333-3333-3333-3333-333333333333",
            "deal_id": deal_row["id"],
            "amount": Decimal("1000.00"),
            "currency": "USD",
            "status": "pending",
        }

        db = MagicMock()
        db.fetchrow = AsyncMock()
        db.fetchval = AsyncMock(return_value=None)  # no duplicate by default
        db.fetch = AsyncMock(return_value=[])
        db.execute = AsyncMock()
        db.transaction = MagicMock()
        # Async context manager for transaction()
        tx_cm = AsyncMock()
        tx_cm.__aenter__ = AsyncMock(return_value=tx_cm)
        tx_cm.__aexit__ = AsyncMock(return_value=False)
        db.transaction.return_value = tx_cm

        # First fetchrow = deal, second fetchrow = item
        db.fetchrow.side_effect = [deal_row, item_row]

        valid_body = SubmitPaymentRecord(
            amount_paid=Decimal("1000.00"),
            currency="USD",
            payment_method="bank_transfer",
            payment_date="2026-05-26",
            bank_reference="REF-001",
        )

        buyer = {"id": deal_row["buyer_id"], "roles": ["buyer"]}
        return db, item_row, deal_row, buyer, valid_body

    async def test_currency_mismatch_rejected(self, stub_db_and_body):
        from app.services.payment_service import buyer_submit_payment
        from app.schemas.payments import SubmitPaymentRecord

        db, item, deal, buyer, _ = stub_db_and_body
        bad_body = SubmitPaymentRecord(
            amount_paid=Decimal("1000.00"),
            currency="NGN",
            payment_method="bank_transfer",
            payment_date="2026-05-26",
        )
        with pytest.raises(HTTPException) as exc:
            await buyer_submit_payment(db, deal["id"], item["id"], bad_body, buyer)
        assert exc.value.status_code == 422
        assert "currency" in exc.value.detail.lower()

    async def test_underpayment_rejected(self, stub_db_and_body):
        from app.services.payment_service import buyer_submit_payment
        from app.schemas.payments import SubmitPaymentRecord

        db, item, deal, buyer, _ = stub_db_and_body
        underpay = SubmitPaymentRecord(
            amount_paid=Decimal("1.00"),  # huge underpayment
            currency="USD",
            payment_method="bank_transfer",
            payment_date="2026-05-26",
        )
        with pytest.raises(HTTPException) as exc:
            await buyer_submit_payment(db, deal["id"], item["id"], underpay, buyer)
        assert exc.value.status_code == 422
        assert "less than" in exc.value.detail.lower()

    async def test_duplicate_bank_reference_rejected(self, stub_db_and_body):
        from app.services.payment_service import buyer_submit_payment

        db, item, deal, buyer, body = stub_db_and_body
        db.fetchval = AsyncMock(return_value=1)  # simulate prior record with same ref
        with pytest.raises(HTTPException) as exc:
            await buyer_submit_payment(db, deal["id"], item["id"], body, buyer)
        assert exc.value.status_code == 409
        assert "reference" in exc.value.detail.lower()


# C4 ── Account lockout ─────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestLockout:
    async def test_assert_not_locked_passes_when_unlocked(self):
        from app.core.lockout import assert_not_locked

        db = MagicMock()
        db.fetchrow = AsyncMock(return_value=None)
        # Should not raise
        await assert_not_locked(db, "user@example.com")

    async def test_assert_not_locked_passes_when_lock_expired(self):
        from app.core.lockout import assert_not_locked

        past = datetime.now(timezone.utc) - timedelta(minutes=5)
        db = MagicMock()
        db.fetchrow = AsyncMock(return_value={"locked_until": past})
        await assert_not_locked(db, "user@example.com")

    async def test_assert_not_locked_raises_when_locked(self):
        from app.core.lockout import assert_not_locked

        future = datetime.now(timezone.utc) + timedelta(minutes=20)
        db = MagicMock()
        db.fetchrow = AsyncMock(return_value={"locked_until": future})
        with pytest.raises(HTTPException) as exc:
            await assert_not_locked(db, "user@example.com")
        assert exc.value.status_code == 429
        assert "Retry-After" in exc.value.headers

    async def test_email_hash_is_lowercase_normalised(self):
        from app.core.lockout import _hash_email

        assert _hash_email("Foo@Bar.com") == _hash_email("foo@bar.com")
        assert _hash_email("  foo@bar.com  ") == _hash_email("foo@bar.com")


# C5 ── Phone OTP hashing ───────────────────────────────────────────────────


class TestOtpHashing:
    def test_hash_is_sha256_hex(self):
        from app.services.sms_service import _hash_code

        h = _hash_code("123456")
        assert len(h) == 64  # SHA-256 hex
        assert all(c in "0123456789abcdef" for c in h)

    def test_hash_strips_whitespace(self):
        from app.services.sms_service import _hash_code
        assert _hash_code("123456") == _hash_code("  123456  ")

    def test_hash_is_deterministic(self):
        from app.services.sms_service import _hash_code
        assert _hash_code("abcdef") == _hash_code("abcdef")

    def test_hash_distinguishes_codes(self):
        from app.services.sms_service import _hash_code
        assert _hash_code("123456") != _hash_code("123457")


# C6 ── Staff invite refuses to send without an https link ──────────────────


@pytest.mark.asyncio
class TestStaffInvite:
    async def test_refuses_empty_invite_link(self):
        from app.services import notification_service

        ok = await notification_service.send_staff_welcome(
            staff_email="x@y.com",
            staff_name="X",
            role_label="KYC Agent",
            invite_link="",
            invited_by_name="Admin",
        )
        assert ok is False

    async def test_refuses_non_https_invite_link(self):
        from app.services import notification_service

        ok = await notification_service.send_staff_welcome(
            staff_email="x@y.com",
            staff_name="X",
            role_label="KYC Agent",
            invite_link="not-a-url",
            invited_by_name="Admin",
        )
        assert ok is False

    async def test_signature_does_not_accept_temp_password(self):
        import inspect
        from app.services.notification_service import send_staff_welcome
        sig = inspect.signature(send_staff_welcome)
        assert "temp_password" not in sig.parameters


# C9 ── Critical audit-log failure re-raises ─────────────────────────────────


@pytest.mark.asyncio
class TestAuditReraise:
    async def test_critical_action_reraises_on_db_failure(self):
        from app.core.audit import write_audit_log, AuditAction

        db = MagicMock()
        db.execute = AsyncMock(side_effect=RuntimeError("simulated DB down"))

        with pytest.raises(RuntimeError):
            await write_audit_log(
                db,
                actor_id=None,
                actor_roles=[],
                action=AuditAction.KYC_APPROVED,  # in CRITICAL_AUDIT_ACTIONS
                resource_type="kyc_submission",
            )

    async def test_non_critical_action_swallows_db_failure(self):
        from app.core.audit import write_audit_log, AuditAction

        db = MagicMock()
        db.execute = AsyncMock(side_effect=RuntimeError("simulated DB down"))

        # Must not raise — auth.logout is not in CRITICAL_AUDIT_ACTIONS
        await write_audit_log(
            db,
            actor_id=None,
            actor_roles=[],
            action=AuditAction.AUTH_LOGOUT,
            resource_type="session",
        )

    def test_critical_set_covers_expected_actions(self):
        from app.core.audit import CRITICAL_AUDIT_ACTIONS

        # Sanity: high-value actions must be in the critical set
        for expected in [
            "kyc.approved",
            "payment.record_verified",
            "deal.created",
            "deal.completed",
            "auth.role_added",
        ]:
            assert expected in CRITICAL_AUDIT_ACTIONS


# Rate-limit AUTH_LIMIT exposed and applied ─────────────────────────────────


class TestRateLimitConfig:
    def test_auth_limit_includes_per_minute(self):
        from app.core.rate_limit import AUTH_LIMIT
        assert "/minute" in AUTH_LIMIT

    def test_kyc_otp_paths_in_auth_bucket(self):
        from app.core.rate_limit import _AUTH_PATHS
        assert "/api/v1/kyc/me/phone/send-otp" in _AUTH_PATHS
        assert "/api/v1/kyc/me/phone/verify" in _AUTH_PATHS
