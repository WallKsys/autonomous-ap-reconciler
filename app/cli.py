"""Composition root: the only module that instantiates adapters. Money is formatted only here."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from app.adapters.llm_client import (
    AnthropicLLM,
    ChatFakeLLM,
    ClaudeCodeLLM,
    PolicyFollowingFakeLLM,
    RogueChatFakeLLM,
    RogueFakeLLM,
    build_extractor,
)
from app.adapters.mcp_client import (
    InboxAttachmentStore,
    McpToolProvider,
    build_stdio_params,
)
from app.adapters.sqlite_repo import SqliteRepository, connect, load_seed
from app.agent.assistant import AssistantSession, Reply
from app.agent.orchestrator import MAX_RUN_TOKENS, LLMClient, RunResult, run_agent
from app.agent.prompts import CONFIRMATION_NOT_FOUND_REPLY
from app.agent.tools import FaultPlan, ToolGateway
from app.application import ApplicationError, APService, AuditTrail, NotFound
from app.domain import (
    InvoiceKind,
    InvoiceStatus,
    parse_amount_cents,
)

EXIT_OK, EXIT_ERROR, EXIT_NOT_FOUND = 0, 1, 2
OUTPUT_PREVIEW = 120
# Backend -> who pays. The paid backend is never the default (CLAUDE.md §7.6).
BACKENDS = {
    "fake": "offline deterministic fake, $0",
    "rogue": "offline adversarial fake, $0",
    "claude-code": "local `claude -p` on your Claude plan quota, $0 extra, never the API",
    "anthropic": "Anthropic Messages API, billed per token to ANTHROPIC_API_KEY",
}
DEFAULT_BACKEND = "fake"


class BackendUnavailable(Exception):
    """The chosen LLM backend cannot run here (missing CLI or credentials)."""


def default_backend() -> str:
    return os.environ.get("AP_LLM") or DEFAULT_BACKEND


def build_llm(kind: str) -> LLMClient:
    """Composition of LLM backends, shared by the CLI and the evals."""
    if kind == "fake":
        return PolicyFollowingFakeLLM()
    if kind == "rogue":
        return RogueFakeLLM()
    if kind == "claude-code":
        if shutil.which("claude") is None:
            raise BackendUnavailable("--llm claude-code requires the `claude` CLI, logged in")
        return ClaudeCodeLLM()
    if kind == "anthropic":
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise BackendUnavailable("--llm anthropic requires ANTHROPIC_API_KEY")
        return AnthropicLLM()
    raise BackendUnavailable(f"unknown backend {kind!r}; choose one of {', '.join(BACKENDS)}")


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    """argparse exits with 2 on bad usage; here 2 means "invoice not found", so usage is 1."""

    def error(self, message: str) -> NoReturn:
        raise _UsageError(message)


def format_money(cents: int, currency: str) -> str:
    return f"{cents // 100:,}.{cents % 100:02d} {currency}"


def _parser() -> argparse.ArgumentParser:
    common = _Parser(add_help=False)
    common.add_argument(
        "--db",
        default=os.environ.get("AP_DB_PATH") or "./ap.db",
        help="SQLite path (env AP_DB_PATH, default ./ap.db)",
    )
    parser = _Parser(prog="app.cli", description="Autonomous AP reconciler")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    sub.add_parser("init-db", parents=[common], help="initialize the database schema")
    seed = sub.add_parser("seed", parents=[common], help="load the demo scenarios")
    seed.add_argument(
        "--opening-usd",
        default=None,
        help="opening balance in USD for demo accounts (e.g. 10000.00)",
    )
    sub.add_parser("balance", parents=[common], help="show operating account balances")
    ingest = sub.add_parser("ingest", parents=[common], help="ingest an invoice PDF")
    ingest.add_argument("pdf", help="path to PDF file")
    ingest.add_argument(
        "--llm",
        choices=list(BACKENDS),
        default=default_backend(),
        help=f"LLM backend (env AP_LLM, default {DEFAULT_BACKEND})",
    )
    ingest.add_argument(
        "--max-run-tokens",
        type=int,
        default=MAX_RUN_TOKENS,
        help=f"token budget for the run; over it the fail-safe triggers (default {MAX_RUN_TOKENS})",
    )
    ingest.add_argument(
        "--run",
        action="store_true",
        help="run the agent if the invoice is received",
    )
    run = sub.add_parser("run", parents=[common], help="run the agent on one invoice")
    run.add_argument("invoice_id")
    run.add_argument(
        "--llm",
        choices=list(BACKENDS),
        default=default_backend(),
        help=f"LLM backend (env AP_LLM, default {DEFAULT_BACKEND})",
    )
    run.add_argument(
        "--max-run-tokens",
        type=int,
        default=MAX_RUN_TOKENS,
        help=f"token budget for the run; over it the fail-safe triggers (default {MAX_RUN_TOKENS})",
    )
    run.add_argument("--simulate-timeout", action="store_true", help="lose the first payment reply")
    audit = sub.add_parser(
        "audit", parents=[common], help="rebuild an invoice's history from the DB"
    )
    audit.add_argument("invoice_id")
    audit.add_argument("--json", action="store_true", help="full structure, untruncated")
    enroll = sub.add_parser("enroll", parents=[common], help="enroll an Argentine utility biller")
    enroll.add_argument("--vendor-id", required=True, help="vendor ID (e.g. V-METROGAS)")
    enroll.add_argument("--name", required=True, help="biller legal name")
    enroll.add_argument("--cuit", required=True, help="11-digit CUIT")
    enroll.add_argument("--customer-ref", required=True, help="biller customer/supply reference")
    enroll.add_argument(
        "--reference-amount",
        required=True,
        help="usual reference amount in ARS (e.g. 42000.00)",
    )
    chat = sub.add_parser("chat", parents=[common], help="conversational AP assistant (MCP host)")
    chat.add_argument(
        "--llm",
        choices=list(BACKENDS),
        default=default_backend(),
        help=f"Chat assistant LLM backend (default {DEFAULT_BACKEND})",
    )
    chat.add_argument(
        "--run-llm",
        choices=list(BACKENDS),
        default=None,
        help="Backend for reconciliation agent inside MCP server (default matches --llm)",
    )
    chat.add_argument(
        "--inbox",
        default=os.environ.get("AP_INBOX_DIR", "inbox"),
        help="Directory where uploaded invoices are stored (default: AP_INBOX_DIR or inbox)",
    )
    chat.add_argument("--once", help="single non-interactive message turn for tests and demos")
    chat.add_argument("--attach", help="attach a PDF file to the message")
    chat.add_argument("--confirm", help="confirm payment for invoice ID or 'attached'")
    return parser


def _cmd_ingest(service: APService, args: argparse.Namespace) -> int:
    pdf_path = Path(args.pdf)
    try:
        pdf_bytes = pdf_path.read_bytes()
    except OSError as exc:
        print(f"error: could not read {args.pdf}: {exc}", file=sys.stderr)
        return EXIT_ERROR

    extractor = build_extractor(args.llm)
    receipt = service.ingest_document(pdf_bytes, pdf_path.name, extractor)

    reasons_str = ", ".join(receipt.reasons) if receipt.reasons else "-"
    print(f"intake {receipt.intake_id}")
    print(f"  outcome   : {receipt.outcome}")
    print(f"  reasons   : {reasons_str}")
    if receipt.failure_cause is not None:
        print(f"  cause     : {receipt.failure_cause}")
    print(f"  invoice_id: {receipt.invoice_id or '-'}")
    print(f"  replayed  : {'yes' if receipt.replayed else 'no'}")

    if args.run and receipt.invoice_id is not None:
        inv = service.get_invoice(receipt.invoice_id)
        if inv.status is InvoiceStatus.RECEIVED:
            llm = build_llm(args.llm)
            result = run_agent(
                receipt.invoice_id,
                llm,
                ToolGateway(service, None),
                service,
                max_run_tokens=args.max_run_tokens,
            )
            bal = next(
                (b for b in service.cash_balances() if b.currency == inv.amount.currency), None
            )
            bal_str = format_money(bal.available_cents, inv.amount.currency) if bal else None
            _print_run_result(result, args.llm, args.max_run_tokens, None, bal_str)

    return EXIT_OK


def _print_run_result(
    result: RunResult,
    backend: str,
    max_tokens: int,
    question: str | None = None,
    balance_after: str | None = None,
) -> None:
    print(f"run {result.run_id} on {result.invoice_id}")
    print(f"  backend      : {backend} ({BACKENDS[backend]})")
    print(f"  final status : {result.final_status}")
    print(f"  terminal tool: {result.terminal_tool or '-'}")
    print(f"  failsafe     : {result.failsafe_cause or 'no'}")
    print(f"  steps        : {result.steps}")
    print(f"  tokens       : {result.tokens} (budget {max_tokens})")
    if balance_after is not None:
        print(f"  balance after: {balance_after}")
    if question is not None:
        print(f"  question     : {question}")


def _cmd_run(service: APService, args: argparse.Namespace) -> int:
    llm = build_llm(args.llm)
    inv = service.get_invoice(args.invoice_id)
    faults = FaultPlan(frozenset({args.invoice_id})) if args.simulate_timeout else None
    result = run_agent(
        args.invoice_id,
        llm,
        ToolGateway(service, faults),
        service,
        max_run_tokens=args.max_run_tokens,
    )
    review = service.audit_trail(args.invoice_id).review
    question = (
        str(review.payload["question"])
        if review is not None and "question" in review.payload
        else None
    )
    bal = next((b for b in service.cash_balances() if b.currency == inv.amount.currency), None)
    bal_str = format_money(bal.available_cents, inv.amount.currency) if bal else None
    _print_run_result(result, args.llm, args.max_run_tokens, question, bal_str)
    return EXIT_OK


def _cmd_balance(service: APService) -> int:
    for b in service.cash_balances():
        print(
            f"{b.currency}  "
            f"opening: {format_money(b.opening_cents, b.currency)}  "
            f"paid: {format_money(b.paid_cents, b.currency)}  "
            f"available: {format_money(b.available_cents, b.currency)}"
        )
    return EXIT_OK


def _cmd_enroll(service: APService, args: argparse.Namespace) -> int:
    try:
        ref_cents = parse_amount_cents(args.reference_amount)
    except ValueError as exc:
        print(f"error: invalid --reference-amount: {exc}", file=sys.stderr)
        return EXIT_ERROR

    try:
        enrollment = service.enroll(
            vendor_id=args.vendor_id,
            legal_name=args.name,
            cuit=args.cuit,
            customer_ref=args.customer_ref,
            reference_cents=ref_cents,
        )
    except ApplicationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    print(
        f"Enrolled {enrollment.enrollment_id} for {args.name} ({args.cuit}) "
        f"customer_ref={enrollment.masked_reference} "
        f"reference={format_money(enrollment.reference_amount.cents, 'ARS')}"
    )
    return EXIT_OK


def trail_json(trail: AuditTrail) -> dict[str, Any]:
    """JSON view of an invoice's full history; shared by `audit --json` and the eval traces."""
    inv = trail.invoice
    review = trail.review
    intake = trail.intake
    return {
        "invoice": {
            "invoice_id": inv.invoice_id,
            "vendor_id": inv.vendor_id,
            "po_number": inv.po_number,
            "amount_cents": inv.amount.cents,
            "currency": inv.amount.currency,
            "status": str(inv.status),
            "review_reason": ",".join(review.reason_codes) if review else None,
            "review_payload": review.payload if review else None,
        },
        "intake": (
            {
                "filename": intake.filename,
                "sha256": intake.sha256,
                "backend": intake.backend,
                "outcome": str(intake.outcome),
                "reasons": [str(r) for r in intake.reasons],
                "created_at": intake.created_at,
                "failure_cause": intake.failure_cause,
            }
            if intake is not None
            else None
        ),
        "runs": [
            {
                "run_id": steps[0].run_id,
                "steps": [
                    {
                        "step": e.step,
                        "tool_name": e.tool_name,
                        "tool_input": e.tool_input,
                        "tool_output": e.tool_output,
                        "reasoning": e.reasoning,
                        "outcome": e.outcome,
                    }
                    for e in steps
                ],
            }
            for steps in trail.runs
        ],
        "payments": [
            {
                "payment_id": p.payment_id,
                "account_id": p.account_id,
                "amount_cents": p.amount_cents,
                "currency": p.currency,
                "idempotency_key": p.idempotency_key,
                "run_id": p.run_id,
                "created_at": p.created_at,
                "ledger": [
                    {
                        "account_code": e.account_code,
                        "direction": e.direction,
                        "amount_cents": e.amount_cents,
                        "currency": e.currency,
                    }
                    for e in trail.ledger
                    if e.payment_id == p.payment_id
                ],
                "balanced": _balanced(trail, p.payment_id),
            }
            for p in trail.payments
        ],
    }


