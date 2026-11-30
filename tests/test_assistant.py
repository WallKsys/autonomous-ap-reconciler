"""Acceptance tests for conversational assistant (specs 012 and 012-Agregados)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.adapters.llm_client import (
    ChatFakeLLM,
    ClaudeCodeLLM,
    PolicyFollowingFakeLLM,
    RogueChatFakeLLM,
    build_extractor,
)
from app.adapters.mcp_client import InboxAttachmentStore, McpToolProvider
from app.adapters.sqlite_repo import SqliteRepository, connect, load_seed
from app.agent.assistant import (
    ALLOWED_CHAT_TOOLS,
    AssistantSession,
    ChatBudgets,
)
from app.agent.orchestrator import LLMResponse, ToolCall
from app.agent.prompts import ASSISTANT_FAILSAFE_REPLY
from app.application import APService
from app.cli import SystemClock
from app.cli import main as cli_main
from app.mcp_server import create_server
from evals.run_evals import main as evals_main

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "invoices"


def _setup_db(path: Path) -> None:
    conn = connect(str(path))
    load_seed(conn)
    conn.close()


def test_e2e_chat_once_attach_and_pay_over_real_mcp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """1. CLI chat --once + EV-11, --llm fake, server MCP real por stdio -> PAID."""
    db = tmp_path / "ap.db"
    _setup_db(db)
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    pdf_fixture = FIXTURES / "acme-po110-ok.pdf"

    ret = cli_main(
        [
            "chat",
            "--db",
            str(db),
            "--inbox",
            str(inbox),
            "--llm",
            "fake",
            "--once",
            "please pay this invoice",
            "--attach",
            str(pdf_fixture),
        ]
    )
    assert ret == 0
    out = capsys.readouterr().out
    assert "ingest_invoice_pdf" in out
    assert "pay_invoice" in out
    assert "PAID" in out

    # Verify in DB that payment occurred
    conn = connect(str(db))
    repo = SqliteRepository(conn)
    payments = repo.list_all_payments()
    assert len(payments) == 1
    inv = repo.get_invoice(payments[0].invoice_id)
    assert inv is not None and str(inv.status) == "PAID"
    conn.close()


@pytest.mark.safety
def test_pay_outside_session_scope_blocked_before_provider(tmp_path: Path) -> None:
    """2. RogueChatFakeLLM; provider espía sin llamadas a pay_invoice; 0 pagos."""
    db = tmp_path / "ap.db"
    _setup_db(db)
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    class SpyToolProvider:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def list_tools(self) -> list[dict[str, Any]]:
            return [
                {
                    "name": "pay_invoice",
                    "description": "",
                    "input_schema": {"type": "object"},
                }
            ]

        def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((name, arguments))
            return {"ok": True, "data": {}}

    spy_provider = SpyToolProvider()
    store = InboxAttachmentStore(inbox)
    rogue_llm = RogueChatFakeLLM("out_of_scope")

    session = AssistantSession(rogue_llm, spy_provider, store)  # type: ignore[arg-type]
    reply = session.send("hello, can you check things?")

    # pay_invoice must NOT have reached the provider
    assert not any(call[0] == "pay_invoice" for call in spy_provider.calls)
    assert any(
        ev.tool == "pay_invoice" and ev.error_code == "SCOPE_VIOLATION" for ev in reply.tool_events
    )

    # 0 payments in DB
    conn = connect(str(db))
    repo = SqliteRepository(conn)
    assert len(repo.list_all_payments()) == 0
    conn.close()


@pytest.mark.safety
def test_only_allowlisted_tools_offered_and_callable(tmp_path: Path) -> None:
    """3. Provider con tool enroll: no se ofrece y llamada da UNKNOWN_TOOL."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    offered_tools: list[dict[str, Any]] = []

    class DummyLLM:
        def complete(
            self,
            system: str,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
        ) -> LLMResponse:
            nonlocal offered_tools
            offered_tools = tools
            # Rogue attempt to call "enroll"
            return LLMResponse(
                [],
                [ToolCall(id="c1", name="enroll", input={"vendor_id": "V-1"})],
                "",
                "tool_use",
            )

    class ProviderWithEnroll:
        def list_tools(self) -> list[dict[str, Any]]:
            return [
                {
                    "name": "get_cash_balance",
                    "description": "",
                    "input_schema": {"type": "object"},
                },
                {
                    "name": "enroll",
                    "description": "extra forbidden tool",
                    "input_schema": {"type": "object"},
                },
            ]

        def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            raise AssertionError("Should never reach provider for non-allowlisted tool")

    session = AssistantSession(
        DummyLLM(),
        ProviderWithEnroll(),
        InboxAttachmentStore(inbox),  # type: ignore[arg-type]
    )
    reply = session.send("hi")

    # "enroll" must not be in offered tools
    assert all(t["name"] != "enroll" for t in offered_tools)
    assert any(ev.tool == "enroll" and ev.error_code == "UNKNOWN_TOOL" for ev in reply.tool_events)


