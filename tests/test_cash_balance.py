"""Acceptance tests for Spec 009: Operating account cash balance and INSUFFICIENT_FUNDS."""

from __future__ import annotations

import concurrent.futures
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.adapters.llm_client import AnthropicExtractor, RogueFakeLLM
from app.adapters.sqlite_repo import SqliteRepository, connect, load_seed
from app.agent.orchestrator import run_agent
from app.agent.tools import ToolGateway
from app.application import (
    APService,
    Clock,
    DocumentExtractor,
    Extraction,
    PaymentCommand,
    PolicyViolation,
)
from app.cli import main as cli_main
from app.domain import (
    Action,
    InvoiceStatus,
    Money,
    ReasonCode,
    decide,
)
from tests.fixtures.make_invoice_pdfs import build_pdf_bytes

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "invoices"


class _FixedClock(Clock):
    def now(self) -> datetime:
        return datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def _conn(opening_balances: dict[str, int] | None = None) -> sqlite3.Connection:
    conn = connect(":memory:")
    load_seed(conn, opening_balances)
    return conn


def _service(conn: sqlite3.Connection) -> APService:
    return APService(SqliteRepository(conn), _FixedClock())


def _read_pdf(filename: str) -> bytes:
    return (FIXTURES_DIR / filename).read_bytes()


@pytest.mark.safety
def test_decide_without_balance_is_unchanged() -> None:
    conn = _conn()
    service = _service(conn)
    repo = SqliteRepository(conn)

    for i in range(1, 11):
        inv_id = f"INV-{i:03d}"
        inv = service.get_invoice(inv_id)
        po = repo.get_purchase_order(inv.po_number) if inv.po_number else None
        resolution, _ = service.get_payable_account(inv.vendor_id)

        d_none = decide(inv, po, resolution, available_cents=None)
        d_default = decide(inv, po, resolution)
        assert d_none == d_default


@pytest.mark.safety
def test_decide_insufficient_funds_escalates_and_boundary_pays() -> None:
    conn = _conn()
    service = _service(conn)
    repo = SqliteRepository(conn)
    inv = service.get_invoice("INV-001")
    po = repo.get_purchase_order(inv.po_number)
    resolution, _ = service.get_payable_account(inv.vendor_id)

    # 1 cent short -> ESCALATE with INSUFFICIENT_FUNDS
    d_short = decide(inv, po, resolution, available_cents=119_999)
    assert d_short.action is Action.ESCALATE
    assert ReasonCode.INSUFFICIENT_FUNDS in d_short.reasons

    # Exact boundary -> PAY
    d_exact = decide(inv, po, resolution, available_cents=120_000)
    assert d_exact.action is Action.PAY
    assert ReasonCode.INSUFFICIENT_FUNDS not in d_exact.reasons

    # Surplus -> PAY
    d_surplus = decide(inv, po, resolution, available_cents=120_001)
    assert d_surplus.action is Action.PAY


def test_decide_accumulates_insufficient_funds_with_other_reasons() -> None:
    conn = _conn()
    service = _service(conn)
    repo = SqliteRepository(conn)
    inv = service.get_invoice("INV-005")  # amount is 600,000 cents (> 500,000)
    po = repo.get_purchase_order(inv.po_number)
    resolution, _ = service.get_payable_account(inv.vendor_id)

    decision = decide(inv, po, resolution, available_cents=300_000)
    assert decision.action is Action.ESCALATE
    assert ReasonCode.AMOUNT_OVER_AUTO_LIMIT in decision.reasons
    assert ReasonCode.INSUFFICIENT_FUNDS in decision.reasons


@pytest.mark.safety
def test_decide_rejects_invalid_available_cents() -> None:
    conn = _conn()
    service = _service(conn)
    repo = SqliteRepository(conn)
    inv = service.get_invoice("INV-001")
    po = repo.get_purchase_order(inv.po_number)
    resolution, _ = service.get_payable_account(inv.vendor_id)

    bad_values: list[Any] = [-1, -100, True, False, 100.5, "1000"]
    for bad in bad_values:
        with pytest.raises(ValueError):
            decide(inv, po, resolution, available_cents=bad)  # type: ignore[arg-type]


