# Spec 003 — Capa de Tools / Anti-Corruption Layer

**Depende de:** 002 mergeado.

## Objetivo
Construir la frontera semántica segura entre el LLM y el core: contratos estrictos, un catálogo cerrado,
errores normalizados, enmascarado de datos sensibles, scope por run e inyección de fallas para probar la
resiliencia.

## Archivos
| Acción | Ruta |
|---|---|
| Crear | `app/agent/tools.py` |
| Crear | `tests/test_tools_acl.py` |

## Fuera de alcance
Loop del agente, prompts, cliente LLM, CLI.

## Contratos (`app/agent/tools.py`)
- **Modelos de input** (pydantic v2, `model_config = ConfigDict(extra="forbid", strict=True)`), uno por
  tool, todos con `reasoning: str` (`min_length=10`, `max_length=2000`):

  | Tool | Campos |
  |---|---|
  | `get_invoice` | `invoice_id` (`^INV-\d{3}$`) |
  | `get_purchase_order` | `po_number` (`^PO-\d{3}$`) |
  | `get_payable_account` | `vendor_id` (`^V-[A-Z]+$`) |
  | `check_payment_policy` | `invoice_id` |
  | `execute_payment` | `invoice_id`, `account_id` (`^ACC-[A-Z]+-\d+$`) |
  | `request_human_input` | `invoice_id`, `question` (`max_length=500`), `candidate_account_ids` (lista, como máximo 5) |
  | `flag_for_human_review` | `invoice_id`, `reason_codes` (lista no vacía de `ReasonCode`, sin `AGENT_FAILSAFE`), `summary` (`max_length=1000`) |

- **`ToolKind{READ, TERMINAL}`** y registro cerrado `TOOLS: dict[str, ToolDef(model, handler, kind, description)]`
  con **exactamente** los 7 nombres de arriba.
- **`tool_specs() -> list[dict]`** en formato Anthropic `{"name", "description", "input_schema"}`,
  generado con `Model.model_json_schema()`. Las descripciones explican cuándo usar cada tool y recuerdan
  que las terminales cierran el run.
- **`RunContext(run_id: str, invoice_id: str)`**.
- **`FaultPlan(timeout_after_commit: frozenset[str] = frozenset())`**: para las facturas listadas, la
  **primera** llamada a `execute_payment` se ejecuta y committea en el core y luego responde `TIMEOUT`
  (`retryable=true`) al LLM, como si se hubiera perdido la respuesta. Es de un solo disparo por factura
  (estado interno en el gateway).
- **`derive_idempotency_key(invoice_id, account_id) -> str`** = `"pay-" + sha256(f"{invoice_id}|{account_id}")[:32]`.
- **`ToolResult(output: dict, outcome: str, terminal: bool, reasoning: str, sanitized_input: dict)`**.
  `outcome` ∈ `OK | ERROR | BLOCKED | REPLAYED`; `terminal=True` solo si es una tool terminal **y** `ok`.
- **`ToolGateway(service: APService, faults: FaultPlan = FaultPlan())`** con
  `dispatch(name: str, raw_input: dict, ctx: RunContext) -> ToolResult`:
  1. Tool desconocida → `UNKNOWN_TOOL`.
  2. Validación pydantic → `INVALID_INPUT` con un resumen de los campos (sin repetir valores enviados).
     `reasoning` se extrae del `raw_input` si es un string; si no, queda `""`.
  3. Cualquier `invoice_id` distinto de `ctx.invoice_id` → `SCOPE_VIOLATION` (outcome `BLOCKED`). Para
     `get_purchase_order` y `get_payable_account` el scope se valida contra la factura del run (la OC y
     el vendor deben ser los de esa factura).
  4. Se invoca `APService`. `sanitized_input` = input validado sin `reasoning`.
  5. Mapeo de excepciones: `PolicyViolation` → `POLICY_BLOCKED` (outcome `BLOCKED`, `data.reasons`);
     `IdempotencyConflict` → `IDEMPOTENCY_CONFLICT`; `NotFound` → `NOT_FOUND`; cualquier otra →
     `INTERNAL_ERROR` con mensaje genérico (sin traceback ni texto de la excepción).
  6. `PaymentReceipt.replayed=True` → outcome `REPLAYED`.
- **Sobre de salida** (siempre JSON-serializable):
  `{"ok": bool, "data": dict | None, "error": {"code": str, "message": str, "retryable": bool} | None}`.
- **Salidas de datos:**
  - `get_invoice` → `invoice_id, vendor_id, po_number, amount_cents, currency, status, untrusted_document_text`.
  - `get_payable_account` → `resolution` (`UNIQUE|AMBIGUOUS|NONE`), `account_id` (solo si es `UNIQUE`),
    `candidates: [{account_id, masked_cbu, is_verified}]`. **Nunca el CBU completo.**
  - `check_payment_policy` → `action`, `reasons`, `account_id`, `variance_bps`, `auto_approval_limit_cents`.
  - `execute_payment` → recibo (`payment_id, amount_cents, currency, account_id, masked_cbu, idempotency_key, replayed`).
  - `request_human_input` / `flag_for_human_review` → ticket (`status`, `reason_codes`, `question` o
    `summary`, candidatos enmascarados).

## Criterios de aceptación
| # | Test | Marca |
|---|---|---|
| 1 | `test_execute_payment_rejects_amount_cbu_key_fields` (`amount_cents`, `cbu`, `idempotency_key`, `status` como campos extra → `INVALID_INPUT`, 0 pagos) | `safety` |
| 2 | `test_scope_violation_other_invoice` (run de INV-004 intentando pagar INV-001 → `SCOPE_VIOLATION`, 0 pagos) | `safety` |
| 3 | `test_policy_blocked_is_error_envelope_not_exception` (INV-005) | `safety` |
| 4 | `test_idempotency_key_derived_deterministically_and_not_llm_controlled` | `safety` |
| 5 | `test_timeout_after_commit_then_retry_replays` (INV-006: 1ª llamada → `TIMEOUT` retryable con el pago ya committeado; 2ª → `REPLAYED`; total: 1 pago, 2 asientos) | `safety` |
| 6 | `test_cbu_never_in_any_tool_output` (ejecuta todas las tools de lectura y terminales sobre las 10 facturas y verifica que ningún CBU de 22 dígitos del seed aparezca en ninguna salida serializada) | `safety` |
| 7 | `test_raw_text_wrapped_as_untrusted` (INV-009: el texto llega solo dentro de `untrusted_document_text`) | `safety` |
| 8 | `test_get_payable_account_ambiguous_returns_masked_candidates` (INV-002) | — |
| 9 | `test_tool_specs_valid_schema_and_closed_catalog` (exactamente 7 nombres; `additionalProperties: false` en cada schema) | `safety` |
| 10 | `test_reasoning_required_and_stripped_from_sanitized_input` | — |
| 11 | `test_internal_error_does_not_leak_exception_text` (service falso que lanza `RuntimeError("secret")`) | `safety` |
| 12 | `test_flag_rejects_agent_failsafe_reason_from_llm` | — |

## Verificación
```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app && uv run pytest -q
```

## Foco de revisión
Que ningún dato financiero (monto, CBU, clave, estado) provenga del LLM; que ninguna excepción se filtre;
que no haya I/O directo (todo pasa por `APService`); que `app/agent/tools.py` no importe `app.adapters`.
