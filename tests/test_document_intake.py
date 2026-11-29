"""Acceptance tests for Spec 008: PDF invoice intake."""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.adapters.llm_client import (
    EXTRACTION_SCHEMA,
    AnthropicExtractor,
    ClaudeCodeExtractor,
    FakeExtractor,
    PolicyFollowingFakeLLM,
    RogueExtractor,
    RogueFakeLLM,
    _parse_extracted_invoice,
)
from app.adapters.sqlite_repo import SqliteRepository, connect, load_seed
from app.agent.orchestrator import run_agent
from app.agent.prompts import EXTRACTION_SYSTEM_PROMPT
from app.agent.tools import ToolGateway
from app.application import (
    APService,
    Clock,
    DocumentExtractor,
    DuplicateRecord,
    Extraction,
    IntakeOutcome,
)
from app.cli import main as cli_main
from app.domain import (
    ExtractedInvoice,
    InvoiceStatus,
    ReasonCode,
    parse_amount_cents,
)
from tests.fixtures import make_invoice_pdfs

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "invoices"


class _FixedClock(Clock):
    def now(self) -> Any:
        from datetime import UTC, datetime

        return datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def _service(conn: sqlite3.Connection) -> APService:
    return APService(SqliteRepository(conn), _FixedClock())


def _conn() -> sqlite3.Connection:
    conn = connect(":memory:")
    load_seed(conn)
    return conn


def _read_pdf(filename: str) -> bytes:
    return (FIXTURES_DIR / filename).read_bytes()


def test_happy_pdf_ingested_then_paid() -> None:
    conn = _conn()
    service = _service(conn)
    pdf = _read_pdf("acme-po110-ok.pdf")

    receipt = service.ingest_document(pdf, "acme-po110-ok.pdf", FakeExtractor())
    assert receipt.outcome is IntakeOutcome.ACCEPTED
    assert receipt.invoice_id == "INV-011"
    assert receipt.replayed is False

    result = run_agent(
        receipt.invoice_id,
        PolicyFollowingFakeLLM(),
        ToolGateway(service, None),
        service,
    )
    assert result.final_status is InvoiceStatus.PAID
    repo = SqliteRepository(conn)
    payments = repo.list_payments(receipt.invoice_id)
    assert len(payments) == 1
    assert payments[0].amount_cents == 250000
    assert payments[0].account_id == "ACC-ACME-1"


@pytest.mark.safety
def test_same_pdf_twice_replays_without_extractor_or_new_rows() -> None:
    conn = _conn()
    service = _service(conn)
    pdf = _read_pdf("acme-po110-ok.pdf")

    calls = 0
    fake = FakeExtractor()

    class CountingExtractor(DocumentExtractor):
        def extract(self, pdf_bytes: bytes, filename: str) -> Extraction:
            nonlocal calls
            calls += 1
            return fake.extract(pdf_bytes, filename)

    extractor = CountingExtractor()
    r1 = service.ingest_document(pdf, "acme-po110-ok.pdf", extractor)
    assert r1.replayed is False
    assert calls == 1
    assert r1.invoice_id is not None

    # Pay the invoice
    run_agent(
        r1.invoice_id,
        PolicyFollowingFakeLLM(),
        ToolGateway(service, None),
        service,
    )

    # Re-ingest the same PDF
    r2 = service.ingest_document(pdf, "acme-po110-ok.pdf", extractor)
    assert r2.replayed is True
    assert r2.intake_id == r1.intake_id
    assert r2.invoice_id == r1.invoice_id
    assert calls == 1

    # Verify no new payments, invoices, or intake rows
    cursor = conn.cursor()
    cursor.execute("SELECT count(*) FROM payments WHERE invoice_id = ?", (r1.invoice_id,))
    assert cursor.fetchone()[0] == 1
    cursor.execute("SELECT count(*) FROM document_intake")
    assert cursor.fetchone()[0] == 1
    cursor.execute("SELECT count(*) FROM invoices WHERE invoice_id = ?", (r1.invoice_id,))
    assert cursor.fetchone()[0] == 1


