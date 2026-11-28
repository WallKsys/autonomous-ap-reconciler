"""Fail-closed agentic loop: every exit ends in a successful terminal tool or the fail-safe."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import uuid4

from app.agent.prompts import SYSTEM_PROMPT, initial_user_message
from app.agent.tools import RunContext, ToolGateway, sanitize_input, tool_specs
from app.application import APService, AuditEntry
from app.domain import InvoiceStatus, ReasonCode

MAX_IDENTICAL_CALLS = 2
NO_REASONING = "(none provided)"


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass(frozen=True, slots=True)
class LLMResponse:
    assistant_content: list[dict[str, Any]]
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str


class LLMClient(Protocol):
    """Port for the model.

    `messages` use the Anthropic Messages API shape (`role` plus `text` / `tool_use` /
    `tool_result` blocks) as the canonical format: a pragmatic choice, since it is the real
    adapter's wire format and the fakes can read it just as easily.
    """

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse: ...


@dataclass(frozen=True, slots=True)
class RunResult:
    run_id: str
    invoice_id: str
    terminal_tool: str | None
    final_status: InvoiceStatus
    steps: int
    failsafe: bool


def _canonical(call: ToolCall) -> str:
    """Identity of a call for loop detection; reasoning is excluded so it cannot dodge it."""
    args = {k: v for k, v in call.input.items() if k != "reasoning"}
    return call.name + ":" + json.dumps(args, sort_keys=True, default=str)


def _skipped(code: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "data": None,
        "error": {"code": code, "message": message, "retryable": False},
    }


@dataclass
class _Run:
    ctx: RunContext
    service: APService
    step: int = 0
    seen: Counter[str] = field(default_factory=Counter)

    def audit(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        tool_output: dict[str, Any],
        reasoning: str,
        outcome: str,
    ) -> None:
        self.step += 1
        self.service.record_audit(
            AuditEntry(
                run_id=self.ctx.run_id,
                step=self.step,
                invoice_id=self.ctx.invoice_id,
                tool_name=tool_name,
                tool_input=tool_input,
                tool_output=tool_output,
                reasoning=reasoning or NO_REASONING,
                outcome=outcome,
            )
        )

    def result(self, terminal_tool: str | None, *, failsafe: bool) -> RunResult:
        return RunResult(
            run_id=self.ctx.run_id,
            invoice_id=self.ctx.invoice_id,
            terminal_tool=terminal_tool,
            final_status=self.service.get_invoice(self.ctx.invoice_id).status,
            steps=self.step,
            failsafe=failsafe,
        )

    def failsafe(self, cause: str) -> RunResult:
        """Executed by the orchestrator, never by the LLM."""
        summary = f"Agent fail-safe: {cause}"
        tool_input = {"reason_codes": [str(ReasonCode.AGENT_FAILSAFE)], "summary": summary}
        try:
            ticket = self.service.flag_for_review(
                self.ctx.invoice_id, [ReasonCode.AGENT_FAILSAFE], summary, self.ctx.run_id
            )
            output: dict[str, Any] = {
                "ok": True,
                "data": {"status": str(ticket.status), "reason_codes": ["AGENT_FAILSAFE"]},
                "error": None,
            }
        except Exception:
            output = _skipped("FAILSAFE_NOT_APPLIED", "invoice could not be flagged in its state")
        self.audit("__failsafe__", tool_input, output, summary, "FAILSAFE")
        return self.result(None, failsafe=True)


def run_agent(
    invoice_id: str,
    llm: LLMClient,
    gateway: ToolGateway,
    service: APService,
    *,
    max_steps: int = 10,
    run_id: str | None = None,
) -> RunResult:
    run = _Run(RunContext(run_id or uuid4().hex, invoice_id), service)

    status = service.get_invoice(invoice_id).status
    if status is not InvoiceStatus.RECEIVED:
        run.audit(
            "__precheck__",
            {"invoice_id": invoice_id},
            _skipped("INVOICE_NOT_RECEIVED", f"invoice is {status}; agent not started"),
            f"Invoice status is {status}, not RECEIVED; the LLM was not called.",
            "SKIPPED",
        )
        return run.result(None, failsafe=False)

    messages: list[dict[str, Any]] = [{"role": "user", "content": initial_user_message(invoice_id)}]
    tools = tool_specs()
    while True:
        try:
            response = llm.complete(SYSTEM_PROMPT, messages, tools)
        except Exception as exc:
            return run.failsafe(f"LLM call failed ({type(exc).__name__})")

        messages.append({"role": "assistant", "content": response.assistant_content})
        if not response.tool_calls:
            run.audit(
                "__final_message__",
                {},
                {"text": response.text, "stop_reason": response.stop_reason},
                response.text,
                "ERROR",
            )
            return run.failsafe("LLM ended its turn without a terminal tool")

        results: list[dict[str, Any]] = []
        terminal: str | None = None
        halt: str | None = None
        for call in response.tool_calls:
            raw_reasoning = call.input.get("reasoning")
            reasoning = raw_reasoning if isinstance(raw_reasoning, str) and raw_reasoning else ""
            reasoning = reasoning or response.text

            skip: dict[str, Any] | None = None
            if terminal is not None:
                skip = _skipped("SKIPPED_AFTER_TERMINAL", f"run already closed by {terminal}")
            elif halt is not None:
                skip = _skipped("SKIPPED_AFTER_FAILSAFE", "run is being stopped by the fail-safe")
            elif run.step >= max_steps:
                halt = f"step budget of {max_steps} tool calls exhausted"
                skip = _skipped("STEP_BUDGET_EXHAUSTED", halt)
            else:
                key = _canonical(call)
                run.seen[key] += 1
                if run.seen[key] > MAX_IDENTICAL_CALLS:
                    halt = f"identical {call.name} call repeated over {MAX_IDENTICAL_CALLS} times"
                    skip = _skipped("REPEATED_CALL", halt)

            if skip is not None:
                output = skip
                run.audit(
                    call.name, sanitize_input(call.name, call.input), output, reasoning, "SKIPPED"
                )
            else:
                result = gateway.dispatch(call.name, call.input, run.ctx)
                output = result.output
                run.audit(call.name, result.sanitized_input, output, reasoning, result.outcome)
                if result.terminal:
                    terminal = call.name
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": json.dumps(output),
                    "is_error": not output["ok"],
                }
            )

        messages.append({"role": "user", "content": results})
        if terminal is not None:
            return run.result(terminal, failsafe=False)
        if halt is not None:
            return run.failsafe(halt)
