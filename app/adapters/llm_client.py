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
from app.agent.prompts import EXTRACTION_SYSTEM_PROMPT, claude_code_turn_prompt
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