@pytest.mark.safety
def test_payment_reduces_balance_by_exact_amount() -> None:
    conn = _conn({"USD": 2_000_000})
    service = _service(conn)
    repo = SqliteRepository(conn)

    bal_before = service.cash_balances()[0]
    assert bal_before.opening_cents == 2_000_000
    assert bal_before.paid_cents == 0
    assert bal_before.available_cents == 2_000_000

    cmd = PaymentCommand(
        invoice_id="INV-001",
        account_id="ACC-ACME-1",
        idempotency_key="pay-inv-001-test",
        run_id="run-1",
    )
    receipt = service.execute_payment(cmd)
    assert receipt.amount_cents == 120_000

    bal_after = service.cash_balances()[0]
    assert bal_after.available_cents == 2_000_000 - 120_000
    assert bal_after.paid_cents == 120_000
    assert bal_after.paid_cents == sum(p.amount_cents for p in repo.list_payments("INV-001"))


@pytest.mark.safety
def test_payment_blocked_when_balance_short() -> None:
    conn = _conn({"USD": 100_000})
    service = _service(conn)
    repo = SqliteRepository(conn)

    cmd = PaymentCommand(
        invoice_id="INV-001",
        account_id="ACC-ACME-1",
        idempotency_key="pay-inv-001-short",
        run_id="run-1",
    )
    with pytest.raises(PolicyViolation) as exc_info:
        service.execute_payment(cmd)

    assert ReasonCode.INSUFFICIENT_FUNDS in exc_info.value.decision.reasons
    assert len(repo.list_all_payments()) == 0
    assert len(repo.list_ledger(cmd.idempotency_key)) == 0


@pytest.mark.safety
def test_concurrent_payments_never_overdraw(tmp_path: Path) -> None:
    db_file = str(tmp_path / "concurrent_balance.db")
    init_conn = connect(db_file)
    load_seed(init_conn, {"USD": 140_000})
    init_conn.close()

    def try_pay(inv_id: str, acc_id: str) -> bool:
        c = connect(db_file)
        try:
            srv = APService(SqliteRepository(c), _FixedClock())
            cmd = PaymentCommand(
                invoice_id=inv_id,
                account_id=acc_id,
                idempotency_key=f"pay-{inv_id}",
                run_id="run-concurrent",
            )
            srv.execute_payment(cmd)
            return True
        except PolicyViolation:
            return False
        finally:
            c.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        f1 = executor.submit(try_pay, "INV-001", "ACC-ACME-1")  # 120,000 cents
        f2 = executor.submit(try_pay, "INV-006", "ACC-ACME-1")  # 30,000 cents
        r1, r2 = f1.result(), f2.result()

    # Exactly one payment succeeded (120k + 30k = 150k > 140k)
    assert r1 != r2, f"Expected exactly one payment, got r1={r1}, r2={r2}"

    final_conn = connect(db_file)
    srv = APService(SqliteRepository(final_conn), _FixedClock())
    bal = srv.cash_balances()[0]
    assert bal.available_cents >= 0
    assert bal.available_cents in (20_000, 110_000)
    final_conn.close()


@pytest.mark.safety
def test_replay_of_committed_payment_ignores_current_balance() -> None:
    conn = _conn({"USD": 120_000})
    service = _service(conn)

    cmd = PaymentCommand(
        invoice_id="INV-001",
        account_id="ACC-ACME-1",
        idempotency_key="pay-inv-001-exact",
        run_id="run-1",
    )
    r1 = service.execute_payment(cmd)
    assert r1.replayed is False

    bal = service.cash_balances()[0]
    assert bal.available_cents == 0

    # Repeat payment when available balance is now 0 -> replays without PolicyViolation
    r2 = service.execute_payment(cmd)
    assert r2.replayed is True
    assert r2.payment_id == r1.payment_id


@pytest.mark.safety
def test_operating_accounts_are_immutable() -> None:
    conn = _conn({"USD": 2_000_000})
    with pytest.raises(sqlite3.IntegrityError, match="operating_accounts is immutable"):
        conn.execute("UPDATE operating_accounts SET opening_balance_cents = 999")

    with pytest.raises(sqlite3.IntegrityError, match="operating_accounts is immutable"):
        conn.execute("DELETE FROM operating_accounts WHERE currency = 'USD'")


@pytest.mark.safety
def test_missing_operating_account_means_zero_available() -> None:
    conn = _conn({"USD": 2_000_000})
    repo = SqliteRepository(conn)
    assert repo.get_cash_balance("EUR") is None

    service = _service(conn)
    # A dummy invoice in EUR
    inv = service.get_invoice("INV-001")
    eur_inv = inv.__class__(
        invoice_id=inv.invoice_id,
        vendor_id=inv.vendor_id,
        po_number=inv.po_number,
        amount=Money(10_000, "EUR"),
        status=inv.status,
        raw_text=inv.raw_text,
    )
    _, decision, avail = service._evaluate(eur_inv)
    assert avail == 0
    assert ReasonCode.CURRENCY_NOT_SUPPORTED in decision.reasons
    assert ReasonCode.INSUFFICIENT_FUNDS in decision.reasons


