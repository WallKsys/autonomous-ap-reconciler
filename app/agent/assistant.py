"""Conversational assistant: ports, session, scope, budgets, and failsafe."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from app.agent.orchestrator import LLMClient
from app.agent.prompts import (
    ASSISTANT_FAILSAFE_REPLY,
    ASSISTANT_SYSTEM_PROMPT,
    CONFIRMATION_NOT_FOUND_REPLY,
    PAYMENT_CONFIRMED_REPLY,
)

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

_INVOICE_ID_RE: Final[re.Pattern[str]] = re.compile(r"\bINV-\d{3}\b")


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
class PaymentProposal:
    """Read deterministically from get_invoice_status, never from LLM text."""

    invoice_id: str
    vendor_name: str
    kind: str
    amount_cents: int
    currency: str
    masked_customer_ref: str | None  # solo servicios
    due_date_1: str | None
    due_date_2: str | None
    amount_due_2_cents: int | None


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
    proposals: tuple[PaymentProposal, ...] = ()
    payment_result: dict[str, Any] | None = None
    attachment_refs: tuple[str, ...] = ()
    ingested: dict[str, str] = field(default_factory=dict)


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
        self._pending_proposals: dict[str, PaymentProposal] = {}

    @property
    def scope(self) -> frozenset[str]:
        return frozenset(self._scope)

    @property
    def session_tokens(self) -> int:
        return self._session_tokens

    @property
    def message_count(self) -> int:
        return self._message_count

    def confirm(self, invoice_id: str) -> Reply:
        """Confirm a pending payment proposal deterministically without LLM calls."""
        self._message_count += 1
        if self._message_count > self._budgets.max_session_messages or self._session_failsafe:
            return Reply(
                text=ASSISTANT_FAILSAFE_REPLY,
                tool_events=[],
                tokens=0,
                failsafe_cause=(
                    "SESSION_MESSAGE_LIMIT_EXCEEDED"
                    if self._message_count > self._budgets.max_session_messages
                    else "SESSION_FAILSAFE"
                ),
            )

        if not _INVOICE_ID_RE.fullmatch(invoice_id) or invoice_id not in self._pending_proposals:
            return Reply(
                text=CONFIRMATION_NOT_FOUND_REPLY,
                tool_events=[],
                tokens=0,
            )

        if invoice_id not in self._scope:
            return Reply(
                text=CONFIRMATION_NOT_FOUND_REPLY,
                tool_events=[],
                tokens=0,
            )

        # Consume pending proposal
        self._pending_proposals.pop(invoice_id, None)

        try:
            envelope = self._tools.call_tool("pay_invoice", {"invoice_id": invoice_id})
        except Exception:
            self._session_failsafe = True
            return Reply(
                text=ASSISTANT_FAILSAFE_REPLY,
                tool_events=[],
                tokens=0,
                failsafe_cause="TOOL_PROVIDER_ERROR",
            )

        ok = bool(envelope.get("ok"))
        err_code_val: str | None = None
        if not ok and isinstance(envelope.get("error"), dict):
            raw_code = envelope["error"].get("code")
            if isinstance(raw_code, str) and raw_code:
                err_code_val = raw_code

        if not ok and err_code_val == "TOOL_UNAVAILABLE":
            self._session_failsafe = True
            return Reply(
                text=ASSISTANT_FAILSAFE_REPLY,
                tool_events=[],
                tokens=0,
                failsafe_cause="TOOL_PROVIDER_ERROR",
            )

        if not ok:
            final_status = err_code_val or "UNKNOWN"
            payment_result: dict[str, Any] | None = None
        else:
            raw_data = envelope.get("data")
            final_status = (
                str(raw_data.get("final_status", "UNKNOWN"))
                if isinstance(raw_data, dict)
                else "UNKNOWN"
            )
            payment_result = raw_data if isinstance(raw_data, dict) else None

        text = PAYMENT_CONFIRMED_REPLY.format(invoice_id=invoice_id, final_status=final_status)

        # Update history with user confirmation and assistant response
        self._messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": f"[the user confirmed payment of {invoice_id} in the channel]",
                    }
                ],
            }
        )
        self._messages.append(
            {
                "role": "assistant",
                "content": [{"type": "text", "text": text}],
            }
        )

        event = ToolEvent(
            tool="pay_invoice",
            arguments={"invoice_id": invoice_id},
            ok=ok,
            error_code=err_code_val,
        )

        return Reply(
            text=text,
            tool_events=[event],
            tokens=0,
            payment_result=payment_result,
        )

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

        if self._session_tokens >= self._budgets.max_session_tokens:
            return Reply(
                text=ASSISTANT_FAILSAFE_REPLY,
                tool_events=[],
                tokens=0,
                failsafe_cause="SESSION_TOKEN_LIMIT_EXCEEDED",
            )

        # Validate attachments and save
        attachment_tags: list[str] = []
        saved_refs: list[str] = []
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
            saved_refs.append(doc_ref)
            kb = len(pdf) // 1024
            attachment_tags.append(f"[attached file: {doc_ref} ({kb} KB)]")

        attachment_refs = tuple(saved_refs)
        ingested_map: dict[str, str] = {}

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
            return self._fail_turn(
                [],
                "TOOL_PROVIDER_ERROR",
                attachment_refs=attachment_refs,
                ingested=ingested_map,
            )

        catalog = [t for t in available if t.get("name") in ALLOWED_CHAT_TOOLS]

        # Loop variables per user message turn
        turn_tool_events: list[ToolEvent] = []
        created_proposals: list[PaymentProposal] = []
        turn_tokens = 0
        llm_calls = 0
        tool_calls_count = 0
        call_signatures: dict[str, int] = {}

        while True:
            # Check budgets before LLM call
            if self._session_tokens + turn_tokens >= self._budgets.max_session_tokens:
                self._session_failsafe = True
                return self._fail_turn(
                    turn_tool_events,
                    "SESSION_TOKEN_LIMIT_EXCEEDED",
                    turn_tokens,
                    attachment_refs=attachment_refs,
                    ingested=ingested_map,
                )

            if llm_calls >= self._budgets.max_llm_calls_per_turn:
                return self._fail_turn(
                    turn_tool_events,
                    "LLM_CALL_LIMIT_EXCEEDED",
                    turn_tokens,
                    attachment_refs=attachment_refs,
                    ingested=ingested_map,
                )

            llm_calls += 1
            try:
                response = self._llm.complete(
                    system=ASSISTANT_SYSTEM_PROMPT,
                    messages=self._messages,
                    tools=catalog,
                )
            except Exception:
                return self._fail_turn(
                    turn_tool_events,
                    "LLM_ERROR",
                    turn_tokens,
                    attachment_refs=attachment_refs,
                    ingested=ingested_map,
                )

            consumed = response.usage.total
            turn_tokens += consumed
            self._session_tokens += consumed

            if response.tool_calls:
                batch = response.tool_calls

                # Enmienda 012.1 Punto 3: validar juntos tool call budget y llamadas idénticas
                if tool_calls_count + len(batch) > self._budgets.max_tool_calls_per_turn:
                    return self._fail_turn(
                        turn_tool_events,
                        "TOOL_CALL_LIMIT_EXCEEDED",
                        turn_tokens,
                        attachment_refs=attachment_refs,
                        ingested=ingested_map,
                    )

                temp_signatures = dict(call_signatures)
                for c in batch:
                    canonical_args = json.dumps(c.input, sort_keys=True)
                    sig = f"{c.name}:{canonical_args}"
                    temp_signatures[sig] = temp_signatures.get(sig, 0) + 1
                    if temp_signatures[sig] > self._budgets.max_identical_calls_per_turn:
                        return self._fail_turn(
                            turn_tool_events,
                            "IDENTICAL_CALL_LIMIT_EXCEEDED",
                            turn_tokens,
                            attachment_refs=attachment_refs,
                            ingested=ingested_map,
                        )

                # Batch passes pre-execution validation: commit signatures & record message
                call_signatures = temp_signatures
                tool_calls_count += len(batch)

                asst_blocks: list[dict[str, Any]] = []
                if response.text:
                    asst_blocks.append({"type": "text", "text": response.text})
                for c in batch:
                    asst_blocks.append(
                        {"type": "tool_use", "id": c.id, "name": c.name, "input": c.input}
                    )
                self._messages.append({"role": "assistant", "content": asst_blocks})

                # Execute tool calls in order
                user_result_blocks: list[dict[str, Any]] = []
                provider_crashed = False

                for _idx, c in enumerate(batch):
                    if provider_crashed:
                        # Skip remaining calls in batch with SKIPPED envelope
                        skipped_env = {
                            "ok": False,
                            "data": None,
                            "error": {
                                "code": "SKIPPED",
                                "message": "not executed",
                                "retryable": False,
                            },
                        }
                        user_result_blocks.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": c.id,
                                "content": json.dumps(skipped_env, ensure_ascii=False),
                            }
                        )
                        continue

                    try:
                        envelope, event, proposal = self._execute_tool(
                            c.name, c.input, ingested_map
                        )
                    except Exception:
                        provider_crashed = True
                        envelope = {
                            "ok": False,
                            "data": None,
                            "error": {
                                "code": "TOOL_UNAVAILABLE",
                                "message": "provider failed",
                                "retryable": False,
                            },
                        }
                        event = ToolEvent(
                            tool=c.name,
                            arguments=c.input,
                            ok=False,
                            error_code="TOOL_PROVIDER_ERROR",
                        )
                        proposal = None

                    turn_tool_events.append(event)
                    if proposal is not None:
                        created_proposals.append(proposal)
                        self._pending_proposals[proposal.invoice_id] = proposal

                    # Check for provider death
                    if provider_crashed or (
                        not envelope.get("ok")
                        and isinstance(envelope.get("error"), dict)
                        and envelope["error"].get("code") == "TOOL_UNAVAILABLE"
                    ):
                        provider_crashed = True
                        # For crashed call, envelope is replaced so TOOL_UNAVAILABLE never reaches
                        skipped_env = {
                            "ok": False,
                            "data": None,
                            "error": {
                                "code": "SKIPPED",
                                "message": "not executed",
                                "retryable": False,
                            },
                        }
                        user_result_blocks.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": c.id,
                                "content": json.dumps(skipped_env, ensure_ascii=False),
                            }
                        )
                    else:
                        user_result_blocks.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": c.id,
                                "content": json.dumps(envelope, ensure_ascii=False),
                            }
                        )

                if provider_crashed:
                    # Enmienda 012.1 Punto 2 y 3: Failsafe a mitad de lote
                    # Append the user response with all tool_results to maintain history invariant
                    self._messages.append({"role": "user", "content": user_result_blocks})
                    self._session_failsafe = True
                    return self._fail_turn(
                        turn_tool_events,
                        "TOOL_PROVIDER_ERROR",
                        turn_tokens,
                        attachment_refs=attachment_refs,
                        ingested=ingested_map,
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
                    proposals=tuple(created_proposals),
                    attachment_refs=attachment_refs,
                    ingested=ingested_map,
                )

    def _execute_tool(
        self,
        name: str,
        args: dict[str, Any],
        ingested_map: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any], ToolEvent, PaymentProposal | None]:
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
            return (
                envelope,
                ToolEvent(tool=name, arguments=args, ok=False, error_code="UNKNOWN_TOOL"),
                None,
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
                return (
                    envelope,
                    ToolEvent(tool=name, arguments=args, ok=False, error_code="SCOPE_VIOLATION"),
                    None,
                )

            # Check if arguments contain extra fields
            if set(args.keys()) != {"invoice_id"}:
                envelope = {
                    "ok": False,
                    "data": None,
                    "error": {
                        "code": "INVALID_INPUT",
                        "message": "Extra arguments not permitted on pay_invoice",
                        "retryable": False,
                    },
                }
                return (
                    envelope,
                    ToolEvent(tool=name, arguments=args, ok=False, error_code="INVALID_INPUT"),
                    None,
                )

            # Enmienda 012.1: pay_invoice converts to proposal
            status_env = self._tools.call_tool("get_invoice_status", {"invoice_id": inv_id})
            if not status_env.get("ok"):
                # If error (NOT_FOUND, TOOL_UNAVAILABLE, etc.), return as is
                err = status_env.get("error", {})
                err_code = err.get("code") if isinstance(err, dict) else "UNKNOWN_ERROR"
                return (
                    status_env,
                    ToolEvent(tool=name, arguments=args, ok=False, error_code=err_code),
                    None,
                )

            raw_status_data = status_env.get("data")
            status_data: dict[str, Any] = (
                raw_status_data if isinstance(raw_status_data, dict) else {}
            )
            curr_status = status_data.get("status")
            if curr_status != "RECEIVED":
                envelope = {
                    "ok": False,
                    "data": status_data,
                    "error": {
                        "code": "INVOICE_NOT_OPEN",
                        "message": "invoice is not open for payment",
                        "retryable": False,
                    },
                }
                return (
                    envelope,
                    ToolEvent(tool=name, arguments=args, ok=False, error_code="INVOICE_NOT_OPEN"),
                    None,
                )

            proposal = PaymentProposal(
                invoice_id=inv_id,
                vendor_name=str(status_data.get("vendor_name", "")),
                kind=str(status_data.get("kind", "")),
                amount_cents=int(status_data.get("amount_cents", 0)),
                currency=str(status_data.get("currency", "")),
                masked_customer_ref=status_data.get("masked_customer_ref"),
                due_date_1=status_data.get("due_date_1"),
                due_date_2=status_data.get("due_date_2"),
                amount_due_2_cents=status_data.get("amount_due_2_cents"),
            )

            envelope = {
                "ok": False,
                "data": {
                    "invoice_id": proposal.invoice_id,
                    "vendor_name": proposal.vendor_name,
                    "kind": proposal.kind,
                    "amount_cents": proposal.amount_cents,
                    "currency": proposal.currency,
                    "masked_customer_ref": proposal.masked_customer_ref,
                    "due_date_1": proposal.due_date_1,
                    "due_date_2": proposal.due_date_2,
                    "amount_due_2_cents": proposal.amount_due_2_cents,
                },
                "error": {
                    "code": "CONFIRMATION_REQUIRED",
                    "message": "the user must confirm this payment in the channel",
                    "retryable": False,
                },
            }
            return (
                envelope,
                ToolEvent(tool=name, arguments=args, ok=False, error_code="CONFIRMATION_REQUIRED"),
                proposal,
            )

        # 3. Call provider for other tools
        envelope = self._tools.call_tool(name, args)
        ok = bool(envelope.get("ok"))
        provider_err_code: str | None = None
        if not ok:
            err_dict = envelope.get("error")
            if isinstance(err_dict, dict):
                code_val = err_dict.get("code")
                if isinstance(code_val, str):
                    provider_err_code = code_val

        # 4. If ingest_invoice_pdf was successful, accumulate invoice_id into scope and ingested map
        if name == "ingest_invoice_pdf" and ok:
            data = envelope.get("data")
            if isinstance(data, dict):
                ingested_id = data.get("invoice_id")
                if isinstance(ingested_id, str) and _INVOICE_ID_RE.fullmatch(ingested_id):
                    self._scope.add(ingested_id)
                    doc_ref_arg = args.get("document_ref")
                    if ingested_map is not None and isinstance(doc_ref_arg, str):
                        ingested_map[doc_ref_arg] = ingested_id

        return (
            envelope,
            ToolEvent(tool=name, arguments=args, ok=ok, error_code=provider_err_code),
            None,
        )

    def _fail_turn(
        self,
        events: list[ToolEvent],
        cause: str,
        tokens: int = 0,
        *,
        attachment_refs: tuple[str, ...] = (),
        ingested: dict[str, str] | None = None,
    ) -> Reply:
        self._messages.append(
            {"role": "assistant", "content": [{"type": "text", "text": ASSISTANT_FAILSAFE_REPLY}]}
        )
        return Reply(
            text=ASSISTANT_FAILSAFE_REPLY,
            tool_events=events,
            tokens=tokens,
            failsafe_cause=cause,
            attachment_refs=attachment_refs,
            ingested=dict(ingested) if ingested is not None else {},
        )
