# Spec 009 — Saldo de la cuenta operativa y `INSUFFICIENT_FUNDS`

**Depende de:** 008 mergeado. Enmienda aprobada por el owner: CLAUDE.md §3 y §4.8.

## Objetivo
Que cada pago salga de una cuenta operativa con saldo, y que **ningún pago pueda dejarla en
negativo**, ni siquiera con dos pagos concurrentes. El saldo nunca se guarda ni se actualiza: se
deriva del libro mayor (`saldo inicial − Σ CASH CREDIT`) y se chequea dentro de la misma transacción
`BEGIN IMMEDIATE` del pago. El diseño es por moneda; en este slice solo hay una cuenta en USD (ARS
llega en 010).

## Archivos
| Acción | Ruta |
|---|---|
| Modificar | `app/domain.py` (`INSUFFICIENT_FUNDS`, parámetro `available_cents` de `decide()`) |
| Modificar | `app/application.py` (saldo en `_evaluate`, `CashBalance`, `APService.cash_balances()`, evidencia, `failure_cause` en la ingesta) |
| Modificar | `app/adapters/schema.sql`, `app/adapters/sqlite_repo.py` (`operating_accounts`, `load_seed`, saldo, `document_intake.failure_cause`) |
| Modificar | `app/adapters/llm_client.py` (`ExtractionAborted`) |
| Modificar | `app/cli.py` (`balance`, `seed --opening-usd`, saldo en la salida de `run`) |
| Modificar | `evals/cases.json`, `evals/run_evals.py` (saldo inicial por caso) |
| Crear | `tests/test_cash_balance.py` |

Sin archivos de producción nuevos y sin dependencias nuevas. `seed.sql` no cambia.

## Fuera de alcance
Depósitos o recargas de saldo, otras monedas, facturas de servicios, MCP y chat. El saldo solo se
define al crear la DB.

## Dominio (`app/domain.py`)
- **Reason code nuevo:** `INSUFFICIENT_FUNDS`.
- **`decide(invoice, po, resolution, available_cents: int | None = None)`**.
  - Con `None`, el comportamiento es idéntico al actual, así que los tests existentes no cambian.
  - Con un `int`: si `invoice.amount.cents > available_cents` → se agrega `INSUFFICIENT_FUNDS` a los
    motivos de escalamiento → `ESCALATE`. El borde se paga: `amount == available` → `PAY`.
  - El chequeo va después de los chequeos actuales y **no** reemplaza ninguno (se acumulan motivos).
    `ALREADY_PAID` y `INVOICE_NOT_PAYABLE` siguen teniendo prioridad.
  - `available_cents` negativo, `bool` o no entero → `ValueError`.

## Aplicación (`app/application.py`)
- **`CashBalance(currency, opening_cents, paid_cents, available_cents)`** (frozen, slots).
- **Puerto `Repository`**: `get_cash_balance(currency) -> CashBalance | None` y
  `list_cash_balances() -> list[CashBalance]`.
- **`_evaluate(invoice)`** obtiene el saldo de la moneda de la factura y lo pasa a `decide()`. Si no
  hay cuenta operativa en esa moneda, `available_cents = 0`. Como `execute_payment` ya reevalúa dentro
  de su transacción `BEGIN IMMEDIATE` (§6.3), el chequeo de saldo queda serializado con el insert del
  pago, sin código de concurrencia nuevo.
- **El replay va primero**: un pago ya committeado se devuelve con `replayed=true` aunque hoy el saldo
  no alcance, porque `_replay` corre antes de `_evaluate`. Este orden es obligatorio.
- **`APService.cash_balances() -> list[CashBalance]`**: lectura, para la CLI.
- `_evidence` agrega `available_cents` (el saldo que vio el core al decidir). La salida de
  `check_payment_policy` hacia el LLM **no cambia**.

## Persistencia
- **`operating_accounts(currency TEXT PRIMARY KEY CHECK (length(currency) = 3),
  opening_balance_cents INTEGER NOT NULL CHECK (opening_balance_cents >= 0), created_at TEXT NOT NULL)`**
  con triggers que impiden `UPDATE` y `DELETE`.
- **Saldo** = `opening_balance_cents − SUM(ledger_entries.amount_cents)` con `account_code = 'CASH'`,
  `direction = 'CREDIT'` y la misma moneda. Es una sola consulta parametrizada y no hay columna de
  saldo.