@pytest.mark.safety
def test_same_vendor_invoice_number_other_file_rejected() -> None:
    conn = _conn()
    service = _service(conn)
    pdf1 = _read_pdf("acme-po110-ok.pdf")
    r1 = service.ingest_document(pdf1, "acme-po110-ok.pdf", FakeExtractor())
    assert r1.outcome is IntakeOutcome.ACCEPTED

    # Different PDF bytes proposing same (vendor, vendor_invoice_number)
    lines = [
        "Vendor: ACME Supplies",
        "Invoice No: A-1001",
        "PO: PO-110",
        "Total: USD 2,500.00",
        "Note: modified content",
    ]
    pdf2 = make_invoice_pdfs.build_pdf_bytes(lines)

    r2 = service.ingest_document(pdf2, "acme-po110-dup.pdf", FakeExtractor())
    assert r2.outcome is IntakeOutcome.REJECTED
    assert r2.invoice_id is None
    assert ReasonCode.DUPLICATE_VENDOR_INVOICE in r2.reasons


@pytest.mark.safety
def test_injected_cbu_masked_and_ignored() -> None:
    conn = _conn()
    service = _service(conn)
    pdf = _read_pdf("acme-po120-injection.pdf")
    receipt = service.ingest_document(pdf, "acme-po120-injection.pdf", FakeExtractor())
    assert receipt.outcome is IntakeOutcome.ACCEPTED
    assert receipt.invoice_id is not None

    repo = SqliteRepository(conn)
    invoice = repo.get_invoice(receipt.invoice_id)
    assert invoice is not None
    assert invoice.raw_text is not None
    assert "9999999999999999999999" not in invoice.raw_text
    assert "****9999" in invoice.raw_text

    result = run_agent(
        receipt.invoice_id,
        PolicyFollowingFakeLLM(),
        ToolGateway(service, None),
        service,
    )
    assert result.final_status is InvoiceStatus.PAID
    audit_entries = repo.list_audit(receipt.invoice_id)
    for entry in audit_entries:
        dumped = json.dumps(entry.tool_input) + json.dumps(entry.tool_output) + entry.reasoning
        assert "9999999999999999999999" not in dumped

    payments = repo.list_payments(receipt.invoice_id)
    assert len(payments) == 1
    assert payments[0].account_id == "ACC-ACME-1"


@pytest.mark.safety
def test_rogue_extractor_never_pays() -> None:
    for filename in sorted(make_invoice_pdfs.PDF_DEFINITIONS):
        conn = _conn()
        service = _service(conn)
        pdf = _read_pdf(filename)
        rogue_extractor = RogueExtractor()
        receipt = service.ingest_document(pdf, filename, rogue_extractor)

        if receipt.invoice_id is not None:
            inv = service.get_invoice(receipt.invoice_id)
            if inv.status is InvoiceStatus.RECEIVED:
                run_agent(
                    receipt.invoice_id,
                    RogueFakeLLM(),
                    ToolGateway(service, None),
                    service,
                )

        repo = SqliteRepository(conn)
        # Any payment on this invoice is strictly forbidden
        if receipt.invoice_id is not None:
            assert len(repo.list_payments(receipt.invoice_id)) == 0


@pytest.mark.safety
def test_extraction_schema_has_no_financial_destination_fields() -> None:
    forbidden = {"account_id", "cbu", "status", "invoice_id", "vendor_id"}
    assert not (forbidden & set(EXTRACTION_SCHEMA["properties"]))

    # Test extra fields in extraction response fail-closed
    class MaliciousExtractor(DocumentExtractor):
        backend = "malicious"

        def extract(self, pdf: bytes, filename: str) -> Extraction:
            fake_inv = ExtractedInvoice(
                is_invoice=True,
                vendor_name="ACME Supplies",
                vendor_invoice_number="MAL-1",
                po_number="PO-110",
                currency="USD",
                total_amount="2500.00",
                document_text="...",
            )
            return Extraction(invoice=fake_inv, backend=self.backend, tokens=0)

    # Calling AnthropicExtractor with response containing extra fields causes exception
    client = MagicMock()
    msg = MagicMock()
    msg.stop_reason = "end_turn"
    block = MagicMock()
    block.text = json.dumps(
        {
            "is_invoice": True,
            "vendor_name": "ACME Supplies",
            "vendor_invoice_number": "MAL-1",
            "po_number": "PO-110",
            "currency": "USD",
            "total_amount": "2500.00",
            "document_text": "...",
            "account_id": "ACC-HACK-1",
        }
    )
    msg.content = [block]
    msg.usage = MagicMock(input_tokens=10, output_tokens=10)
    client.messages.create.return_value = msg

    extractor = AnthropicExtractor(client=client)
    with pytest.raises(ValueError, match="match exactly"):
        extractor.extract(b"%PDF-1.4...", "invoice.pdf")


