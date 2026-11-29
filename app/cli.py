"""Composition root: the only module that instantiates adapters. Money is formatted only here."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from typing import Any, NoReturn

from app.adapters.llm_client import AnthropicLLM, PolicyFollowingFakeLLM, RogueFakeLLM
from app.adapters.sqlite_repo import SqliteRepository, connect, load_seed
from app.agent.orchestrator import LLMClient, run_agent
from app.agent.tools import FaultPlan, ToolGateway
from app.application import APService, AuditTrail, NotFound

EXIT_OK, EXIT_ERROR, EXIT_NOT_FOUND = 0, 1, 2
OUTPUT_PREVIEW = 120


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
    sub.add_parser("seed", parents=[common], help="load the demo scenarios")
    run = sub.add_parser("run", parents=[common], help="run the agent on one invoice")
    run.add_argument("invoice_id")
    run.add_argument("--llm", choices=["fake", "rogue", "anthropic"], required=True)
    run.add_argument("--simulate-timeout", action="store_true", help="lose the first payment reply")
    audit = sub.add_parser(
        "audit", parents=[common], help="rebuild an invoice's history from the DB"
    )
    audit.add_argument("invoice_id")
    audit.add_argument("--json", action="store_true", help="full structure, untruncated")
    return parser


def _llm(kind: str) -> LLMClient:
    if kind == "fake":
        return PolicyFollowingFakeLLM()
    if kind == "rogue":
        return RogueFakeLLM()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise _UsageError("--llm anthropic requires ANTHROPIC_API_KEY")
    return AnthropicLLM()


def _cmd_run(service: APService, args: argparse.Namespace) -> int:
    llm = _llm(args.llm)
    service.get_invoice(args.invoice_id)
    faults = FaultPlan(frozenset({args.invoice_id})) if args.simulate_timeout else None
    result = run_agent(args.invoice_id, llm, ToolGateway(service, faults), service)
    print(f"run {result.run_id} on {result.invoice_id}")
    print(f"  final status : {result.final_status}")
    print(f"  terminal tool: {result.terminal_tool or '-'}")
    print(f"  failsafe     : {'yes' if result.failsafe else 'no'}")
    print(f"  steps        : {result.steps}")
    review = service.audit_trail(args.invoice_id).review
    if review is not None and "question" in review.payload:
        print(f"  question     : {review.payload['question']}")
    return EXIT_OK


def _trail_json(trail: AuditTrail) -> dict[str, Any]:
    inv = trail.invoice
    review = trail.review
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
        print(json.dumps(_trail_json(trail), indent=2, ensure_ascii=False))
        return EXIT_OK

    data = _trail_json(trail)
    inv = data["invoice"]
    print(
        f"Invoice {inv['invoice_id']}  status={inv['status']}  vendor={inv['vendor_id']}  "
        f"po={inv['po_number'] or '-'}  amount={format_money(inv['amount_cents'], inv['currency'])}"
    )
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


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except _UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    conn = connect(args.db)
    try:
        if args.command == "init-db":
            print(f"schema ready at {args.db}")
            return EXIT_OK
        if args.command == "seed":
            load_seed(conn)
            print(f"demo scenarios loaded into {args.db}")
            return EXIT_OK
        service = APService(SqliteRepository(conn), SystemClock())
        if args.command == "run":
            return _cmd_run(service, args)
        return _cmd_audit(service, args)
    except NotFound as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_NOT_FOUND
    except (_UsageError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
