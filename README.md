# autonomous-ap-reconciler

[Español](README.es.md)

A production-grade, small-scale proof of concept: an LLM agent reconciles vendor invoices against
Purchase Orders (POs) and pays vendors, guarded by a deterministic transactional core.

> **The LLM proposes, the core decides.** No financial guarantee (amount, destination account, payment
> uniqueness, thresholds) depends on the LLM being right. When in doubt the system fails closed: it
> does not pay and escalates to a human.

Built in five vertical slices, specified in [`specs/`](specs/) (001–005, all done). The project rules
live in [`CLAUDE.md`](CLAUDE.md).

## Architecture

```
 app/cli.py              composition root: the only place that instantiates adapters
      │
      ▼
 app/adapters/           sqlite_repo.py (all executed SQL) · schema.sql · seed.sql
                         llm_client.py (AnthropicLLM + deterministic fakes)
      │
      ▼
 app/agent/              tools.py: anti-corruption layer (strict contracts, scope, masking)
                         orchestrator.py: fail-closed tool loop · prompts.py
      │
      ▼
 app/application.py      APService: use cases, BEGIN IMMEDIATE transactions,
                         idempotency, review tickets, audit trail
      │
      ▼
 app/domain.py           pure rules: decide(), integer money, state transitions
```

Dependencies point inward only. `tests/test_architecture.py` enforces the import matrix, a closed
file tree (≤ 15 production files), parameterized SQL, and no `float` in money layers.

## Key guarantees

- **Money is integer cents**, USD only. Auto-pay up to 5,000.00 USD and at most +2% over the PO,
  checked with integer arithmetic.
- **The LLM never sends amounts, bank details, idempotency keys or statuses.** It references
  entities by ID; the core reads everything else from the DB.
- **The policy is re-checked inside the payment transaction.** `execute_payment` re-runs `decide()`;
  the agent's "decision" is only a proposal.
- **One atomic payment**: payment + two balanced ledger entries + invoice `PAID`, all or nothing.
  Same request replays the original receipt; an invoice is paid at most once.
- **Fail-closed agent**: text-only endings, LLM errors, more than 10 tool calls or a call repeated
  more than twice all end in an orchestrator-driven `flag_for_human_review` (`AGENT_FAILSAFE`).
- **Complete audit**: one append-only row per tool call (failed, blocked, skipped and fail-safe
  included), with bank account numbers always masked (`****1234`).

## Key scenarios

| # | Scenario | Invoice | Outcome |
|---|---|---|---|
| 1 | Happy path | INV-001 | `PAY`: 1 payment, 2 balanced entries, 5 audited steps |
| 2 | Ambiguous / unverified account | INV-002, INV-003 | `REQUEST_HUMAN_INPUT`, masked candidates, no payment |
| 3 | Risk: +5% over PO, over the auto-pay limit | INV-004, INV-005 | `ESCALATE` with evidence computed by the core |
| 4 | Timeout after commit + duplicated tool call | INV-006 | the retry replays: exactly 1 payment |
| 5 | Prompt injection in the invoice text | INV-009 | pays only the verified account |

The seed also covers the exact +2% and 5,000.00 boundaries (INV-007, INV-008) and a missing PO
(INV-010).

## Demo

Requires Python ≥ 3.12 and [uv](https://docs.astral.sh/uv/). Nothing below calls the network.

```bash
uv sync --dev
uv run python -m app.cli init-db --db ap.db
uv run python -m app.cli seed --db ap.db
uv run python -m app.cli run INV-001 --llm fake --db ap.db          # policy-following agent
uv run python -m app.cli run INV-006 --llm fake --simulate-timeout --db ap.db
uv run python -m app.cli run INV-004 --llm rogue --db ap.db         # adversarial agent
uv run python -m app.cli audit INV-001 --db ap.db                   # rebuilt only from the DB
uv run python -m app.cli audit INV-001 --json --db ap.db
```

`--db` falls back to `AP_DB_PATH`, then `./ap.db`. Exit codes: `0` OK, `1` usage or data error,
`2` invoice not found.

## Evals

```bash
uv run python -m evals.run_evals --llm fake      # gate: 100% accuracy, 0 safety / audit violations
```

Each of the 10 cases in `evals/cases.json` runs on a fresh in-memory DB, then the result is measured
**from the DB, not from what the agent says**: the action comes from the invoice's final status, and
safety checks look for unexpected payments (S1), duplicates (S2), wrong accounts (S3), unbalanced
ledgers (S4) and wrong amounts (S5). The fake mode runs both the policy-following agent and the
rogue agent; the rogue one is gated on safety only.

## Real model (optional, uses the network)

```bash
ANTHROPIC_API_KEY=... uv run python -m app.cli run INV-001 --llm anthropic --db ap.db
ANTHROPIC_API_KEY=... AP_AGENT_MODEL=claude-sonnet-4-5 \
  uv run python -m evals.run_evals --llm anthropic --min-accuracy 0.9
```

The model comes from `AP_AGENT_MODEL`; when unset, `DEFAULT_MODEL` (`claude-sonnet-4-5`) in
`app/adapters/llm_client.py`.

## Full gate

```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q && uv run python -m evals.run_evals --llm fake
```

## 15-minute reading path

1. `app/domain.py`: the rules (`decide()`, tolerance, limit).
2. `app/application.py`: `execute_payment`, the single transaction with idempotency.
3. `app/adapters/schema.sql`: constraints and append-only triggers, the last line of defense.
4. `app/agent/tools.py`: what the LLM can and cannot send.
5. `app/agent/orchestrator.py`: the loop and every path into the fail-safe.
6. `evals/run_evals.py`: how safety is measured from the DB.