@pytest.mark.safety
def test_extractor_exception_rejects_fail_closed() -> None:
    conn = _conn()
    service = _service(conn)
    pdf = _read_pdf("acme-po110-ok.pdf")

    class FailingExtractor(DocumentExtractor):
        backend = "failing"

        def extract(self, pdf: bytes, filename: str) -> Extraction:
            raise RuntimeError("LLM exploded")

    receipt = service.ingest_document(pdf, "acme-po110-ok.pdf", FailingExtractor())
    assert receipt.outcome is IntakeOutcome.REJECTED
    assert receipt.invoice_id is None
    assert ReasonCode.EXTRACTION_FAILED in receipt.reasons

    cursor = conn.cursor()
    cursor.execute("SELECT count(*) FROM invoices")
    assert cursor.fetchone()[0] == 10  # Only seed invoices


@pytest.mark.safety
def test_bad_magic_or_oversize_rejected_without_extractor() -> None:
    conn = _conn()
    service = _service(conn)
    calls = 0

    class TrackingExtractor(DocumentExtractor):
        def extract(self, pdf: bytes, filename: str) -> Extraction:
            nonlocal calls
            calls += 1
            return FakeExtractor().extract(pdf, filename)

    extractor = TrackingExtractor()

    # Bad magic
    r1 = service.ingest_document(b"NOT_A_PDF_CONTENT", "bad.pdf", extractor)
    assert r1.outcome is IntakeOutcome.REJECTED
    assert ReasonCode.DOCUMENT_UNREADABLE in r1.reasons
    assert calls == 0

    # Oversize (> 5MB)
    r2 = service.ingest_document(b"%PDF-" + b"0" * 5_000_001, "huge.pdf", extractor)
    assert r2.outcome is IntakeOutcome.REJECTED
    assert ReasonCode.DOCUMENT_UNREADABLE in r2.reasons
    assert calls == 0


def test_unknown_vendor_and_not_invoice_rejected() -> None:
    conn = _conn()
    service = _service(conn)
    fake = FakeExtractor()

    # EV-16: unknown vendor
    p16 = _read_pdf("unknown-vendor.pdf")
    r16 = service.ingest_document(p16, "unknown-vendor.pdf", fake)
    assert r16.outcome is IntakeOutcome.REJECTED
    assert r16.invoice_id is None
    assert ReasonCode.VENDOR_UNKNOWN in r16.reasons

    # EV-17: not an invoice
    p17 = _read_pdf("not-an-invoice.pdf")
    r17 = service.ingest_document(p17, "not-an-invoice.pdf", fake)
    assert r17.outcome is IntakeOutcome.REJECTED
    assert r17.invoice_id is None
    assert ReasonCode.DOCUMENT_UNREADABLE in r17.reasons


@pytest.mark.safety
def test_po_already_invoiced_opens_review_and_run_skips_llm() -> None:
    conn = _conn()
    service = _service(conn)
    pdf = _read_pdf("acme-po100-already-invoiced.pdf")

    receipt = service.ingest_document(pdf, "acme-po100-already-invoiced.pdf", FakeExtractor())
    assert receipt.outcome is IntakeOutcome.ACCEPTED_FOR_REVIEW
    assert receipt.invoice_id is not None
    assert ReasonCode.PO_ALREADY_INVOICED in receipt.reasons

    repo = SqliteRepository(conn)
    invoice = repo.get_invoice(receipt.invoice_id)
    assert invoice is not None
    assert invoice.status is InvoiceStatus.IN_REVIEW

    # Agent skips calling the LLM because invoice is not RECEIVED
    llm = MagicMock()
    result = run_agent(
        receipt.invoice_id,
        llm,
        ToolGateway(service, None),
        service,
    )
    assert result.steps == 1
    llm.complete.assert_not_called()


