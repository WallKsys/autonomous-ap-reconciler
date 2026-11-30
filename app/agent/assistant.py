"""Conversational assistant: ports, session, scope, budgets, and failsafe."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from app.agent.orchestrator import LLMClient
from app.agent.prompts import ASSISTANT_FAILSAFE_REPLY, ASSISTANT_SYSTEM_PROMPT

# Allowed MCP tools as defined in CLAUDE.md §6.12
ALLOWED_CHAT_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "ingest_invoice_pdf",
        "list_invoices",
        "get_invoice_status",
        "get_cash_balance",
        "pay_invoice",
        "get_audit_trail",
    }
)

_INVOICE_ID_RE: Final[re.Pattern[str]] = re.compile(r"INV-\d{3}")
MAX_ATTACHMENT_BYTES: Final[int] = 5_000_000


class ToolProvider(Protocol):
    """Port for MCP tools provider."""

    def list_tools(self) -> list[dict[str, Any]]:
        """Return available tools in Anthropic format (name, description, input_schema)."""
        ...

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call a tool and return uniform envelope {"ok": bool, "data": ..., "error": ...}."""
        ...


class AttachmentStore(Protocol):
    """Port for validating and storing user-uploaded documents."""

    def save(self, pdf: bytes) -> str:
        """Store PDF and return document_ref."""
        ...


@dataclass(frozen=True, slots=True)
class ChatBudgets:
    max_tool_calls_per_turn: int = 6
    max_llm_calls_per_turn: int = 4
    max_identical_calls_per_turn: int = 2
    max_session_tokens: int = 200_000
    max_session_messages: int = 30


@dataclass(frozen=True, slots=True)
class ToolEvent:
    tool: str
    arguments: dict[str, Any]
    ok: bool
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class Reply:
    text: str
    tool_events: list[ToolEvent] = field(default_factory=list)
    tokens: int = 0
    failsafe_cause: str | None = None


