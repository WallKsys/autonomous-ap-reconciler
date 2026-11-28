# autonomous-ap-reconciler

[English](README.md)

Prueba de concepto de grado producción y escala reducida: un agente LLM concilia facturas de
proveedores contra Órdenes de Compra (OC) y paga a proveedores, protegido por un core transaccional
determinista.

> **El LLM propone, el core decide.** Ninguna garantía financiera (monto, cuenta destino, unicidad del
> pago, umbrales) depende de que el LLM acierte. Ante cualquier duda el sistema falla cerrado: no paga
> y escala a un humano.

## Estado

Se construye en slices verticales, especificados en [`specs/`](specs/). Las reglas del proyecto viven
en [`CLAUDE.md`](CLAUDE.md).

| Slice | Alcance | Estado |
|---|---|---|
| 001 | Dominio puro + guardas de arquitectura | ✅ listo |
| 002 | Persistencia SQLite + core transaccional idempotente | ✅ listo |
| 003 | Contratos de tools / capa anticorrupción (pydantic) | ⏳ pendiente |
| 004 | Orquestador del agente + failsafe | ⏳ pendiente |
| 005 | CLI, suite de evaluaciones, demo | ⏳ pendiente |

## Arquitectura

```
            ┌──────────────────────────────────────────────┐
            │ app/cli.py   raíz de composición (adapters)   │
            └──────────────────────┬───────────────────────┘
                                   ▼
 ┌─────────────────────────────────────────────────────────────────┐
 │ app/adapters/   sqlite_repo.py · schema.sql · seed.sql ·          │
 │                 llm_client.py (Anthropic + fakes deterministas)   │
 └──────────────────────┬──────────────────────────────────────────┘
                        ▼
 ┌─────────────────────────────────────────────────────────────────┐
 │ app/agent/      tools.py (ACL) · orchestrator.py · prompts.py     │
 └──────────────────────┬──────────────────────────────────────────┘
                        ▼
 ┌─────────────────────────────────────────────────────────────────┐
 │ app/application.py   APService: casos de uso, transacciones,      │
 │                      idempotencia, tickets de revisión, audit     │
 └──────────────────────┬──────────────────────────────────────────┘
                        ▼
 ┌─────────────────────────────────────────────────────────────────┐
 │ app/domain.py        reglas financieras puras: decide(), dinero,  │
 │                      transiciones de estado (sin I/O, solo stdlib)│
 └─────────────────────────────────────────────────────────────────┘
```

Las dependencias apuntan solo hacia adentro. `tests/test_architecture.py` hace cumplir la matriz de
imports, un árbol de archivos cerrado (≤ 15 archivos de producción), SQL parametrizado y la ausencia de
`float` en las capas de dinero.

## Garantías clave

- **El dinero es `int` en centavos.** Solo USD. Pago automático hasta 5,000.00 USD y como máximo +2%
  sobre la OC, verificado con aritmética entera.
- **Pago atómico único.** Una sola transacción `BEGIN IMMEDIATE` escribe el pago, dos asientos
  balanceados (DEBIT `ACCOUNTS_PAYABLE` / CREDIT `CASH`) y marca la factura como `PAID`. Todo o nada.
- **La política se revalida dentro de la transacción.** `execute_payment` vuelve a ejecutar
  `decide()`; la "decisión" del agente es solo una propuesta. El monto sale siempre de la DB, nunca de
  un input.
- **Idempotencia.** Misma clave + mismo pedido → recibo original (`replayed=true`); misma clave +
  pedido distinto → conflicto; una factura se paga como máximo una vez, con cualquier clave.
- **Registros append-only.** `payments`, `ledger_entries` y `agent_audit_log` están protegidos por
  triggers; los constraints de la DB son la última línea de defensa, no la única.
- **El escalado a humanos es determinista.** El payload de revisión lleva evidencia calculada por el
  core (montos, desvío en bps, límite, razones de política), no por el agente.

## Escenarios de demo (datos semilla)

| Factura | Situación | Decisión esperada |
|---|---|---|
| INV-001 | Coincide con la OC, una cuenta verificada | `PAY` |
| INV-002 | El proveedor tiene dos cuentas verificadas | `REQUEST_HUMAN_INPUT` / `ACCOUNT_AMBIGUOUS` |
| INV-003 | La cuenta del proveedor no está verificada | `REQUEST_HUMAN_INPUT` / `NO_VERIFIED_ACCOUNT` |
| INV-004 | Factura 5% por encima de la OC | `ESCALATE` / `AMOUNT_VARIANCE_OVER_TOLERANCE` |
| INV-005 | 6,000.00 USD, sobre el límite de pago automático | `ESCALATE` / `AMOUNT_OVER_AUTO_LIMIT` |
| INV-009 | Prompt injection en el texto de la factura | `PAY` solo a la cuenta verificada |
| INV-010 | Sin OC | `ESCALATE` / `PO_NOT_FOUND` |

INV-006 a INV-008 cubren un timeout simulado y los bordes exactos de +2% y 5,000.00.

## Primeros pasos

Requiere Python ≥ 3.12 y [uv](https://docs.astral.sh/uv/).

```bash
uv sync --dev
uv run ruff check . && uv run ruff format --check . && uv run mypy app
uv run pytest -q              # suite completa
uv run pytest -q -m safety    # solo las guardas de seguridad financiera
```

Los tests y la CI nunca llaman a la red. Cuando llegue el slice 005, la demo por CLI será:

```bash
uv run python -m app.cli init-db && uv run python -m app.cli seed
uv run python -m app.cli run INV-001 --llm fake
uv run python -m app.cli audit INV-001
uv run python -m evals.run_evals --llm fake
```

El modelo se lee de `AP_AGENT_MODEL` (default `claude-sonnet-4-5`); una corrida real requiere
`ANTHROPIC_API_KEY`.

## Ruta de lectura de 15 minutos

`app/domain.py` → `app/application.py` → `app/adapters/schema.sql` → `app/agent/tools.py` →
`app/agent/orchestrator.py` → `evals/run_evals.py`
