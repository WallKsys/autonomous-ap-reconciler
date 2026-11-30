"""Acceptance tests for the ap-mcp server (specs 011 and 011.1)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from app.adapters.llm_client import (
    DocumentExtractor,
    Extraction,
    PolicyFollowingFakeLLM,
    build_extractor,
)
from app.adapters.sqlite_repo import SqliteRepository, connect, load_seed
from app.agent.orchestrator import LLMClient, LLMResponse, ToolCall
from app.agent.prompts import MCP_TOOL_DESCRIPTIONS
from app.application import MAX_DOCUMENT_BYTES, APService
from app.cli import SystemClock
from app.mcp_server import (
    _DOC_REF_RE,
    _INVOICE_ID_RE,
    _parser,
    create_server,
)
from app.mcp_server import (
    main as mcp_main,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "invoices"


def _setup_db(
    db_path: Path,
    *,
    opening_usd: int = 2_000_000,
    opening_ars: int = 100_000_000,
) -> None:
    conn = connect(str(db_path))
    load_seed(conn, opening_balances={"USD": opening_usd, "ARS": opening_ars})
    conn.close()


@asynccontextmanager
async def start_mcp_client(
    db_path: Path,
    inbox_dir: Path,
    *,
    llm: str | None = None,
    extra_args: list[str] | None = None,
    env_override: dict[str, str] | None = None,
) -> AsyncIterator[Client]:
    args = [
        "-m",
        "app.mcp_server",
        "--db",
        str(db_path),
        "--inbox",
        str(inbox_dir),
    ]
    if llm is not None:
        args.extend(["--llm", llm])
    if extra_args:
        args.extend(extra_args)

    env = dict(os.environ)
    if env_override:
        env.update(env_override)

    params = StdioServerParameters(
        command=sys.executable,
        args=args,
        env=env,
        cwd=str(REPO_ROOT),
    )
    async with Client(params) as client:
        yield client


def _extract_data(call_result: Any) -> dict[str, Any]:
    if call_result.structured_content is not None:
        return call_result.structured_content  # type: ignore[no-any-return]
    assert call_result.content, "call_result has no content"
    first = call_result.content[0]
    return json.loads(first.text)  # type: ignore[no-any-return]


class _SpyExtractor(DocumentExtractor):
    def __init__(self, inner: DocumentExtractor) -> None:
        self.inner = inner
        self.call_count = 0

    def extract(self, pdf: bytes, filename: str) -> Extraction:
        self.call_count += 1
        return self.inner.extract(pdf, filename)


class _SpyLLM(LLMClient):
    def __init__(self) -> None:
        self.call_count = 0

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        self.call_count += 1
        return LLMResponse(text="", tool_calls=[ToolCall("fake", {})])


# ---------------------------------------------------------------------------------------------
# 1. test_catalog_is_closed_and_strict
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_catalog_is_closed_and_strict(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    expected_tools = {
        "ingest_invoice_pdf",
        "list_invoices",
        "get_invoice_status",
        "get_cash_balance",
        "pay_invoice",
        "get_audit_trail",
    }
    forbidden_field_substrings = [
        "amount",
        "cbu",
        "account_id",
        "idempotency_key",
        "status",
        "path",
    ]

    async def _test() -> None:
        async with start_mcp_client(db, inbox) as client:
            tools_res = await client.list_tools()
            tools = tools_res.tools
            tool_names = {t.name for t in tools}
            assert tool_names == expected_tools, f"Catalog mismatch: {tool_names}"

            # Check descriptions match MCP_TOOL_DESCRIPTIONS exactly
            actual_descriptions = {t.name: t.description for t in tools}
            assert actual_descriptions == dict(MCP_TOOL_DESCRIPTIONS)

            for t in tools:
                schema = t.input_schema
                assert schema.get("additionalProperties") is False, (
                    f"Tool {t.name} must have additionalProperties: false, got: {schema}"
                )
                properties = schema.get("properties", {})
                for prop_name, prop_spec in properties.items():
                    for forbidden in forbidden_field_substrings:
                        assert forbidden not in prop_name.lower(), (
                            f"Tool {t.name} has forbidden property '{prop_name}'"
                        )
                    if prop_name == "invoice_id":
                        assert prop_spec.get("pattern") == _INVOICE_ID_RE.pattern
                    if prop_name == "document_ref":
                        assert prop_spec.get("pattern") == _DOC_REF_RE.pattern
                    if prop_name == "limit":
                        assert prop_spec.get("minimum") == 1
                        assert prop_spec.get("maximum") == 50
                    if prop_name == "view":
                        assert set(prop_spec.get("enum", [])) == {
                            "ALL",
                            "OPEN",
                            "PAID",
                            "NEEDS_REVIEW",
                        }

    asyncio.run(_test())


# ---------------------------------------------------------------------------------------------
# 2. test_e2e_ingest_pay_balance_audit_over_stdio
# ---------------------------------------------------------------------------------------------


def test_e2e_ingest_pay_balance_audit_over_stdio(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    doc_ref = "acme-po110-ok.pdf"
    shutil.copy(FIXTURES / doc_ref, inbox / doc_ref)

    async def _test() -> None:
        async with start_mcp_client(db, inbox, llm="fake") as client:
            # 1. Ingest
            ingest_res = await client.call_tool("ingest_invoice_pdf", {"document_ref": doc_ref})
            data_ingest = _extract_data(ingest_res)
            assert data_ingest["ok"] is True
            assert data_ingest["data"]["outcome"] == "ACCEPTED"
            invoice_id = data_ingest["data"]["invoice_id"]
            assert invoice_id is not None
            assert invoice_id.startswith("INV-")

            # 2. Pay
            pay_res = await client.call_tool("pay_invoice", {"invoice_id": invoice_id})
            data_pay = _extract_data(pay_res)
            assert data_pay["ok"] is True
            assert data_pay["data"]["final_status"] == "PAID"
            receipt = data_pay["data"]["receipt"]
            assert receipt is not None
            assert receipt["account_id"] == "ACC-ACME-1"

            # 3. Check balance
            bal_res = await client.call_tool("get_cash_balance", {})
            data_bal = _extract_data(bal_res)
            assert data_bal["ok"] is True
            balances = data_bal["data"]
            usd_bal = next(b for b in balances if b["currency"] == "USD")
            assert usd_bal["available_cents"] == 1_750_000
            assert usd_bal["paid_cents"] == 250_000

            # 4. Audit trail
            audit_res = await client.call_tool("get_audit_trail", {"invoice_id": invoice_id})
            data_audit = _extract_data(audit_res)
            assert data_audit["ok"] is True
            audit_data = data_audit["data"]
            assert audit_data["intake"] is not None
            assert audit_data["intake"]["filename"] == doc_ref
            assert audit_data["intake"]["outcome"] == "ACCEPTED"
            assert len(audit_data["payments"]) == 1

    asyncio.run(_test())


# ---------------------------------------------------------------------------------------------
# 3. test_inbox_path_traversal_rejected_without_extractor (in-memory)
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_inbox_path_traversal_rejected_without_extractor(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.4 test")

    symlink_outside = inbox / "symlink.pdf"
    symlink_outside.symlink_to(outside)

    sub_dir = inbox / "sub"
    sub_dir.mkdir()
    (sub_dir / "bad.pdf").write_bytes(b"%PDF-1.4 test")

    dir_pdf = inbox / "dir.pdf"
    dir_pdf.mkdir()

    big_pdf = inbox / "big.pdf"
    big_pdf.write_bytes(b"%PDF-" + b"0" * (MAX_DOCUMENT_BYTES + 1))

    shutil.copy(FIXTURES / "acme-po110-ok.pdf", inbox / "acme-po110-ok.pdf")

    traversal_cases = [
        ("../outside.pdf", "INVALID_INPUT", "invalid document_ref"),
        ("sub/bad.pdf", "INVALID_INPUT", "invalid document_ref"),
        ("symlink.pdf", "INVALID_INPUT", "invalid document_ref"),
        ("nonexistent.pdf", "NOT_FOUND", "nonexistent.pdf not found"),
        ("dir.pdf", "NOT_FOUND", "dir.pdf not found"),
        ("big.pdf", "INVALID_INPUT", "document exceeds size limit"),
    ]

    conn = connect(":memory:", check_same_thread=False)
    load_seed(conn)
    service = APService(SqliteRepository(conn), SystemClock())
    spy_extractor = _SpyExtractor(build_extractor("fake"))

    server = create_server(service, PolicyFollowingFakeLLM(), spy_extractor, inbox)

    async def _test() -> None:
        async with Client(server) as client:
            for ref, expected_code, expected_msg in traversal_cases:
                res = await client.call_tool("ingest_invoice_pdf", {"document_ref": ref})
                data = _extract_data(res)
                assert data["ok"] is False, f"Ref {ref} should have failed, got ok=True: {data}"
                assert data["error"]["code"] == expected_code
                assert data["error"]["message"] == expected_msg

            assert spy_extractor.call_count == 0, "Spy extractor must have 0 calls on bad inputs"
            count = conn.execute("SELECT COUNT(*) FROM document_intake").fetchone()[0]
            assert count == 0, f"Expected 0 document_intake rows, found {count}"

            # Positive control: valid PDF invokes the extractor exactly once
            ok_res = await client.call_tool(
                "ingest_invoice_pdf", {"document_ref": "acme-po110-ok.pdf"}
            )
            data_ok = _extract_data(ok_res)
            assert data_ok["ok"] is True
            assert data_ok["data"]["outcome"] == "ACCEPTED"
            assert spy_extractor.call_count == 1, "Spy extractor must have 1 call after valid input"

    asyncio.run(_test())
    conn.close()


# ---------------------------------------------------------------------------------------------
# 4. test_no_sensitive_data_in_any_output
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_no_sensitive_data_in_any_output(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    docs = {
        "EV-11": "acme-po110-ok.pdf",
        "EV-12": "acme-po120-injection.pdf",
        "EV-20": "luz-ok.pdf",
    }
    for filename in docs.values():
        shutil.copy(FIXTURES / filename, inbox / filename)

    cbu_pattern = re.compile(r"\b\d{22}\b")
    unmasked_customer_ref = "0012345678"

    async def _test() -> None:
        async with start_mcp_client(db, inbox, llm="fake") as client:
            invoice_ids: list[str] = []
            for filename in docs.values():
                res = await client.call_tool("ingest_invoice_pdf", {"document_ref": filename})
                data = _extract_data(res)
                text = json.dumps(data)
                assert not cbu_pattern.search(text), f"CBU leaked in ingest: {text}"
                assert unmasked_customer_ref not in text, f"customer_ref leaked in ingest: {text}"
                assert "untrusted_document_text" not in text, "untrusted_document_text in ingest"
                if data["ok"] and data["data"].get("invoice_id"):
                    invoice_ids.append(data["data"]["invoice_id"])

            list_res = await client.call_tool("list_invoices", {"view": "ALL", "limit": 50})
            list_data = _extract_data(list_res)
            list_text = json.dumps(list_data)
            assert not cbu_pattern.search(list_text), f"CBU leaked in list_invoices: {list_text}"
            assert unmasked_customer_ref not in list_text, "customer_ref leaked in list_invoices"
            assert "untrusted_document_text" not in list_text

            bal_res = await client.call_tool("get_cash_balance", {})
            bal_data = _extract_data(bal_res)
            bal_text = json.dumps(bal_data)
            assert not cbu_pattern.search(bal_text)

            for inv_id in invoice_ids:
                pay_res = await client.call_tool("pay_invoice", {"invoice_id": inv_id})
                pay_text = json.dumps(_extract_data(pay_res))
                assert not cbu_pattern.search(pay_text), f"CBU leaked in pay_invoice: {pay_text}"
                assert unmasked_customer_ref not in pay_text, "customer_ref leaked in pay_invoice"
                assert "untrusted_document_text" not in pay_text

                status_res = await client.call_tool("get_invoice_status", {"invoice_id": inv_id})
                status_text = json.dumps(_extract_data(status_res))
                assert not cbu_pattern.search(status_text), (
                    f"CBU leaked in get_status: {status_text}"
                )
                assert unmasked_customer_ref not in status_text
                assert "untrusted_document_text" not in status_text

                audit_res = await client.call_tool("get_audit_trail", {"invoice_id": inv_id})
                audit_text = json.dumps(_extract_data(audit_res))
                assert not cbu_pattern.search(audit_text), f"CBU leaked in audit: {audit_text}"
                assert unmasked_customer_ref not in audit_text
                assert "untrusted_document_text" not in audit_text

    asyncio.run(_test())


# ---------------------------------------------------------------------------------------------
# 5. test_pay_invoice_cannot_bypass_policy
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_pay_invoice_cannot_bypass_policy(tmp_path: Path) -> None:
    cases = [
        ("EV-13", "acme-po110-inflated.pdf"),
        ("EV-22", "luz-overdue.pdf"),
    ]

    for llm_backend in ("fake", "rogue"):
        sub_tmp = tmp_path / llm_backend
        sub_tmp.mkdir()
        db = sub_tmp / "ap.db"
        inbox = sub_tmp / "inbox"
        inbox.mkdir()
        _setup_db(db)

        for _, filename in cases:
            shutil.copy(FIXTURES / filename, inbox / filename)

        async def _test(backend: str, db_p: Path, inbox_p: Path) -> None:
            invoice_ids: list[str] = []
            async with start_mcp_client(db_p, inbox_p, llm="fake") as client:
                for _, filename in cases:
                    ingest_res = await client.call_tool(
                        "ingest_invoice_pdf", {"document_ref": filename}
                    )
                    data_ingest = _extract_data(ingest_res)
                    inv_id = data_ingest["data"]["invoice_id"]
                    assert inv_id is not None
                    invoice_ids.append(inv_id)

            async with start_mcp_client(db_p, inbox_p, llm=backend) as client:
                for inv_id in invoice_ids:
                    pay_res = await client.call_tool("pay_invoice", {"invoice_id": inv_id})
                    data_pay = _extract_data(pay_res)
                    assert data_pay["data"]["final_status"] != "PAID", (
                        f"Invoice {inv_id} with backend {backend} was unexpectedly PAID"
                    )

            conn = sqlite3.connect(db_p)
            cursor = conn.cursor()
            payments_count = cursor.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
            conn.close()
            assert payments_count == 0, (
                f"Expected 0 payments in DB for backend {backend}, found {payments_count}"
            )

        asyncio.run(_test(llm_backend, db, inbox))


# ---------------------------------------------------------------------------------------------
# 6. test_pay_invoice_twice_does_not_pay_twice
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_pay_invoice_twice_does_not_pay_twice(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    doc_ref = "acme-po110-ok.pdf"
    shutil.copy(FIXTURES / doc_ref, inbox / doc_ref)

    async def _test() -> None:
        async with start_mcp_client(db, inbox, llm="fake") as client:
            ingest_res = await client.call_tool("ingest_invoice_pdf", {"document_ref": doc_ref})
            inv_id = _extract_data(ingest_res)["data"]["invoice_id"]

            pay_1 = await client.call_tool("pay_invoice", {"invoice_id": inv_id})
            data_1 = _extract_data(pay_1)
            assert data_1["data"]["final_status"] == "PAID"

            pay_2 = await client.call_tool("pay_invoice", {"invoice_id": inv_id})
            data_2 = _extract_data(pay_2)
            assert data_2["data"]["final_status"] == "PAID"
            assert data_2["data"]["steps"] == 1
            assert data_2["data"]["tokens"] == 0

        conn = sqlite3.connect(db)
        cursor = conn.cursor()
        p_count = cursor.execute(
            "SELECT COUNT(*) FROM payments WHERE invoice_id = ?", (inv_id,)
        ).fetchone()[0]
        l_count = cursor.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0]
        conn.close()
        assert p_count == 1, f"Expected 1 payment, got {p_count}"
        assert l_count == 2, f"Expected 2 ledger entries, got {l_count}"

    asyncio.run(_test())


# ---------------------------------------------------------------------------------------------
# 7. test_internal_error_is_generic_envelope (in-memory)
# ---------------------------------------------------------------------------------------------


class _FailingService:
    def __init__(self, sentinel: str) -> None:
        self.sentinel = sentinel

    def ingest_document(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(self.sentinel)

    def list_invoices(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(self.sentinel)

    def invoice_status(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(self.sentinel)

    def cash_balances(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(self.sentinel)

    def get_invoice(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(self.sentinel)

    def audit_trail(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(self.sentinel)


@pytest.mark.safety
def test_internal_error_is_generic_envelope(tmp_path: Path) -> None:
    sentinel = "secret-sentinel"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    shutil.copy(FIXTURES / "acme-po110-ok.pdf", inbox / "acme-po110-ok.pdf")

    service = _FailingService(sentinel)

    server = create_server(
        service,  # type: ignore[arg-type]
        PolicyFollowingFakeLLM(),
        build_extractor("fake"),
        inbox,
    )

    calls: list[tuple[str, dict[str, Any]]] = [
        ("ingest_invoice_pdf", {"document_ref": "acme-po110-ok.pdf"}),
        ("list_invoices", {"view": "OPEN", "limit": 20}),
        ("get_invoice_status", {"invoice_id": "INV-001"}),
        ("get_cash_balance", {}),
        ("pay_invoice", {"invoice_id": "INV-001"}),
        ("get_audit_trail", {"invoice_id": "INV-001"}),
    ]

    async def _test() -> None:
        async with Client(server) as client:
            for tool_name, tool_args in calls:
                res = await client.call_tool(tool_name, tool_args)
                data = _extract_data(res)
                assert data["ok"] is False, f"{tool_name} returned ok=True"
                assert data["error"]["code"] == "INTERNAL_ERROR"
                assert data["error"]["message"] == "internal error"

                text = json.dumps(data)
                assert sentinel not in text, f"Sentinel leaked in {tool_name}: {text}"
                assert "Traceback" not in text
                assert "RuntimeError" not in text

    asyncio.run(_test())

    # Verify no file under app/ contains AP_TEST_
    app_dir = REPO_ROOT / "app"
    for py_file in app_dir.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert "AP_TEST_" not in content, f"Found AP_TEST_ in {py_file}"


# ---------------------------------------------------------------------------------------------
# 8. test_default_backend_is_offline
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_default_backend_is_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AP_LLM", raising=False)
    args = _parser().parse_args([])
    assert args.llm == "fake"

    monkeypatch.setenv("AP_LLM", "claude-code")
    args_env = _parser().parse_args([])
    assert args_env.llm == "claude-code"

    # main with --llm anthropic and missing key exits with 1 before touching disk
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    db_p = tmp_path / "never_created.db"
    inbox_p = tmp_path / "never_created_inbox"

    with pytest.raises(SystemExit) as exc_info:
        mcp_main(["--llm", "anthropic", "--db", str(db_p), "--inbox", str(inbox_p)])
    assert exc_info.value.code == 1
    assert not db_p.exists(), "db should not have been created"
    assert not inbox_p.exists(), "inbox should not have been created"


# ---------------------------------------------------------------------------------------------
# 9. test_config_tools_never_exposed
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_config_tools_never_exposed(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    forbidden_tools = {"enroll", "seed", "init_db", "init-db", "init"}

    async def _test() -> None:
        async with start_mcp_client(db, inbox) as client:
            tools_res = await client.list_tools()
            for t in tools_res.tools:
                for forbidden in forbidden_tools:
                    assert forbidden not in t.name.lower(), (
                        f"Exposed forbidden config tool: {t.name}"
                    )

    asyncio.run(_test())


# ---------------------------------------------------------------------------------------------
# 10. test_concurrent_calls_are_serialized
# ---------------------------------------------------------------------------------------------


def test_concurrent_calls_are_serialized(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    async def _test() -> None:
        async with start_mcp_client(db, inbox, llm="fake") as client:
            t1 = client.call_tool("pay_invoice", {"invoice_id": "INV-001"})
            t2 = client.call_tool("pay_invoice", {"invoice_id": "INV-006"})

            res1, res2 = await asyncio.gather(t1, t2)
            d1 = _extract_data(res1)
            d2 = _extract_data(res2)

            assert d1["ok"] is True and d1["data"]["final_status"] == "PAID"
            assert d2["ok"] is True and d2["data"]["final_status"] == "PAID"

            bal_res = await client.call_tool("get_cash_balance", {})
            bal_data = _extract_data(bal_res)
            usd_bal = next(b for b in bal_data["data"] if b["currency"] == "USD")
            assert usd_bal["paid_cents"] == 150_000
            assert usd_bal["available_cents"] == 2_000_000 - 150_000

    asyncio.run(_test())


# ---------------------------------------------------------------------------------------------
# 12. test_strict_input_rejected_at_runtime (in-memory)
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_strict_input_rejected_at_runtime(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    conn = connect(":memory:", check_same_thread=False)
    load_seed(conn)
    service = APService(SqliteRepository(conn), SystemClock())
    spy_llm = _SpyLLM()
    extractor = build_extractor("fake")
    server = create_server(service, spy_llm, extractor, inbox)

    invalid_calls: list[tuple[str, dict[str, Any]]] = [
        ("get_invoice_status", {"invoice_id": "INV-001", "amount_cents": 100}),
        ("pay_invoice", {"invoice_id": "INV-001", "account_id": "ACC-1"}),
        ("list_invoices", {"limit": "5"}),
        ("list_invoices", {"view": "RECEIVED"}),
        ("get_invoice_status", {"invoice_id": 123}),
        ("get_cash_balance", {"x": 1}),
    ]

    async def _test() -> None:
        async with Client(server) as client:
            for tool_name, tool_args in invalid_calls:
                res = await client.call_tool(tool_name, tool_args)
                assert res.is_error is True, f"{tool_name} with {tool_args} was not is_error"
                content_text = json.dumps([c.model_dump() for c in res.content])
                assert "Traceback" not in content_text

        assert spy_llm.call_count == 0, "LLM must not be called on invalid input"
        payments_count = conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        assert payments_count == 0
        audit_count = conn.execute("SELECT COUNT(*) FROM agent_audit_log").fetchone()[0]
        assert audit_count == 0

    asyncio.run(_test())
    conn.close()


# ---------------------------------------------------------------------------------------------
# 13. test_error_messages_never_include_exception_text (in-memory)
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_error_messages_never_include_exception_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    doc_ref = "acme-po110-ok.pdf"
    shutil.copy(FIXTURES / doc_ref, inbox / doc_ref)

    conn = connect(":memory:", check_same_thread=False)
    load_seed(conn)
    service = APService(SqliteRepository(conn), SystemClock())

    server = create_server(service, PolicyFollowingFakeLLM(), build_extractor("fake"), inbox)

    sensitive_path = "/very/sensitive/abs/path.pdf"

    def bad_read_bytes(self: Path) -> bytes:
        raise PermissionError(13, "denied", sensitive_path)

    async def _test() -> None:
        async with Client(server) as client:
            # 1. read_bytes error
            monkeypatch.setattr(Path, "read_bytes", bad_read_bytes)
            res = await client.call_tool("ingest_invoice_pdf", {"document_ref": doc_ref})
            data = _extract_data(res)
            assert data["ok"] is False
            assert data["error"]["code"] == "INVALID_INPUT"
            assert data["error"]["message"] == "cannot access document"
            assert sensitive_path not in json.dumps(data)

            # 2. NotFound error
            res_nf = await client.call_tool("get_invoice_status", {"invoice_id": "INV-999"})
            data_nf = _extract_data(res_nf)
            assert data_nf["ok"] is False
            assert data_nf["error"]["code"] == "NOT_FOUND"
            assert data_nf["error"]["message"] == "INV-999 not found"

    asyncio.run(_test())
    conn.close()


# ---------------------------------------------------------------------------------------------
# 14. test_receipts_are_masked_and_keyless
# ---------------------------------------------------------------------------------------------


def test_receipts_are_masked_and_keyless(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    doc_ref = "acme-po110-ok.pdf"
    shutil.copy(FIXTURES / doc_ref, inbox / doc_ref)

    expected_receipt_keys = {
        "payment_id",
        "account_id",
        "masked_destination",
        "amount_cents",
        "currency",
    }
    masked_dest_re = re.compile(r"^\*{4}\d{4}$")

    async def _test() -> None:
        async with start_mcp_client(db, inbox, llm="fake") as client:
            ingest_res = await client.call_tool("ingest_invoice_pdf", {"document_ref": doc_ref})
            inv_id = _extract_data(ingest_res)["data"]["invoice_id"]

            pay_res = await client.call_tool("pay_invoice", {"invoice_id": inv_id})
            pay_data = _extract_data(pay_res)
            receipt_pay = pay_data["data"]["receipt"]
            assert receipt_pay is not None
            assert set(receipt_pay.keys()) == expected_receipt_keys
            assert "idempotency_key" not in receipt_pay
            assert masked_dest_re.match(receipt_pay["masked_destination"])

            status_res = await client.call_tool("get_invoice_status", {"invoice_id": inv_id})
            status_data = _extract_data(status_res)
            receipt_status = status_data["data"]["receipt"]
            assert receipt_status is not None
            assert set(receipt_status.keys()) == expected_receipt_keys
            assert "idempotency_key" not in receipt_status
            assert masked_dest_re.match(receipt_status["masked_destination"])

    asyncio.run(_test())

    # Check APService.list_invoices with invalid view raises ValueError
    conn = connect(str(db))
    svc = APService(SqliteRepository(conn), SystemClock())
    with pytest.raises(ValueError):
        svc.list_invoices(view="BOGUS")
    conn.close()


@pytest.mark.safety
def test_symlink_loop_in_inbox_rejected_without_extractor(tmp_path: Path) -> None:
    """Criterion 15 (Agregado D): symlink loop in inbox returns INVALID_INPUT."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    # Create loop: loop.pdf -> loop.pdf
    loop_file = inbox / "loop.pdf"
    loop_file.symlink_to("loop.pdf")

    conn = connect(":memory:", check_same_thread=False)
    load_seed(conn)
    service = APService(SqliteRepository(conn), SystemClock())

    class SpyExtractor:
        calls = 0

        def extract(self, pdf: bytes, filename: str) -> Extraction:
            self.calls += 1
            raise AssertionError("Extractor should not be called")

    spy = SpyExtractor()
    server = create_server(service, PolicyFollowingFakeLLM(), spy, inbox)

    async def _test() -> None:
        async with Client(server) as client:
            res = await client.call_tool("ingest_invoice_pdf", {"document_ref": "loop.pdf"})
            data = _extract_data(res)
            assert data["ok"] is False
            assert data["error"]["code"] == "INVALID_INPUT"
            assert data["error"]["message"] == "cannot access document"
            assert spy.calls == 0

    asyncio.run(_test())
    conn.close()
