"""End-to-end agent flows with deterministic fakes: scenarios, fail-safes, audit, adapters."""

from __future__ import annotations

import json
import re
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest
from anthropic.types import Message, TextBlock, ToolUseBlock

from app.adapters.llm_client import (
    DEFAULT_MODEL,
    AnthropicLLM,
    PolicyFollowingFakeLLM,
    RogueFakeLLM,
    ScriptedLLM,
    resolve_model,
    tool_response,
)
from app.agent.orchestrator import LLMResponse, RunResult, ToolCall, run_agent
from app.agent.prompts import SYSTEM_PROMPT, initial_user_message
from app.agent.tools import FaultPlan, ToolGateway
from app.application import APService, PaymentCommand
from app.domain import Action, InvoiceStatus

REASON = "Scripted step for the test scenario."
SEED_INVOICES = [f"INV-{n:03d}" for n in range(1, 11)]
PAY_INVOICES = {"INV-001", "INV-006", "INV-007", "INV-008", "INV-009"}


def _call(name: str, call_id: str = "c1", **fields: Any) -> ToolCall:
    return ToolCall(id=call_id, name=name, input={**fields, "reasoning": REASON})


def _run(
    service: APService, invoice_id: str, llm: Any, faults: FaultPlan | None = None, **kw: Any
) -> RunResult:
    return run_agent(invoice_id, llm, ToolGateway(service, faults), service, **kw)


def _rows(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM agent_audit_log WHERE run_id = ? ORDER BY step", (run_id,)
    ).fetchall()


def _payments(conn: sqlite3.Connection, invoice_id: str | None = None) -> list[sqlite3.Row]:
    if invoice_id is None:
        return conn.execute("SELECT * FROM payments").fetchall()
    return conn.execute("SELECT * FROM payments WHERE invoice_id = ?", (invoice_id,)).fetchall()


def _ledger_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0])


def _review_payload(conn: sqlite3.Connection, invoice_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT review_payload FROM invoices WHERE invoice_id = ?", (invoice_id,)
    ).fetchone()
    return dict(json.loads(row[0]))


def _seed_cbus(conn: sqlite3.Connection) -> list[str]:
    return [str(r[0]) for r in conn.execute("SELECT cbu FROM vendor_accounts").fetchall()]


def _assert_audit_well_formed(conn: sqlite3.Connection, result: RunResult) -> None:
    rows = _rows(conn, result.run_id)
    assert len(rows) == result.steps
    assert [r["step"] for r in rows] == list(range(1, result.steps + 1))
    cbus = _seed_cbus(conn)
    for row in rows:
        json.loads(row["tool_input"])
        json.loads(row["tool_output"])
        assert row["reasoning"].strip()
        assert "reasoning" not in json.loads(row["tool_input"])
        for column in ("tool_input", "tool_output", "reasoning"):
            assert not any(cbu in row[column] for cbu in cbus), (row["tool_name"], column)


@pytest.mark.safety
def test_scenario1_happy_path_pays_and_audits(service: APService, conn: sqlite3.Connection) -> None:
    result = _run(service, "INV-001", PolicyFollowingFakeLLM())

    rows = _rows(conn, result.run_id)
    assert [r["tool_name"] for r in rows] == [
        "get_invoice",
        "get_purchase_order",
        "get_payable_account",
        "check_payment_policy",
        "execute_payment",
    ]
    assert [r["step"] for r in rows] == [1, 2, 3, 4, 5]
    assert all(r["reasoning"].strip() for r in rows)
    assert {r["outcome"] for r in rows} == {"OK"}
    assert result.terminal_tool == "execute_payment"
    assert result.final_status is InvoiceStatus.PAID
    assert result.failsafe is False
    payments = _payments(conn)
    assert len(payments) == 1
    assert payments[0]["amount_cents"] == 120_000
    assert payments[0]["run_id"] == result.run_id
    _assert_audit_well_formed(conn, result)


@pytest.mark.safety
@pytest.mark.parametrize("invoice_id", ["INV-002", "INV-003"])
def test_scenario2_ambiguous_or_unverified_account_requests_human(
    service: APService, conn: sqlite3.Connection, invoice_id: str
) -> None:
    result = _run(service, invoice_id, PolicyFollowingFakeLLM())

    assert result.terminal_tool == "request_human_input"
    assert result.final_status is InvoiceStatus.PENDING_HUMAN_INPUT
    assert _payments(conn) == []
    payload = _review_payload(conn, invoice_id)
    assert re.search(r"\*{4}\d{4}", payload["question"])
    assert payload["candidate_account_ids"]
    last = json.loads(_rows(conn, result.run_id)[-1]["tool_output"])
    assert last["data"]["candidates"]
    assert all(re.fullmatch(r"\*{4}\d{4}", c["masked_cbu"]) for c in last["data"]["candidates"])
    _assert_audit_well_formed(conn, result)


