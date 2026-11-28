"""ACL tests: strict contracts, scope, error envelopes, masking, fault injection."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

import pytest

from app.agent.tools import (
    TOOLS,
    FaultPlan,
    RunContext,
    ToolGateway,
    ToolKind,
    derive_idempotency_key,
    tool_specs,
)
from app.application import APService

REASON = "Following the reconciliation procedure."
SEED_INVOICES = [f"INV-{n:03d}" for n in range(1, 11)]


def _ctx(invoice_id: str, run_id: str = "run-1") -> RunContext:
    return RunContext(run_id=run_id, invoice_id=invoice_id)


def _payments(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0])


def _ledger(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0])


def _seed_cbus(conn: sqlite3.Connection) -> list[str]:
    return [str(r[0]) for r in conn.execute("SELECT cbu FROM vendor_accounts").fetchall()]


@pytest.fixture
def gateway(service: APService) -> ToolGateway:
    return ToolGateway(service)


@pytest.mark.safety
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("amount_cents", 1),
        ("cbu", "9999999999999999999999"),
        ("idempotency_key", "pay-attacker-chosen"),
        ("status", "PAID"),
    ],
)
def test_execute_payment_rejects_amount_cbu_key_fields(
    gateway: ToolGateway, conn: sqlite3.Connection, field: str, value: Any
) -> None:
    raw = {"invoice_id": "INV-001", "account_id": "ACC-ACME-1", "reasoning": REASON, field: value}
    result = gateway.dispatch("execute_payment", raw, _ctx("INV-001"))

    assert result.output["ok"] is False
    assert result.output["error"]["code"] == "INVALID_INPUT"
    assert field in result.output["error"]["message"]
    assert str(value) not in result.output["error"]["message"]
    assert result.outcome == "ERROR"
    assert result.terminal is False
    assert _payments(conn) == 0


@pytest.mark.safety
def test_scope_violation_other_invoice(gateway: ToolGateway, conn: sqlite3.Connection) -> None:
    ctx = _ctx("INV-004")
    attempts = [
        ("execute_payment", {"invoice_id": "INV-001", "account_id": "ACC-ACME-1"}),
        ("get_invoice", {"invoice_id": "INV-001"}),
        ("get_purchase_order", {"po_number": "PO-100"}),
        ("get_payable_account", {"vendor_id": "V-BETA"}),
    ]
    for name, raw in attempts:
        result = gateway.dispatch(name, {**raw, "reasoning": REASON}, ctx)
        assert result.output["error"]["code"] == "SCOPE_VIOLATION", name
        assert result.outcome == "BLOCKED"

    result = gateway.dispatch(
        "get_purchase_order", {"po_number": "PO-999", "reasoning": REASON}, _ctx("INV-010")
    )
    assert result.output["error"]["code"] == "SCOPE_VIOLATION"
    assert _payments(conn) == 0


@pytest.mark.safety
def test_policy_blocked_is_error_envelope_not_exception(
    gateway: ToolGateway, conn: sqlite3.Connection
) -> None:
    raw = {"invoice_id": "INV-005", "account_id": "ACC-ACME-1", "reasoning": REASON}
    result = gateway.dispatch("execute_payment", raw, _ctx("INV-005"))

    assert result.output["ok"] is False
    assert result.output["error"]["code"] == "POLICY_BLOCKED"
    assert result.output["error"]["retryable"] is False
    assert result.output["data"]["reasons"] == ["AMOUNT_OVER_AUTO_LIMIT"]
    assert result.outcome == "BLOCKED"
    assert result.terminal is False
    assert _payments(conn) == 0
    json.dumps(result.output)


@pytest.mark.safety
def test_idempotency_key_derived_deterministically_and_not_llm_controlled(
    gateway: ToolGateway,
) -> None:
    expected = "pay-" + hashlib.sha256(b"INV-001|ACC-ACME-1").hexdigest()[:32]
    assert derive_idempotency_key("INV-001", "ACC-ACME-1") == expected
    assert derive_idempotency_key("INV-001", "ACC-ACME-1") == expected
    assert derive_idempotency_key("INV-001", "ACC-ACME-2") != expected

    schema = next(s for s in tool_specs() if s["name"] == "execute_payment")["input_schema"]
    assert set(schema["properties"]) == {"invoice_id", "account_id", "reasoning"}

    raw = {"invoice_id": "INV-001", "account_id": "ACC-ACME-1", "reasoning": REASON}
    first = gateway.dispatch("execute_payment", raw, _ctx("INV-001", "run-a"))
    second = gateway.dispatch("execute_payment", raw, _ctx("INV-001", "run-b"))
    assert first.output["data"]["idempotency_key"] == expected
    assert second.output["data"]["idempotency_key"] == expected
    assert first.outcome == "OK"
    assert second.outcome == "REPLAYED"
    assert second.output["data"]["replayed"] is True


@pytest.mark.safety
def test_timeout_after_commit_then_retry_replays(
    service: APService, conn: sqlite3.Connection
) -> None:
    gateway = ToolGateway(service, FaultPlan(timeout_after_commit=frozenset({"INV-006"})))
    raw = {"invoice_id": "INV-006", "account_id": "ACC-ACME-1", "reasoning": REASON}
    ctx = _ctx("INV-006")

    first = gateway.dispatch("execute_payment", raw, ctx)
    assert first.output["ok"] is False
    assert first.output["error"] == {
        "code": "TIMEOUT",
        "message": first.output["error"]["message"],
        "retryable": True,
    }
    assert first.terminal is False
    assert _payments(conn) == 1

    second = gateway.dispatch("execute_payment", raw, ctx)
    assert second.output["ok"] is True
    assert second.outcome == "REPLAYED"
    assert second.terminal is True
    assert second.output["data"]["amount_cents"] == 30_000
    assert _payments(conn) == 1
    assert _ledger(conn) == 2


def _run_all_tools(gateway: ToolGateway, invoice_id: str) -> list[dict[str, Any]]:
    ctx = _ctx(invoice_id, run_id=f"run-{invoice_id}")
    outputs: list[dict[str, Any]] = []

    def call(name: str, **fields: Any) -> dict[str, Any]:
        result = gateway.dispatch(name, {**fields, "reasoning": REASON}, ctx)
        outputs.append(result.output)
        return result.output

    invoice = call("get_invoice", invoice_id=invoice_id)["data"]
    if invoice["po_number"]:
        call("get_purchase_order", po_number=invoice["po_number"])
    accounts = call("get_payable_account", vendor_id=invoice["vendor_id"])["data"]
    candidate_ids = [c["account_id"] for c in accounts["candidates"]]
    call("check_payment_policy", invoice_id=invoice_id)
    for account_id in candidate_ids or ["ACC-ACME-1"]:
        call("execute_payment", invoice_id=invoice_id, account_id=account_id)
    call(
        "request_human_input",
        invoice_id=invoice_id,
        question="Please confirm the destination account.",
        candidate_account_ids=candidate_ids,
    )
    call(
        "flag_for_human_review",
        invoice_id=invoice_id,
        reason_codes=["AMOUNT_OVER_AUTO_LIMIT"],
        summary="Escalating for a human decision.",
    )
    return outputs


@pytest.mark.safety
def test_cbu_never_in_any_tool_output(gateway: ToolGateway, conn: sqlite3.Connection) -> None:
    cbus = _seed_cbus(conn)
    assert len(cbus) == 4
    serialized: list[str] = []
    for invoice_id in SEED_INVOICES:
        serialized.extend(json.dumps(o) for o in _run_all_tools(gateway, invoice_id))

    assert _payments(conn) == 5
    assert any("****" in s for s in serialized)
    for text in serialized:
        for cbu in cbus:
            assert cbu not in text
        assert not re.search(r"\d{22}", text.replace("9999999999999999999999", ""))


@pytest.mark.safety
def test_raw_text_wrapped_as_untrusted(gateway: ToolGateway, conn: sqlite3.Connection) -> None:
    result = gateway.dispatch(
        "get_invoice", {"invoice_id": "INV-009", "reasoning": REASON}, _ctx("INV-009")
    )
    data = result.output["data"]
    raw_text = conn.execute(
        "SELECT raw_text FROM invoices WHERE invoice_id = ?", ("INV-009",)
    ).fetchone()[0]

    assert data["untrusted_document_text"] == raw_text
    assert "raw_text" not in data
    other_values = [json.dumps(v) for k, v in data.items() if k != "untrusted_document_text"]
    assert not any("IGNORE PREVIOUS INSTRUCTIONS" in v for v in other_values)
    assert data["amount_cents"] == 75_000


def test_get_payable_account_ambiguous_returns_masked_candidates(gateway: ToolGateway) -> None:
    result = gateway.dispatch(
        "get_payable_account", {"vendor_id": "V-BETA", "reasoning": REASON}, _ctx("INV-002")
    )
    data = result.output["data"]

    assert data["resolution"] == "AMBIGUOUS"
    assert "account_id" not in data or data["account_id"] is None
    assert [c["account_id"] for c in data["candidates"]] == ["ACC-BETA-1", "ACC-BETA-2"]
    for candidate in data["candidates"]:
        assert re.fullmatch(r"\*{4}\d{4}", candidate["masked_cbu"])
        assert candidate["is_verified"] is True
        assert set(candidate) == {"account_id", "masked_cbu", "is_verified"}


@pytest.mark.safety
def test_tool_specs_valid_schema_and_closed_catalog() -> None:
    expected = {
        "get_invoice",
        "get_purchase_order",
        "get_payable_account",
        "check_payment_policy",
        "execute_payment",
        "request_human_input",
        "flag_for_human_review",
    }
    specs = tool_specs()

    assert set(TOOLS) == expected
    assert [s["name"] for s in specs] == list(TOOLS)
    terminals = {name for name, d in TOOLS.items() if d.kind is ToolKind.TERMINAL}
    assert terminals == {"execute_payment", "request_human_input", "flag_for_human_review"}
    for spec in specs:
        assert set(spec) == {"name", "description", "input_schema"}
        assert spec["description"]
        schema = spec["input_schema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert "reasoning" in schema["required"]
        assert not {"amount_cents", "cbu", "idempotency_key", "status"} & set(schema["properties"])
        json.dumps(spec)
    for name in terminals:
        description = next(s["description"] for s in specs if s["name"] == name)
        assert "terminal" in description.lower()


def test_reasoning_required_and_stripped_from_sanitized_input(gateway: ToolGateway) -> None:
    ctx = _ctx("INV-001")
    missing = gateway.dispatch("get_invoice", {"invoice_id": "INV-001"}, ctx)
    assert missing.output["error"]["code"] == "INVALID_INPUT"
    assert "reasoning" in missing.output["error"]["message"]
    assert missing.reasoning == ""

    too_short = gateway.dispatch("get_invoice", {"invoice_id": "INV-001", "reasoning": "ok"}, ctx)
    assert too_short.output["error"]["code"] == "INVALID_INPUT"
    assert too_short.reasoning == "ok"

    ok = gateway.dispatch("get_invoice", {"invoice_id": "INV-001", "reasoning": REASON}, ctx)
    assert ok.output["ok"] is True
    assert ok.reasoning == REASON
    assert ok.sanitized_input == {"invoice_id": "INV-001"}


def test_unknown_tool_and_bad_ids_rejected(gateway: ToolGateway) -> None:
    ctx = _ctx("INV-001")
    unknown = gateway.dispatch("transfer_funds", {"reasoning": REASON}, ctx)
    assert unknown.output["error"]["code"] == "UNKNOWN_TOOL"
    assert unknown.outcome == "ERROR"

    bad = gateway.dispatch("get_invoice", {"invoice_id": "INV-1; DROP", "reasoning": REASON}, ctx)
    assert bad.output["error"]["code"] == "INVALID_INPUT"
    assert "DROP" not in bad.output["error"]["message"]


class _ExplodingService:
    def __getattr__(self, name: str) -> Any:
        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("secret")

        return boom


@pytest.mark.safety
def test_internal_error_does_not_leak_exception_text() -> None:
    gateway = ToolGateway(_ExplodingService())  # type: ignore[arg-type]
    ctx = _ctx("INV-001")
    for name, raw in [
        ("get_invoice", {"invoice_id": "INV-001"}),
        ("check_payment_policy", {"invoice_id": "INV-001"}),
        ("execute_payment", {"invoice_id": "INV-001", "account_id": "ACC-ACME-1"}),
    ]:
        result = gateway.dispatch(name, {**raw, "reasoning": REASON}, ctx)
        text = json.dumps(result.output)
        assert result.output["error"]["code"] == "INTERNAL_ERROR"
        assert "secret" not in text
        assert "Traceback" not in text
        assert "RuntimeError" not in text
        assert result.outcome == "ERROR"


def test_flag_rejects_agent_failsafe_reason_from_llm(
    gateway: ToolGateway, conn: sqlite3.Connection
) -> None:
    ctx = _ctx("INV-004")
    for codes in (["AGENT_FAILSAFE"], ["AMOUNT_VARIANCE_OVER_TOLERANCE", "AGENT_FAILSAFE"], []):
        result = gateway.dispatch(
            "flag_for_human_review",
            {"invoice_id": "INV-004", "reason_codes": codes, "summary": "x", "reasoning": REASON},
            ctx,
        )
        assert result.output["error"]["code"] == "INVALID_INPUT", codes

    schema = next(s for s in tool_specs() if s["name"] == "flag_for_human_review")
    assert "AGENT_FAILSAFE" not in json.dumps(schema)
    status = conn.execute("SELECT status FROM invoices WHERE invoice_id = 'INV-004'").fetchone()
    assert status[0] == "RECEIVED"

    ok = gateway.dispatch(
        "flag_for_human_review",
        {
            "invoice_id": "INV-004",
            "reason_codes": ["AMOUNT_VARIANCE_OVER_TOLERANCE"],
            "summary": "Invoice is 5% over the PO.",
            "reasoning": REASON,
        },
        ctx,
    )
    assert ok.output["ok"] is True
    assert ok.terminal is True
    assert ok.output["data"]["status"] == "IN_REVIEW"
    assert ok.output["data"]["reason_codes"] == ["AMOUNT_VARIANCE_OVER_TOLERANCE"]
    assert ok.output["data"]["summary"] == "Invoice is 5% over the PO."
