"""LLMClient implementations: the real Anthropic adapter and deterministic offline fakes."""

from __future__ import annotations

import json
import os
import re
from typing import Any

import anthropic

from app.agent.orchestrator import LLMResponse, ToolCall

DEFAULT_MODEL = "claude-sonnet-5-5"


def resolve_model() -> str:
    return os.environ.get("AP_AGENT_MODEL") or DEFAULT_MODEL


def tool_response(calls: list[ToolCall], text: str = "") -> LLMResponse:
    """Build an LLMResponse in Anthropic block format (used by the fakes and by tests)."""
    content: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls]
    return LLMResponse(content, calls, text, "tool_use" if calls else "end_turn")


class AnthropicLLM:
    """Real model via the Messages API. The client is injectable so tests never hit the network."""

    def __init__(
        self,
        client: anthropic.Anthropic | None = None,
        model: str | None = None,
        max_tokens: int = 16000,
    ) -> None:
        self._client = client if client is not None else anthropic.Anthropic()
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
        )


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