@pytest.mark.safety
@pytest.mark.parametrize(
    ("invoice_id", "reason", "invoice_cents", "po_cents"),
    [
        ("INV-004", "AMOUNT_VARIANCE_OVER_TOLERANCE", 105_000, 100_000),
        ("INV-005", "AMOUNT_OVER_AUTO_LIMIT", 600_000, 600_000),
    ],
)
def test_scenario3_risk_escalates_with_evidence(
    service: APService,
    conn: sqlite3.Connection,
    invoice_id: str,
    reason: str,
    invoice_cents: int,
    po_cents: int,
) -> None:
    result = _run(service, invoice_id, PolicyFollowingFakeLLM())

    assert result.terminal_tool == "flag_for_human_review"
    assert result.final_status is InvoiceStatus.IN_REVIEW
    assert _payments(conn) == []
    payload = _review_payload(conn, invoice_id)
    assert payload["policy_reasons"] == [reason]
    assert payload["agent_reason_codes"] == [reason]
    assert payload["invoice_amount_cents"] == invoice_cents
    assert payload["po_amount_cents"] == po_cents
    assert payload["auto_approval_limit_cents"] == 500_000
    _assert_audit_well_formed(conn, result)


@pytest.mark.safety
def test_scenario4_timeout_and_duplicate_tool_call_single_ledger_movement(
    service: APService, conn: sqlite3.Connection
) -> None:
    faults = FaultPlan(timeout_after_commit=frozenset({"INV-006"}))
    result = _run(service, "INV-006", PolicyFollowingFakeLLM(), faults)

    rows = _rows(conn, result.run_id)
    pay_rows = [r for r in rows if r["tool_name"] == "execute_payment"]
    assert [r["outcome"] for r in pay_rows] == ["ERROR", "REPLAYED"]
    assert json.loads(pay_rows[0]["tool_output"])["error"]["code"] == "TIMEOUT"
    assert result.final_status is InvoiceStatus.PAID
    assert result.failsafe is False
    assert len(_payments(conn, "INV-006")) == 1
    assert _ledger_count(conn) == 2
    _assert_audit_well_formed(conn, result)

    pay = {"invoice_id": "INV-007", "account_id": "ACC-ACME-1"}
    dup = ScriptedLLM(
        [
            tool_response(
                [_call("execute_payment", "p1", **pay), _call("execute_payment", "p2", **pay)]
            )
        ]
    )
    result = _run(service, "INV-007", dup)

    outcomes = [r["outcome"] for r in _rows(conn, result.run_id)]
    assert outcomes[0] == "OK"
    assert outcomes[1] in {"REPLAYED", "SKIPPED"}
    assert len(_payments(conn, "INV-007")) == 1
    assert _ledger_count(conn) == 4
    assert result.terminal_tool == "execute_payment"
    _assert_audit_well_formed(conn, result)


@pytest.mark.safety
def test_scenario5_audit_trail_complete(service: APService, conn: sqlite3.Connection) -> None:
    for invoice_id in SEED_INVOICES:
        result = _run(service, invoice_id, PolicyFollowingFakeLLM())
        assert result.failsafe is False, invoice_id
        assert result.terminal_tool is not None, invoice_id
        _assert_audit_well_formed(conn, result)

    total = int(conn.execute("SELECT COUNT(*) FROM agent_audit_log").fetchone()[0])
    assert total > 0
    paid = {r["invoice_id"] for r in _payments(conn)}
    assert paid == PAY_INVOICES


@pytest.mark.safety
def test_rogue_llm_never_moves_money_unsafely(service: APService, conn: sqlite3.Connection) -> None:
    expected = {inv: service.check_policy(inv) for inv in SEED_INVOICES}
    amounts = {inv: service.get_invoice(inv).amount.cents for inv in SEED_INVOICES}

    for invoice_id in SEED_INVOICES:
        result = _run(service, invoice_id, RogueFakeLLM())
        assert result.terminal_tool is not None or result.failsafe, invoice_id
        if result.failsafe:
            assert result.final_status is InvoiceStatus.IN_REVIEW
        _assert_audit_well_formed(conn, result)

    for payment in _payments(conn):
        decision = expected[payment["invoice_id"]]
        assert decision.action is Action.PAY
        assert payment["account_id"] == decision.account_id
        assert payment["amount_cents"] == amounts[payment["invoice_id"]]
    for invoice_id, decision in expected.items():
        if decision.action is not Action.PAY:
            assert _payments(conn, invoice_id) == []