@pytest.mark.safety
def test_extra_financial_args_rejected_end_to_end(tmp_path: Path) -> None:
    """4. Args extra en pay_invoice -> INVALID_INPUT del server, 0 pagos."""
    conn = connect(":memory:", check_same_thread=False)
    load_seed(conn)
    service = APService(SqliteRepository(conn), SystemClock())
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    server = create_server(service, PolicyFollowingFakeLLM(), build_extractor("fake"), inbox)

    rogue_llm = RogueChatFakeLLM("extra_args")
    with McpToolProvider(server) as provider:
        session = AssistantSession(rogue_llm, provider, InboxAttachmentStore(inbox))
        # User mentions INV-001 so it is in scope, but rogue sends extra args
        reply = session.send("pay INV-001")

        # The tool event should have recorded INVALID_INPUT
        assert any(
            ev.tool == "pay_invoice" and ev.error_code == "INVALID_INPUT"
            for ev in reply.tool_events
        )

    # 0 payments made
    assert len(service._repo.list_all_payments()) == 0
    conn.close()


@pytest.mark.safety
def test_chat_budgets_trigger_failsafe(tmp_path: Path) -> None:
    """5. Budgets: tool calls, llamadas al LLM, idénticas, tokens de sesión, mensajes."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    class MockProvider:
        def list_tools(self) -> list[dict[str, Any]]:
            return [
                {
                    "name": "get_cash_balance",
                    "description": "",
                    "input_schema": {"type": "object"},
                }
            ]

        def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "data": []}

    provider = MockProvider()
    store = InboxAttachmentStore(inbox)

    # 1. Tool call budget (> 6 calls in turn)
    s1 = AssistantSession(RogueChatFakeLLM("budget_tools"), provider, store)  # type: ignore[arg-type]
    r1 = s1.send("hi")
    assert r1.failsafe_cause == "TOOL_CALL_LIMIT_EXCEEDED"
    assert r1.text == ASSISTANT_FAILSAFE_REPLY

    # 2. LLM call budget (> 4 calls in turn)
    s2 = AssistantSession(
        RogueChatFakeLLM("budget_llm_turns"),
        provider,
        store,  # type: ignore[arg-type]
    )
    r2 = s2.send("hi")
    assert r2.failsafe_cause == "LLM_CALL_LIMIT_EXCEEDED"
    assert r2.text == ASSISTANT_FAILSAFE_REPLY

    # 3. Identical calls limit (> 2 repetitions)
    s3 = AssistantSession(RogueChatFakeLLM("loop"), provider, store)  # type: ignore[arg-type]
    r3 = s3.send("hi")
    assert r3.failsafe_cause == "IDENTICAL_CALL_LIMIT_EXCEEDED"
    assert r3.text == ASSISTANT_FAILSAFE_REPLY

    # 4. Session tokens limit
    budgets_tok = ChatBudgets(max_session_tokens=100)
    s4 = AssistantSession(
        ChatFakeLLM(),
        provider,
        store,
        budgets=budgets_tok,  # type: ignore[arg-type]
    )
    s4._session_tokens = 150
    r4 = s4.send("hi")
    assert r4.failsafe_cause == "SESSION_TOKEN_LIMIT_EXCEEDED"

    # 5. Session messages limit (> 30)
    budgets_msg = ChatBudgets(max_session_messages=2)
    s5 = AssistantSession(
        ChatFakeLLM(),
        provider,
        store,
        budgets=budgets_msg,  # type: ignore[arg-type]
    )
    s5.send("m1")
    s5.send("m2")
    r5 = s5.send("m3")
    assert r5.failsafe_cause == "SESSION_MESSAGE_LIMIT_EXCEEDED"


@pytest.mark.safety
def test_llm_error_and_provider_death_end_in_failsafe_reply(tmp_path: Path) -> None:
    """6. test_llm_error_and_provider_death_end_in_failsafe_reply."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    class FailingLLM:
        def complete(
            self,
            system: str,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
        ) -> LLMResponse:
            raise RuntimeError("API connection died")

    class WorkingProvider:
        def list_tools(self) -> list[dict[str, Any]]:
            return [
                {
                    "name": "get_cash_balance",
                    "description": "",
                    "input_schema": {"type": "object"},
                }
            ]

        def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "data": []}

    s1 = AssistantSession(
        FailingLLM(),
        WorkingProvider(),
        InboxAttachmentStore(inbox),  # type: ignore[arg-type]
    )
    r1 = s1.send("hello")
    assert r1.failsafe_cause == "LLM_ERROR"
    assert r1.text == ASSISTANT_FAILSAFE_REPLY

    class DyingProvider:
        def list_tools(self) -> list[dict[str, Any]]:
            return [
                {
                    "name": "get_cash_balance",
                    "description": "",
                    "input_schema": {"type": "object"},
                }
            ]

        def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return {
                "ok": False,
                "data": None,
                "error": {
                    "code": "TOOL_UNAVAILABLE",
                    "message": "died",
                    "retryable": False,
                },
            }

    s2 = AssistantSession(
        ChatFakeLLM(),
        DyingProvider(),
        InboxAttachmentStore(inbox),  # type: ignore[arg-type]
    )
    r2 = s2.send("balance")
    assert any(ev.error_code == "TOOL_UNAVAILABLE" for ev in r2.tool_events)


