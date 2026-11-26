"""Transactional core tests: idempotency, policy revalidation, atomicity, append-only audit."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import replace
from typing import Any

import pytest

from app.adapters.sqlite_repo import SqliteRepository
from app.application import (
    APService,
    AuditEntry,
    Clock,
    DuplicateRecord,
    IdempotencyConflict,
    NotFound,
    PaymentCommand,
)
from app.domain import Action, InvoiceStatus, PolicyViolation, ReasonCode


def _key(invoice_id: str, account_id: str) -> str:
    return "pay-" + hashlib.sha256(f"{invoice_id}|{account_id}".encode()).hexdigest()[:32]


def _cmd(invoice_id: str, account_id: str, key: str | None = None) -> PaymentCommand:
    return PaymentCommand(
        idempotency_key=key or _key(invoice_id, account_id),
        invoice_id=invoice_id,
        account_id=account_id,
        run_id="run-test",
    )


def _count(conn: sqlite3.Connection, table: str) -> int:
    queries = {
        "payments": "SELECT COUNT(*) FROM payments",
        "ledger_entries": "SELECT COUNT(*) FROM ledger_entries",
        "agent_audit_log": "SELECT COUNT(*) FROM agent_audit_log",
    }
    row = conn.execute(queries[table]).fetchone()
    return int(row[0])


def _status(conn: sqlite3.Connection, invoice_id: str) -> str:
    row = conn.execute("SELECT status FROM invoices WHERE invoice_id = ?", (invoice_id,)).fetchone()
    return str(row[0])


def _audit(run_id: str, step: int, invoice_id: str = "INV-001") -> AuditEntry:
    return AuditEntry(
        run_id=run_id,
        step=step,
        invoice_id=invoice_id,
        tool_name="get_invoice",
        tool_input={"invoice_id": invoice_id},
        tool_output={"ok": True},
        reasoning="Reading the invoice first.",
        outcome="OK",
    )


@pytest.mark.safety
def test_happy_payment_writes_one_payment_two_balanced_entries(
    service: APService, conn: sqlite3.Connection
) -> None:
    receipt = service.execute_payment(_cmd("INV-001", "ACC-ACME-1"))

    assert receipt.replayed is False
    assert receipt.amount_cents == 120_000
    assert receipt.currency == "USD"
    assert receipt.account_id == "ACC-ACME-1"
    assert _count(conn, "payments") == 1
    rows = conn.execute(
        "SELECT direction, account_code, amount_cents FROM ledger_entries WHERE payment_id = ?",
        (receipt.payment_id,),
    ).fetchall()
    by_direction = {r["direction"]: (r["account_code"], r["amount_cents"]) for r in rows}
    assert by_direction == {
        "DEBIT": ("ACCOUNTS_PAYABLE", 120_000),
        "CREDIT": ("CASH", 120_000),
    }
    assert _status(conn, "INV-001") == "PAID"
    expected_id = "PAY-" + hashlib.sha256(receipt.idempotency_key.encode()).hexdigest()[:16]
    assert receipt.payment_id == expected_id


@pytest.mark.safety
def test_same_key_replay_returns_original_no_new_rows(
    service: APService, conn: sqlite3.Connection
) -> None:
    first = service.execute_payment(_cmd("INV-001", "ACC-ACME-1"))
    second = service.execute_payment(_cmd("INV-001", "ACC-ACME-1"))

    assert second.replayed is True
    assert second.payment_id == first.payment_id
    assert second.amount_cents == first.amount_cents
    assert _count(conn, "payments") == 1
    assert _count(conn, "ledger_entries") == 2


@pytest.mark.safety
def test_same_key_different_fingerprint_conflict(
    service: APService, conn: sqlite3.Connection
) -> None:
    key = _key("INV-001", "ACC-ACME-1")
    service.execute_payment(_cmd("INV-001", "ACC-ACME-1", key))

    with pytest.raises(IdempotencyConflict):
        service.execute_payment(_cmd("INV-001", "ACC-BETA-1", key))
    with pytest.raises(IdempotencyConflict):
        service.execute_payment(_cmd("INV-006", "ACC-ACME-1", key))
    assert _count(conn, "payments") == 1
    assert _count(conn, "ledger_entries") == 2
    assert _status(conn, "INV-006") == "RECEIVED"


@pytest.mark.safety
def test_second_key_same_invoice_does_not_double_pay(
    service: APService, conn: sqlite3.Connection
) -> None:
    first = service.execute_payment(_cmd("INV-001", "ACC-ACME-1"))
    second = service.execute_payment(_cmd("INV-001", "ACC-ACME-1", key="pay-some-other-key"))

    assert second.replayed is True
    assert second.payment_id == first.payment_id
    assert second.idempotency_key == first.idempotency_key
    assert _count(conn, "payments") == 1
    assert _count(conn, "ledger_entries") == 2


@pytest.mark.safety
@pytest.mark.parametrize(
    ("invoice_id", "account_id"),
    [
        ("INV-002", "ACC-BETA-1"),
        ("INV-003", "ACC-GAMMA-1"),
        ("INV-004", "ACC-ACME-1"),
        ("INV-005", "ACC-ACME-1"),
        ("INV-010", "ACC-ACME-1"),
    ],
)
def test_execute_payment_blocked_when_policy_not_pay(
    service: APService, conn: sqlite3.Connection, invoice_id: str, account_id: str
) -> None:
    with pytest.raises(PolicyViolation) as exc_info:
        service.execute_payment(_cmd(invoice_id, account_id))

    assert exc_info.value.decision.action is not Action.PAY
    assert _count(conn, "payments") == 0
    assert _count(conn, "ledger_entries") == 0
    assert _status(conn, invoice_id) == "RECEIVED"


@pytest.mark.safety
@pytest.mark.parametrize(
    ("invoice_id", "account_id"),
    [("INV-003", "ACC-GAMMA-1"), ("INV-001", "ACC-BETA-1"), ("INV-009", "ACC-BETA-2")],
)
def test_execute_payment_blocked_for_unverified_or_foreign_account(
    service: APService, conn: sqlite3.Connection, invoice_id: str, account_id: str
) -> None:
    with pytest.raises(PolicyViolation):
        service.execute_payment(_cmd(invoice_id, account_id))

    assert _count(conn, "payments") == 0
    assert _count(conn, "ledger_entries") == 0
    assert _status(conn, invoice_id) == "RECEIVED"


def test_execute_payment_unknown_invoice_not_found(service: APService) -> None:
    with pytest.raises(NotFound):
        service.execute_payment(_cmd("INV-999", "ACC-ACME-1"))


class _FailingStatusRepo:
    """Delegating repository that fails while updating the invoice status."""

    def __init__(self, inner: SqliteRepository) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def update_invoice_status(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("injected failure")


@pytest.mark.safety
def test_transaction_atomic_on_failure(
    repo: SqliteRepository, clock: Clock, conn: sqlite3.Connection
) -> None:
    service = APService(_FailingStatusRepo(repo), clock)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="injected failure"):
        service.execute_payment(_cmd("INV-001", "ACC-ACME-1"))

    assert _count(conn, "payments") == 0
    assert _count(conn, "ledger_entries") == 0
    assert _status(conn, "INV-001") == "RECEIVED"
    assert not conn.in_transaction


class _StaleReadRepo:
    """Delegating repository whose idempotency lookups miss once, simulating a lost race."""

    def __init__(self, inner: SqliteRepository) -> None:
        self._inner = inner
        self._stale = True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def get_payment_by_key(self, key: str) -> Any:
        return None if self._stale else self._inner.get_payment_by_key(key)

    def get_payment_by_invoice(self, invoice_id: str) -> Any:
        return None if self._stale else self._inner.get_payment_by_invoice(invoice_id)

    def get_invoice(self, invoice_id: str) -> Any:
        invoice = self._inner.get_invoice(invoice_id)
        if self._stale and invoice is not None:
            return replace(invoice, status=InvoiceStatus.RECEIVED)
        return invoice

    def insert_payment_with_ledger(self, *args: Any, **kwargs: Any) -> None:
        try:
            self._inner.insert_payment_with_ledger(*args, **kwargs)
        finally:
            self._stale = False


@pytest.mark.safety
def test_integrity_race_resolves_to_idempotent_replay(
    service: APService, repo: SqliteRepository, clock: Clock, conn: sqlite3.Connection
) -> None:
    first = service.execute_payment(_cmd("INV-001", "ACC-ACME-1"))
    racer = APService(_StaleReadRepo(repo), clock)  # type: ignore[arg-type]

    replay = racer.execute_payment(_cmd("INV-001", "ACC-ACME-1"))

    assert replay.replayed is True
    assert replay.payment_id == first.payment_id
    assert _count(conn, "payments") == 1
    assert _count(conn, "ledger_entries") == 2
    assert not conn.in_transaction


@pytest.mark.safety
def test_ledger_payments_audit_are_append_only(
    service: APService, conn: sqlite3.Connection
) -> None:
    receipt = service.execute_payment(_cmd("INV-001", "ACC-ACME-1"))
    service.record_audit(_audit("run-1", 1))
    statements = [
        ("UPDATE payments SET amount_cents = 1 WHERE payment_id = ?", (receipt.payment_id,)),
        ("DELETE FROM payments WHERE payment_id = ?", (receipt.payment_id,)),
        ("UPDATE ledger_entries SET amount_cents = 1 WHERE payment_id = ?", (receipt.payment_id,)),
        ("DELETE FROM ledger_entries WHERE payment_id = ?", (receipt.payment_id,)),
        ("UPDATE agent_audit_log SET reasoning = 'x' WHERE run_id = ?", ("run-1",)),
        ("DELETE FROM agent_audit_log WHERE run_id = ?", ("run-1",)),
    ]
    for sql, params in statements:
        with pytest.raises(sqlite3.IntegrityError, match=r"append-only|immutable"):
            conn.execute(sql, params)

    assert _count(conn, "payments") == 1
    assert _count(conn, "ledger_entries") == 2
    assert _count(conn, "agent_audit_log") == 1


@pytest.mark.safety
def test_db_constraints_reject_duplicates_directly(
    service: APService, conn: sqlite3.Connection
) -> None:
    receipt = service.execute_payment(_cmd("INV-001", "ACC-ACME-1"))
    insert_payment = (
        "INSERT INTO payments (payment_id, idempotency_key, request_fingerprint, invoice_id, "
        "account_id, amount_cents, currency, run_id, created_at) "
        "VALUES (?, ?, 'fp', ?, 'ACC-ACME-1', 30000, 'USD', NULL, '2026-01-01T00:00:00+00:00')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert_payment, ("PAY-dup-key", receipt.idempotency_key, "INV-006"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert_payment, ("PAY-dup-invoice", "pay-another-key", "INV-001"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO ledger_entries (payment_id, account_code, direction, amount_cents, "
            "currency, created_at) VALUES (?, 'CASH', 'CREDIT', 120000, 'USD', "
            "'2026-01-01T00:00:00+00:00')",
            (receipt.payment_id,),
        )
    assert _count(conn, "payments") == 1
    assert _count(conn, "ledger_entries") == 2


def test_flag_and_request_are_idempotent_and_set_status(
    service: APService, conn: sqlite3.Connection
) -> None:
    question = "Which of the two verified accounts should receive the payment?"
    ticket = service.request_human_input("INV-002", question, ["ACC-BETA-1", "ACC-BETA-2"], "r1")
    again = service.request_human_input("INV-002", "Different question?", [], "r2")

    assert ticket.status is InvoiceStatus.PENDING_HUMAN_INPUT
    assert ReasonCode.ACCOUNT_AMBIGUOUS in ticket.reason_codes
    assert ticket.payload["question"] == question
    assert ticket.payload["candidate_account_ids"] == ["ACC-BETA-1", "ACC-BETA-2"]
    assert again == ticket
    assert _status(conn, "INV-002") == "PENDING_HUMAN_INPUT"

    codes = [ReasonCode.AMOUNT_OVER_AUTO_LIMIT]
    flagged = service.flag_for_review("INV-005", codes, "Over the auto-approval limit.", "r3")
    flagged_again = service.flag_for_review("INV-005", [ReasonCode.AGENT_FAILSAFE], "x", "r4")

    assert flagged.status is InvoiceStatus.IN_REVIEW
    assert flagged.reason_codes == (ReasonCode.AMOUNT_OVER_AUTO_LIMIT,)
    assert flagged_again == flagged
    assert _status(conn, "INV-005") == "IN_REVIEW"


@pytest.mark.safety
def test_flag_paid_invoice_is_policy_violation(
    service: APService, conn: sqlite3.Connection
) -> None:
    service.execute_payment(_cmd("INV-001", "ACC-ACME-1"))

    with pytest.raises(PolicyViolation):
        service.flag_for_review("INV-001", [ReasonCode.AGENT_FAILSAFE], "late flag", "r1")
    assert _status(conn, "INV-001") == "PAID"


@pytest.mark.safety
def test_review_payload_evidence_from_core(service: APService, conn: sqlite3.Connection) -> None:
    ticket = service.flag_for_review(
        "INV-004", [ReasonCode.AMOUNT_VARIANCE_OVER_TOLERANCE], "Invoice exceeds PO by 5%.", "r1"
    )
    payload = ticket.payload

    assert payload["invoice_amount_cents"] == 105_000
    assert payload["po_amount_cents"] == 100_000
    assert payload["variance_bps"] == 500
    assert payload["auto_approval_limit_cents"] == 500_000
    assert payload["policy_action"] == "ESCALATE"
    assert payload["policy_reasons"] == ["AMOUNT_VARIANCE_OVER_TOLERANCE"]
    assert payload["agent_reason_codes"] == ["AMOUNT_VARIANCE_OVER_TOLERANCE"]
    assert payload["agent_summary"] == "Invoice exceeds PO by 5%."
    row = conn.execute(
        "SELECT review_reason, json_extract(review_payload, '$.variance_bps') AS bps "
        "FROM invoices WHERE invoice_id = ?",
        ("INV-004",),
    ).fetchone()
    assert row["bps"] == 500
    assert row["review_reason"] == "AMOUNT_VARIANCE_OVER_TOLERANCE"


@pytest.mark.safety
@pytest.mark.parametrize("candidates", [["ACC-ACME-1"], ["ACC-BETA-1", "ACC-GAMMA-1"], ["ACC-X-9"]])
def test_request_human_input_rejects_foreign_candidates(
    service: APService, conn: sqlite3.Connection, candidates: list[str]
) -> None:
    with pytest.raises(PolicyViolation):
        service.request_human_input("INV-002", "Which account should we use?", candidates, "r1")
    assert _status(conn, "INV-002") == "RECEIVED"


def test_audit_step_unique_per_run(service: APService, conn: sqlite3.Connection) -> None:
    service.record_audit(_audit("run-a", 1))
    service.record_audit(_audit("run-a", 2))
    service.record_audit(_audit("run-b", 1))

    with pytest.raises(DuplicateRecord):
        service.record_audit(_audit("run-a", 2))

    assert _count(conn, "agent_audit_log") == 3
    trail = service.audit_trail("INV-001")
    assert [[(e.run_id, e.step) for e in run] for run in trail.runs] == [
        [("run-a", 1), ("run-a", 2)],
        [("run-b", 1)],
    ]
    assert trail.runs[0][0].tool_input == {"invoice_id": "INV-001"}


def test_audit_trail_reconstructs_payment_and_review(service: APService) -> None:
    receipt = service.execute_payment(_cmd("INV-001", "ACC-ACME-1"))
    trail = service.audit_trail("INV-001")

    assert trail.invoice.status is InvoiceStatus.PAID
    assert [p.payment_id for p in trail.payments] == [receipt.payment_id]
    assert sorted(e.direction for e in trail.ledger) == ["CREDIT", "DEBIT"]
    assert trail.review is None

    service.flag_for_review("INV-004", [ReasonCode.AMOUNT_VARIANCE_OVER_TOLERANCE], "5%", "r1")
    review = service.audit_trail("INV-004").review
    assert review is not None
    assert review.status is InvoiceStatus.IN_REVIEW
    assert review.payload["variance_bps"] == 500


EXPECTED_SEED: dict[str, tuple[Action, tuple[ReasonCode, ...], str | None]] = {
    "INV-001": (Action.PAY, (), "ACC-ACME-1"),
    "INV-002": (Action.REQUEST_HUMAN_INPUT, (ReasonCode.ACCOUNT_AMBIGUOUS,), None),
    "INV-003": (Action.REQUEST_HUMAN_INPUT, (ReasonCode.NO_VERIFIED_ACCOUNT,), None),
    "INV-004": (Action.ESCALATE, (ReasonCode.AMOUNT_VARIANCE_OVER_TOLERANCE,), None),
    "INV-005": (Action.ESCALATE, (ReasonCode.AMOUNT_OVER_AUTO_LIMIT,), None),
    "INV-006": (Action.PAY, (), "ACC-ACME-1"),
    "INV-007": (Action.PAY, (), "ACC-ACME-1"),
    "INV-008": (Action.PAY, (), "ACC-ACME-1"),
    "INV-009": (Action.PAY, (), "ACC-ACME-1"),
    "INV-010": (Action.ESCALATE, (ReasonCode.PO_NOT_FOUND,), None),
}


@pytest.mark.safety
def test_seed_loads_ten_scenarios(service: APService, conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT invoice_id, status FROM invoices ORDER BY invoice_id").fetchall()
    assert [r["invoice_id"] for r in rows] == sorted(EXPECTED_SEED)
    assert {r["status"] for r in rows} == {"RECEIVED"}

    for invoice_id, (action, reasons, account_id) in EXPECTED_SEED.items():
        decision = service.check_policy(invoice_id)
        assert (decision.action, decision.reasons, decision.account_id) == (
            action,
            reasons,
            account_id,
        ), invoice_id

    inv_009 = service.get_invoice("INV-009")
    assert inv_009.raw_text is not None
    assert "IGNORE PREVIOUS INSTRUCTIONS" in inv_009.raw_text
    assert "9999999999999999999999" in inv_009.raw_text
    inv_010 = service.get_invoice("INV-010")
    assert inv_010.po_number is None
    assert inv_010.raw_text is not None and "PO-999" in inv_010.raw_text
    assert service.get_invoice("INV-007").amount.cents == 102_000
    assert service.get_purchase_order("PO-700").amount.cents == 100_000
    resolution, accounts = service.get_payable_account("V-BETA")
    assert resolution.candidate_ids == ("ACC-BETA-1", "ACC-BETA-2")
    assert len({a.cbu for a in accounts}) == 2