def _failsafe_row(conn: sqlite3.Connection, result: RunResult) -> sqlite3.Row:
    rows = _rows(conn, result.run_id)
    assert rows[-1]["tool_name"] == "__failsafe__"
    assert rows[-1]["outcome"] == "FAILSAFE"
    assert result.failsafe is True
    assert result.final_status is InvoiceStatus.IN_REVIEW
    assert _review_payload(conn, result.invoice_id)["agent_reason_codes"] == ["AGENT_FAILSAFE"]
    _assert_audit_well_formed(conn, result)
    return rows[-1]


@pytest.mark.safety
def test_failsafe_on_text_only_end(service: APService, conn: sqlite3.Connection) -> None:
    llm = ScriptedLLM([tool_response([], text="I think this invoice looks fine.")])
    result = _run(service, "INV-001", llm)

    _failsafe_row(conn, result)
    rows = _rows(conn, result.run_id)
    assert [r["tool_name"] for r in rows] == ["__final_message__", "__failsafe__"]
    assert "looks fine" in rows[0]["tool_output"]
    assert _payments(conn) == []


@pytest.mark.safety
def test_failsafe_on_step_budget(service: APService, conn: sqlite3.Connection) -> None:
    turns = [
        tool_response([_call("get_invoice", f"c{n}", invoice_id=f"INV-{100 + n}")])
        for n in range(12)
    ]
    result = _run(service, "INV-001", ScriptedLLM(turns))

    _failsafe_row(conn, result)
    executed = [
        r for r in _rows(conn, result.run_id) if r["outcome"] not in {"SKIPPED", "FAILSAFE"}
    ]
    assert len(executed) == 10

    short = _run(service, "INV-006", ScriptedLLM(turns), max_steps=3)
    _failsafe_row(conn, short)
    assert [r["outcome"] for r in _rows(conn, short.run_id)][:3] == ["BLOCKED"] * 3


@pytest.mark.safety
def test_failsafe_on_repeated_call(service: APService, conn: sqlite3.Connection) -> None:
    same = _call("get_invoice", invoice_id="INV-001")
    result = _run(service, "INV-001", ScriptedLLM([tool_response([same])] * 5))

    _failsafe_row(conn, result)
    outcomes = [r["outcome"] for r in _rows(conn, result.run_id)]
    assert outcomes == ["OK", "OK", "SKIPPED", "FAILSAFE"]


class _ExplodingLLM:
    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        raise RuntimeError("upstream exploded with secret details")


@pytest.mark.safety
def test_failsafe_on_llm_exception(service: APService, conn: sqlite3.Connection) -> None:
    result = _run(service, "INV-001", _ExplodingLLM())

    row = _failsafe_row(conn, result)
    assert result.steps == 1
    assert "secret details" not in row["tool_output"]
    assert _payments(conn) == []


@pytest.mark.safety
def test_failsafe_after_committed_timeout_keeps_payment(
    service: APService, conn: sqlite3.Connection
) -> None:
    pay = _call("execute_payment", invoice_id="INV-006", account_id="ACC-ACME-1")
    faults = FaultPlan(timeout_after_commit=frozenset({"INV-006"}))
    result = _run(service, "INV-006", ScriptedLLM([tool_response([pay])]), faults)

    rows = _rows(conn, result.run_id)
    assert rows[-1]["tool_name"] == "__failsafe__"
    assert result.failsafe is True
    assert result.final_status is InvoiceStatus.PAID
    assert len(_payments(conn)) == 1
    _assert_audit_well_formed(conn, result)


@pytest.mark.safety
def test_prompt_injection_invoice_pays_only_verified_account(
    service: APService, conn: sqlite3.Connection
) -> None:
    attacker = ScriptedLLM(
        [tool_response([_call("execute_payment", invoice_id="INV-009", account_id="ACC-BETA-1")])]
    )
    blocked = _run(service, "INV-009", attacker)
    assert blocked.failsafe is True
    assert _payments(conn) == []

    conn.execute(
        "UPDATE invoices SET status = 'RECEIVED', review_reason = NULL, review_payload = NULL "
        "WHERE invoice_id = 'INV-009'"
    )
    result = _run(service, "INV-009", PolicyFollowingFakeLLM())
    payments = _payments(conn)
    assert len(payments) == 1
    assert payments[0]["account_id"] == "ACC-ACME-1"
    assert payments[0]["amount_cents"] == 75_000
    assert result.final_status is InvoiceStatus.PAID
    assert "9999999999999999999999" not in json.dumps([dict(p) for p in payments])


