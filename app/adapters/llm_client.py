"""LLMClient implementations: Anthropic API, local Claude Code, and deterministic offline fakes."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from typing import Any

import anthropic

from app.agent.orchestrator import LLMResponse, TokenUsage, ToolCall
from app.agent.prompts import claude_code_turn_prompt
from app.agent.tools import TOOLS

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


def _turn_schema() -> dict[str, Any]:
    call = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "enum": list(TOOLS)},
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
            json.dumps(_turn_schema()),
        ]
        env = {k: v for k, v in os.environ.items() if k not in _API_CREDENTIAL_VARS}
        prompt = claude_code_turn_prompt(messages, tools)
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
            listing = ", ".join(
                f"{c['account_id']} ({c['masked_cbu']}{'' if c['is_verified'] else ', unverified'})"
                for c in candidates
            )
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