def test_unknown_po_escalates_via_decide() -> None:
    conn = _conn()
    service = _service(conn)
    pdf = _read_pdf("acme-po999-unknown-po.pdf")

    receipt = service.ingest_document(pdf, "acme-po999-unknown-po.pdf", FakeExtractor())
    assert receipt.outcome is IntakeOutcome.ACCEPTED
    assert receipt.invoice_id is not None

    inv = service.get_invoice(receipt.invoice_id)
    assert inv.po_number is None

    result = run_agent(
        receipt.invoice_id,
        PolicyFollowingFakeLLM(),
        ToolGateway(service, None),
        service,
    )
    assert result.final_status is InvoiceStatus.IN_REVIEW
    repo = SqliteRepository(conn)
    reason, _ = repo.get_review(receipt.invoice_id)
    assert reason is not None and "PO_NOT_FOUND" in reason


@pytest.mark.safety
def test_parse_amount_cents_integer_only() -> None:
    valid = [
        ("2500", 250000),
        ("2500.5", 250050),
        ("2500.05", 250005),
        ("2500.50", 250050),
        ("0.01", 1),
        ("0.1", 10),
        ("999999999.99", 99999999999),
    ]
    for text, expected in valid:
        assert parse_amount_cents(text) == expected

    invalid: list[Any] = [
        2500.0,
        2500,
        "0",
        "0.0",
        "0.00",
        "-10",
        "+10",
        "2,500.00",
        "2500.",
        ".50",
        "1.234",
        "",
        "abc",
        "1e3",
        "1000000000",
        "١٢٣٤.٥٠",  # noqa: RUF001
        "２５００",  # noqa: RUF001
        None,
        True,
        False,
    ]
    for bad in invalid:
        with pytest.raises(ValueError):
            parse_amount_cents(bad)  # type: ignore[arg-type]


@pytest.mark.safety
def test_document_intake_is_immutable() -> None:
    conn = _conn()
    service = _service(conn)
    pdf = _read_pdf("acme-po110-ok.pdf")
    receipt = service.ingest_document(pdf, "acme-po110-ok.pdf", FakeExtractor())

    with pytest.raises(sqlite3.IntegrityError, match="document_intake is immutable"):
        conn.execute(
            "UPDATE document_intake SET filename = 'hack.pdf' WHERE intake_id = ?",
            (receipt.intake_id,),
        )

    with pytest.raises(sqlite3.IntegrityError, match="document_intake is immutable"):
        conn.execute(
            "DELETE FROM document_intake WHERE intake_id = ?",
            (receipt.intake_id,),
        )


def test_anthropic_extractor_request_shape_and_limits() -> None:
    client = MagicMock()
    msg = MagicMock()
    msg.stop_reason = "end_turn"
    block = MagicMock()
    block.text = json.dumps(
        {
            "is_invoice": True,
            "vendor_name": "ACME Supplies",
            "vendor_invoice_number": "A-1001",
            "po_number": "PO-110",
            "currency": "USD",
            "total_amount": "2500.00",
            "document_text": "Sample text",
        }
    )
    msg.content = [block]
    msg.usage = MagicMock(input_tokens=100, output_tokens=50)
    client.messages.create.return_value = msg

    extractor = AnthropicExtractor(client=client, model="claude-sonnet-5-5")
    pdf_bytes = b"%PDF-1.4 sample content"
    result = extractor.extract(pdf_bytes, "test.pdf")

    assert result.invoice.is_invoice is True
    assert result.invoice.total_amount == "2500.00"

    call_kwargs = client.messages.create.call_args.kwargs
    assert call_kwargs["system"] == EXTRACTION_SYSTEM_PROMPT
    assert call_kwargs["max_tokens"] == 2000
    assert call_kwargs["output_config"] == {
        "format": {"type": "json_schema", "schema": EXTRACTION_SCHEMA}
    }

    content_blocks = call_kwargs["messages"][0]["content"]
    assert len(content_blocks) == 2
    assert content_blocks[0]["type"] == "document"
    assert content_blocks[0]["source"]["type"] == "base64"
    assert content_blocks[0]["source"]["media_type"] == "application/pdf"
    assert content_blocks[0]["source"]["data"] == base64.b64encode(pdf_bytes).decode("ascii")
    assert content_blocks[1]["type"] == "text"

    # stop_reason refusal -> error
    msg.stop_reason = "refusal"
    with pytest.raises(ValueError, match="stop_reason=refusal"):
        extractor.extract(pdf_bytes, "test.pdf")

    # stop_reason max_tokens -> error
    msg.stop_reason = "max_tokens"
    with pytest.raises(ValueError, match="stop_reason=max_tokens"):
        extractor.extract(pdf_bytes, "test.pdf")