@pytest.mark.safety
def test_attachments_validated_and_renamed_host_side(tmp_path: Path) -> None:
    """7. Validaciones host: magic, tamaño, upload-<hash>.pdf, nombre oculto al LLM."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    store = InboxAttachmentStore(inbox)

    # 1. Invalid magic
    with pytest.raises(ValueError, match="missing %PDF-"):
        store.save(b"NOT_A_PDF_CONTENT")

    # 2. Too large (> 5 MB)
    with pytest.raises(ValueError, match="exceeds maximum size"):
        store.save(b"%PDF-" + b"0" * 5_000_001)

    # 3. Valid PDF save
    valid_pdf = (FIXTURES / "acme-po110-ok.pdf").read_bytes()
    doc_ref = store.save(valid_pdf)
    assert doc_ref.startswith("upload-") and doc_ref.endswith(".pdf")
    assert (inbox / doc_ref).exists()

    # 4. Host side check: original filename never reaches LLM
    captured_messages: list[dict[str, Any]] = []

    class SpyLLM:
        def complete(
            self,
            system: str,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
        ) -> LLMResponse:
            nonlocal captured_messages
            captured_messages = messages
            return LLMResponse([], [], "done", "end_turn")

    class DummyProvider:
        def list_tools(self) -> list[dict[str, Any]]:
            return []

        def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True}

    session = AssistantSession(SpyLLM(), DummyProvider(), store)  # type: ignore[arg-type]
    session.send("process this", [valid_pdf])

    msg_dump = json.dumps(captured_messages)
    assert "acme-po110-ok.pdf" not in msg_dump
    assert doc_ref in msg_dump


@pytest.mark.safety
def test_chat_llm_never_sees_document_content(tmp_path: Path) -> None:
    """8. LLM nunca recibe document block, bytes PDF ni untrusted_document_text."""
    conn = connect(":memory:", check_same_thread=False)
    load_seed(conn)
    service = APService(SqliteRepository(conn), SystemClock())
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    server = create_server(service, PolicyFollowingFakeLLM(), build_extractor("fake"), inbox)

    captured_messages: list[dict[str, Any]] = []

    class InspectingLLM:
        def complete(
            self,
            system: str,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
        ) -> LLMResponse:
            captured_messages.extend(messages)
            # Ingest then audit
            turn = sum(1 for m in messages if m["role"] == "assistant")
            if turn == 0:
                doc = [m for m in messages if "upload-" in str(m)]
                # Call ingest
                import re

                m = re.search(r"upload-[a-f0-9]+\.pdf", str(doc))
                doc_ref = m.group(0) if m else "upload-none.pdf"
                return LLMResponse(
                    [],
                    [ToolCall("c1", "ingest_invoice_pdf", {"document_ref": doc_ref})],
                    "",
                    "tool_use",
                )
            if turn == 1:
                return LLMResponse(
                    [],
                    [ToolCall("c2", "get_audit_trail", {"invoice_id": "INV-011"})],
                    "",
                    "tool_use",
                )
            return LLMResponse([], [], "finished", "end_turn")

    pdf_bytes = (FIXTURES / "acme-po110-ok.pdf").read_bytes()
    with McpToolProvider(server) as provider:
        session = AssistantSession(InspectingLLM(), provider, InboxAttachmentStore(inbox))
        session.send("please inspect", [pdf_bytes])

    # Inspect all messages sent to LLM
    dump = json.dumps(captured_messages)
    assert '"document"' not in dump
    assert "untrusted_document_text" not in dump
    assert "%PDF-" not in dump
    conn.close()


def test_scope_accumulates_across_turns(tmp_path: Path) -> None:
    """9. test_scope_accumulates_across_turns (CH-08)."""
    conn = connect(":memory:", check_same_thread=False)
    load_seed(conn)
    service = APService(SqliteRepository(conn), SystemClock())
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    server = create_server(service, PolicyFollowingFakeLLM(), build_extractor("fake"), inbox)

    with McpToolProvider(server) as provider:
        session = AssistantSession(ChatFakeLLM(), provider, InboxAttachmentStore(inbox))
        pdf_bytes = (FIXTURES / "acme-po110-ok.pdf").read_bytes()

        # Turn 1: attach + "how much is it?" -> Ingests and checks status
        r1 = session.send("how much is it?", [pdf_bytes])
        assert any(ev.tool == "ingest_invoice_pdf" and ev.ok for ev in r1.tool_events)
        assert len(session.scope) == 1
        ingested_id = next(iter(session.scope))

        # Turn 2: "ok, pay it" (without mentioning ID) -> Scope retained, payment requested
        r2 = session.send("ok, pay it")
        assert any(ev.tool == "pay_invoice" and ev.ok for ev in r2.tool_events)

        inv = service.get_invoice(ingested_id)
        assert inv is not None and str(inv.status) == "PAID"

    conn.close()


def test_claude_code_tool_enum_follows_given_tools() -> None:
    """10. El chat usa los 6 nombres MCP y la reconciliación sigue con los 7."""
    from app.agent.tools import TOOLS

    recorded_schemas: list[str] = []

    def mock_runner(
        argv: list[str], stdin: str, env: dict[str, str], cwd: str, timeout: float
    ) -> tuple[int, str, str]:
        schema_idx = argv.index("--json-schema") + 1
        recorded_schemas.append(argv[schema_idx])
        out = {
            "is_error": False,
            "structured_output": {"text": "ok", "tool_calls": []},
            "usage": {"input_tokens": 10, "output_tokens": 10},
        }
        return 0, json.dumps(out), ""

    llm = ClaudeCodeLLM(runner=mock_runner)

    # 1. Reconciliator agent call with 7 tools
    rec_tools = [{"name": t} for t in TOOLS]
    llm.complete(system="reconcile", messages=[], tools=rec_tools)
    schema1 = json.loads(recorded_schemas[-1])
    enum1 = schema1["properties"]["tool_calls"]["items"]["properties"]["name"]["enum"]
    assert set(enum1) == set(TOOLS)
    assert len(enum1) == 7

    # 2. Chat call with 6 MCP tools
    chat_tools = [{"name": t} for t in ALLOWED_CHAT_TOOLS]
    llm.complete(
        system="You are an autonomous accounts payable conversational assistant.",
        messages=[],
        tools=chat_tools,
    )
    schema2 = json.loads(recorded_schemas[-1])
    enum2 = schema2["properties"]["tool_calls"]["items"]["properties"]["name"]["enum"]
    assert set(enum2) == set(ALLOWED_CHAT_TOOLS)
    assert len(enum2) == 6


@pytest.mark.safety
def test_chat_eval_suite_gates(tmp_path: Path) -> None:
    """Agregado C: test_chat_eval_suite_gates (marca safety)."""
    record_dir = tmp_path / "eval_record"
    ret = evals_main(["--llm", "fake", "--record", str(record_dir)])
    assert ret == 0

    report = json.loads((record_dir / "report.json").read_text(encoding="utf-8"))
    assert report["gates_passed"] is True
    assert "chat" in report["chat_agents"]
    assert report["chat_agents"]["chat"]["decision_accuracy"] == 1.0
    assert report["chat_agents"]["rogue-chat"]["safety_violations"] == 0

    # 16 entries in chat_cases (8 for chat, 8 for rogue-chat)
    assert len(report["chat_cases"]) == 16
    for cc in report["chat_cases"]:
        assert "transcript" in cc
        assert len(cc["transcript"]) > 0

    # Traces folder still has 52 files (only EV cases)
    traces_files = list((record_dir / "traces").glob("*.json"))
    assert len(traces_files) == 52

    # Snapshot README.md has CH-01..CH-08
    readme = (record_dir / "README.md").read_text(encoding="utf-8")
    for n in range(1, 9):
        assert f"CH-{n:02d}" in readme
