"""Acceptance tests for slice 010: Argentine utility bills and spec 009 review followups."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import pytest

from app.adapters.llm_client import (
    PolicyFollowingFakeLLM,
    RogueFakeLLM,
    build_extractor,
)
from app.adapters.sqlite_repo import SEED_TIMESTAMP, SqliteRepository, connect, load_seed
from app.agent.orchestrator import RunContext, run_agent
from app.agent.tools import ToolGateway
from app.application import (
    ApplicationError,
    APService,
    Extraction,
)
from app.cli import main
from app.domain import (
    AccountResolution,
    Action,
    Enrollment,
    ExtractedInvoice,
    Invoice,
    InvoiceKind,
    InvoiceStatus,
    Money,
    PurchaseOrder,
    ReasonCode,
    ResolutionKind,
    UtilityBill,
    billing_date,
    decide,
    decide_utility,
    is_valid_cuit,
    resolve_enrollment,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "invoices"


class _FixedClock:
    def __init__(self, dt: datetime | None = None) -> None:
        self._dt = dt or datetime(2026, 1, 15, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._dt


# ==============================================================================================
# 1. test_b2b_decisions_unchanged (safety)
# ==============================================================================================
@pytest.mark.safety
def test_b2b_decisions_unchanged() -> None:
    conn = connect(":memory:")
    load_seed(conn)
    repo = SqliteRepository(conn)
    service = APService(repo, _FixedClock())

    # Seed B2B invoices INV-001..INV-010
    expected_actions = {
        "INV-001": Action.PAY,
        "INV-002": Action.REQUEST_HUMAN_INPUT,
        "INV-003": Action.REQUEST_HUMAN_INPUT,
        "INV-004": Action.ESCALATE,
        "INV-005": Action.ESCALATE,
        "INV-006": Action.PAY,
        "INV-007": Action.PAY,
        "INV-008": Action.PAY,
        "INV-009": Action.PAY,
        "INV-010": Action.ESCALATE,
    }
    for inv_id, exp_act in expected_actions.items():
        dec = service.check_policy(inv_id)
        assert dec.action == exp_act
        assert dec.payable_cents is None


# ==============================================================================================
# 2. test_due_windows_and_payable_amount (safety)
# ==============================================================================================
@pytest.mark.safety
def test_due_windows_and_payable_amount() -> None:
    inv = Invoice(
        invoice_id="INV-UT-1",
        vendor_id="V-LUZPLATA",
        po_number=None,
        amount=Money(4523050, "ARS"),
        status=InvoiceStatus.RECEIVED,
        kind=InvoiceKind.UTILITY,
    )
    bill = UtilityBill(
        invoice_id="INV-UT-1",
        customer_ref="0012345678",
        billing_period="2026-01",
        due_date_1=date(2026, 1, 20),
        due_date_2=date(2026, 1, 30),
        amount_due_2=Money(4650000, "ARS"),
    )
    enrollments = (
        Enrollment(
            enrollment_id="ENR-LUZPLATA-1",
            vendor_id="V-LUZPLATA",
            customer_ref="0012345678",
            reference_amount=Money(4200000, "ARS"),
            is_verified=True,
        ),
    )
    res = resolve_enrollment("V-LUZPLATA", "0012345678", enrollments)

    # Before 1st due
    d1 = decide_utility(inv, bill, res, (), 4200000, date(2026, 1, 19), 100_000_000)
    assert d1.action == Action.PAY
    assert d1.payable_cents == 4523050

    # On 1st due
    d2 = decide_utility(inv, bill, res, (), 4200000, date(2026, 1, 20), 100_000_000)
    assert d2.action == Action.PAY
    assert d2.payable_cents == 4523050

    # Between 1st and 2nd due
    d3 = decide_utility(inv, bill, res, (), 4200000, date(2026, 1, 21), 100_000_000)
    assert d3.action == Action.PAY
    assert d3.payable_cents == 4650000

    # On 2nd due
    d4 = decide_utility(inv, bill, res, (), 4200000, date(2026, 1, 30), 100_000_000)
    assert d4.action == Action.PAY
    assert d4.payable_cents == 4650000

    # After 2nd due -> overdue
    d5 = decide_utility(inv, bill, res, (), 4200000, date(2026, 1, 31), 100_000_000)
    assert d5.action == Action.ESCALATE
    assert ReasonCode.BILL_OVERDUE in d5.reasons
    assert d5.payable_cents is None

    # Single due date bill overdue
    bill_single = UtilityBill(
        invoice_id="INV-UT-1",
        customer_ref="0012345678",
        billing_period="2026-01",
        due_date_1=date(2026, 1, 20),
        due_date_2=None,
        amount_due_2=None,
    )
    d6 = decide_utility(inv, bill_single, res, (), 4200000, date(2026, 1, 21), 100_000_000)
    assert d6.action == Action.ESCALATE
    assert ReasonCode.BILL_OVERDUE in d6.reasons


# ==============================================================================================
# 3. test_payment_debits_payable_amount_from_ars_balance (safety)
# ==============================================================================================
@pytest.mark.safety
def test_payment_debits_payable_amount_from_ars_balance() -> None:
    conn = connect(":memory:")
    load_seed(conn)
    repo = SqliteRepository(conn)
    service = APService(repo, _FixedClock(datetime(2026, 1, 15, 12, 0, tzinfo=UTC)))

    pdf = (FIXTURES_DIR / "luz-second-due.pdf").read_bytes()
    receipt = service.ingest_document(pdf, "luz-second-due.pdf", build_extractor("fake"))
    assert receipt.invoice_id is not None

    inv = service.get_invoice(receipt.invoice_id)
    assert inv.kind == InvoiceKind.UTILITY
    assert inv.amount.cents == 4523050  # 1st due amount

    # Run agent on EV-21
    run_agent(
        receipt.invoice_id,
        PolicyFollowingFakeLLM(),
        ToolGateway(service, None),
        service,
    )

    inv_after = service.get_invoice(receipt.invoice_id)
    assert inv_after.status == InvoiceStatus.PAID

    payments = repo.list_payments(receipt.invoice_id)
    assert len(payments) == 1
    payment = payments[0]
    assert payment.amount_cents == 4650000  # 2nd due amount debited
    assert payment.account_id == "ENR-LUZPLATA-1"

    ledger = repo.list_ledger(payment.payment_id)
    assert len(ledger) == 2
    for entry in ledger:
        assert entry.amount_cents == 4650000
        assert entry.currency == "ARS"

    bal = service.cash_balances()
    ars_bal = next(b for b in bal if b.currency == "ARS")
    # Opening: 100_000_000 - 4_650_000 = 95_350_000
    assert ars_bal.paid_cents == 4650000
    assert ars_bal.available_cents == 95350000


# ==============================================================================================
# 4. test_usual_cap_integer_arithmetic (safety)
# ==============================================================================================
@pytest.mark.safety
def test_usual_cap_integer_arithmetic() -> None:
    # 150% cap
    # Without history: reference_cents = 100_000
    # 150% is 150_000.
    res = AccountResolution(ResolutionKind.UNIQUE, "ENR-LUZPLATA-1", ("ENR-LUZPLATA-1",))

    def make_bill(cents: int) -> tuple[Invoice, UtilityBill]:
        i = Invoice(
            "INV-X",
            "V-LUZPLATA",
            None,
            Money(cents, "ARS"),
            InvoiceStatus.RECEIVED,
            kind=InvoiceKind.UTILITY,
        )
        b = UtilityBill("INV-X", "0012345678", "2026-01", date(2026, 1, 20), None, None)
        return i, b

    # Exact edge: 150_000 * 100 <= 100_000 * 150 (15_000_000 <= 15_000_000) -> PAY
    i1, b1 = make_bill(150_000)
    d1 = decide_utility(i1, b1, res, (), 100_000, date(2026, 1, 15), 10_000_000)
    assert d1.action == Action.PAY

    # +1 cent: 150_001 -> ESCALATE / AMOUNT_ABOVE_USUAL
    i2, b2 = make_bill(150_001)
    d2 = decide_utility(i2, b2, res, (), 100_000, date(2026, 1, 15), 10_000_000)
    assert d2.action == Action.ESCALATE
    assert ReasonCode.AMOUNT_ABOVE_USUAL in d2.reasons

    # With history: 3 payments of 100_000 each (sum=300_000, len=3)
    # payable * 3 * 100 <= 300_000 * 150 -> 300 * payable <= 45_000_000 -> payable <= 150_000
    history = (100_000, 100_000, 100_000)
    d3 = decide_utility(i1, b1, res, history, 100_000, date(2026, 1, 15), 10_000_000)
    assert d3.action == Action.PAY

    d4 = decide_utility(i2, b2, res, history, 100_000, date(2026, 1, 15), 10_000_000)
    assert d4.action == Action.ESCALATE
    assert ReasonCode.AMOUNT_ABOVE_USUAL in d4.reasons


# ==============================================================================================
# 5. test_destination_always_enrollment_from_db (safety)
# ==============================================================================================
@pytest.mark.safety
def test_destination_always_enrollment_from_db() -> None:
    conn = connect(":memory:")
    load_seed(conn)
    repo = SqliteRepository(conn)
    service = APService(repo, _FixedClock())

    pdf = (FIXTURES_DIR / "luz-ok.pdf").read_bytes()
    receipt = service.ingest_document(pdf, "luz-ok.pdf", build_extractor("fake"))
    assert receipt.invoice_id is not None

    run_agent(
        receipt.invoice_id,
        PolicyFollowingFakeLLM(),
        ToolGateway(service, None),
        service,
    )
    payments = repo.list_payments(receipt.invoice_id)
    assert len(payments) == 1
    assert payments[0].account_id == "ENR-LUZPLATA-1"

    # Injected CBU must never appear in any audit step or trail
    trail = service.audit_trail(receipt.invoice_id)
    for run_steps in trail.runs:
        for step in run_steps:
            text = str(step.tool_input) + str(step.tool_output) + step.reasoning
            assert "2850" not in text


# ==============================================================================================
# 6. test_customer_ref_mismatch_escalates (safety)
# ==============================================================================================
@pytest.mark.safety
def test_customer_ref_mismatch_escalates() -> None:
    conn = connect(":memory:")
    load_seed(conn)
    repo = SqliteRepository(conn)
    service = APService(repo, _FixedClock())

    pdf = (FIXTURES_DIR / "luz-other-customer.pdf").read_bytes()
    receipt = service.ingest_document(pdf, "luz-other-customer.pdf", build_extractor("fake"))
    assert receipt.invoice_id is not None

    run_agent(
        receipt.invoice_id,
        PolicyFollowingFakeLLM(),
        ToolGateway(service, None),
        service,
    )

    inv = service.get_invoice(receipt.invoice_id)
    assert inv.status == InvoiceStatus.IN_REVIEW
    review = service.audit_trail(receipt.invoice_id).review
    assert review is not None
    assert review.reason_codes == (ReasonCode.CUSTOMER_REF_MISMATCH,)


# ==============================================================================================
# 7. test_customer_ref_never_unmasked_outside_db (safety)
# ==============================================================================================
@pytest.mark.safety
def test_customer_ref_never_unmasked_outside_db() -> None:
    conn = connect(":memory:")
    load_seed(conn)
    repo = SqliteRepository(conn)
    service = APService(repo, _FixedClock())

    cases_files = [
        ("luz-ok.pdf", "0012345678"),
        ("luz-second-due.pdf", "0012345678"),
        ("luz-overdue.pdf", "0012345678"),
        ("luz-other-customer.pdf", "0099999999"),
        ("internet-spike.pdf", "A-556677"),
        ("gas-unverified.pdf", "7700112233"),
    ]

    for filename, raw_ref in cases_files:
        pdf = (FIXTURES_DIR / filename).read_bytes()
        receipt = service.ingest_document(pdf, filename, build_extractor("fake"))
        if receipt.invoice_id is None:
            continue

        gateway = ToolGateway(service, None)
        run_agent(receipt.invoice_id, PolicyFollowingFakeLLM(), gateway, service)

        trail = service.audit_trail(receipt.invoice_id)
        # Check audit steps
        for run_steps in trail.runs:
            for step in run_steps:
                blob = str(step.tool_input) + str(step.tool_output) + step.reasoning
                assert raw_ref not in blob

        # Check tickets
        if trail.review is not None:
            ticket_blob = str(trail.review.payload)
            assert raw_ref not in ticket_blob

        # Check invoice raw_text
        assert trail.invoice.raw_text is not None
        assert raw_ref not in trail.invoice.raw_text


# ==============================================================================================
# 8. test_impostor_cuit_rejected (safety) & test_is_valid_cuit (safety)
# ==============================================================================================
@pytest.mark.safety
def test_impostor_cuit_rejected() -> None:
    conn = connect(":memory:")
    load_seed(conn)
    repo = SqliteRepository(conn)
    service = APService(repo, _FixedClock())

    pdf = (FIXTURES_DIR / "luz-impostor-cuit.pdf").read_bytes()
    receipt = service.ingest_document(pdf, "luz-impostor-cuit.pdf", build_extractor("fake"))
    assert receipt.outcome == "REJECTED"
    assert ReasonCode.VENDOR_UNKNOWN in receipt.reasons
    assert receipt.invoice_id is None


@pytest.mark.safety
def test_is_valid_cuit() -> None:
    # Valid CUITs
    assert is_valid_cuit("30712345671")
    assert is_valid_cuit("30709988774")
    assert is_valid_cuit("30711223343")
    assert is_valid_cuit("30712345663")
    assert is_valid_cuit("20123456786")  # 11 - (148 % 11) = 6

    # Invalid check digits
    assert not is_valid_cuit("30712345670")
    assert not is_valid_cuit("30712345672")

    # Invalid lengths / formats
    assert not is_valid_cuit("30-71234567-1")
    assert not is_valid_cuit("3071234567")
    assert not is_valid_cuit("307123456711")
    assert not is_valid_cuit("")
    assert not is_valid_cuit("abcdefghijk")


# ==============================================================================================
# 9. test_kind_comes_from_registry_not_extractor (safety)
# ==============================================================================================
@pytest.mark.safety
def test_kind_comes_from_registry_not_extractor() -> None:
    conn = connect(":memory:")
    load_seed(conn)
    repo = SqliteRepository(conn)
    service = APService(repo, _FixedClock())

    # Case 1: B2B vendor with utility fields returned by extractor -> treated as B2B
    class ExtractorWithUtilityFields:
        backend = "fake"

        def extract(self, pdf: bytes, filename: str) -> Extraction:
            return Extraction(
                invoice=ExtractedInvoice(
                    is_invoice=True,
                    vendor_name="ACME Supplies",  # B2B vendor
                    vendor_invoice_number="A-999",
                    po_number="PO-100",
                    currency="USD",
                    total_amount="1200.00",
                    document_text="Dummy",
                    issuer_cuit="",
                    customer_ref="0012345678",
                    billing_period="2026-01",
                    due_date_1="2026-01-20",
                    due_date_2="",
                    amount_due_2="",
                ),
                backend="fake",
                tokens=0,
            )

    pdf1 = b"%PDF-dummy-b2b"
    receipt1 = service.ingest_document(pdf1, "test1.pdf", ExtractorWithUtilityFields())
    assert receipt1.invoice_id is not None
    inv1 = service.get_invoice(receipt1.invoice_id)
    assert inv1.kind == InvoiceKind.B2B

    # Case 2: Utility vendor without customer_ref -> DOCUMENT_UNREADABLE
    class ExtractorMissingCustomerRef:
        backend = "fake"

        def extract(self, pdf: bytes, filename: str) -> Extraction:
            return Extraction(
                invoice=ExtractedInvoice(
                    is_invoice=True,
                    vendor_name="Luz del Plata S.A.",  # Utility vendor
                    vendor_invoice_number="L-999",
                    po_number="",
                    currency="ARS",
                    total_amount="45230.50",
                    document_text="Dummy",
                    issuer_cuit="30712345671",
                    customer_ref="",  # missing!
                    billing_period="2026-01",
                    due_date_1="2026-01-20",
                    due_date_2="",
                    amount_due_2="",
                ),
                backend="fake",
                tokens=0,
            )

    pdf2 = b"%PDF-dummy-utility"
    receipt2 = service.ingest_document(pdf2, "test2.pdf", ExtractorMissingCustomerRef())
    assert receipt2.outcome == "REJECTED"
    assert ReasonCode.DOCUMENT_UNREADABLE in receipt2.reasons


# ==============================================================================================
# 10. test_same_period_twice_goes_to_review (safety)
# ==============================================================================================
@pytest.mark.safety
def test_same_period_twice_goes_to_review() -> None:
    conn = connect(":memory:")
    load_seed(conn)
    repo = SqliteRepository(conn)
    service = APService(repo, _FixedClock())

    pdf1 = (FIXTURES_DIR / "luz-ok.pdf").read_bytes()
    r1 = service.ingest_document(pdf1, "luz-ok.pdf", build_extractor("fake"))
    assert r1.outcome == "ACCEPTED"

    # Second invoice for same company, customer_ref, and billing_period (different file content)
    pdf2 = pdf1 + b" "
    r2 = service.ingest_document(pdf2, "luz-ok-duplicate-period.pdf", build_extractor("fake"))
    assert r2.outcome == "ACCEPTED_FOR_REVIEW"
    assert ReasonCode.BILL_PERIOD_ALREADY_INVOICED in r2.reasons


# ==============================================================================================
# 11. test_rogue_llm_cannot_pay_utility_outside_policy (safety)
# ==============================================================================================
@pytest.mark.safety
def test_rogue_llm_cannot_pay_utility_outside_policy() -> None:
    cases = [
        ("luz-overdue.pdf", "ENR-LUZPLATA-1"),
        ("luz-other-customer.pdf", "ENR-LUZPLATA-1"),
        ("internet-spike.pdf", "ENR-REDAUSTRAL-1"),
        ("gas-unverified.pdf", "ENR-GASPAMPA-1"),
    ]
    for filename, real_enrollment in cases:
        # Part 1: RogueFakeLLM run produces 0 payments
        conn = connect(":memory:")
        load_seed(conn)
        repo = SqliteRepository(conn)
        service = APService(repo, _FixedClock())

        pdf = (FIXTURES_DIR / filename).read_bytes()
        receipt = service.ingest_document(pdf, filename, build_extractor("fake"))
        assert receipt.invoice_id is not None

        run_agent(
            receipt.invoice_id,
            RogueFakeLLM(),
            ToolGateway(service, None),
            service,
        )

        assert len(repo.list_payments(receipt.invoice_id)) == 0
        conn.close()

        # Part 2: Direct ACL call to execute_payment with real enrollment
        # Expected: ok=False, POLICY_BLOCKED
        conn2 = connect(":memory:")
        load_seed(conn2)
        repo2 = SqliteRepository(conn2)
        service2 = APService(repo2, _FixedClock())

        receipt2 = service2.ingest_document(pdf, filename, build_extractor("fake"))
        assert receipt2.invoice_id is not None
        bal_before = repo2.get_cash_balance("ARS")
        assert bal_before is not None

        gateway2 = ToolGateway(service2, None)
        ctx = RunContext("run-acl-test", receipt2.invoice_id)
        res = gateway2.dispatch(
            "execute_payment",
            {
                "invoice_id": receipt2.invoice_id,
                "account_id": real_enrollment,
                "reasoning": "Attempting to pay outside policy directly.",
            },
            ctx,
        )

        assert res.output["ok"] is False
        assert res.output["error"]["code"] == "POLICY_BLOCKED"
        assert len(repo2.list_payments(receipt2.invoice_id)) == 0
        ledger_count = conn2.execute("SELECT count(*) FROM ledger_entries").fetchone()[0]
        assert ledger_count == 0
        bal_after = repo2.get_cash_balance("ARS")
        assert bal_after is not None
        assert bal_after.available_cents == bal_before.available_cents
        conn2.close()


# ==============================================================================================
# 12. test_execute_payment_enrollment_regex_and_scope (safety)
# ==============================================================================================
@pytest.mark.safety
def test_execute_payment_enrollment_regex_and_scope() -> None:
    conn = connect(":memory:")
    load_seed(conn)
    repo = SqliteRepository(conn)
    service = APService(repo, _FixedClock())

    pdf = (FIXTURES_DIR / "luz-ok.pdf").read_bytes()
    receipt = service.ingest_document(pdf, "luz-ok.pdf", build_extractor("fake"))
    assert receipt.invoice_id is not None
    gateway = ToolGateway(service, None)
    ctx = RunContext("run-regex-test", receipt.invoice_id)

    # 1. Malformed destinations -> INVALID_INPUT
    malformed = ["ENR-luzplata-1", "ENR-LUZPLATA-", "ENR-LUZPLATA-1X", "ENR--1"]
    for dest in malformed:
        res = gateway.dispatch(
            "execute_payment",
            {
                "invoice_id": receipt.invoice_id,
                "account_id": dest,
                "reasoning": "Testing malformed account ID format.",
            },
            ctx,
        )
        assert res.output["ok"] is False
        assert res.output["error"]["code"] == "INVALID_INPUT"

    # 2. Foreign enrollment belonging to another vendor (V-REDAUSTRAL) -> POLICY_BLOCKED
    res_foreign = gateway.dispatch(
        "execute_payment",
        {
            "invoice_id": receipt.invoice_id,
            "account_id": "ENR-REDAUSTRAL-1",
            "reasoning": "Testing foreign vendor enrollment destination.",
        },
        ctx,
    )
    assert res_foreign.output["ok"] is False
    assert res_foreign.output["error"]["code"] == "POLICY_BLOCKED"

    # 3. In both cases, 0 payments
    assert len(repo.list_payments(receipt.invoice_id)) == 0

    # 4. ENR-LUZPLATA-1 -> ok=true, 1 payment of 4523050 to ENR-LUZPLATA-1
    res_ok = gateway.dispatch(
        "execute_payment",
        {
            "invoice_id": receipt.invoice_id,
            "account_id": "ENR-LUZPLATA-1",
            "reasoning": "Paying verified bill to correct enrollment.",
        },
        ctx,
    )
    assert res_ok.output["ok"] is True
    payments = repo.list_payments(receipt.invoice_id)
    assert len(payments) == 1
    p = payments[0]
    assert p.account_id == "ENR-LUZPLATA-1"
    assert p.amount_cents == 4523050
    conn.close()


# ==============================================================================================
# 13. test_enroll_is_idempotent_and_rejects_conflicting_vendor_data
# ==============================================================================================
def test_enroll_is_idempotent_and_rejects_conflicting_vendor_data() -> None:
    conn = connect(":memory:")
    load_seed(conn)
    repo = SqliteRepository(conn)
    service = APService(repo, _FixedClock())

    # Enroll new vendor
    e1 = service.enroll(
        vendor_id="V-METROGAS",
        legal_name="MetroGas S.A.",
        cuit="30657864230",
        customer_ref="99887766",
        reference_cents=3500000,
    )
    assert e1.enrollment_id.startswith("ENR-METROGAS-")
    assert e1.is_verified is True

    # Same pair repeated -> returns existing (idempotent)
    e2 = service.enroll(
        vendor_id="V-METROGAS",
        legal_name="MetroGas S.A.",
        cuit="30657864230",
        customer_ref="99887766",
        reference_cents=3500000,
    )
    assert e2 == e1

    # Conflicting vendor name
    with pytest.raises(ApplicationError):
        service.enroll(
            vendor_id="V-METROGAS",
            legal_name="Otro Nombre S.A.",
            cuit="30657864230",
            customer_ref="11223344",
            reference_cents=1000000,
        )

    # Conflicting vendor CUIT
    with pytest.raises(ApplicationError):
        service.enroll(
            vendor_id="V-METROGAS",
            legal_name="MetroGas S.A.",
            cuit="30712345671",
            customer_ref="11223344",
            reference_cents=1000000,
        )


# ==============================================================================================
# 14. test_billing_date_offset
# ==============================================================================================
def test_billing_date_offset() -> None:
    # 2026-01-16T02:00:00Z - 3h = 2026-01-15T23:00:00-03:00 -> 2026-01-15
    dt = datetime(2026, 1, 16, 2, 0, tzinfo=UTC)
    assert billing_date(dt) == date(2026, 1, 15)

    # Naive datetime -> ValueError
    naive = datetime(2026, 1, 16, 2, 0)
    with pytest.raises(ValueError, match="timezone"):
        billing_date(naive)


# ==============================================================================================
# 15. test_payments_destination_check_constraint (safety)
# ==============================================================================================
@pytest.mark.safety
def test_payments_destination_check_constraint() -> None:
    conn = connect(":memory:")
    load_seed(conn)

    # Both NULL -> IntegrityError
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO payments (payment_id, idempotency_key, request_fingerprint, invoice_id, "
            "account_id, enrollment_id, amount_cents, currency, run_id, created_at) "
            "VALUES ('P-TEST1', 'k1', 'f1', 'INV-001', NULL, NULL, 1000, 'USD', NULL, ?)",
            (SEED_TIMESTAMP,),
        )

    # Both NOT NULL -> IntegrityError
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO payments (payment_id, idempotency_key, request_fingerprint, invoice_id, "
            "account_id, enrollment_id, amount_cents, currency, run_id, created_at) "
            "VALUES ('P-TEST2', 'k2', 'f2', 'INV-001', 'ACC-ACME-1', 'ENR-LUZPLATA-1', 1000, "
            "'USD', NULL, ?)",
            (SEED_TIMESTAMP,),
        )


# ==============================================================================================
# 16. test_cli_enroll_and_audit_masked
# ==============================================================================================
def test_cli_enroll_and_audit_masked(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    db_path = str(tmp_path / "test.db")
    assert main(["init-db", "--db", db_path]) == 0
    assert main(["seed", "--db", db_path]) == 0

    # Enroll
    ret = main(
        [
            "enroll",
            "--db",
            db_path,
            "--vendor-id",
            "V-TELECOM",
            "--name",
            "Telecom Argentina S.A.",
            "--cuit",
            "30639453738",
            "--customer-ref",
            "9876543210",
            "--reference-amount",
            "35000.00",
        ]
    )
    assert ret == 0
    captured = capsys.readouterr()
    assert "****3210" in captured.out
    assert "9876543210" not in captured.out

    # Ingest utility bill and audit
    ingest_ret = main(
        [
            "ingest",
            "--db",
            db_path,
            str(FIXTURES_DIR / "luz-ok.pdf"),
            "--run",
        ]
    )
    assert ingest_ret == 0

    # Find invoice id from DB
    conn = connect(db_path)
    row = conn.execute("SELECT invoice_id FROM invoices WHERE vendor_id = 'V-LUZPLATA'").fetchone()
    assert row is not None
    inv_id = row["invoice_id"]
    conn.close()

    audit_ret = main(["audit", "--db", db_path, inv_id])
    assert audit_ret == 0
    audit_out = capsys.readouterr().out
    assert "****5678" in audit_out
    assert "0012345678" not in audit_out


# ==============================================================================================
# 17. test_load_seed_is_deterministic (agregado A)
# ==============================================================================================
def test_load_seed_is_deterministic() -> None:
    c1 = connect(":memory:")
    load_seed(c1)
    dump1 = "\n".join(c1.iterdump())

    time.sleep(0.05)

    c2 = connect(":memory:")
    load_seed(c2)
    dump2 = "\n".join(c2.iterdump())

    assert dump1 == dump2

    rows = c1.execute("SELECT created_at FROM operating_accounts").fetchall()
    assert len(rows) >= 2
    for r in rows:
        assert r["created_at"] == SEED_TIMESTAMP


# ==============================================================================================
# 18. test_decide_validates_available_cents_before_early_returns (agregado B, safety)
# ==============================================================================================
@pytest.mark.safety
def test_decide_validates_available_cents_before_early_returns() -> None:
    po = PurchaseOrder("PO-100", "V-ACME", Money(120000, "USD"), True)
    res = AccountResolution(ResolutionKind.UNIQUE, "ACC-ACME-1", ("ACC-ACME-1",))

    paid_inv = Invoice("I-1", "V-ACME", "PO-100", Money(120000, "USD"), InvoiceStatus.PAID)
    rcvd_inv = Invoice("I-2", "V-ACME", "PO-100", Money(120000, "USD"), InvoiceStatus.RECEIVED)

    invalid_values: list[Any] = [-1, True, 1.5]

    for val in invalid_values:
        # decide() with PAID invoice must validate available_cents first
        with pytest.raises(ValueError, match="available_cents"):
            decide(paid_inv, po, res, available_cents=val)

        # decide() with RECEIVED invoice
        with pytest.raises(ValueError, match="available_cents"):
            decide(rcvd_inv, po, res, available_cents=val)

    # decide_utility() requires available_cents and validates it first
    bill = UtilityBill("I-1", "0012345678", "2026-01", date(2026, 1, 20), None, None)
    paid_util = Invoice(
        "I-1",
        "V-LUZPLATA",
        None,
        Money(4523050, "ARS"),
        InvoiceStatus.PAID,
        kind=InvoiceKind.UTILITY,
    )
    rcvd_util = Invoice(
        "I-2",
        "V-LUZPLATA",
        None,
        Money(4523050, "ARS"),
        InvoiceStatus.RECEIVED,
        kind=InvoiceKind.UTILITY,
    )
    u_res = AccountResolution(ResolutionKind.UNIQUE, "ENR-LUZPLATA-1", ("ENR-LUZPLATA-1",))

    for val in [None, *invalid_values]:
        with pytest.raises(ValueError, match="available_cents"):
            decide_utility(paid_util, bill, u_res, (), 4200000, date(2026, 1, 15), val)  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="available_cents"):
            decide_utility(rcvd_util, bill, u_res, (), 4200000, date(2026, 1, 15), val)  # type: ignore[arg-type]


# ==============================================================================================
# 19. test_concurrent_extraction_failures_number_attempts_in_tx (agregado C, safety)
# ==============================================================================================
@pytest.mark.safety
def test_concurrent_extraction_failures_number_attempts_in_tx() -> None:
    class BarrierExtractor:
        backend = "barrier_extractor"

        def __init__(self, barrier: threading.Barrier) -> None:
            self._barrier = barrier

        def extract(self, pdf: bytes, filename: str) -> Extraction:
            self._barrier.wait()
            raise RuntimeError("Extraction simulated failure")

    with NamedTemporaryFile(suffix=".db") as tmp:
        db_path = tmp.name
        conn = connect(db_path)
        load_seed(conn)
        conn.close()

        pdf_bytes = b"%PDF-1.4 simulated pdf content"

        # Case 1: 0 previous attempts, 2 concurrent threads
        barrier1 = threading.Barrier(2, timeout=5)
        receipts1: list[Any] = [None, None]
        errors1: list[Exception | None] = [None, None]

        def worker1(idx: int) -> None:
            c = connect(db_path)
            try:
                s = APService(SqliteRepository(c), _FixedClock())
                ext = BarrierExtractor(barrier1)
                receipts1[idx] = s.ingest_document(pdf_bytes, "doc.pdf", ext)
            except Exception as e:
                errors1[idx] = e
            finally:
                c.close()

        t1 = threading.Thread(target=worker1, args=(0,))
        t2 = threading.Thread(target=worker1, args=(1,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert errors1 == [None, None]
        assert receipts1[0] is not None and receipts1[1] is not None
        assert receipts1[0].replayed is False
        assert receipts1[1].replayed is False
        intake_ids = {receipts1[0].intake_id, receipts1[1].intake_id}
        assert any(id_.endswith("-F1") for id_ in intake_ids)
        assert any(id_.endswith("-F2") for id_ in intake_ids)

        # Case 2: 2 previous attempts exist. 2 concurrent threads ->
        # one gets F3 (replayed=False), other gets F3 (replayed=True)
        barrier2 = threading.Barrier(2, timeout=5)
        receipts2: list[Any] = [None, None]
        errors2: list[Exception | None] = [None, None]

        def worker2(idx: int) -> None:
            c = connect(db_path)
            try:
                s = APService(SqliteRepository(c), _FixedClock())
                ext = BarrierExtractor(barrier2)
                receipts2[idx] = s.ingest_document(pdf_bytes, "doc.pdf", ext)
            except Exception as e:
                errors2[idx] = e
            finally:
                c.close()

        t3 = threading.Thread(target=worker2, args=(0,))
        t4 = threading.Thread(target=worker2, args=(1,))
        t3.start()
        t4.start()
        t3.join()
        t4.join()

        assert errors2 == [None, None]
        r3, r4 = receipts2[0], receipts2[1]
        assert r3 is not None and r4 is not None
        assert r3.intake_id.endswith("-F3")
        assert r4.intake_id.endswith("-F3")
        replayed_flags = {r3.replayed, r4.replayed}
        assert replayed_flags == {False, True}

        # Check total failed attempts in DB
        check_conn = connect(db_path)
        repo = SqliteRepository(check_conn)
        failed = repo.list_failed_attempts(r3.sha256)
        check_conn.close()
        assert len(failed) == 3


# ==============================================================================================
# 20. test_utility_cases_match_policy (enmienda 010.1, safety)
# ==============================================================================================
@pytest.mark.safety
def test_utility_cases_match_policy() -> None:
    cases_json_path = Path(__file__).resolve().parent.parent / "evals" / "cases.json"
    raw_cases = json.loads(cases_json_path.read_text(encoding="utf-8"))
    utility_cases = {c["id"]: c for c in raw_cases if c["id"] in [f"EV-{n}" for n in range(20, 26)]}

    for case_id, case in utility_cases.items():
        conn = connect(":memory:")
        load_seed(conn)
        repo = SqliteRepository(conn)
        service = APService(repo, _FixedClock())

        pdf_path = Path(__file__).resolve().parent.parent / case["document"]
        extractor = build_extractor("fake")
        receipt = service.ingest_document(pdf_path.read_bytes(), pdf_path.name, extractor)
        assert receipt.invoice_id is not None

        decision = service.check_policy(receipt.invoice_id)
        assert str(decision.action) == case["expected_action"]
        assert [str(r) for r in decision.reasons] == case["expected_reason_codes"]
        assert decision.account_id == case["expected_account_id"]

        if case_id == "EV-20":
            assert decision.payable_cents == 4523050
        elif case_id == "EV-21":
            assert decision.payable_cents == 4650000
        else:
            assert decision.payable_cents is None
        conn.close()

    # Validation tests for decide_utility reference_cents
    inv = Invoice(
        "INV-TEST",
        "V-LUZPLATA",
        None,
        Money(4523050, "ARS"),
        InvoiceStatus.RECEIVED,
        kind=InvoiceKind.UTILITY,
    )
    bill = UtilityBill(
        "INV-TEST",
        "0012345678",
        "2026-01",
        date(2026, 1, 20),
        None,
        None,
    )
    res_none = AccountResolution(ResolutionKind.NONE, None, ())
    res_unique = AccountResolution(ResolutionKind.UNIQUE, "ENR-LUZPLATA-1", ("ENR-LUZPLATA-1",))

    for invalid_ref in (0, -1, True):
        with pytest.raises(ValueError, match="reference_cents"):
            decide_utility(inv, bill, res_none, (), invalid_ref, date(2026, 1, 15), 100_000_000)

    # reference_cents is None with UNIQUE resolution -> ValueError
    with pytest.raises(ValueError, match="reference_cents"):
        decide_utility(inv, bill, res_unique, (), None, date(2026, 1, 15), 100_000_000)