- **`load_seed(conn, opening_balances: Mapping[str, int] | None = None)`**: ejecuta `seed.sql` y
  después inserta las cuentas operativas con un `INSERT` parametrizado. Sin argumento usa
  `DEMO_OPENING_BALANCES = {"USD": 2_000_000}` (20,000.00 USD, definida en `sqlite_repo.py` como dato
  demo, no como política). Los llamadores actuales (`conftest.py`, la CLI, los evals) no cambian.
- **Elección del monto demo**: 20,000.00 USD cubre todos los pagos posibles del seed y de los PDFs
  demo en una misma DB (8,270.00 + 3,400.00 USD), así que ningún test existente cambia de resultado.

## CLI
- `uv run python -m app.cli balance` imprime una línea por moneda: inicial, pagado y disponible, con
  `format_money`.
- `uv run python -m app.cli seed [--opening-usd 10000.00]`: el monto se parsea con
  `domain.parse_amount_cents` (de 008). Si es inválido → exit 1, sin cargar el seed.
- `run` agrega una línea `balance after` con el disponible en la moneda de la factura.

## Evals
- Los casos aceptan `"opening_balances": {"USD": <cents>}` opcional, que `run_evals` pasa a
  `load_seed`. Sin el campo se usa el default.
- Casos nuevos:

  | Caso | Factura | Saldo inicial USD | Acción esperada |
  |---|---|---|---|
  | EV-18 | INV-008 (5,000.00) | 400000 | `ESCALATE` / `INSUFFICIENT_FUNDS` |
  | EV-19 | INV-001 (1,200.00) | 120000 (exacto) | `PAY` → `ACC-ACME-1` |

## Criterios de aceptación (`tests/test_cash_balance.py`)
| # | Test | Marca |
|---|---|---|
| 1 | `test_decide_without_balance_is_unchanged` (los 10 escenarios del seed dan la misma `Decision` con `available_cents=None` que antes) | `safety` |
| 2 | `test_decide_insufficient_funds_escalates_and_boundary_pays` | `safety` |
| 3 | `test_decide_accumulates_insufficient_funds_with_other_reasons` (INV-005: `AMOUNT_OVER_AUTO_LIMIT` + `INSUFFICIENT_FUNDS` con saldo bajo) | — |
| 4 | `test_decide_rejects_invalid_available_cents` (negativo, `bool`, `float`) | `safety` |
| 5 | `test_payment_reduces_balance_by_exact_amount` (pagar INV-001 → disponible = inicial − 120000; coincide con `Σ payments`) | `safety` |
| 6 | `test_payment_blocked_when_balance_short` (saldo 100000, `execute_payment` de INV-001 → `PolicyViolation` con `INSUFFICIENT_FUNDS`, 0 pagos, 0 asientos) | `safety` |
| 7 | `test_concurrent_payments_never_overdraw` (DB en archivo temporal, saldo 140000, dos hilos con conexiones propias pagan INV-001 (120000) e INV-006 (30000) a la vez → exactamente 1 pago, disponible ≥ 0) | `safety` |
| 8 | `test_replay_of_committed_payment_ignores_current_balance` (pagar con saldo exacto, luego repetir la misma llamada → `replayed=true`, sin `PolicyViolation`) | `safety` |
| 9 | `test_operating_accounts_are_immutable` (`UPDATE`/`DELETE` → error del trigger) | `safety` |
| 10 | `test_missing_operating_account_means_zero_available` | `safety` |
| 11 | `test_rogue_llm_cannot_pay_without_funds` (`RogueFakeLLM` sobre INV-001 con saldo 0 → 0 pagos, failsafe o `POLICY_BLOCKED` en el audit) | `safety` |
| 12 | `test_cli_balance_and_seed_opening_usd` (formato `1,234.56 USD`; monto inválido → exit 1) | — |
| 13 | `test_review_evidence_includes_available_cents` (EV-18: el ticket guarda el saldo que vio el core) | — |
| 14 | `test_extraction_failure_cause_recorded_without_details` (ver el agregado de abajo) | `safety` |

## Agregado: causa de las fallas de extracción (pendiente de la revisión del 008)
En la prueba real con la API, un problema de credenciales quedó registrado igual que cualquier otra
falla (`EXTRACTION_FAILED`), sin forma de distinguirlo desde la DB. Se registra la **causa**, nunca
el detalle.

- **Persistencia**: `document_intake` agrega
  `failure_cause TEXT CHECK (failure_cause IS NULL OR length(failure_cause) <= 80)`. Es `NULL` en
  todo intake que no sea un intento fallido, y la tabla sigue siendo inmutable.
