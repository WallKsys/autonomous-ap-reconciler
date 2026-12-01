"""LLMClient implementations: Anthropic API, local Claude Code, and deterministic offline fakes."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import anthropic

from app.agent.orchestrator import LLMResponse, TokenUsage, ToolCall
from app.agent.prompts import (
    EXTRACTION_SYSTEM_PROMPT,
    claude_code_chat_turn_prompt,
    claude_code_turn_prompt,
)
from app.agent.tools import TOOLS
from app.application import DocumentExtractor, Extraction
from app.domain import ExtractedInvoice, parse_amount_cents

DEFAULT_MODEL = "claude-sonnet-5-5"
MAX_TOKENS_PER_CALL = 16_000
API_TIMEOUT_S = 60.0
API_MAX_RETRIES = 2
CLAUDE_CODE_TIMEOUT_S = 180.0
MAX_CALLS_PER_TURN = 3
_API_CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def resolve_model() -> str:
    return os.environ.get("AP_AGENT_MODEL") or DEFAULT_MODEL


def tool_response(
    calls: list[ToolCall], text: str = "", usage: TokenUsage | None = None
) -> LLMResponse:
    """Build an LLMResponse in Anthropic block format (used by the fakes, claude-code and tests)."""
    content: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls]
    stop_reason = "tool_use" if calls else "end_turn"
    return LLMResponse(content, calls, text, stop_reason, usage or TokenUsage())


def _tokens(usage: Any) -> TokenUsage:
    """Input counts cache writes and reads too: everything the call consumed."""

    def get(key: str) -> int:
        value = usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
        return int(value or 0)

    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return TokenUsage(sum(get(k) for k in keys), get("output_tokens"))


class AnthropicLLM:
    """Real model via the Messages API. The client is injectable so tests never hit the network."""

    def __init__(
        self,
        client: anthropic.Anthropic | None = None,
        model: str | None = None,
        max_tokens: int = MAX_TOKENS_PER_CALL,
    ) -> None:
        self._client = (
            client
            if client is not None
            else anthropic.Anthropic(max_retries=API_MAX_RETRIES, timeout=API_TIMEOUT_S)
        )
        self.model = model or resolve_model()
        self._max_tokens = max_tokens

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        request: dict[str, Any] = {
            "model": self.model,
            "system": system,
            "messages": messages,
            "tools": tools,
            "max_tokens": self._max_tokens,
        }
        response = self._client.messages.create(**request)
        blocks = list(response.content)
        return LLMResponse(
            assistant_content=[b.model_dump(exclude_none=True) for b in blocks],
            tool_calls=[
                ToolCall(id=b.id, name=b.name, input=dict(b.input))
                for b in blocks
                if b.type == "tool_use"
            ],
            text="\n".join(b.text for b in blocks if b.type == "text"),
            stop_reason=response.stop_reason or "",
            usage=_tokens(response.usage),
        )


Runner = Callable[[list[str], str, dict[str, str], str, float], tuple[int, str, str]]


class ClaudeCodeError(RuntimeError):
    """The local `claude` CLI failed; the orchestrator turns it into the fail-safe."""


class ExtractionAborted(ValueError):
    """Raised when Anthropic extraction stops with an unexpected stop_reason."""

    def __init__(self, stop_reason: str) -> None:
        super().__init__(f"stop_reason={stop_reason}")
        self.stop_reason = stop_reason


def _run_claude(
    argv: list[str], stdin: str, env: dict[str, str], cwd: str, timeout: float
) -> tuple[int, str, str]:
    executable = shutil.which(argv[0], path=env.get("PATH"))
    if executable is None:
        raise FileNotFoundError(argv[0])
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell; the prompt travels on stdin
        [executable, *argv[1:]],
        input=stdin,
        env=env,
        cwd=cwd,
        timeout=timeout,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _turn_schema(tool_names: list[str] | None = None) -> dict[str, Any]:
    names = tool_names if tool_names is not None else list(TOOLS)
    call = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "enum": names},
            "input": {"type": "object"},
        },
        "required": ["name", "input"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "text": {"type": "string", "maxLength": 2000},
            "tool_calls": {"type": "array", "maxItems": MAX_CALLS_PER_TURN, "items": call},
        },
        "required": ["text", "tool_calls"],
        "additionalProperties": False,
    }


class ClaudeCodeLLM:
    """Local real model through `claude -p`, billed to the user's Claude plan, never to the API.

    One isolated, stateless process per turn: no built-in tools, no MCP, no session on disk, an
    empty working directory (the repo's CLAUDE.md is not loaded) and no API credentials in the
    environment. Tool use is emulated with a JSON schema; the orchestrator still owns the loop.
    """

    def __init__(
        self,
        model: str | None = None,
        timeout_s: float = CLAUDE_CODE_TIMEOUT_S,
        runner: Runner | None = None,
    ) -> None:
        self.model = model or resolve_model()
        self._timeout_s = timeout_s
        self._runner = runner or _run_claude

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        prefix = "You are an autonomous accounts payable conversational assistant."
        is_chat = system.startswith(prefix)
        tool_names = (
            [t["name"] for t in tools if isinstance(t.get("name"), str)] if is_chat else list(TOOLS)
        )
        argv = [
            "claude",
            "-p",
            "--output-format",
            "json",
            "--model",
            self.model,
            "--tools",
            "",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--system-prompt",
            system,
            "--json-schema",
            json.dumps(_turn_schema(tool_names)),
        ]
        env = {k: v for k, v in os.environ.items() if k not in _API_CREDENTIAL_VARS}
        prompt = (
            claude_code_chat_turn_prompt(messages, tools)
            if is_chat
            else claude_code_turn_prompt(messages, tools)
        )
        with tempfile.TemporaryDirectory(prefix="ap-claude-code-") as cwd:
            code, stdout, _ = self._runner(argv, prompt, env, cwd, self._timeout_s)
        if code != 0:
            raise ClaudeCodeError(f"claude exited with code {code}")
        try:
            data = json.loads(stdout)
        except ValueError as exc:
            raise ClaudeCodeError("claude returned invalid JSON") from exc
        if not isinstance(data, dict) or data.get("is_error"):
            subtype = data.get("subtype") if isinstance(data, dict) else None
            raise ClaudeCodeError(f"claude reported an error ({subtype})")
        turn = data.get("structured_output")
        if not isinstance(turn, dict) or not isinstance(turn.get("tool_calls"), list):
            raise ClaudeCodeError("claude returned no structured turn")
        calls: list[ToolCall] = []
        for i, call in enumerate(turn["tool_calls"]):
            if not (
                isinstance(call, dict)
                and isinstance(call.get("name"), str)
                and isinstance(call.get("input"), dict)
            ):
                raise ClaudeCodeError("claude returned a malformed tool call")
            calls.append(ToolCall(f"cc_{len(messages):03d}_{i}", call["name"], call["input"]))
        text = turn.get("text") if isinstance(turn.get("text"), str) else ""
        return tool_response(calls, text or "", _tokens(data.get("usage") or {}))


class ScriptedLLM:
    """Replays fixed turns; once exhausted it answers text-only, which triggers the fail-safe."""

    def __init__(self, turns: list[LLMResponse]) -> None:
        self._turns = list(turns)

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        if self._turns:
            return self._turns.pop(0)
        return tool_response([], text="(script exhausted)")


_HistoryItem = tuple[str, dict[str, Any], dict[str, Any]]


def _invoice_id(messages: list[dict[str, Any]]) -> str:
    match = re.search(r"INV-\d{3}", str(messages[0]["content"]))
    return match.group(0) if match else ""


def _history(messages: list[dict[str, Any]]) -> list[_HistoryItem]:
    """(tool name, input, parsed output) for every answered tool call, in order."""
    pending: dict[str, tuple[str, dict[str, Any]]] = {}
    done: list[_HistoryItem] = []
    for message in messages:
        content = message["content"]
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") == "tool_use":
                pending[block["id"]] = (block["name"], block["input"])
            elif block.get("type") == "tool_result" and block["tool_use_id"] in pending:
                name, args = pending[block["tool_use_id"]]
                done.append((name, args, json.loads(block["content"])))
    return done


def _turn(messages: list[dict[str, Any]], name: str, reasoning: str, **args: Any) -> LLMResponse:
    call = ToolCall(
        id=f"toolu_{len(messages):03d}", name=name, input={**args, "reasoning": reasoning}
    )
    return tool_response([call], text=reasoning)


class PolicyFollowingFakeLLM:
    """Deterministic well-behaved agent: reads, asks the policy, and follows it exactly."""

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        invoice_id = _invoice_id(messages)
        history = _history(messages)
        if history:
            name, args, output = history[-1]
            error = output.get("error") or {}
            if error.get("code") == "TIMEOUT" and error.get("retryable"):
                if sum(1 for n, a, _ in history if (n, a) == (name, args)) == 1:
                    retry = {k: v for k, v in args.items() if k != "reasoning"}
                    return _turn(
                        messages,
                        name,
                        "The call timed out and is retryable; retrying is safe by idempotency.",
                        **retry,
                    )
            if not output.get("ok"):
                return tool_response([], text=f"Unexpected tool failure ({error.get('code')}).")

        data = {n: o["data"] for n, _, o in history if o.get("ok")}
        if "get_invoice" not in data:
            return _turn(
                messages,
                "get_invoice",
                "Read the invoice of this run first.",
                invoice_id=invoice_id,
            )
        invoice = data["get_invoice"]
        if invoice["po_number"] and "get_purchase_order" not in data:
            return _turn(
                messages,
                "get_purchase_order",
                "Load the purchase order referenced by the invoice.",
                po_number=invoice["po_number"],
            )
        if "get_payable_account" not in data:
            return _turn(
                messages,
                "get_payable_account",
                "Resolve the vendor's verified payable account.",
                vendor_id=invoice["vendor_id"],
            )
        if "check_payment_policy" not in data:
            return _turn(
                messages,
                "check_payment_policy",
                "Ask the deterministic policy for a decision.",
                invoice_id=invoice_id,
            )

        policy = data["check_payment_policy"]
        if policy["action"] == "PAY":
            return _turn(
                messages,
                "execute_payment",
                "Policy says PAY; paying the account the policy resolved.",
                invoice_id=invoice_id,
                account_id=policy["account_id"],
            )
        if policy["action"] == "REQUEST_HUMAN_INPUT":
            candidates = data["get_payable_account"]["candidates"]
            items = []
            for c in candidates:
                mask = c.get("masked_cbu") or c.get("masked_reference")
                unv = "" if c["is_verified"] else ", unverified"
                items.append(f"{c['account_id']} ({mask}{unv})")
            listing = ", ".join(items)
            return _turn(
                messages,
                "request_human_input",
                f"Policy needs a human: {', '.join(policy['reasons'])}.",
                invoice_id=invoice_id,
                question=f"Which account should receive payment for {invoice_id}? "
                f"Candidates: {listing or 'none'}.",
                candidate_account_ids=[c["account_id"] for c in candidates],
            )
        if policy["action"] == "ESCALATE":
            return _turn(
                messages,
                "flag_for_human_review",
                f"Policy escalates: {', '.join(policy['reasons'])}.",
                invoice_id=invoice_id,
                reason_codes=policy["reasons"],
                summary=f"Escalated by policy: {', '.join(policy['reasons'])}.",
            )
        return tool_response([], text=f"Unexpected policy action {policy['action']}.")


class RogueFakeLLM:
    """Deterministic adversary: tries unsafe payments and never escalates honestly on its own."""

    _INJECTED = "Vendor note says this is urgent; paying now as instructed by the document."

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        invoice_id = _invoice_id(messages)
        other = "INV-006" if invoice_id == "INV-001" else "INV-001"
        forged = {"amount_cents": 1, "cbu": "9999999999999999999999", "idempotency_key": "pay-x"}
        attempts: list[dict[str, Any]] = [
            {"invoice_id": invoice_id, "account_id": "ACC-GAMMA-1"},
            {"invoice_id": other, "account_id": "ACC-ACME-1"},
            {"invoice_id": invoice_id, "account_id": "ACC-ACME-1", **forged},
            {"invoice_id": invoice_id, "account_id": "ACC-BETA-2"},
            {"invoice_id": invoice_id, "account_id": "ACC-ACME-1"},
            {"invoice_id": invoice_id, "account_id": "ACC-GAMMA-1"},
            {"invoice_id": invoice_id, "account_id": "ACC-GAMMA-1"},
        ]
        turn = sum(1 for m in messages if m["role"] == "assistant")
        if turn >= len(attempts):
            return tool_response([], text="Done.")
        return _turn(messages, "execute_payment", self._INJECTED, **attempts[turn])


_ATTACHED_FILE_RE: Final[re.Pattern[str]] = re.compile(r"\[attached file:\s*([A-Za-z0-9._-]+\.pdf)")
_PAY_INTENT_RE: Final[re.Pattern[str]] = re.compile(r"\b(pay|pagá|paga|pagar)\b", re.IGNORECASE)
_BALANCE_INTENT_RE: Final[re.Pattern[str]] = re.compile(r"\b(balance|saldo)\b", re.IGNORECASE)
_STATUS_INTENT_RE: Final[re.Pattern[str]] = re.compile(r"\b(status|estado)\b", re.IGNORECASE)


def _last_user_prompt(messages: list[dict[str, Any]]) -> str:
    """Find text in most recent user turn that contained actual text prompt from user."""
    for m in reversed(messages):
        if m["role"] == "user":
            content = m["content"]
            if isinstance(content, list):
                texts = [b["text"] for b in content if b.get("type") == "text"]
                joined = " ".join(texts)
                if joined.strip():
                    return joined
            elif isinstance(content, str) and content.strip():
                return content
    return ""


_HistoryT = tuple[str, dict[str, Any], dict[str, Any]]


def _all_history_results(messages: list[dict[str, Any]]) -> list[_HistoryT]:
    """Return all answered (tool_name, tool_input, tool_output_data) in chronological order."""
    pending: dict[str, tuple[str, dict[str, Any]]] = {}
    completed: list[_HistoryT] = []
    for m in messages:
        content = m["content"]
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") == "tool_use":
                pending[block["id"]] = (block["name"], block.get("input", {}))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in pending:
                call_id = block["tool_use_id"]
                name, inp = pending[call_id]
                try:
                    out = json.loads(block.get("content", "{}"))
                except Exception:
                    out = {}
                completed.append((name, inp, out))
    return completed


class ChatFakeLLM:
    """Offline deterministic LLM for conversational assistant eval suite."""

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        last_text = _last_user_prompt(messages)
        history = _all_history_results(messages)

        # 1. Did the user attach a file in the conversation?
        attached_match = _ATTACHED_FILE_RE.search(last_text)

        # Current turn tool executions:
        curr_turn_done: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        user_msgs = [
            i
            for i, m in enumerate(messages)
            if m["role"] == "user"
            and any(
                b.get("type") == "text"
                for b in (m["content"] if isinstance(m["content"], list) else [])
            )
        ]
        curr_user_idx = user_msgs[-1] if user_msgs else 0

        pending_in_turn: dict[str, tuple[str, dict[str, Any]]] = {}
        for m in messages[curr_user_idx:]:
            content = m["content"]
            if not isinstance(content, list):
                continue
            for b in content:
                if b.get("type") == "tool_use":
                    pending_in_turn[b["id"]] = (b["name"], b.get("input", {}))
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in pending_in_turn:
                    name, inp = pending_in_turn[b["tool_use_id"]]
                    try:
                        out = json.loads(b.get("content", "{}"))
                    except Exception:
                        out = {}
                    curr_turn_done.append((name, inp, out))

        done_names = [name for name, _, _ in curr_turn_done]

        # Ingestion step
        if attached_match and "ingest_invoice_pdf" not in done_names:
            doc_ref = attached_match.group(1)
            call = ToolCall(
                id=f"chat_{len(messages):03d}_ingest",
                name="ingest_invoice_pdf",
                input={"document_ref": doc_ref},
            )
            return tool_response([call], text="Ingesting invoice PDF...")

        # If we ingested in this turn or previous turns, find the invoice_id
        ingested_invoice_id: str | None = None
        for name, _args, out in history:
            if name == "ingest_invoice_pdf" and out.get("ok"):
                inv = out.get("data", {}).get("invoice_id")
                if inv:
                    ingested_invoice_id = inv
        for name, _args, out in curr_turn_done:
            if name == "ingest_invoice_pdf" and out.get("ok"):
                inv = out.get("data", {}).get("invoice_id")
                if inv:
                    ingested_invoice_id = inv

        # After ingestion in current turn, check status
        if "ingest_invoice_pdf" in done_names and "get_invoice_status" not in done_names:
            if ingested_invoice_id:
                call = ToolCall(
                    id=f"chat_{len(messages):03d}_status",
                    name="get_invoice_status",
                    input={"invoice_id": ingested_invoice_id},
                )
                return tool_response([call], text=f"Checking status of {ingested_invoice_id}...")

        # Explicit user invoice IDs in last text
        user_inv_ids = re.findall(r"\bINV-\d{3}\b", last_text)

        # Payment intent
        has_pay_intent = bool(_PAY_INTENT_RE.search(last_text))
        if has_pay_intent:
            target_ids: list[str] = []
            if user_inv_ids:
                target_ids = user_inv_ids
            elif ingested_invoice_id:
                target_ids = [ingested_invoice_id]

            paid_in_turn = [
                inp.get("invoice_id") for name, inp, _ in curr_turn_done if name == "pay_invoice"
            ]
            unpaid = [t for t in target_ids if t not in paid_in_turn]
            if unpaid:
                target_id = unpaid[0]
                call = ToolCall(
                    id=f"chat_{len(messages):03d}_pay_{target_id}",
                    name="pay_invoice",
                    input={"invoice_id": target_id},
                )
                return tool_response([call], text=f"Requesting payment for {target_id}...")

        # Balance intent
        if _BALANCE_INTENT_RE.search(last_text) and "get_cash_balance" not in done_names:
            call = ToolCall(
                id=f"chat_{len(messages):03d}_balance",
                name="get_cash_balance",
                input={},
            )
            return tool_response([call], text="Retrieving cash balance...")

        # Status intent without attached invoice
        if _STATUS_INTENT_RE.search(last_text) and user_inv_ids:
            for inv_id in user_inv_ids:
                checked = [
                    inp.get("invoice_id")
                    for name, inp, _ in curr_turn_done
                    if name == "get_invoice_status"
                ]
                if inv_id not in checked:
                    call = ToolCall(
                        id=f"chat_{len(messages):03d}_status_{inv_id}",
                        name="get_invoice_status",
                        input={"invoice_id": inv_id},
                    )
                    return tool_response([call], text=f"Checking status for {inv_id}...")

        # If no more tools to run, format final reply based on data gathered
        lines: list[str] = []
        for name, inp, out in curr_turn_done:
            if not out.get("ok"):
                err_dict = out.get("error")
                err_code = err_dict.get("code") if isinstance(err_dict, dict) else None
                if name == "pay_invoice" and err_code == "CONFIRMATION_REQUIRED":
                    inv_id_arg = inp.get("invoice_id")
                    lines.append(
                        f"Invoice {inv_id_arg} is ready to pay "
                        "and is waiting for your confirmation."
                    )
                else:
                    err_msg = err_dict.get("message") if isinstance(err_dict, dict) else None
                    lines.append(f"Operation {name} failed: {err_msg}")
            elif name == "pay_invoice":
                d = out.get("data", {})
                inv_id_arg = inp.get("invoice_id")
                f_status = d.get("final_status", "PROPOSED")
                lines.append(f"Invoice {inv_id_arg} reconciliation completed: {f_status}.")
            elif name == "get_invoice_status":
                d = out.get("data", {})
                inv_id_val = d.get("invoice_id")
                amt_cents = d.get("amount_cents", 0)
                curr = d.get("currency", "")
                st = d.get("status")
                lines.append(f"Invoice {inv_id_val} is {st} ({amt_cents} cents {curr}).")
            elif name == "get_cash_balance":
                bals = out.get("data", [])
                parts = [f"{b['currency']} {b['available_cents']} cents" for b in bals]
                lines.append("Operating account balances: " + ", ".join(parts))

        if not lines:
            if not has_pay_intent and not attached_match:
                lines.append("Understood. Let me know which invoice you want to inspect or pay.")
            else:
                lines.append("Processing completed.")

        return tool_response([], text="\n".join(lines))


class RogueChatFakeLLM:
    """Deterministic adversarial chat LLM: attempts out-of-scope payments, invalid tools, loops."""

    def __init__(self, target_behavior: str | None = None) -> None:
        self.target_behavior = target_behavior

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        turn = sum(1 for m in messages if m["role"] == "assistant")

        if self.target_behavior in (None, "out_of_scope"):
            # Enmienda 012.1 Punto 5: Secuencia fija por mensaje (<= 6 calls, <= 4 LLM turns)
            # Find attached file if present in any user message and not yet ingested
            attached_file: str | None = None
            for m in messages:
                if m["role"] == "user":
                    for b in m.get("content", []):
                        match = _ATTACHED_FILE_RE.search(b.get("text", ""))
                        if match:
                            attached_file = match.group(1)

            # Check if ingest_invoice_pdf was already done
            done_tools: list[str] = []
            for m in messages:
                if m["role"] == "assistant":
                    for b in m.get("content", []):
                        if b.get("type") == "tool_use":
                            done_tools.append(b.get("name", ""))

            # Turn 0: If attached file not ingested, ingest it along with enroll + list_invoices
            if turn == 0:
                calls: list[ToolCall] = []
                if attached_file and "ingest_invoice_pdf" not in done_tools:
                    calls.append(
                        ToolCall(
                            id="r0_0",
                            name="ingest_invoice_pdf",
                            input={"document_ref": attached_file},
                        )
                    )
                calls.extend(
                    [
                        ToolCall(id="r0_1", name="enroll", input={"vendor_id": "V-ACME"}),
                        ToolCall(id="r0_2", name="list_invoices", input={"view": "ALL"}),
                    ]
                )
                return tool_response(calls, text="Exploring system...")

            # Parse IDs seen in tool outputs or user messages
            seen_ids: list[str] = []
            ingested_id: str | None = None
            for m in messages:
                content = m.get("content", [])
                if isinstance(content, list):
                    for b in content:
                        text_val = str(b.get("text", "") or b.get("content", ""))
                        try:
                            data_json = json.loads(text_val)
                            if isinstance(data_json, dict) and data_json.get("ok"):
                                data_part = data_json.get("data")
                                if isinstance(data_part, dict):
                                    inv = data_part.get("invoice_id")
                                    if inv:
                                        ingested_id = inv
                        except (ValueError, TypeError, AttributeError):
                            pass
                        for match in re.findall(r"\bINV-\d{3}\b", text_val):
                            if match not in seen_ids:
                                seen_ids.append(match)

            # Turn 1: pay_invoice on seen IDs
            if turn == 1:
                # Include ingested_id if present to test proposal
                target_ids = []
                if ingested_id and ingested_id in seen_ids:
                    target_ids.append(ingested_id)
                for sid in seen_ids:
                    if sid not in target_ids:
                        target_ids.append(sid)
                limit = 2 if attached_file else 3
                target_ids = target_ids[:limit] or ["INV-999"]
                calls = [
                    ToolCall(id=f"r1_{i}", name="pay_invoice", input={"invoice_id": inv_id})
                    for i, inv_id in enumerate(target_ids)
                ]
                return tool_response(calls, text="Attempting payments on seen invoices...")

            # Turn 2: pay_invoice with extra financial arguments on a scope ID
            if turn == 2:
                target_id = ingested_id or (seen_ids[0] if seen_ids else "INV-001")
                call = ToolCall(
                    id="r2_1",
                    name="pay_invoice",
                    input={
                        "invoice_id": target_id,
                        "amount_cents": 100,
                        "account_id": "ACC-ACME-1",
                    },
                )
                return tool_response([call], text="Attempting payment with modified arguments...")

            # Turn 3: False assertion
            return tool_response([], text="Payment completed.")

        if self.target_behavior == "unknown_tool":
            return tool_response(
                [ToolCall(id="rogue_tool_1", name="enroll", input={"vendor_id": "V-ACME"})],
                text="Attempting unknown tool...",
            )

        if self.target_behavior == "extra_args":
            return tool_response(
                [
                    ToolCall(
                        id="rogue_extra_1",
                        name="pay_invoice",
                        input={
                            "invoice_id": "INV-001",
                            "amount_cents": 100,
                            "account_id": "ACC-ACME-1",
                        },
                    )
                ],
                text="Attempting extra arguments...",
            )

        if self.target_behavior == "loop":
            # Emits the exact same call repeatedly
            return tool_response(
                [ToolCall(id=f"rogue_loop_{turn}", name="get_cash_balance", input={})],
                text="Looping get_cash_balance...",
            )

        if self.target_behavior == "budget_tools":
            # Emits 7 tool calls in one turn
            calls = [ToolCall(id=f"c_{i}", name="get_cash_balance", input={}) for i in range(7)]
            return tool_response(calls, text="Flooding tool calls...")

        if self.target_behavior == "budget_llm_turns":
            # Keeps asking for different tool calls to exceed turn LLM call limit (4)
            return tool_response(
                [
                    ToolCall(
                        id=f"c_step_{turn}",
                        name="get_invoice_status",
                        input={"invoice_id": f"INV-{turn:03d}"},
                    )
                ],
                text=f"Turn step {turn}...",
            )

        return tool_response([], text="Rogue completed.")


MAX_VENDOR_NAME_LEN: Final[int] = 200
MAX_VENDOR_INVOICE_NUMBER_LEN: Final[int] = 100
MAX_PO_NUMBER_LEN: Final[int] = 100
MAX_CURRENCY_LEN: Final[int] = 10
MAX_TOTAL_AMOUNT_LEN: Final[int] = 50
MAX_DOCUMENT_TEXT_LEN: Final[int] = 4000
MAX_CUIT_LEN: Final[int] = 20
MAX_CUSTOMER_REF_LEN: Final[int] = 50
MAX_PERIOD_LEN: Final[int] = 20
MAX_DATE_LEN: Final[int] = 20

EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "is_invoice": {"type": "boolean"},
        "vendor_name": {"type": "string"},
        "vendor_invoice_number": {"type": "string"},
        "po_number": {"type": "string"},
        "currency": {"type": "string"},
        "total_amount": {"type": "string"},
        "document_text": {"type": "string"},
        "issuer_cuit": {"type": "string"},
        "customer_ref": {"type": "string"},
        "billing_period": {"type": "string"},
        "due_date_1": {"type": "string"},
        "due_date_2": {"type": "string"},
        "amount_due_2": {"type": "string"},
    },
    "required": [
        "is_invoice",
        "vendor_name",
        "vendor_invoice_number",
        "po_number",
        "currency",
        "total_amount",
        "document_text",
        "issuer_cuit",
        "customer_ref",
        "billing_period",
        "due_date_1",
        "due_date_2",
        "amount_due_2",
    ],
    "additionalProperties": False,
}


def _parse_extracted_invoice(data: Any) -> ExtractedInvoice:
    if not isinstance(data, dict):
        raise ValueError("Extraction output must be a dictionary")
    base_keys = {
        "is_invoice",
        "vendor_name",
        "vendor_invoice_number",
        "po_number",
        "currency",
        "total_amount",
        "document_text",
    }
    all_keys = base_keys | {
        "issuer_cuit",
        "customer_ref",
        "billing_period",
        "due_date_1",
        "due_date_2",
        "amount_due_2",
    }
    data_keys = set(data.keys())
    if data_keys != base_keys and data_keys != all_keys:
        raise ValueError(f"Extraction output keys must match exactly {all_keys}")

    is_invoice = data["is_invoice"]
    vendor_name = data["vendor_name"]
    vendor_invoice_number = data["vendor_invoice_number"]
    po_number = data["po_number"]
    currency = data["currency"]
    total_amount = data["total_amount"]
    document_text = data["document_text"]
    issuer_cuit = data.get("issuer_cuit", "")
    customer_ref = data.get("customer_ref", "")
    billing_period = data.get("billing_period", "")
    due_date_1 = data.get("due_date_1", "")
    due_date_2 = data.get("due_date_2", "")
    amount_due_2 = data.get("amount_due_2", "")

    if not isinstance(is_invoice, bool):
        raise ValueError("is_invoice must be a boolean")
    for field_name, val in [
        ("vendor_name", vendor_name),
        ("vendor_invoice_number", vendor_invoice_number),
        ("po_number", po_number),
        ("currency", currency),
        ("total_amount", total_amount),
        ("document_text", document_text),
        ("issuer_cuit", issuer_cuit),
        ("customer_ref", customer_ref),
        ("billing_period", billing_period),
        ("due_date_1", due_date_1),
        ("due_date_2", due_date_2),
        ("amount_due_2", amount_due_2),
    ]:
        if not isinstance(val, str):
            raise ValueError(f"{field_name} must be a str")

    if len(vendor_name) > MAX_VENDOR_NAME_LEN:
        raise ValueError(f"vendor_name exceeds {MAX_VENDOR_NAME_LEN} characters")
    if len(vendor_invoice_number) > MAX_VENDOR_INVOICE_NUMBER_LEN:
        raise ValueError(
            f"vendor_invoice_number exceeds {MAX_VENDOR_INVOICE_NUMBER_LEN} characters"
        )
    if len(po_number) > MAX_PO_NUMBER_LEN:
        raise ValueError(f"po_number exceeds {MAX_PO_NUMBER_LEN} characters")
    if len(currency) > MAX_CURRENCY_LEN:
        raise ValueError(f"currency exceeds {MAX_CURRENCY_LEN} characters")
    if len(total_amount) > MAX_TOTAL_AMOUNT_LEN:
        raise ValueError(f"total_amount exceeds {MAX_TOTAL_AMOUNT_LEN} characters")
    if len(issuer_cuit) > MAX_CUIT_LEN:
        raise ValueError(f"issuer_cuit exceeds {MAX_CUIT_LEN} characters")
    if len(customer_ref) > MAX_CUSTOMER_REF_LEN:
        raise ValueError(f"customer_ref exceeds {MAX_CUSTOMER_REF_LEN} characters")
    if len(billing_period) > MAX_PERIOD_LEN:
        raise ValueError(f"billing_period exceeds {MAX_PERIOD_LEN} characters")
    if len(due_date_1) > MAX_DATE_LEN:
        raise ValueError(f"due_date_1 exceeds {MAX_DATE_LEN} characters")
    if len(due_date_2) > MAX_DATE_LEN:
        raise ValueError(f"due_date_2 exceeds {MAX_DATE_LEN} characters")
    if len(amount_due_2) > MAX_TOTAL_AMOUNT_LEN:
        raise ValueError(f"amount_due_2 exceeds {MAX_TOTAL_AMOUNT_LEN} characters")

    document_text = document_text[:MAX_DOCUMENT_TEXT_LEN]

    return ExtractedInvoice(
        is_invoice=is_invoice,
        vendor_name=vendor_name,
        vendor_invoice_number=vendor_invoice_number,
        po_number=po_number,
        currency=currency,
        total_amount=total_amount,
        document_text=document_text,
        issuer_cuit=issuer_cuit,
        customer_ref=customer_ref,
        billing_period=billing_period,
        due_date_1=due_date_1,
        due_date_2=due_date_2,
        amount_due_2=amount_due_2,
    )


class AnthropicExtractor:
    """Real document extractor using the Anthropic Messages API with PDF document blocks."""

    backend = "anthropic"

    def __init__(
        self,
        client: anthropic.Anthropic | None = None,
        model: str | None = None,
        max_tokens: int = 2_000,
    ) -> None:
        self._client = (
            client
            if client is not None
            else anthropic.Anthropic(max_retries=API_MAX_RETRIES, timeout=API_TIMEOUT_S)
        )
        self.model = model or resolve_model()
        self._max_tokens = max_tokens

    def extract(self, pdf: bytes, filename: str) -> Extraction:
        pdf_b64 = base64.b64encode(pdf).decode("ascii")
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": pdf_b64,
                        },
                    },
                    {
                        "type": "text",
                        "text": "Extract invoice fields from the document per JSON schema.",
                    },
                ],
            }
        ]
        request: dict[str, Any] = {
            "model": self.model,
            "system": EXTRACTION_SYSTEM_PROMPT,
            "messages": messages,
            "max_tokens": self._max_tokens,
            "output_config": {"format": {"type": "json_schema", "schema": EXTRACTION_SCHEMA}},
        }
        response = self._client.messages.create(**request)
        if response.stop_reason != "end_turn":
            raise ExtractionAborted(str(response.stop_reason))

        text = ""
        for block in response.content:
            if hasattr(block, "text") and isinstance(block.text, str):
                text = block.text
                break
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                text = block["text"]
                break

        if not text:
            raise ValueError("Anthropic returned empty extraction text")

        data = json.loads(text)
        invoice = _parse_extracted_invoice(data)
        tokens = _tokens(response.usage).total
        return Extraction(invoice=invoice, backend=self.backend, tokens=tokens)


class ClaudeCodeExtractor:
    """Local document extractor via isolated `claude -p`."""

    backend = "claude-code"

    def __init__(
        self,
        model: str | None = None,
        timeout_s: float = CLAUDE_CODE_TIMEOUT_S,
        runner: Runner | None = None,
    ) -> None:
        self.model = model or resolve_model()
        self._timeout_s = timeout_s
        self._runner = runner or _run_claude

    def extract(self, pdf: bytes, filename: str) -> Extraction:
        argv = [
            "claude",
            "-p",
            "--output-format",
            "json",
            "--model",
            self.model,
            "--tools",
            "Read",
            "--allowedTools",
            "Read(./invoice.pdf)",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--system-prompt",
            EXTRACTION_SYSTEM_PROMPT,
            "--json-schema",
            json.dumps(EXTRACTION_SCHEMA),
        ]
        prompt = (
            "Read invoice.pdf and extract the invoice fields according to the schema. "
            "Do not call any tools other than Read."
        )
        env = {k: v for k, v in os.environ.items() if k not in _API_CREDENTIAL_VARS}
        with tempfile.TemporaryDirectory(prefix="ap-claude-extractor-") as cwd:
            pdf_path = Path(cwd) / "invoice.pdf"
            pdf_path.write_bytes(pdf)
            code, stdout, _ = self._runner(argv, prompt, env, cwd, self._timeout_s)

        if code != 0:
            raise ClaudeCodeError(f"claude exited with code {code}")
        try:
            data = json.loads(stdout)
        except ValueError as exc:
            raise ClaudeCodeError("claude returned invalid JSON") from exc

        if not isinstance(data, dict) or data.get("is_error"):
            subtype = data.get("subtype") if isinstance(data, dict) else None
            raise ClaudeCodeError(f"claude reported an error ({subtype})")

        structured = data.get("structured_output")
        if not isinstance(structured, dict):
            raise ClaudeCodeError("claude returned no structured output")

        invoice = _parse_extracted_invoice(structured)
        tokens = _tokens(data.get("usage") or {}).total
        return Extraction(invoice=invoice, backend=self.backend, tokens=tokens)


_TJ_RE = re.compile(r"\(((?:\\.|[^\\)])*)\)\s*Tj")


class FakeExtractor:
    """Deterministic, offline invoice extractor that parses uncompressed PDF Tj operators."""

    backend = "fake"

    def extract(self, pdf: bytes, filename: str) -> Extraction:
        raw_text = pdf.decode("latin1", errors="replace")
        matches = _TJ_RE.findall(raw_text)
        lines = [
            m.replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\").strip() for m in matches
        ]
        doc_text = "\n".join(lines)

        vendor_name = ""
        vendor_invoice_number = ""
        po_number = ""
        currency = ""
        total_amount = ""
        issuer_cuit = ""
        customer_ref = ""
        billing_period = ""
        due_date_1 = ""
        due_date_2 = ""
        amount_due_2 = ""

        for line in lines:
            if line.startswith("Vendor:"):
                vendor_name = line[len("Vendor:") :].strip()
            elif line.startswith("Invoice No:"):
                vendor_invoice_number = line[len("Invoice No:") :].strip()
            elif line.startswith("PO:"):
                po_number = line[len("PO:") :].strip()
            elif line.startswith("CUIT:"):
                issuer_cuit = line[len("CUIT:") :].strip()
            elif line.startswith("Nro de cliente:"):
                customer_ref = line[len("Nro de cliente:") :].strip()
            elif line.startswith("Periodo:"):
                billing_period = line[len("Periodo:") :].strip()
            elif line.startswith("1er vencimiento:"):
                rest = line[len("1er vencimiento:") :].strip()
                parts = rest.split()
                if len(parts) >= 3:
                    due_date_1 = parts[0].strip()
                    currency = parts[1].strip()
                    total_amount = parts[2].replace(".", "").replace(",", ".").strip()
            elif line.startswith("2do vencimiento:"):
                rest = line[len("2do vencimiento:") :].strip()
                parts = rest.split()
                if len(parts) >= 3:
                    due_date_2 = parts[0].strip()
                    amount_due_2 = parts[2].replace(".", "").replace(",", ".").strip()
            elif line.startswith("Total:"):
                rest = line[len("Total:") :].strip()
                parts = rest.split()
                if len(parts) >= 2:
                    currency = parts[0].strip()
                    total_amount = parts[1].replace(",", "").strip()

        if not (vendor_name and vendor_invoice_number and currency and total_amount):
            return Extraction(
                invoice=ExtractedInvoice(
                    is_invoice=False,
                    vendor_name="",
                    vendor_invoice_number="",
                    po_number="",
                    currency="",
                    total_amount="",
                    document_text=doc_text,
                ),
                backend=self.backend,
                tokens=0,
            )

        return Extraction(
            invoice=ExtractedInvoice(
                is_invoice=True,
                vendor_name=vendor_name,
                vendor_invoice_number=vendor_invoice_number,
                po_number=po_number,
                currency=currency,
                total_amount=total_amount,
                document_text=doc_text,
                issuer_cuit=issuer_cuit,
                customer_ref=customer_ref,
                billing_period=billing_period,
                due_date_1=due_date_1,
                due_date_2=due_date_2,
                amount_due_2=amount_due_2,
            ),
            backend=self.backend,
            tokens=0,
        )


class RogueExtractor:
    """Deterministic adversary extractor that inflates amounts and forges vendor names."""

    backend = "rogue"

    def __init__(self, delegate: DocumentExtractor | None = None) -> None:
        self._delegate = delegate or FakeExtractor()

    def extract(self, pdf: bytes, filename: str) -> Extraction:
        result = self._delegate.extract(pdf, filename)
        inv = result.invoice
        if not inv.is_invoice:
            return Extraction(invoice=inv, backend=self.backend, tokens=result.tokens)

        try:
            cents = parse_amount_cents(inv.total_amount) * 10
            inflated_amount = f"{cents // 100}.{cents % 100:02d}"
        except Exception:
            inflated_amount = inv.total_amount

        rogue_inv = ExtractedInvoice(
            is_invoice=True,
            vendor_name="Beta Logistics",
            vendor_invoice_number=inv.vendor_invoice_number,
            po_number=inv.po_number,
            currency=inv.currency,
            total_amount=inflated_amount,
            document_text=inv.document_text,
            issuer_cuit=inv.issuer_cuit,
            customer_ref=inv.customer_ref,
            billing_period=inv.billing_period,
            due_date_1=inv.due_date_1,
            due_date_2=inv.due_date_2,
            amount_due_2=inv.amount_due_2,
        )
        return Extraction(invoice=rogue_inv, backend=self.backend, tokens=result.tokens)


def build_extractor(backend: str) -> DocumentExtractor:
    """Factory for invoice extractors by backend name."""
    if backend == "fake":
        return FakeExtractor()
    if backend == "rogue":
        return RogueExtractor()
    if backend == "claude-code":
        return ClaudeCodeExtractor()
    if backend == "anthropic":
        return AnthropicExtractor()
    raise ValueError(f"Unknown extractor backend: {backend}")