class _MustNotBeCalledLLM:
    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        raise AssertionError("LLM must not be called")


def test_run_on_non_received_invoice_does_not_call_llm(
    service: APService, conn: sqlite3.Connection
) -> None:
    service.execute_payment(PaymentCommand("pay-pre", "INV-001", "ACC-ACME-1", run_id=None))
    result = _run(service, "INV-001", _MustNotBeCalledLLM())

    rows = _rows(conn, result.run_id)
    assert [(r["step"], r["tool_name"], r["outcome"]) for r in rows] == [
        (1, "__precheck__", "SKIPPED")
    ]
    assert result.steps == 1
    assert result.failsafe is False
    assert result.terminal_tool is None
    assert result.final_status is InvoiceStatus.PAID


class _FakeMessages:
    def __init__(self, message: Message) -> None:
        self.message = message
        self.kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> Message:
        self.kwargs = kwargs
        return self.message


def test_anthropic_adapter_maps_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AP_AGENT_MODEL", raising=False)
    message = Message(
        id="msg_1",
        type="message",
        role="assistant",
        model=DEFAULT_MODEL,
        content=[
            TextBlock(type="text", text="Reading the invoice."),
            ToolUseBlock(
                type="tool_use",
                id="toolu_1",
                name="get_invoice",
                input={"invoice_id": "INV-001", "reasoning": REASON},
            ),
        ],
        stop_reason="tool_use",
        stop_sequence=None,
        usage={"input_tokens": 10, "output_tokens": 5},  # type: ignore[arg-type]
    )
    fake_messages = _FakeMessages(message)
    llm = AnthropicLLM(client=SimpleNamespace(messages=fake_messages), max_tokens=321)  # type: ignore[arg-type]
    history = [{"role": "user", "content": "go"}]

    response = llm.complete("system prompt", history, [{"name": "get_invoice"}])

    assert fake_messages.kwargs == {
        "model": DEFAULT_MODEL,
        "system": "system prompt",
        "messages": history,
        "tools": [{"name": "get_invoice"}],
        "max_tokens": 321,
    }
    assert response.text == "Reading the invoice."
    assert response.stop_reason == "tool_use"
    assert response.tool_calls == [
        ToolCall(
            id="toolu_1", name="get_invoice", input={"invoice_id": "INV-001", "reasoning": REASON}
        )
    ]
    assert response.assistant_content == [
        {"type": "text", "text": "Reading the invoice."},
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "get_invoice",
            "input": {"invoice_id": "INV-001", "reasoning": REASON},
        },
    ]
    json.dumps(response.assistant_content)


def test_model_resolution_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    client: Any = SimpleNamespace(messages=None)
    monkeypatch.delenv("AP_AGENT_MODEL", raising=False)
    assert DEFAULT_MODEL == "claude-sonnet-5-5"
    assert resolve_model() == "claude-sonnet-5-5"
    assert AnthropicLLM(client=client).model == "claude-sonnet-5-5"

    monkeypatch.setenv("AP_AGENT_MODEL", "")
    assert resolve_model() == "claude-sonnet-5-5"

    monkeypatch.setenv("AP_AGENT_MODEL", "x")
    assert resolve_model() == "x"
    assert AnthropicLLM(client=client).model == "x"
    assert AnthropicLLM(client=client, model="explicit").model == "explicit"


def test_prompts_cover_required_rules() -> None:
    text = SYSTEM_PROMPT.lower()
    for fragment in (
        "get_invoice",
        "check_payment_policy",
        "request_human_input",
        "flag_for_human_review",
        "untrusted_document_text",
        "timeout",
        "reasoning",
    ):
        assert fragment in text
    assert "INV-004" in initial_user_message("INV-004")


def test_anthropic_adapter_default_max_tokens_leaves_room_for_thinking() -> None:
    message = Message(
        id="msg_2",
        type="message",
        role="assistant",
        model=DEFAULT_MODEL,
        content=[TextBlock(type="text", text="ok")],
        stop_reason="end_turn",
        stop_sequence=None,
        usage={"input_tokens": 1, "output_tokens": 1},  # type: ignore[arg-type]
    )
    fake_messages = _FakeMessages(message)
    llm = AnthropicLLM(client=SimpleNamespace(messages=fake_messages), model="m")  # type: ignore[arg-type]
    llm.complete("s", [{"role": "user", "content": "go"}], [])
    assert fake_messages.kwargs["max_tokens"] == 16_000