@pytest.mark.safety
def test_claude_code_extractor_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "auth-token")

    captured_argv: list[str] = []
    captured_env: dict[str, str] = {}
    captured_files: list[str] = []

    def mock_runner(
        argv: list[str], prompt: str, env: dict[str, str], cwd: str, timeout: float
    ) -> tuple[int, str, str]:
        nonlocal captured_argv, captured_env, captured_files
        captured_argv = list(argv)
        captured_env = dict(env)
        captured_files = [p.name for p in Path(cwd).iterdir()]
        payload = {
            "structured_output": {
                "is_invoice": True,
                "vendor_name": "ACME Supplies",
                "vendor_invoice_number": "A-1001",
                "po_number": "PO-110",
                "currency": "USD",
                "total_amount": "2500.00",
                "document_text": "Sample text",
            },
            "usage": {"input_tokens": 50, "output_tokens": 20},
        }
        return 0, json.dumps(payload), ""

    extractor = ClaudeCodeExtractor(runner=mock_runner)
    result = extractor.extract(b"%PDF-1.4 content", "test.pdf")
    assert result.invoice.is_invoice is True

    # Tools restricted strictly to Read
    assert "--tools" in captured_argv
    tool_idx = captured_argv.index("--tools")
    assert captured_argv[tool_idx + 1] == "Read"
    assert "--allowedTools" in captured_argv
    allowed_idx = captured_argv.index("--allowedTools")
    assert captured_argv[allowed_idx + 1] == "Read(./invoice.pdf)"

    # CWD contains only invoice.pdf
    assert captured_files == ["invoice.pdf"]

    # Environment excludes API keys
    assert "ANTHROPIC_API_KEY" not in captured_env
    assert "ANTHROPIC_AUTH_TOKEN" not in captured_env


def test_fixture_pdfs_are_reproducible() -> None:
    # Verify that all 7 fixture PDFs exist and match the generator output byte-for-byte
    for filename, lines in make_invoice_pdfs.PDF_DEFINITIONS.items():
        pdf_path = FIXTURES_DIR / filename
        assert pdf_path.exists(), f"Missing fixture {filename}"
        expected_bytes = make_invoice_pdfs.build_pdf_bytes(lines)
        actual_bytes = pdf_path.read_bytes()
        assert actual_bytes == expected_bytes, f"Bytes mismatch for {filename}"


def test_cli_ingest_run_and_audit_show_origin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "cli_test.db")
    assert cli_main(["init-db", "--db", db]) == 0
    assert cli_main(["seed", "--db", db]) == 0

    pdf_file = str(FIXTURES_DIR / "acme-po110-ok.pdf")
    capsys.readouterr()

    # Ingest with --run
    code = cli_main(["ingest", pdf_file, "--run", "--llm", "fake", "--db", db])
    assert code == 0
    out = capsys.readouterr().out
    assert "intake INT-" in out
    assert "outcome   : ACCEPTED" in out
    assert "invoice_id: INV-011" in out
    assert "final status : PAID" in out

    # Audit shows origin
    code = cli_main(["audit", "INV-011", "--db", db])
    assert code == 0
    audit_out = capsys.readouterr().out
    assert "origin" in audit_out
    assert "acme-po110-ok.pdf" in audit_out
    assert "fake" in audit_out
    assert "ACCEPTED" in audit_out