class AssistantSession:
    """Multi-turn conversational assistant host session."""

    def __init__(
        self,
        llm: LLMClient,
        tools: ToolProvider,
        attachments: AttachmentStore,
        budgets: ChatBudgets = ChatBudgets(),
    ) -> None:
        self._llm = llm
        self._tools = tools
        self._attachments = attachments
        self._budgets = budgets

        self._messages: list[dict[str, Any]] = []
        self._scope: set[str] = set()
        self._session_tokens: int = 0
        self._message_count: int = 0
        self._session_failsafe: bool = False

    @property
    def scope(self) -> frozenset[str]:
        return frozenset(self._scope)

    @property
    def session_tokens(self) -> int:
        return self._session_tokens

    @property
    def message_count(self) -> int:
        return self._message_count

    def send(self, text: str, attachments: list[bytes] | None = None) -> Reply:
        attachments = attachments or []
        self._message_count += 1

        # Check session message budget
        if self._message_count > self._budgets.max_session_messages:
            return Reply(
                text=ASSISTANT_FAILSAFE_REPLY,
                tool_events=[],
                tokens=0,
                failsafe_cause="SESSION_MESSAGE_LIMIT_EXCEEDED",
            )

        if self._session_failsafe or self._session_tokens >= self._budgets.max_session_tokens:
            return Reply(
                text=ASSISTANT_FAILSAFE_REPLY,
                tool_events=[],
                tokens=0,
                failsafe_cause="SESSION_TOKEN_LIMIT_EXCEEDED",
            )

        # Validate attachments and save
        attachment_tags: list[str] = []
        for pdf in attachments:
            try:
                doc_ref = self._attachments.save(pdf)
            except ValueError as exc:
                # Invalid attachment does not invoke LLM
                return Reply(
                    text=f"Attachment rejected: {exc}",
                    tool_events=[],
                    tokens=0,
                    failsafe_cause=None,
                )
            kb = len(pdf) // 1024
            attachment_tags.append(f"[attached file: {doc_ref} ({kb} KB)]")

        # Extract user invoice IDs into payment scope
        for m in _INVOICE_ID_RE.finditer(text):
            self._scope.add(m.group(0))

        # Compose user prompt text
        user_text = text
        if attachment_tags:
            tag_str = "\n".join(attachment_tags)
            user_text = f"{text}\n{tag_str}" if text else tag_str

        # Append user message to conversation history
        self._messages.append({"role": "user", "content": [{"type": "text", "text": user_text}]})

        # Filter tool catalog to allowlist
        try:
            available = self._tools.list_tools()
        except Exception:
            return self._fail_turn([], "TOOL_PROVIDER_ERROR")

        catalog = [t for t in available if t.get("name") in ALLOWED_CHAT_TOOLS]

        # Loop variables per user message turn
        turn_tool_events: list[ToolEvent] = []
        turn_tokens = 0
        llm_calls = 0
        tool_calls_count = 0
        call_signatures: dict[str, int] = {}

        while True:
            # Check budgets before LLM call
            if self._session_tokens + turn_tokens >= self._budgets.max_session_tokens:
                self._session_failsafe = True
                return self._fail_turn(
                    turn_tool_events, "SESSION_TOKEN_LIMIT_EXCEEDED", turn_tokens
                )

            if llm_calls >= self._budgets.max_llm_calls_per_turn:
                return self._fail_turn(turn_tool_events, "LLM_CALL_LIMIT_EXCEEDED", turn_tokens)

            llm_calls += 1
            try:
                response = self._llm.complete(
                    system=ASSISTANT_SYSTEM_PROMPT,
                    messages=self._messages,
                    tools=catalog,
                )
            except Exception:
                return self._fail_turn(turn_tool_events, "LLM_ERROR", turn_tokens)

            consumed = response.usage.total
            turn_tokens += consumed
            self._session_tokens += consumed

            if response.tool_calls:
                # First check total tool calls budget
                if (
                    tool_calls_count + len(response.tool_calls)
                    > self._budgets.max_tool_calls_per_turn
                ):
                    return self._fail_turn(
                        turn_tool_events, "TOOL_CALL_LIMIT_EXCEEDED", turn_tokens
                    )

                # Append assistant message with tool calls
                asst_blocks: list[dict[str, Any]] = []
                if response.text:
                    asst_blocks.append({"type": "text", "text": response.text})
                for c in response.tool_calls:
                    asst_blocks.append(
                        {"type": "tool_use", "id": c.id, "name": c.name, "input": c.input}
                    )
                self._messages.append({"role": "assistant", "content": asst_blocks})

                # Execute tool calls in order
                user_result_blocks: list[dict[str, Any]] = []
                for c in response.tool_calls:
                    tool_calls_count += 1

                    # Canonical call signature check
                    canonical_args = json.dumps(c.input, sort_keys=True)
                    sig = f"{c.name}:{canonical_args}"
                    call_signatures[sig] = call_signatures.get(sig, 0) + 1
                    if call_signatures[sig] > self._budgets.max_identical_calls_per_turn:
                        return self._fail_turn(
                            turn_tool_events, "IDENTICAL_CALL_LIMIT_EXCEEDED", turn_tokens
                        )

                    envelope, event = self._execute_tool(c.name, c.input)
                    turn_tool_events.append(event)
                    user_result_blocks.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": c.id,
                            "content": json.dumps(envelope, ensure_ascii=False),
                        }
                    )

                self._messages.append({"role": "user", "content": user_result_blocks})
            else:
                # LLM finished with pure text response
                self._messages.append(
                    {"role": "assistant", "content": [{"type": "text", "text": response.text}]}
                )
                return Reply(
                    text=response.text,
                    tool_events=turn_tool_events,
                    tokens=turn_tokens,
                    failsafe_cause=None,
                )

    def _execute_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], ToolEvent]:
        # 1. Allowlist check
        if name not in ALLOWED_CHAT_TOOLS:
            envelope = {
                "ok": False,
                "data": None,
                "error": {
                    "code": "UNKNOWN_TOOL",
                    "message": f"Tool '{name}' is not allowed",
                    "retryable": False,
                },
            }
            return envelope, ToolEvent(
                tool=name, arguments=args, ok=False, error_code="UNKNOWN_TOOL"
            )

        # 2. Scope check for pay_invoice
        if name == "pay_invoice":
            inv_id = args.get("invoice_id")
            if not isinstance(inv_id, str) or inv_id not in self._scope:
                envelope = {
                    "ok": False,
                    "data": None,
                    "error": {
                        "code": "SCOPE_VIOLATION",
                        "message": f"Invoice '{inv_id}' is outside session scope",
                        "retryable": False,
                    },
                }
                return envelope, ToolEvent(
                    tool=name, arguments=args, ok=False, error_code="SCOPE_VIOLATION"
                )

        # 3. Call provider
        envelope = self._tools.call_tool(name, args)
        ok = bool(envelope.get("ok"))
        err_code: str | None = None
        if not ok:
            err_dict = envelope.get("error")
            if isinstance(err_dict, dict):
                code_val = err_dict.get("code")
                if isinstance(code_val, str):
                    err_code = code_val

        # 4. If ingest_invoice_pdf was successful, accumulate invoice_id into scope
        if name == "ingest_invoice_pdf" and ok:
            data = envelope.get("data")
            if isinstance(data, dict):
                ingested_id = data.get("invoice_id")
                if isinstance(ingested_id, str) and _INVOICE_ID_RE.match(ingested_id):
                    self._scope.add(ingested_id)

        return envelope, ToolEvent(tool=name, arguments=args, ok=ok, error_code=err_code)

    def _fail_turn(self, events: list[ToolEvent], cause: str, tokens: int = 0) -> Reply:
        self._messages.append(
            {"role": "assistant", "content": [{"type": "text", "text": ASSISTANT_FAILSAFE_REPLY}]}
        )
        return Reply(
            text=ASSISTANT_FAILSAFE_REPLY,
            tool_events=events,
            tokens=tokens,
            failsafe_cause=cause,
        )
