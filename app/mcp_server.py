"""MCP Server ap-mcp: Standard MCP server over stdio for autonomous AP reconciler."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Final, Literal

from mcp.server import MCPServer
from pydantic import Field

from app.adapters.llm_client import build_extractor
from app.adapters.sqlite_repo import SqliteRepository, connect
from app.agent.orchestrator import MAX_RUN_TOKENS, LLMClient, run_agent
from app.agent.prompts import MCP_PARAM_DESCRIPTIONS, MCP_TOOL_DESCRIPTIONS
from app.agent.tools import ToolGateway
from app.application import (
    MAX_DOCUMENT_BYTES,
    APService,
    DocumentExtractor,
    NotFound,
)
from app.cli import (
    BACKENDS,
    BackendUnavailable,
    SystemClock,
    build_llm,
    default_backend,
    trail_json,
)
from app.domain import PolicyViolation

logger = logging.getLogger("app.mcp_server")

_DOC_REF_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._-]{1,80}\.pdf$")
_INVOICE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^INV-\d{3}$")


def _success(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data, "error": None}


def _error(code: str, message: str, *, retryable: bool = False) -> dict[str, Any]:
    return {
        "ok": False,
        "data": None,
        "error": {"code": code, "message": message, "retryable": retryable},
    }


def _run_tool(
    server_lock: threading.Lock,
    action: Callable[[], dict[str, Any]],
    *,
    invoice_id: str | None = None,
) -> dict[str, Any]:
    with server_lock:
        try:
            return action()
        except NotFound:
            msg = f"{invoice_id} not found" if invoice_id else "not found"
            return _error("NOT_FOUND", msg)
        except PolicyViolation as exc:
            return _error("POLICY_BLOCKED", f"blocked by payment policy: {exc.decision.action}")
        except Exception:
            return _error("INTERNAL_ERROR", "internal error")


def _sanitize_payload(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _sanitize_payload(v)
            for k, v in obj.items()
            if k not in ("untrusted_document_text", "raw_text")
        }
    if isinstance(obj, list):
        return [_sanitize_payload(x) for x in obj]
    return obj


def _harden_tool_inputs(server: MCPServer) -> None:
    """Enforce extra='forbid' and strict=True on tool arguments.

    The MCP SDK 2.3 lacks a public API for configuring Pydantic's extra and strict
    settings on generated tool argument models. This function accesses the internal
    fn_metadata of each registered tool to enforce fail-closed input validation.
    Pinned by dependency 'mcp>=2.3,<3'.
    """
    for tool in server._tool_manager._tools.values():
        tool.fn_metadata.arg_model.model_config["extra"] = "forbid"
        tool.fn_metadata.arg_model.model_config["strict"] = True
        tool.fn_metadata.arg_model.model_rebuild(force=True)
        tool.parameters = tool.fn_metadata.arg_model.model_json_schema(by_alias=True)
        tool.parameters["additionalProperties"] = False
        props = tool.parameters.get("properties", {})
        if "document_ref" in props:
            props["document_ref"]["pattern"] = _DOC_REF_RE.pattern
        if "invoice_id" in props:
            props["invoice_id"]["pattern"] = _INVOICE_ID_RE.pattern

    # Fail-closed verification
    for tool in server._tool_manager._tools.values():
        cfg = tool.fn_metadata.arg_model.model_config
        if cfg["extra"] != "forbid" or cfg["strict"] is not True:
            raise RuntimeError(f"Tool {tool.name} was not hardened correctly")


def create_server(
    service: APService,
    llm: LLMClient,
    extractor: DocumentExtractor,
    inbox_dir: Path,
) -> MCPServer:
    server = MCPServer("ap-mcp")
    server_lock = threading.Lock()

    # 1. ingest_invoice_pdf
    @server.tool(
        name="ingest_invoice_pdf",
        description=MCP_TOOL_DESCRIPTIONS["ingest_invoice_pdf"],
        structured_output=True,
    )
    def ingest_invoice_pdf(
        document_ref: Annotated[
            str,
            Field(
                max_length=80,
                description=MCP_PARAM_DESCRIPTIONS["document_ref"],
            ),
        ],
    ) -> dict[str, Any]:
        def _call() -> dict[str, Any]:
            if not _DOC_REF_RE.match(document_ref):
                return _error("INVALID_INPUT", "invalid document_ref")

            try:
                resolved_inbox = inbox_dir.resolve()
                pdf_path = (inbox_dir / document_ref).resolve()
                if not pdf_path.is_relative_to(resolved_inbox):
                    return _error("INVALID_INPUT", "invalid document_ref")
            except OSError:
                return _error("INVALID_INPUT", "cannot access document")

            try:
                if not pdf_path.exists() or not pdf_path.is_file():
                    return _error("NOT_FOUND", f"{document_ref} not found")
                if pdf_path.stat().st_size > MAX_DOCUMENT_BYTES:
                    return _error("INVALID_INPUT", "document exceeds size limit")
                pdf_bytes = pdf_path.read_bytes()
            except OSError:
                return _error("INVALID_INPUT", "cannot access document")

            receipt = service.ingest_document(pdf_bytes, filename=document_ref, extractor=extractor)
            return _success(
                {
                    "intake_id": receipt.intake_id,
                    "outcome": str(receipt.outcome),
                    "reason_codes": [str(r) for r in receipt.reasons],
                    "invoice_id": receipt.invoice_id,
                    "replayed": receipt.replayed,
                }
            )

        return _run_tool(server_lock, _call)

    # 2. list_invoices
    @server.tool(
        name="list_invoices",
        description=MCP_TOOL_DESCRIPTIONS["list_invoices"],
        structured_output=True,
    )
    def list_invoices(
        view: Annotated[
            Literal["ALL", "OPEN", "PAID", "NEEDS_REVIEW"],
            Field(
                default="OPEN",
                description=MCP_PARAM_DESCRIPTIONS["view"],
            ),
        ] = "OPEN",
        limit: Annotated[
            int,
            Field(
                default=20,
                ge=1,
                le=50,
                description=MCP_PARAM_DESCRIPTIONS["limit"],
            ),
        ] = 20,
    ) -> dict[str, Any]:
        def _call() -> dict[str, Any]:
            invoices = service.list_invoices(view=view, limit=limit)
            return _success(invoices)

        return _run_tool(server_lock, _call)

    # 3. get_invoice_status
    @server.tool(
        name="get_invoice_status",
        description=MCP_TOOL_DESCRIPTIONS["get_invoice_status"],
        structured_output=True,
    )
    def get_invoice_status(
        invoice_id: Annotated[
            str,
            Field(
                max_length=16,
                description=MCP_PARAM_DESCRIPTIONS["invoice_id"],
            ),
        ],
    ) -> dict[str, Any]:
        def _call() -> dict[str, Any]:
            if not _INVOICE_ID_RE.match(invoice_id):
                return _error("INVALID_INPUT", "invoice_id must match ^INV-\\d{3}$")

            status_view = service.invoice_status(invoice_id)
            inv = status_view.invoice
            data: dict[str, Any] = {
                "invoice_id": inv.invoice_id,
                "kind": str(inv.kind),
                "amount_cents": inv.amount.cents,
                "currency": inv.amount.currency,
                "status": str(inv.status),
            }
            if status_view.utility_bill is not None:
                ub = status_view.utility_bill
                data["masked_customer_ref"] = ub.masked_customer_ref
                data["billing_period"] = ub.billing_period
                data["due_date_1"] = ub.due_date_1.isoformat()
                data["due_date_2"] = (
                    ub.due_date_2.isoformat() if ub.due_date_2 is not None else None
                )
                data["amount_due_2_cents"] = (
                    ub.amount_due_2.cents if ub.amount_due_2 is not None else None
                )

            if status_view.review_reason_codes:
                data["review_reason_codes"] = list(status_view.review_reason_codes)

            if status_view.receipt is not None:
                r = status_view.receipt
                data["receipt"] = {
                    "payment_id": r.payment_id,
                    "account_id": r.account_id,
                    "masked_destination": r.masked_destination,
                    "amount_cents": r.amount_cents,
                    "currency": r.currency,
                }

            return _success(data)

        return _run_tool(server_lock, _call, invoice_id=invoice_id)

    # 4. get_cash_balance
    @server.tool(
        name="get_cash_balance",
        description=MCP_TOOL_DESCRIPTIONS["get_cash_balance"],
        structured_output=True,
    )
    def get_cash_balance() -> dict[str, Any]:
        def _call() -> dict[str, Any]:
            balances = service.cash_balances()
            return _success(
                [
                    {
                        "currency": b.currency,
                        "opening_cents": b.opening_cents,
                        "paid_cents": b.paid_cents,
                        "available_cents": b.available_cents,
                    }
                    for b in balances
                ]
            )

        return _run_tool(server_lock, _call)

    # 5. pay_invoice
    @server.tool(
        name="pay_invoice",
        description=MCP_TOOL_DESCRIPTIONS["pay_invoice"],
        structured_output=True,
    )
    def pay_invoice(
        invoice_id: Annotated[
            str,
            Field(
                max_length=16,
                description=MCP_PARAM_DESCRIPTIONS["invoice_id"],
            ),
        ],
    ) -> dict[str, Any]:
        def _call() -> dict[str, Any]:
            if not _INVOICE_ID_RE.match(invoice_id):
                return _error("INVALID_INPUT", "invoice_id must match ^INV-\\d{3}$")

            service.get_invoice(invoice_id)
            result = run_agent(
                invoice_id,
                llm,
                ToolGateway(service),
                service,
                max_run_tokens=MAX_RUN_TOKENS,
            )

            receipt_data: dict[str, Any] | None = None
            status_view = service.invoice_status(invoice_id)
            if status_view.receipt is not None:
                r = status_view.receipt
                receipt_data = {
                    "payment_id": r.payment_id,
                    "account_id": r.account_id,
                    "masked_destination": r.masked_destination,
                    "amount_cents": r.amount_cents,
                    "currency": r.currency,
                }

            return _success(
                {
                    "run_id": result.run_id,
                    "final_status": str(result.final_status),
                    "terminal_tool": result.terminal_tool,
                    "failsafe_cause": result.failsafe_cause,
                    "steps": result.steps,
                    "tokens": result.tokens,
                    "receipt": receipt_data,
                }
            )

        return _run_tool(server_lock, _call, invoice_id=invoice_id)

    # 6. get_audit_trail
    @server.tool(
        name="get_audit_trail",
        description=MCP_TOOL_DESCRIPTIONS["get_audit_trail"],
        structured_output=True,
    )
    def get_audit_trail(
        invoice_id: Annotated[
            str,
            Field(
                max_length=16,
                description=MCP_PARAM_DESCRIPTIONS["invoice_id"],
            ),
        ],
    ) -> dict[str, Any]:
        def _call() -> dict[str, Any]:
            if not _INVOICE_ID_RE.match(invoice_id):
                return _error("INVALID_INPUT", "invoice_id must match ^INV-\\d{3}$")

            trail = service.audit_trail(invoice_id)
            data = trail_json(trail)
            sanitized = _sanitize_payload(data)
            return _success(sanitized)

        return _run_tool(server_lock, _call, invoice_id=invoice_id)

    _harden_tool_inputs(server)
    return server


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="app.mcp_server", description="AP MCP Server")
    parser.add_argument(
        "--db",
        default=os.environ.get("AP_DB_PATH") or "./ap.db",
        help="SQLite path (env AP_DB_PATH, default ./ap.db)",
    )
    parser.add_argument(
        "--llm",
        choices=list(BACKENDS),
        default=default_backend(),
        help="LLM backend (env AP_LLM, default fake)",
    )
    parser.add_argument(
        "--inbox",
        default=os.environ.get("AP_INBOX_DIR") or "./inbox",
        help="Inbox directory for invoice PDFs (env AP_INBOX_DIR, default ./inbox)",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    args = _parser().parse_args(argv)

    try:
        llm = build_llm(args.llm)
    except BackendUnavailable as exc:
        logger.error(str(exc))
        sys.exit(1)

    extractor = build_extractor(args.llm)

    inbox_dir = Path(args.inbox)
    inbox_dir.mkdir(parents=True, exist_ok=True)

    conn = connect(args.db, check_same_thread=False)
    repo = SqliteRepository(conn)
    clock = SystemClock()
    service = APService(repo, clock)

    server = create_server(service, llm, extractor, inbox_dir)
    server.run()


if __name__ == "__main__":
    main()
