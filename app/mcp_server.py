"""MCP Server ap-mcp: Standard MCP server over stdio for autonomous AP reconciler."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import threading
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from pydantic import Field

from app.adapters.llm_client import build_extractor
from app.adapters.sqlite_repo import connect
from app.agent.orchestrator import MAX_RUN_TOKENS, LLMClient, run_agent
from app.agent.tools import ToolGateway
from app.application import APService, NotFound
from app.cli import BACKENDS, SystemClock, build_llm, default_backend, trail_json
from app.domain import Enrollment, InvoiceKind, InvoiceStatus, PolicyViolation, VendorAccount

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
logger = logging.getLogger("app.mcp_server")

_DOC_REF_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}\.pdf$")
_INVOICE_ID_RE = re.compile(r"^INV-\d{3}$")
_VIEW_OPTIONS = frozenset({"ALL", "OPEN", "PAID", "NEEDS_REVIEW"})

_server_lock = threading.Lock()


def _success(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data, "error": None}


def _error(code: str, message: str, *, retryable: bool = False) -> dict[str, Any]:
    return {
        "ok": False,
        "data": None,
        "error": {"code": code, "message": message, "retryable": retryable},
    }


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


def create_server(
    service: APService,
    llm: LLMClient,
    llm_kind: str,
    inbox_dir: Path,
) -> MCPServer:
    server = MCPServer("ap-mcp")

    # 1. ingest_invoice_pdf
    @server.tool(
        name="ingest_invoice_pdf",
        description=(
            "Ingest an invoice PDF located in the inbox folder. Extracts fields, validates "
            "against the vendor registry, and registers the invoice in RECEIVED status if valid. "
            "Decision on payment is not made here."
        ),
        structured_output=True,
    )
    def ingest_invoice_pdf(
        document_ref: Annotated[
            str,
            Field(
                max_length=80,
                description=(
                    "Filename of the invoice PDF inside the inbox folder (e.g. invoice.pdf)"
                ),
            ),
        ],
    ) -> dict[str, Any]:
        with _server_lock:
            if os.environ.get("AP_TEST_SIMULATE_INTERNAL_ERROR"):
                return _error("INTERNAL_ERROR", "internal error")
            if not _DOC_REF_RE.match(document_ref):
                return _error(
                    "INVALID_INPUT", "document_ref must match ^[A-Za-z0-9._-]{1,80}\\.pdf$"
                )

            try:
                resolved_inbox = inbox_dir.resolve()
                pdf_path = (inbox_dir / document_ref).resolve()
                if not pdf_path.is_relative_to(resolved_inbox):
                    return _error("INVALID_INPUT", "document_ref leaves the inbox folder")
                if not pdf_path.is_file():
                    return _error("NOT_FOUND", f"file not found: {document_ref}")
                if pdf_path.stat().st_size > 5 * 1024 * 1024:
                    return _error("INVALID_INPUT", "file size exceeds 5 MB")
                pdf_bytes = pdf_path.read_bytes()
            except Exception as exc:
                return _error("INVALID_INPUT", f"cannot access document: {exc}")

            try:
                extractor = build_extractor(llm_kind)
                receipt = service.ingest_document(
                    pdf_bytes, filename=document_ref, extractor=extractor
                )
                return _success(
                    {
                        "intake_id": receipt.intake_id,
                        "outcome": str(receipt.outcome),
                        "reason_codes": [str(r) for r in receipt.reasons],
                        "invoice_id": receipt.invoice_id,
                        "replayed": receipt.replayed,
                    }
                )
            except NotFound as exc:
                return _error("NOT_FOUND", str(exc))
            except PolicyViolation as exc:
                return _error("POLICY_BLOCKED", str(exc))
            except Exception:
                return _error("INTERNAL_ERROR", "internal error")

    # 2. list_invoices
    @server.tool(
        name="list_invoices",
        description="List invoices filtered by status view (ALL, OPEN, PAID, NEEDS_REVIEW).",
        structured_output=True,
    )
    def list_invoices(
        view: Annotated[
            Literal["ALL", "OPEN", "PAID", "NEEDS_REVIEW"],
            Field(
                default="OPEN",
                description="Status view filter: ALL, OPEN, PAID, or NEEDS_REVIEW",
            ),
        ] = "OPEN",
        limit: Annotated[
            int,
            Field(
                default=20,
                ge=1,
                le=50,
                description="Maximum number of invoices to return (1-50)",
            ),
        ] = 20,
    ) -> dict[str, Any]:
        with _server_lock:
            if os.environ.get("AP_TEST_SIMULATE_INTERNAL_ERROR"):
                return _error("INTERNAL_ERROR", "internal error")
            if view not in _VIEW_OPTIONS:
                return _error("INVALID_INPUT", f"invalid view: {view}")
            if not (1 <= limit <= 50):
                return _error("INVALID_INPUT", f"limit must be between 1 and 50, got {limit}")

            try:
                invoices = service.list_invoices(view=view, limit=limit)
                return _success(invoices)
            except Exception:
                return _error("INTERNAL_ERROR", "internal error")

    # 3. get_invoice_status
    @server.tool(
        name="get_invoice_status",
        description=(
            "Get the current status, amount, and details of an invoice by ID. "
            "Returns ticket details if in review, or masked receipt if paid."
        ),
        structured_output=True,
    )
    def get_invoice_status(
        invoice_id: Annotated[
            str,
            Field(
                max_length=16,
                description="Invoice identifier (e.g. INV-001)",
            ),
        ],
    ) -> dict[str, Any]:
        with _server_lock:
            if os.environ.get("AP_TEST_SIMULATE_INTERNAL_ERROR"):
                return _error("INTERNAL_ERROR", "internal error")
            if not _INVOICE_ID_RE.match(invoice_id):
                return _error("INVALID_INPUT", "invoice_id must match ^INV-\\d{3}$")

            try:
                inv = service.get_invoice(invoice_id)
                data: dict[str, Any] = {
                    "invoice_id": inv.invoice_id,
                    "kind": str(inv.kind),
                    "amount_cents": inv.amount.cents,
                    "currency": inv.amount.currency,
                    "status": str(inv.status),
                }
                if inv.kind == InvoiceKind.UTILITY:
                    bill = service._repo.get_utility_bill(invoice_id)
                    if bill is not None:
                        data["masked_customer_ref"] = bill.masked_customer_ref
                        data["billing_period"] = bill.billing_period
                        data["due_date_1"] = bill.due_date_1.isoformat()
                        data["due_date_2"] = (
                            bill.due_date_2.isoformat() if bill.due_date_2 is not None else None
                        )
                        data["amount_due_2_cents"] = (
                            bill.amount_due_2.cents if bill.amount_due_2 is not None else None
                        )

                if inv.status in (InvoiceStatus.PENDING_HUMAN_INPUT, InvoiceStatus.IN_REVIEW):
                    review_reason, _ = service._repo.get_review(invoice_id)
                    data["review_reason_codes"] = (
                        [c for c in review_reason.split(",") if c] if review_reason else []
                    )

                if inv.status == InvoiceStatus.PAID:
                    payments = service._repo.list_payments(invoice_id)
                    if payments:
                        p = payments[-1]
                        acc: VendorAccount | Enrollment | None = service._repo.get_account(
                            p.account_id
                        ) or service._repo.get_enrollment(p.account_id)
                        masked = (
                            acc.masked_cbu
                            if isinstance(acc, VendorAccount)
                            else (
                                acc.masked_reference if isinstance(acc, Enrollment) else "UNKNOWN"
                            )
                        )
                        data["receipt"] = {
                            "payment_id": p.payment_id,
                            "amount_cents": p.amount_cents,
                            "currency": p.currency,
                            "account_id": p.account_id,
                            "masked_destination": masked,
                            "idempotency_key": p.idempotency_key,
                        }

                return _success(data)
            except NotFound as exc:
                return _error("NOT_FOUND", str(exc))
            except Exception:
                return _error("INTERNAL_ERROR", "internal error")

    # 4. get_cash_balance
    @server.tool(
        name="get_cash_balance",
        description="Get operating account cash balances across currencies.",
        structured_output=True,
    )
    def get_cash_balance() -> dict[str, Any]:
        with _server_lock:
            if os.environ.get("AP_TEST_SIMULATE_INTERNAL_ERROR"):
                return _error("INTERNAL_ERROR", "internal error")
            try:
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
            except Exception:
                return _error("INTERNAL_ERROR", "internal error")

    # 5. pay_invoice
    @server.tool(
        name="pay_invoice",
        description=(
            "Request reconciliation and payment for an invoice. The core transactional rules "
            "determine whether payment is executed or escalated. Amounts and destinations are "
            "strictly decided by the core. Repeated calls on processed invoices do not double-pay."
        ),
        structured_output=True,
    )
    def pay_invoice(
        invoice_id: Annotated[
            str,
            Field(
                max_length=16,
                description=(
                    "Invoice identifier to reconcile and attempt payment for (e.g. INV-001)"
                ),
            ),
        ],
    ) -> dict[str, Any]:
        with _server_lock:
            if os.environ.get("AP_TEST_SIMULATE_INTERNAL_ERROR"):
                return _error("INTERNAL_ERROR", "internal error")
            if not _INVOICE_ID_RE.match(invoice_id):
                return _error("INVALID_INPUT", "invoice_id must match ^INV-\\d{3}$")

            try:
                service.get_invoice(invoice_id)
                result = run_agent(
                    invoice_id,
                    llm,
                    ToolGateway(service),
                    service,
                    max_run_tokens=MAX_RUN_TOKENS,
                )

                receipt_data: dict[str, Any] | None = None
                payments = service._repo.list_payments(invoice_id)
                if payments:
                    p = payments[-1]
                    acc = service._repo.get_account(p.account_id) or service._repo.get_enrollment(
                        p.account_id
                    )
                    masked = (
                        acc.masked_cbu
                        if isinstance(acc, VendorAccount)
                        else (acc.masked_reference if isinstance(acc, Enrollment) else "UNKNOWN")
                    )
                    receipt_data = {
                        "payment_id": p.payment_id,
                        "amount_cents": p.amount_cents,
                        "currency": p.currency,
                        "account_id": p.account_id,
                        "masked_destination": masked,
                        "idempotency_key": p.idempotency_key,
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
            except NotFound as exc:
                return _error("NOT_FOUND", str(exc))
            except PolicyViolation as exc:
                return _error("POLICY_BLOCKED", str(exc))
            except Exception:
                return _error("INTERNAL_ERROR", "internal error")

    # 6. get_audit_trail
    @server.tool(
        name="get_audit_trail",
        description=(
            "Rebuild the complete audit history of an invoice from the database, including "
            "document intake origin, agent runs, review tickets, and ledger entries. "
            "Sensitive data is masked and document raw text is omitted."
        ),
        structured_output=True,
    )
    def get_audit_trail(
        invoice_id: Annotated[
            str,
            Field(
                max_length=16,
                description="Invoice identifier whose audit trail is requested (e.g. INV-001)",
            ),
        ],
    ) -> dict[str, Any]:
        with _server_lock:
            if os.environ.get("AP_TEST_SIMULATE_INTERNAL_ERROR"):
                return _error("INTERNAL_ERROR", "internal error")
            if not _INVOICE_ID_RE.match(invoice_id):
                return _error("INVALID_INPUT", "invoice_id must match ^INV-\\d{3}$")

            try:
                trail = service.audit_trail(invoice_id)
                data = trail_json(trail)
                sanitized = _sanitize_payload(data)
                return _success(sanitized)
            except NotFound as exc:
                return _error("NOT_FOUND", str(exc))
            except Exception:
                return _error("INTERNAL_ERROR", "internal error")

    # Enforce strict input schemas and additionalProperties: False for all tools
    for _tool_name, tool in server._tool_manager._tools.items():
        tool.fn_metadata.arg_model.model_config["extra"] = "forbid"
        tool.fn_metadata.arg_model.model_config["strict"] = True
        tool.fn_metadata.arg_model.model_rebuild(force=True)
        tool.parameters = tool.fn_metadata.arg_model.model_json_schema(by_alias=True)
        tool.parameters["additionalProperties"] = False
        props = tool.parameters.get("properties", {})
        if "document_ref" in props:
            props["document_ref"]["pattern"] = r"^[A-Za-z0-9._-]{1,80}\.pdf$"
        if "invoice_id" in props:
            props["invoice_id"]["pattern"] = r"^INV-\d{3}$"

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
    args = _parser().parse_args(argv)

    # Fail closed if backend cannot run
    llm = build_llm(args.llm)

    inbox_dir = Path(args.inbox)
    inbox_dir.mkdir(parents=True, exist_ok=True)

    conn = connect(args.db, check_same_thread=False)
    from app.adapters.sqlite_repo import SqliteRepository

    repo = SqliteRepository(conn)
    clock = SystemClock()
    service = APService(repo, clock)

    server = create_server(service, llm, args.llm, inbox_dir)
    server.run()


if __name__ == "__main__":
    main()
