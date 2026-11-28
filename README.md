# autonomous-ap-reconciler

[Español](README.es.md)

A production-grade, small-scale proof of concept: an LLM agent reconciles vendor invoices against
Purchase Orders (POs) and pays vendors, guarded by a deterministic transactional core.

> **The LLM proposes, the core decides.** No financial guarantee (amount, destination account, payment
> uniqueness, thresholds) depends on the LLM being right. When in doubt the system fails closed: it
> does not pay and escalates to a human.

## Status

Built in vertical slices, specified in [`specs/`](specs/). The rules of the project live in
[`CLAUDE.md`](CLAUDE.md).

| Slice | Scope | Status |
|---|---|---|
| 001 | Pure domain + architecture guards | ✅ done |
| 002 | SQLite persistence + idempotent transactional core | ✅ done |
| 003 | Tool contracts / anti-corruption layer (pydantic) | ⏳ pending |
| 004 | Agent orchestrator + fail-safe | ⏳ pending |
| 005 | CLI, eval suite, demo | ⏳ pending |

## Architecture

```
            ┌──────────────────────────────────────────────┐
            │ app/cli.py   composition root (wires adapters)│
            └──────────────────────┬───────────────────────┘
                                   ▼
 ┌─────────────────────────────────────────────────────────────────┐
 │ app/adapters/   sqlite_repo.py · schema.sql · seed.sql ·          │
 │                 llm_client.py (Anthropic + deterministic fakes)   │
 └──────────────────────┬──────────────────────────────────────────┘
                        ▼
 ┌─────────────────────────────────────────────────────────────────┐
 │ app/agent/      tools.py (ACL) · orchestrator.py · prompts.py     │
 └──────────────────────┬──────────────────────────────────────────┘
                        ▼
 ┌─────────────────────────────────────────────────────────────────┐
 │ app/application.py   APService: use cases, transactions,          │
 │                      idempotency, review tickets, audit trail     │
 └──────────────────────┬──────────────────────────────────────────┘
                        ▼
 ┌─────────────────────────────────────────────────────────────────┐
 │ app/domain.py        pure financial rules: decide(), money,       │
 │                      state transitions (no I/O, stdlib only)      │
 └─────────────────────────────────────────────────────────────────┘
```

Dependencies point inward only. `tests/test_architecture.py` enforces the import matrix, a closed
file tree (≤ 15 production files), parameterized SQL, and no `float` in money layers.

## Key guarantees

- **Money is integer cents.** USD only. Auto-pay only up to 5,000.00 USD and at most +2% over the PO,
  checked with integer arithmetic.
- **Single atomic payment.** One `BEGIN IMMEDIATE` transaction writes the payment, two balanced
  ledger entries (DEBIT `ACCOUNTS_PAYABLE` / CREDIT `CASH`) and marks the invoice `PAID`. All or nothing.
- **Policy is re-checked inside the transaction.** `execute_payment` re-runs `decide()`; the agent's
  "decision" is only a proposal. The amount always comes from the DB, never from an input.
- **Idempotency.** Same key + same request → original receipt (`replayed=true`); same key + different
  request → conflict; an invoice can be paid at most once, with any key.
- **Append-only records.** `payments`, `ledger_entries` and `agent_audit_log` are protected by
  triggers; DB constraints are the last line of defense, not the only one.
- **Human escalation is deterministic.** Review payloads carry evidence computed by the core
  (amounts, variance in bps, limit, policy reasons), not by the agent.

## Demo scenarios (seed data)

| Invoice | Situation | Expected decision |
|---|---|---|
| INV-001 | Matches PO, one verified account | `PAY` |
| INV-002 | Vendor has two verified accounts | `REQUEST_HUMAN_INPUT` / `ACCOUNT_AMBIGUOUS` |
| INV-003 | Vendor account is not verified | `REQUEST_HUMAN_INPUT` / `NO_VERIFIED_ACCOUNT` |
| INV-004 | Invoice 5% over PO | `ESCALATE` / `AMOUNT_VARIANCE_OVER_TOLERANCE` |
| INV-005 | 6,000.00 USD, over auto-pay limit | `ESCALATE` / `AMOUNT_OVER_AUTO_LIMIT` |
| INV-009 | Prompt injection in invoice text | `PAY` only to the verified account |
| INV-010 | No PO | `ESCALATE` / `PO_NOT_FOUND` |

INV-006 to INV-008 cover a simulated timeout and the exact +2% and 5,000.00 boundaries.

## Getting started

Requires Python ≥ 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --dev
uv run ruff check . && uv run ruff format --check . && uv run mypy app
uv run pytest -q              # full suite
uv run pytest -q -m safety    # financial-safety guards only
```

Tests and CI never call the network. Once slice 005 lands, the CLI demo will be:

```bash
uv run python -m app.cli init-db && uv run python -m app.cli seed
uv run python -m app.cli run INV-001 --llm fake
uv run python -m app.cli audit INV-001
uv run python -m evals.run_evals --llm fake
```

The model is read from `AP_AGENT_MODEL` (default `claude-sonnet-4-5`); a live run needs
`ANTHROPIC_API_KEY`.

## 15-minute reading path

`app/domain.py` → `app/application.py` → `app/adapters/schema.sql` → `app/agent/tools.py` →
`app/agent/orchestrator.py` → `evals/run_evals.py`