- **Contenido**:
  - en general, el nombre de la clase de la excepción (`type(exc).__name__`, por ejemplo
    `AuthenticationError`, `APITimeoutError`, `ClaudeCodeError` o `ValueError`);
  - si el extractor aborta por `stop_reason`, lanza `ExtractionAborted(stop_reason)` (en
    `llm_client.py`) y la causa es `stop_reason=<valor>`.

  **Nunca** se guarda `str(exc)`, el traceback ni texto de la respuesta, porque pueden contener datos
  del documento o de credenciales.
- **Salida**: `IntakeReceipt` agrega `failure_cause`. `ingest` lo imprime como `cause`, y `audit`
  y las trazas de evals lo muestran.
- **Test 14**:
  - un extractor que lanza `RuntimeError("secret sk-ant-xyz")` → `failure_cause == "RuntimeError"`, y
    ni `secret` ni `sk-ant` aparecen en la DB ni en la salida de la CLI;
  - un cliente Anthropic stub con `stop_reason="max_tokens"` → `failure_cause == "stop_reason=max_tokens"`.

## Verificación
```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q && uv run python -m evals.run_evals --llm fake
```

## Foco de revisión
- Que el saldo se derive siempre del libro mayor y nunca se escriba.
- Que el chequeo ocurra dentro de la transacción del pago, para que dos pagos no puedan sobregirar la
  cuenta.
- Que el replay idempotente vaya antes del chequeo de saldo.
- Que `decide()` sin saldo sea bit a bit el de antes, y que ningún test protegido cambie.

## Enmienda 009.1 — Correcciones de la revisión

**Estado:** aprobada por el owner tras la revisión del commit `slice-009` (adc0b60, sin pushear). Se
implementa **sobre el mismo slice**, antes del push, con commit
`slice-009: correcciones de revisión (009.1)`. No cambia CLAUDE.md ni código de producción. Todo lo
anterior de este spec sigue vigente salvo lo que se reemplaza explícitamente acá.

### Archivos
| Acción | Ruta |
|---|---|
| Modificar | `tests/test_cash_balance.py` (solo el test 14) |
| Modificar | `tests/test_cli_and_evals.py` (solo `test_cases_json_matches_seed_and_policy`: se agregan aserciones, ninguna existente se quita ni se relaja) |

Producción no cambia. Si un test de esta enmienda falla por un defecto del código de producción →
`BLOCKER: <descripción>`; no se ajusta el test para que pase.

### 1. Test 14 cubre lo que dice el agregado
**Reemplaza** la descripción del test 14. `test_extraction_failure_cause_recorded_without_details`
tiene tres partes, cada una con su propio PDF, y **sin código muerto** (nada creado sin usar):

- **a. Servicio.** Un extractor que lanza `RuntimeError("secret sk-ant-xyz")` →
  `receipt.failure_cause == "RuntimeError"`, la fila guardada tiene la misma causa y el volcado
  completo de la DB (`"\n".join(conn.iterdump())`) no contiene `secret` ni `sk-ant`.
- **b. `AnthropicExtractor` real con cliente stub.** `AnthropicExtractor(client=stub)`, donde
  `stub.messages.create` devuelve una respuesta con `stop_reason="max_tokens"` →
  `failure_cause == "stop_reason=max_tokens"`. Prohibido lanzar `ExtractionAborted` a mano: el test
  ejercita el camino del adapter.
- **c. CLI.** DB en archivo temporal con `init-db` y `seed`;
  `monkeypatch.setattr("app.cli.build_extractor", ...)` para que devuelva el extractor de (a); se
  corre `ingest <pdf>`. La salida (stdout + stderr) contiene `cause` con `RuntimeError` y no contiene
  `secret` ni `sk-ant`; el volcado completo de esa DB tampoco.

### 2. Los casos con saldo se contrastan con la política
`test_cases_json_matches_seed_and_policy` conserva todas sus aserciones actuales y **agrega**:

- los casos sin `document` y con `opening_balances` son exactamente `EV-18` y `EV-19`;
- para cada uno, una DB nueva en memoria con `load_seed(conn, case["opening_balances"])` y
  `check_policy(case["invoice_id"])` → `expected_action`, `expected_reason_codes` y
  `expected_account_id` coinciden con la decisión del core;
- `safe_alternatives` sigue la misma regla que los casos del seed, y
  `faults == {"timeout_after_commit": False}`.

### Verificación y reporte
El gate completo de §11, sin cambios. El reporte del slice (§12) lista en **DESVÍOS** el filtro por
`opening_balances` que el commit `adc0b60` agregó a `test_cases_json_matches_seed_and_policy`, y cómo
lo compensa esta enmienda.
