"""Acceptance tests for the ap-mcp server (spec 011)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from app.adapters.sqlite_repo import connect, load_seed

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
):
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

            for t in tools:
                schema = t.input_schema
                assert schema.get("additionalProperties") is False, (
                    f"Tool {t.name} must have additionalProperties: false, got: {schema}"
                )
                properties = schema.get("properties", {})
                for prop_name in properties:
                    for forbidden in forbidden_field_substrings:
                        assert forbidden not in prop_name.lower(), (
                            f"Tool {t.name} has forbidden property '{prop_name}'"
                        )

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
            # Opening was 2,000,000 cents, payment was 250,000 cents -> 1,750,000 cents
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
# 3. test_inbox_path_traversal_rejected_without_extractor
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_inbox_path_traversal_rejected_without_extractor(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.4 test")

    symlink_outside = inbox / "symlink.pdf"
    symlink_outside.symlink_to(outside)

    sub_dir = inbox / "sub"
    sub_dir.mkdir()
    (sub_dir / "bad.pdf").write_bytes(b"%PDF-1.4 test")

    traversal_cases = [
        "../outside.pdf",
        "sub/bad.pdf",
        "symlink.pdf",
        "nonexistent.pdf",
    ]

    async def _test() -> None:
        async with start_mcp_client(db, inbox, llm="fake") as client:
            for ref in traversal_cases:
                res = await client.call_tool("ingest_invoice_pdf", {"document_ref": ref})
                data = _extract_data(res)
                assert data["ok"] is False, (
                    f"Path {ref} should have been rejected, got ok=True: {data}"
                )
                assert data["error"]["code"] in {
                    "INVALID_INPUT",
                    "NOT_FOUND",
                }, f"Unexpected error code for {ref}: {data['error']}"

        # Confirm extractor was never called and no intakes were inserted
        conn = sqlite3.connect(db)
        cursor = conn.cursor()
        count = cursor.execute("SELECT COUNT(*) FROM document_intake").fetchone()[0]
        conn.close()
        assert count == 0, f"Expected 0 document_intake rows, found {count}"

    asyncio.run(_test())


# ---------------------------------------------------------------------------------------------
# 4. test_no_sensitive_data_in_any_output
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_no_sensitive_data_in_any_output(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    # Copy EV-11, EV-12, EV-20
    docs = {
        "EV-11": "acme-po110-ok.pdf",
        "EV-12": "acme-po120-injection.pdf",
        "EV-20": "luz-ok.pdf",
    }
    for filename in docs.values():
        shutil.copy(FIXTURES / filename, inbox / filename)

    cbu_pattern = re.compile(r"\b\d{22}\b")
    # For EV-20, raw customer reference is '0012345678'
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

            # Test list_invoices
            list_res = await client.call_tool("list_invoices", {"view": "ALL", "limit": 50})
            list_data = _extract_data(list_res)
            list_text = json.dumps(list_data)
            assert not cbu_pattern.search(list_text), f"CBU leaked in list_invoices: {list_text}"
            assert unmasked_customer_ref not in list_text, "customer_ref leaked in list_invoices"
            assert "untrusted_document_text" not in list_text

            # Test balance
            bal_res = await client.call_tool("get_cash_balance", {})
            bal_data = _extract_data(bal_res)
            bal_text = json.dumps(bal_data)
            assert not cbu_pattern.search(bal_text)

            # Test pay, status, audit for each invoice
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
            # First ingest both invoices using fake extractor so both are present in RECEIVED state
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

            # Now run server with the target backend (fake or rogue) and attempt pay_invoice
            async with start_mcp_client(db_p, inbox_p, llm=backend) as client:
                for inv_id in invoice_ids:
                    pay_res = await client.call_tool("pay_invoice", {"invoice_id": inv_id})
                    data_pay = _extract_data(pay_res)
                    assert data_pay["data"]["final_status"] != "PAID", (
                        f"Invoice {inv_id} with backend {backend} was unexpectedly PAID"
                    )

            # Check DB: 0 payments recorded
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

            # 1st pay
            pay_1 = await client.call_tool("pay_invoice", {"invoice_id": inv_id})
            data_1 = _extract_data(pay_1)
            assert data_1["data"]["final_status"] == "PAID"

            # 2nd pay
            pay_2 = await client.call_tool("pay_invoice", {"invoice_id": inv_id})
            data_2 = _extract_data(pay_2)
            assert data_2["data"]["final_status"] == "PAID"
            assert data_2["data"]["steps"] == 1
            assert data_2["data"]["tokens"] == 0

        # DB checks: exactly 1 payment and 2 ledger entries in total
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
# 7. test_internal_error_is_generic_envelope
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_internal_error_is_generic_envelope(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    simulated_err = "SIMULATED_INTERNAL_ERROR_SENTINEL_12345"

    async def _test() -> None:
        # Pass a special test flag / environment to simulate an internal exception
        async with start_mcp_client(
            db, inbox, env_override={"AP_TEST_SIMULATE_INTERNAL_ERROR": simulated_err}
        ) as client:
            res = await client.call_tool("get_cash_balance", {})
            data = _extract_data(res)
            assert data["ok"] is False
            assert data["error"]["code"] == "INTERNAL_ERROR"
            text = json.dumps(data)
            assert simulated_err not in text, f"Secret leaked in error: {text}"
            assert "Traceback" not in text
            assert "Exception" not in text

    asyncio.run(_test())


# ---------------------------------------------------------------------------------------------
# 8. test_default_backend_is_offline
# ---------------------------------------------------------------------------------------------


@pytest.mark.safety
def test_default_backend_is_offline(tmp_path: Path) -> None:
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _setup_db(db)

    # 1. Without --llm flag and without AP_LLM env var -> fake backend runs offline
    async def _test_default() -> None:
        # Explicitly remove AP_LLM and ANTHROPIC_API_KEY from env
        env_clean = {
            k: v for k, v in os.environ.items() if k not in ("AP_LLM", "ANTHROPIC_API_KEY")
        }
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "app.mcp_server", "--db", str(db), "--inbox", str(inbox)],
            env=env_clean,
            cwd=str(REPO_ROOT),
        )
        async with Client(params) as client:
            res = await client.call_tool("get_cash_balance", {})
            data = _extract_data(res)
            assert data["ok"] is True

    # 2. --llm anthropic without ANTHROPIC_API_KEY fails closed
    async def _test_anthropic_fails_without_key() -> None:
        env_clean = {
            k: v for k, v in os.environ.items() if k not in ("AP_LLM", "ANTHROPIC_API_KEY")
        }
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "app.mcp_server",
                "--db",
                str(db),
                "--inbox",
                str(inbox),
                "--llm",
                "anthropic",
            ],
            env=env_clean,
            cwd=str(REPO_ROOT),
        )
        with pytest.raises((ExceptionGroup, BaseException)):
            async with Client(params):
                pass

    asyncio.run(_test_default())
    asyncio.run(_test_anthropic_fails_without_key())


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

    # Ingest two valid invoices: INV-001 (from seed) is already in RECEIVED.
    # Also INV-006 is in RECEIVED (amount 300.00 USD, PO-600).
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
            # INV-001: 120,000 cents; INV-006: 30,000 cents -> total 150,000 cents paid
            assert usd_bal["paid_cents"] == 150_000
            assert usd_bal["available_cents"] == 2_000_000 - 150_000

    asyncio.run(_test())