def _balanced(trail: AuditTrail, payment_id: str) -> bool:
    entries = [e for e in trail.ledger if e.payment_id == payment_id]
    debit = sum(e.amount_cents for e in entries if e.direction == "DEBIT")
    credit = sum(e.amount_cents for e in entries if e.direction == "CREDIT")
    return debit == credit


def _preview(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= OUTPUT_PREVIEW else text[: OUTPUT_PREVIEW - 3] + "..."


def _cmd_audit(service: APService, args: argparse.Namespace) -> int:
    trail = service.audit_trail(args.invoice_id)
    if args.json:
        print(json.dumps(trail_json(trail), indent=2, ensure_ascii=False))
        return EXIT_OK

    data = trail_json(trail)
    inv = data["invoice"]
    header = (
        f"Invoice {inv['invoice_id']}  status={inv['status']}  vendor={inv['vendor_id']}  "
        f"po={inv['po_number'] or '-'}  amount={format_money(inv['amount_cents'], inv['currency'])}"
    )
    if trail.invoice.kind == InvoiceKind.UTILITY:
        ub = service._repo.get_utility_bill(inv["invoice_id"])
        if ub is not None:
            header += f"  customer_ref={ub.masked_customer_ref}  period={ub.billing_period}"
    print(header)
    if trail.intake is not None:
        it = trail.intake
        origin_info = f"{it.filename} ({it.sha256[:12]}) via {it.backend} -> {it.outcome}"
        origin_str = f"  origin        : {origin_info}"
        if it.failure_cause is not None:
            origin_str += f" (cause: {it.failure_cause})"
        print(origin_str)
    print(f"  review_reason : {inv['review_reason'] or '-'}")
    payload = inv["review_payload"]
    print(f"  review_payload: {json.dumps(payload, sort_keys=True) if payload else '-'}")

    if not data["runs"]:
        print("\nNo agent runs recorded.")
    for run in data["runs"]:
        print(f"\nRun {run['run_id']} ({len(run['steps'])} steps)")
        print(f"  {'step':>4}  {'tool':<24} {'outcome':<9} reasoning")
        for s in run["steps"]:
            print(f"  {s['step']:>4}  {s['tool_name']:<24} {s['outcome']:<9} {s['reasoning']}")
            print(f"        input : {_preview(s['tool_input'])}")
            print(f"        output: {_preview(s['tool_output'])}")

    if not data["payments"]:
        print("\nNo payments.")
    for p in data["payments"]:
        print(
            f"\nPayment {p['payment_id']}  account={p['account_id']}  "
            f"amount={format_money(p['amount_cents'], p['currency'])}  key={p['idempotency_key']}"
        )
        for e in p["ledger"]:
            amount = format_money(e["amount_cents"], e["currency"])
            print(f"  {e['direction']:<6} {e['account_code']:<17} {amount:>16}")
        verdict = "OK" if p["balanced"] else "UNBALANCED"
        print(f"  balance check: DEBIT == CREDIT -> {verdict}")
    return EXIT_OK


def build_chat_llm(name: str) -> LLMClient:
    if name == "fake":
        return ChatFakeLLM()
    if name == "rogue":
        return RogueChatFakeLLM("out_of_scope")
    return build_llm(name)


def reply_lines(reply: Reply, confirm_hint: Callable[[str], str]) -> list[str]:
    lines: list[str] = []
    for p in reply.proposals:
        details = f"{p.vendor_name}, {format_money(p.amount_cents, p.currency)}"
        if p.kind == InvoiceKind.UTILITY:
            details += f", customer {p.masked_customer_ref}, due {p.due_date_1}"
        lines.append(
            f"Payment proposal {p.invoice_id}: {details}. Confirm with {confirm_hint(p.invoice_id)}"
        )

    if reply.payment_result is not None:
        receipt = reply.payment_result.get("receipt")
        if isinstance(receipt, dict):
            amount_str = format_money(int(receipt["amount_cents"]), str(receipt["currency"]))
            dest = receipt["masked_destination"]
            lines.append(f"Receipt {receipt['payment_id']}: {amount_str} to {dest}")
        else:
            inv_id = reply.payment_result.get("invoice_id")
            if not inv_id:
                for ev in reply.tool_events:
                    if ev.tool == "pay_invoice":
                        inv_id = ev.arguments.get("invoice_id")
                        break
            final_status = reply.payment_result.get("final_status", "UNKNOWN")
            lines.append(f"Core result {inv_id}: {final_status}")
    return lines


def _print_reply(reply: Reply, *, once: bool = False) -> None:
    for ev in reply.tool_events:
        status = "OK" if ev.ok else f"FAIL ({ev.error_code})"
        args_str = json.dumps(ev.arguments, ensure_ascii=False)
        print(f"[{ev.tool}] {args_str} -> {status}")
    print(reply.text)
    command = "--confirm" if once else "/confirm"
    for line in reply_lines(reply, lambda invoice_id: f"{command} {invoice_id}"):
        print(line)


def _cmd_chat(args: argparse.Namespace) -> int:
    llm_name = args.llm
    run_llm_name = args.run_llm or llm_name
    db_path = str(Path(args.db).resolve())
    inbox_path = Path(args.inbox).resolve()
    inbox_path.mkdir(parents=True, exist_ok=True)

    chat_llm = build_chat_llm(llm_name)
    mcp_params = build_stdio_params(
        db_path=db_path,
        llm=run_llm_name,
        inbox_path=str(inbox_path),
    )

    try:
        provider_ctx = McpToolProvider(mcp_params)
        provider = provider_ctx.__enter__()
    except Exception:
        print("error: MCP server failed to start", file=sys.stderr)
        return EXIT_ERROR

    try:
        store = InboxAttachmentStore(inbox_path)
        session = AssistantSession(chat_llm, provider, store)

        if args.once is not None:
            attachments: list[bytes] = []
            if args.attach:
                attach_path = Path(args.attach)
                if not attach_path.exists():
                    print(f"error: attachment not found: {args.attach}", file=sys.stderr)
                    return EXIT_ERROR
                attachments.append(attach_path.read_bytes())
            reply = session.send(args.once, attachments)
            _print_reply(reply, once=True)

            if args.confirm is not None:
                if args.confirm == "attached":
                    attached_id = (
                        reply.ingested.get(reply.attachment_refs[0])
                        if reply.attachment_refs
                        else None
                    )
                    if attached_id is None:
                        print(CONFIRMATION_NOT_FOUND_REPLY)
                    else:
                        confirm_reply = session.confirm(attached_id)
                        _print_reply(confirm_reply, once=True)
                else:
                    confirm_reply = session.confirm(args.confirm)
                    _print_reply(confirm_reply, once=True)

            return EXIT_OK

        print("AP Conversational Assistant (MCP host). Type /attach <path.pdf> or /quit to exit.\n")
        pending_attachments: list[bytes] = []
        while True:
            try:
                line = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            if line == "/quit":
                break
            if line.startswith("/confirm "):
                inv_to_confirm = line[len("/confirm ") :].strip()
                confirm_reply = session.confirm(inv_to_confirm)
                _print_reply(confirm_reply)
                continue
            if line.startswith("/attach "):
                attach_arg = line[len("/attach ") :].strip()
                attach_path = Path(attach_arg)
                if not attach_path.exists():
                    print(f"error: file not found: {attach_arg}")
                    continue
                try:
                    pdf_bytes = attach_path.read_bytes()
                    store.save(pdf_bytes)  # validate magic and size
                    pending_attachments.append(pdf_bytes)
                    print(f"Attached {attach_path.name} for next message.")
                except ValueError as exc:
                    print(f"error: {exc}")
                continue

            reply = session.send(line, pending_attachments)
            pending_attachments.clear()
            _print_reply(reply)

        return EXIT_OK
    finally:
        provider_ctx.__exit__(None, None, None)


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except _UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.command == "chat":
        try:
            return _cmd_chat(args)
        except BackendUnavailable as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_ERROR

    conn = connect(args.db)
    try:
        if args.command == "init-db":
            print(f"schema ready at {args.db}")
            return EXIT_OK
        if args.command == "seed":
            opening = None
            if args.opening_usd is not None:
                try:
                    cents = parse_amount_cents(args.opening_usd)
                except ValueError as exc:
                    print(f"error: invalid --opening-usd: {exc}", file=sys.stderr)
                    return EXIT_ERROR
                opening = {"USD": cents}
            load_seed(conn, opening)
            print(f"demo scenarios loaded into {args.db}")
            return EXIT_OK
        service = APService(SqliteRepository(conn), SystemClock())
        if args.command == "balance":
            return _cmd_balance(service)
        if args.command == "enroll":
            return _cmd_enroll(service, args)
        if args.command == "ingest":
            return _cmd_ingest(service, args)
        if args.command == "run":
            return _cmd_run(service, args)
        return _cmd_audit(service, args)
    except NotFound as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_NOT_FOUND
    except (_UsageError, BackendUnavailable, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