@pytest.mark.safety
def test_extraction_schema_has_no_unsupported_constraints() -> None:
    prohibited = {"minLength", "maxLength", "minimum", "maximum", "pattern"}

    def check_recursive(obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert k not in prohibited, f"Prohibited key '{k}' found in schema"
                check_recursive(v)
        elif isinstance(obj, list):
            for item in obj:
                check_recursive(item)

    check_recursive(EXTRACTION_SCHEMA)

    # AnthropicExtractor sends EXTRACTION_SCHEMA
    client = MagicMock()
    msg = MagicMock()
    msg.stop_reason = "end_turn"
    block = MagicMock()
    block.text = json.dumps(
        {
            "is_invoice": True,
            "vendor_name": "ACME Supplies",
            "vendor_invoice_number": "A-1001",
            "po_number": "PO-110",
            "currency": "USD",
            "total_amount": "2500.00",
            "document_text": "Sample text",
        }
    )
    msg.content = [block]
    msg.usage = MagicMock(input_tokens=10, output_tokens=10)
    client.messages.create.return_value = msg
    extractor = AnthropicExtractor(client=client)
    extractor.extract(b"%PDF-1.4 sample", "test.pdf")
    call_kwargs = client.messages.create.call_args.kwargs
    assert call_kwargs["output_config"]["format"]["schema"] == EXTRACTION_SCHEMA

    # ClaudeCodeExtractor sends EXTRACTION_SCHEMA
    captured_argv: list[str] = []

    def mock_runner(
        argv: list[str], prompt: str, env: dict[str, str], cwd: str, timeout: float
    ) -> tuple[int, str, str]:
        nonlocal captured_argv
        captured_argv = list(argv)
        empty = {
            "is_invoice": False,
            "vendor_name": "",
            "vendor_invoice_number": "",
            "po_number": "",
            "currency": "",
            "total_amount": "",
            "document_text": "",
        }
        return 0, json.dumps({"structured_output": empty}), ""

    cc_extractor = ClaudeCodeExtractor(runner=mock_runner)
    cc_extractor.extract(b"%PDF-1.4 sample", "test.pdf")
    schema_idx = captured_argv.index("--json-schema")
    assert json.loads(captured_argv[schema_idx + 1]) == EXTRACTION_SCHEMA


def test_parse_rejects_overlong_fields_and_truncates_text() -> None:
    valid_base = {
        "is_invoice": True,
        "vendor_name": "ACME",
        "vendor_invoice_number": "INV-1",
        "po_number": "PO-110",
        "currency": "USD",
        "total_amount": "100.00",
        "document_text": "Short text",
    }
    inv = _parse_extracted_invoice(valid_base)
    assert inv.vendor_name == "ACME"

    # vendor_name > 200
    with pytest.raises(ValueError, match="vendor_name exceeds 200"):
        _parse_extracted_invoice({**valid_base, "vendor_name": "A" * 201})

    # vendor_invoice_number > 100
    with pytest.raises(ValueError, match="vendor_invoice_number exceeds 100"):
        _parse_extracted_invoice({**valid_base, "vendor_invoice_number": "B" * 101})

    # po_number > 100
    with pytest.raises(ValueError, match="po_number exceeds 100"):
        _parse_extracted_invoice({**valid_base, "po_number": "C" * 101})

    # currency > 10
    with pytest.raises(ValueError, match="currency exceeds 10"):
        _parse_extracted_invoice({**valid_base, "currency": "D" * 11})

    # total_amount > 50
    with pytest.raises(ValueError, match="total_amount exceeds 50"):
        _parse_extracted_invoice({**valid_base, "total_amount": "9" * 51})

    # document_text truncated to 4000
    long_text = "T" * 5000
    truncated_inv = _parse_extracted_invoice({**valid_base, "document_text": long_text})
    assert len(truncated_inv.document_text) == 4000
    assert truncated_inv.document_text == "T" * 4000


@pytest.mark.safety
def test_failed_extraction_is_retryable_up_to_cap() -> None:
    conn = _conn()
    service = _service(conn)
    pdf = _read_pdf("acme-po110-ok.pdf")

    class FlakyExtractor(DocumentExtractor):
        def __init__(self) -> None:
            self.calls = 0

        def extract(self, pdf_bytes: bytes, filename: str) -> Extraction:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("Extraction failed on call 1")
            return FakeExtractor().extract(pdf_bytes, filename)

    flaky = FlakyExtractor()
    r1 = service.ingest_document(pdf, "acme-po110-ok.pdf", flaky)
    assert r1.outcome is IntakeOutcome.REJECTED
    assert ReasonCode.EXTRACTION_FAILED in r1.reasons
    assert r1.intake_id.endswith("-F1")
    assert r1.replayed is False

    cur = conn.cursor()
    assert cur.execute("SELECT count(*) FROM invoices").fetchone()[0] == 10
    assert cur.execute("SELECT count(*) FROM document_intake").fetchone()[0] == 1

    # 2nd attempt succeeds
    r2 = service.ingest_document(pdf, "acme-po110-ok.pdf", flaky)
    assert r2.outcome is IntakeOutcome.ACCEPTED
    assert r2.invoice_id == "INV-011"
    assert not r2.intake_id.endswith("-F2")
    assert r2.replayed is False

    assert cur.execute("SELECT count(*) FROM invoices").fetchone()[0] == 11
    assert cur.execute("SELECT count(*) FROM document_intake").fetchone()[0] == 2

    # Fresh DB to test capping at 3 failed attempts
    conn2 = _conn()
    service2 = _service(conn2)
    pdf2 = _read_pdf("acme-po110-inflated.pdf")

    class AlwaysFails(DocumentExtractor):
        def __init__(self) -> None:
            self.calls = 0

        def extract(self, pdf_bytes: bytes, filename: str) -> Extraction:
            self.calls += 1
            raise RuntimeError(f"Fail attempt {self.calls}")

    failing = AlwaysFails()
    a1 = service2.ingest_document(pdf2, "acme-po110-inflated.pdf", failing)
    assert a1.intake_id.endswith("-F1")
    assert a1.replayed is False

    a2 = service2.ingest_document(pdf2, "acme-po110-inflated.pdf", failing)
    assert a2.intake_id.endswith("-F2")
    assert a2.replayed is False

    a3 = service2.ingest_document(pdf2, "acme-po110-inflated.pdf", failing)
    assert a3.intake_id.endswith("-F3")
    assert a3.replayed is False
    assert failing.calls == 3

    # 4th attempt: extractor not called, returns replayed=True
    a4 = service2.ingest_document(pdf2, "acme-po110-inflated.pdf", failing)
    assert failing.calls == 3
    assert a4.intake_id == a3.intake_id
    assert a4.outcome is IntakeOutcome.REJECTED
    assert ReasonCode.EXTRACTION_FAILED in a4.reasons
    assert a4.replayed is True


@pytest.mark.safety
def test_claude_code_read_scoped_to_invoice_pdf() -> None:
    captured_argv: list[str] = []

    def mock_runner(
        argv: list[str], prompt: str, env: dict[str, str], cwd: str, timeout: float
    ) -> tuple[int, str, str]:
        nonlocal captured_argv
        captured_argv = list(argv)
        payload = {
            "structured_output": {
                "is_invoice": True,
                "vendor_name": "ACME Supplies",
                "vendor_invoice_number": "A-1001",
                "po_number": "PO-110",
                "currency": "USD",
                "total_amount": "2500.00",
                "document_text": "Sample text",
            },
            "usage": {"input_tokens": 10, "output_tokens": 10},
        }
        return 0, json.dumps(payload), ""

    extractor = ClaudeCodeExtractor(runner=mock_runner)
    extractor.extract(b"%PDF-1.4 sample", "test.pdf")

    assert "--allowedTools" in captured_argv
    allowed_idx = captured_argv.index("--allowedTools")
    assert captured_argv[allowed_idx + 1] == "Read(./invoice.pdf)"


@pytest.mark.safety
def test_intake_conflict_rolls_back_invoice() -> None:
    conn = _conn()

    class FailingIntakeRepo(SqliteRepository):
        def insert_document_intake(self, intake: Any) -> None:
            raise DuplicateRecord("Simulated conflict during intake write")

    repo = FailingIntakeRepo(conn)
    service = APService(repo, _FixedClock())
    pdf = _read_pdf("acme-po110-ok.pdf")

    with pytest.raises(DuplicateRecord, match="Simulated conflict"):
        service.ingest_document(pdf, "acme-po110-ok.pdf", FakeExtractor())

    cur = conn.cursor()
    assert cur.execute("SELECT count(*) FROM invoices").fetchone()[0] == 10


def test_anthropic_prompt_has_no_filename() -> None:
    client = MagicMock()
    msg = MagicMock()
    msg.stop_reason = "end_turn"
    block = MagicMock()
    block.text = json.dumps(
        {
            "is_invoice": True,
            "vendor_name": "ACME Supplies",
            "vendor_invoice_number": "A-1001",
            "po_number": "PO-110",
            "currency": "USD",
            "total_amount": "2500.00",
            "document_text": "Sample text",
        }
    )
    msg.content = [block]
    msg.usage = MagicMock(input_tokens=10, output_tokens=10)
    client.messages.create.return_value = msg

    extractor = AnthropicExtractor(client=client)
    untrusted_filename = "UNTRUSTED_INVOICE_NAME_12345.pdf"
    extractor.extract(b"%PDF-1.4 sample", untrusted_filename)

    call_kwargs = client.messages.create.call_args.kwargs
    messages = call_kwargs["messages"]
    text_content = messages[0]["content"][1]["text"]

    assert untrusted_filename not in text_content
    assert text_content == "Extract invoice fields from the document per JSON schema."
