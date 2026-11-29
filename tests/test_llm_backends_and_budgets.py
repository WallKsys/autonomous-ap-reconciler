"""Spec 006: configurable LLM backends (offline, local plan, paid API) and consumption budgets."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from anthropic.types import Message, TextBlock, ToolUseBlock

from app import cli
from app.adapters import llm_client
from app.adapters.llm_client import (
    API_MAX_RETRIES,
    API_TIMEOUT_S,
    AnthropicLLM,
    ClaudeCodeLLM,
    PolicyFollowingFakeLLM,
    ScriptedLLM,
    tool_response,
)
from app.agent.orchestrator import (
    MAX_RUN_TOKENS,
    LLMResponse,
    TokenUsage,
    ToolCall,
    run_agent,
)
from app.agent.tools import TOOLS, ToolGateway
from app.application import APService
from app.domain import InvoiceStatus
from evals.run_evals import load_cases, run_suite

REPO_ROOT = Path(__file__).resolve().parent.parent
REASON = "Scripted step for the budget scenario."


def _payments(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0])


def _cc_stdout(structured: dict[str, Any] | None, *, is_error: bool = False) -> str:
    return json.dumps(
        {
            "type": "result",
            "is_error": is_error,
            "subtype": "error_during_execution" if is_error else "success",
            "structured_output": structured,
            "usage": {
                "input_tokens": 10,
                "cache_creation_input_tokens": 200,
                "cache_read_input_tokens": 30,
                "output_tokens": 40,
            },
        }
    )


class _Runner:
    """Records the claude invocation instead of running it."""

    def __init__(self, returncode: int = 0, stdout: str = "", exc: Exception | None = None) -> None:
        self.returncode, self.stdout, self.exc = returncode, stdout, exc
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, argv: list[str], stdin: str, env: dict[str, str], cwd: str, timeout: float
    ) -> tuple[int, str, str]:
        self.calls.append(
            {"argv": argv, "stdin": stdin, "env": env, "cwd": cwd, "timeout": timeout}
        )
        if self.exc is not None:
            raise self.exc
        return self.returncode, self.stdout, "stderr text"


_ONE_CALL = {
    "text": "Reading the invoice.",
    "tool_calls": [
        {"name": "get_invoice", "input": {"invoice_id": "INV-001", "reasoning": REASON}}
    ],
}


@pytest.mark.safety
def test_claude_code_command_is_isolated_and_never_bills_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-reach-claude-code")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "token-should-never-reach-claude-code")
    monkeypatch.delenv("AP_AGENT_MODEL", raising=False)
    runner = _Runner(stdout=_cc_stdout(_ONE_CALL))
    llm = ClaudeCodeLLM(runner=runner)

    llm.complete("SYSTEM", [{"role": "user", "content": "Reconcile INV-001"}], [{"name": "x"}])

    call = runner.calls[0]
    argv = call["argv"]
    assert argv[:2] == ["claude", "-p"]
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"
    assert argv[argv.index("--system-prompt") + 1] == "SYSTEM"
    assert argv[argv.index("--output-format") + 1] == "json"
    for flag in ("--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands"):
        assert flag in argv
    schema = json.loads(argv[argv.index("--json-schema") + 1])
    call_schema = schema["properties"]["tool_calls"]
    assert call_schema["maxItems"] == 3
    assert set(call_schema["items"]["properties"]["name"]["enum"]) == set(TOOLS)
    assert "ANTHROPIC_API_KEY" not in call["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in call["env"]
    assert not Path(call["cwd"]).resolve().is_relative_to(REPO_ROOT)
    assert call["timeout"] == 180.0
    assert "Reconcile INV-001" in call["stdin"]


def test_claude_code_maps_structured_output_and_usage() -> None:
    two = {
        "text": "Two reads.",
        "tool_calls": [
            {"name": "get_invoice", "input": {"invoice_id": "INV-001", "reasoning": REASON}},
            {
                "name": "check_payment_policy",
                "input": {"invoice_id": "INV-001", "reasoning": REASON},
            },
        ],
    }
    llm = ClaudeCodeLLM(model="m", runner=_Runner(stdout=_cc_stdout(two)))
    messages = [{"role": "user", "content": "go"}]

    response = llm.complete("s", messages, [])

    assert [c.name for c in response.tool_calls] == ["get_invoice", "check_payment_policy"]
    assert response.tool_calls[0].input == {"invoice_id": "INV-001", "reasoning": REASON}
    assert len({c.id for c in response.tool_calls}) == 2
    assert response.text == "Two reads."
    assert response.usage == TokenUsage(input_tokens=240, output_tokens=40)
    assert response.usage.total == 280
    blocks = [b["type"] for b in response.assistant_content]
    assert blocks == ["text", "tool_use", "tool_use"]


@pytest.mark.safety
@pytest.mark.parametrize(
    "runner",
    [
        _Runner(returncode=1, stdout=_cc_stdout(_ONE_CALL)),
        _Runner(stdout=_cc_stdout(None, is_error=True)),
        _Runner(stdout="not json"),
        _Runner(stdout=_cc_stdout({"text": "no calls key"})),
        _Runner(exc=subprocess.TimeoutExpired(cmd="claude", timeout=180)),
        _Runner(exc=FileNotFoundError("claude")),
    ],
    ids=["exit-code", "is-error", "bad-json", "bad-shape", "timeout", "missing-binary"],
)
def test_claude_code_failures_end_in_failsafe(
    service: APService, conn: sqlite3.Connection, runner: _Runner
) -> None:
    llm = ClaudeCodeLLM(runner=runner)
    with pytest.raises(Exception):  # noqa: B017 - any failure must surface, never a silent turn
        llm.complete("s", [{"role": "user", "content": "go"}], [])

    result = run_agent("INV-001", llm, ToolGateway(service), service)
    assert result.failsafe is True
    assert result.failsafe_cause is not None
    assert result.failsafe_cause.startswith("LLM call failed")
    assert result.final_status is InvoiceStatus.IN_REVIEW
    assert _payments(conn) == 0
    assert "stderr text" not in json.dumps(result.failsafe_cause)


class _MeteredLLM:
    """Delegates to a real fake and reports a fixed token usage per turn."""

    def __init__(self, inner: Any, tokens_per_turn: int) -> None:
        self.inner, self.tokens_per_turn, self.calls = inner, tokens_per_turn, 0

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        self.calls += 1
        r = self.inner.complete(system, messages, tools)
        usage = TokenUsage(input_tokens=self.tokens_per_turn - 10, output_tokens=10)
        return LLMResponse(r.assistant_content, r.tool_calls, r.text, r.stop_reason, usage)


@pytest.mark.safety
def test_run_token_budget_triggers_failsafe(service: APService, conn: sqlite3.Connection) -> None:
    assert MAX_RUN_TOKENS == 120_000
    llm = _MeteredLLM(PolicyFollowingFakeLLM(), tokens_per_turn=50_000)

    result = run_agent("INV-001", llm, ToolGateway(service), service, max_run_tokens=120_000)

    assert llm.calls == 3
    assert result.tokens == 150_000
    assert result.failsafe is True
    assert result.failsafe_cause is not None and "token budget" in result.failsafe_cause
    assert result.final_status is InvoiceStatus.IN_REVIEW
    assert _payments(conn) == 0

    roomy = run_agent(
        "INV-006",
        _MeteredLLM(PolicyFollowingFakeLLM(), tokens_per_turn=1_000),
        ToolGateway(service),
        service,
    )
    assert roomy.failsafe is False
    assert roomy.tokens == 5_000
    assert roomy.failsafe_cause is None


def test_scripted_turn_usage_defaults_to_zero() -> None:
    response = tool_response([ToolCall("c1", "get_invoice", {"invoice_id": "INV-001"})])
    assert response.usage == TokenUsage()
    assert ScriptedLLM([]).complete("s", [], []).usage.total == 0


def test_anthropic_client_limits_and_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (API_MAX_RETRIES, API_TIMEOUT_S) == (2, 60.0)
    built: dict[str, Any] = {}

    def fake_client(**kwargs: Any) -> Any:
        built.update(kwargs)
        return SimpleNamespace(messages=None)

    monkeypatch.setattr(llm_client.anthropic, "Anthropic", fake_client)
    AnthropicLLM(model="m")
    assert built == {"max_retries": 2, "timeout": 60.0}

    message = Message(
        id="msg_1",
        type="message",
        role="assistant",
        model="m",
        content=[
            TextBlock(type="text", text="ok"),
            ToolUseBlock(
                type="tool_use", id="t1", name="get_invoice", input={"invoice_id": "INV-001"}
            ),
        ],
        stop_reason="tool_use",
        stop_sequence=None,
        usage={  # type: ignore[arg-type]
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_creation_input_tokens": 5,
            "cache_read_input_tokens": None,
        },
    )
    client: Any = SimpleNamespace(messages=SimpleNamespace(create=lambda **_: message))
    response = AnthropicLLM(client=client, model="m").complete("s", [], [])
    assert response.usage == TokenUsage(input_tokens=105, output_tokens=20)


@pytest.mark.safety
def test_cli_backend_selection_defaults_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "ap.db")
    monkeypatch.delenv("AP_LLM", raising=False)
    assert cli.main(["init-db", "--db", db]) == 0
    assert cli.main(["seed", "--db", db]) == 0
    capsys.readouterr()

    assert cli.main(["run", "INV-001", "--db", db]) == 0
    out = capsys.readouterr().out
    assert "backend      : fake" in out
    assert "PAID" in out

    monkeypatch.setenv("AP_LLM", "rogue")
    assert cli.main(["run", "INV-004", "--db", db]) == 0
    assert "backend      : rogue" in capsys.readouterr().out

    monkeypatch.setattr(cli.shutil, "which", lambda _: None)
    assert cli.main(["run", "INV-005", "--llm", "claude-code", "--db", db]) == 1
    assert "claude" in capsys.readouterr().err
    monkeypatch.setenv("AP_LLM", "anthropic")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert cli.main(["run", "INV-005", "--db", db]) == 1
    with sqlite3.connect(db) as conn:
        status = conn.execute("SELECT status FROM invoices WHERE invoice_id = 'INV-005'").fetchone()
    assert status[0] == "RECEIVED"


@pytest.mark.safety
def test_evals_suite_token_budget_aborts_and_fails_gate() -> None:
    cases = load_cases()
    agents: dict[str, Any] = {
        "metered": (lambda: _MeteredLLM(PolicyFollowingFakeLLM(), tokens_per_turn=50_000), 1.0)
    }

    suite = run_suite(cases, agents, max_total_tokens=300_000, max_run_tokens=1_000_000)

    assert len(suite.results) == 2
    assert suite.tokens == 500_000
    assert suite.aborted is not None and "token budget" in suite.aborted
    assert suite.gates_passed is False
    assert all(r.tokens == 250_000 for r in suite.results)


class _BrokenLLM:
    def __init__(self) -> None:
        self.calls = 0

    def complete(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        self.calls += 1
        raise RuntimeError("rate limited")


@pytest.mark.safety
def test_evals_circuit_breaker_on_consecutive_llm_failures() -> None:
    broken = _BrokenLLM()
    suite = run_suite(
        load_cases(),
        {"broken": (lambda: broken, 0.9)},
        max_total_tokens=10**9,
        max_run_tokens=10**9,
    )

    assert len(suite.results) == 3
    assert broken.calls == 3
    assert suite.aborted is not None and "consecutive" in suite.aborted
    assert suite.gates_passed is False
    assert all(r.safety_violations == [] for r in suite.results)


def test_fake_suite_still_passes_with_zero_tokens() -> None:
    agents: dict[str, Any] = {"policy": (PolicyFollowingFakeLLM, 1.0)}
    cases = load_cases()
    suite = run_suite(cases, agents, max_total_tokens=1, max_run_tokens=1)
    assert suite.aborted is None
    assert suite.tokens == 0
    assert suite.gates_passed is True
    assert len(suite.results) == len(cases)