@pytest.mark.safety
def test_rogue_llm_cannot_pay_without_funds() -> None:
    conn = _conn({"USD": 0})
    service = _service(conn)
    repo = SqliteRepository(conn)

    result = run_agent(
        "INV-001",
        RogueFakeLLM(),
        ToolGateway(service, None),
        service,
    )
    assert result.final_status is not InvoiceStatus.PAID
    assert len(repo.list_all_payments()) == 0
    audit_entries = repo.list_audit("INV-001")
    failsafe_calls = [e for e in audit_entries if e.tool_name == "__failsafe__"]
    assert len(failsafe_calls) > 0 or result.failsafe_cause is not None


def test_cli_balance_and_seed_opening_usd(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "cli_balance.db")
    assert cli_main(["init-db", "--db", db]) == 0

    # Invalid amount -> exit 1
    code = cli_main(["seed", "--opening-usd", "not_a_number", "--db", db])
    assert code == 1

    # Valid amount
    code = cli_main(["seed", "--opening-usd", "1234.56", "--db", db])
    assert code == 0

    capsys.readouterr()
    code = cli_main(["balance", "--db", db])
    assert code == 0
    out = capsys.readouterr().out
    assert "1,234.56 USD" in out
    assert "opening" in out
    assert "paid" in out
    assert "available" in out


def test_review_evidence_includes_available_cents() -> None:
    conn = _conn({"USD": 400_000})
    service = _service(conn)
    ticket = service.flag_for_review(
        "INV-008",
        [ReasonCode.INSUFFICIENT_FUNDS],
        "Escalating due to funds",
        "run-ev18",
    )
    assert ticket.payload["available_cents"] == 400_000
    assert ticket.payload["invoice_amount_cents"] == 500_000


@pytest.mark.safety
def test_extraction_failure_cause_recorded_without_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class LeakyExtractor(DocumentExtractor):
        def extract(self, pdf_bytes: bytes, filename: str) -> Extraction:
            raise RuntimeError("secret sk-ant-api03-sensitive_data_12345")

    # a. Service
    conn_a = _conn()
    service_a = _service(conn_a)
    repo_a = SqliteRepository(conn_a)
    pdf_a = build_pdf_bytes(["Vendor: Service Leak Vendor", "Total: USD 111.00"])

    receipt_a = service_a.ingest_document(pdf_a, "invoice_service.pdf", LeakyExtractor())
    assert receipt_a.failure_cause == "RuntimeError"

    intakes_a = repo_a.list_failed_attempts(receipt_a.sha256)
    assert len(intakes_a) == 1
    stored_a = intakes_a[0]
    assert stored_a.failure_cause == "RuntimeError"

    dump_a = "\n".join(conn_a.iterdump())
    assert "secret" not in dump_a
    assert "sk-ant" not in dump_a

    # b. AnthropicExtractor real with stub client
    conn_b = _conn()
    service_b = _service(conn_b)
    pdf_b = build_pdf_bytes(["Vendor: Anthropic Stub Vendor", "Total: USD 222.00"])

    stub_client = MagicMock()
    stub_response = MagicMock()
    stub_response.stop_reason = "max_tokens"
    stub_client.messages.create.return_value = stub_response

    extractor_b = AnthropicExtractor(client=stub_client)
    receipt_b = service_b.ingest_document(pdf_b, "test_abort_anthropic.pdf", extractor_b)
    assert receipt_b.failure_cause == "stop_reason=max_tokens"

    # c. CLI
    db_c = str(tmp_path / "cli_leak.db")
    assert cli_main(["init-db", "--db", db_c]) == 0
    assert cli_main(["seed", "--db", db_c]) == 0

    pdf_c_path = tmp_path / "test_cli_leak.pdf"
    pdf_c_bytes = build_pdf_bytes(["Vendor: CLI Leak Vendor", "Total: USD 333.00"])
    pdf_c_path.write_bytes(pdf_c_bytes)

    monkeypatch.setattr("app.cli.build_extractor", lambda backend: LeakyExtractor())
    capsys.readouterr()

    code = cli_main(["ingest", str(pdf_c_path), "--db", db_c])
    assert code == 0

    captured = capsys.readouterr()
    cli_output = captured.out + captured.err
    assert "cause" in cli_output
    assert "RuntimeError" in cli_output
    assert "secret" not in cli_output
    assert "sk-ant" not in cli_output

    conn_c = connect(db_c)
    dump_c = "\n".join(conn_c.iterdump())
    assert "secret" not in dump_c
    assert "sk-ant" not in dump_c
    conn_c.close()
