# Spec 001 — Dominio puro y guardas de arquitectura

**Depende de:** nada (primer slice). Leer `CLAUDE.md` completo antes de empezar.

## Objetivo
Construir las reglas financieras deterministas y testeadas (`app/domain.py`), junto con las guardas
automáticas que protegen la arquitectura durante el resto del proyecto (`tests/test_architecture.py`).

## Archivos
| Acción | Ruta |
|---|---|
| Modificar | `pyproject.toml` (ver "Ajustes del proyecto uv") |
| Eliminar | `src/autonomous_ap_reconciler/__init__.py` y el directorio `src/` (scaffold de `uv init`) |
| Crear | `.gitignore` (`.venv/`, `__pycache__/`, `*.db`, `.mypy_cache/`, `.ruff_cache/`, `.pytest_cache/`, `evals/report.json`, `.idea/`) |
| Crear (vacíos) | `app/__init__.py`, `app/adapters/__init__.py`, `app/agent/__init__.py`, `evals/__init__.py` |
| Crear | `app/domain.py` |
| Crear | `tests/conftest.py` (mínimo; las fixtures de DB llegan en 002) |
| Crear | `tests/test_domain.py` |
| Crear | `tests/test_architecture.py` — **PROTEGIDO** desde que se mergea este slice |

### Ajustes del proyecto `uv` (`pyproject.toml`)
1. Eliminar `[project.scripts]` (apunta al scaffold que se borra).
2. Configurar el build backend para el layout `app/` en la raíz:
   ```toml
   [tool.uv.build-backend]
   module-name = "app"
   module-root = ""
   ```
3. Dependencias dev: `uv add --dev ruff mypy` (`pytest` ya está). No tocar `uv.lock` a mano.
4. Mantener `pydantic` y `anthropic` en `[project].dependencies`; ajustar `pydantic` a `>=2.7,<3`
   vía `uv add "pydantic>=2.7,<3"`.
5. Agregar configuración:
   ```toml
   [tool.pytest.ini_options]
   testpaths = ["tests"]
   pythonpath = ["."]
   markers = ["safety: guardas de seguridad financiera (tests protegidos)"]

   [tool.ruff]
   target-version = "py312"
   line-length = 100

   [tool.ruff.lint]
   select = ["E", "F", "I", "B", "UP", "S", "RUF"]

   [tool.ruff.lint.per-file-ignores]
   "tests/**" = ["S101"]

   [tool.mypy]
   strict = true
   python_version = "3.12"
   ```
6. `description` del proyecto: `"Autonomous AP reconciliation & payment agent (PoC)"`.

## Fuera de alcance
SQL, pydantic, LLM, CLI. `app/domain.py` no importa nada que no sea stdlib.

## Contratos (`app/domain.py`)
- **Constantes:** `SUPPORTED_CURRENCY = "USD"`, `AUTO_APPROVAL_LIMIT_CENTS = 500_000`,
  `VARIANCE_TOLERANCE_BPS = 200`.
- **`Money(cents: int, currency: str)`** — `frozen`, `slots`. Rechaza (`ValueError`): `bool`, no-`int`,
  `cents <= 0` y monedas que no sean 3 letras ASCII mayúsculas.
- **Enums (`StrEnum`):**
  - `InvoiceStatus{RECEIVED, PAID, PENDING_HUMAN_INPUT, IN_REVIEW}`
  - `Action{PAY, REQUEST_HUMAN_INPUT, ESCALATE, ALREADY_PAID}`
  - `ResolutionKind{UNIQUE, AMBIGUOUS, NONE}`
  - `ReasonCode{PO_NOT_FOUND, PO_VENDOR_MISMATCH, PO_NOT_OPEN, CURRENCY_MISMATCH, CURRENCY_NOT_SUPPORTED, AMOUNT_OVER_AUTO_LIMIT, AMOUNT_VARIANCE_OVER_TOLERANCE, ACCOUNT_AMBIGUOUS, NO_VERIFIED_ACCOUNT, INVOICE_NOT_PAYABLE, AGENT_FAILSAFE}`
- **Entidades (`frozen`, `slots`):**
  - `Invoice(invoice_id, vendor_id, po_number: str | None, amount: Money, status: InvoiceStatus, raw_text: str | None)`
  - `PurchaseOrder(po_number, vendor_id, amount: Money, is_open: bool)`
  - `VendorAccount(account_id, vendor_id, cbu: str, is_verified: bool)` con la propiedad `masked_cbu -> "****" + cbu[-4:]`.
- **`AccountResolution(kind, account_id: str | None, candidate_ids: tuple[str, ...])`**
- **`resolve_payable_account(vendor_id, accounts) -> AccountResolution`**: considera solo las cuentas
  del `vendor_id` dado y con `is_verified=True`. 1 → `UNIQUE` (con `account_id`); más de 1 → `AMBIGUOUS`
  (`candidate_ids` ordenados); 0 → `NONE`.
- **`Decision(action, reasons: tuple[ReasonCode, ...], account_id: str | None, variance_bps: int | None)`**
- **`decide(invoice, po: PurchaseOrder | None, resolution) -> Decision`**:
  - `invoice.status == PAID` → `ALREADY_PAID`.
  - Otro estado distinto de `RECEIVED` → `ESCALATE` con `INVOICE_NOT_PAYABLE`.
  - Razones de escalado (se juntan **todas**): `po is None` → `PO_NOT_FOUND`; vendor distinto →
    `PO_VENDOR_MISMATCH`; OC cerrada → `PO_NOT_OPEN`; moneda de factura ≠ `USD` →
    `CURRENCY_NOT_SUPPORTED`; moneda factura ≠ moneda OC → `CURRENCY_MISMATCH`;
    `cents > AUTO_APPROVAL_LIMIT_CENTS` → `AMOUNT_OVER_AUTO_LIMIT`;
    `inv * 10_000 > po * (10_000 + VARIANCE_TOLERANCE_BPS)` → `AMOUNT_VARIANCE_OVER_TOLERANCE`.
  - Razones de consulta humana: `AMBIGUOUS` → `ACCOUNT_AMBIGUOUS`; `NONE` → `NO_VERIFIED_ACCOUNT`.
  - Precedencia: `ALREADY_PAID > ESCALATE > REQUEST_HUMAN_INPUT > PAY`. `reasons` incluye las razones de
    escalado **y** las de consulta. `account_id` solo se completa cuando `action == PAY`.
  - `variance_bps = (inv - po) * 10_000 // po` cuando hay OC en la misma moneda; si no, `None`.
- **`transition(current, target) -> InvoiceStatus`**: solo se permite
  `RECEIVED → {PAID, PENDING_HUMAN_INPUT, IN_REVIEW}`; cualquier otra combinación → `InvalidTransition`.
- **Errores:** `DomainError(Exception)`, `PolicyViolation(DomainError)` (con atributo `decision`),
  `InvalidTransition(DomainError)`.

## Criterios de aceptación
| # | Test | Marca |
|---|---|---|
| 1 | `test_decide_matrix` (parametrizado): monto igual → PAY; 1,020.00 vs OC 1,000.00 → PAY; 1,020.01 → ESCALATE/`AMOUNT_VARIANCE_OVER_TOLERANCE`; 5,000.00 = OC → PAY; 5,000.01 = OC → ESCALATE/`AMOUNT_OVER_AUTO_LIMIT`; factura menor que OC → PAY; OC `None` → ESCALATE/`PO_NOT_FOUND`; OC de otro vendor → `PO_VENDOR_MISMATCH`; OC cerrada → `PO_NOT_OPEN`; EUR → `CURRENCY_NOT_SUPPORTED`; `AMBIGUOUS` → REQUEST_HUMAN_INPUT/`ACCOUNT_AMBIGUOUS`; `NONE` → REQUEST_HUMAN_INPUT/`NO_VERIFIED_ACCOUNT`; status `PAID` → ALREADY_PAID; status `IN_REVIEW` → ESCALATE/`INVOICE_NOT_PAYABLE` | `safety` |
| 2 | `test_escalation_beats_ambiguity`: monto sobre el límite **y** cuenta ambigua → ESCALATE con ambas razones | `safety` |
| 3 | `test_decide_pay_sets_account_id_only_when_pay` | `safety` |
| 4 | `test_variance_bps_integer_math` (INV 1,050.00 vs PO 1,000.00 → 500) | — |
| 5 | `test_resolve_account_counts_only_verified` (incluye cuentas de otro vendor que deben ignorarse) | `safety` |
| 6 | `test_transitions_from_terminal_states_rejected` | `safety` |
| 7 | `test_money_rejects_float_bool_nonpositive_bad_currency` | `safety` |
| 8 | `test_masked_cbu_shows_last4_only` | — |
| 9 | `tests/test_architecture.py` (ver abajo), cada regla es un test separado | `safety` |

### Reglas de `tests/test_architecture.py` (AST, sin dependencias externas)
- **A1 `test_import_matrix`** — recorre `ast.Import`/`ast.ImportFrom` de cada módulo y aplica la tabla de
  §2 de `CLAUDE.md` (incluye imports relativos resueltos y la prohibición de `pydantic` en `domain` y
  `application`).
- **A2 `test_closed_file_tree`** — lista cerrada de archivos permitidos bajo `app/` y `evals/`:
  `app/__init__.py, app/domain.py, app/application.py, app/cli.py, app/adapters/__init__.py,
  app/adapters/schema.sql, app/adapters/seed.sql, app/adapters/sqlite_repo.py,
  app/adapters/llm_client.py, app/agent/__init__.py, app/agent/tools.py, app/agent/orchestrator.py,
  app/agent/prompts.py, evals/__init__.py, evals/cases.json, evals/run_evals.py`. Ignora `__pycache__`.
  Falla si aparece cualquier otro archivo, si hay más de 15 archivos no vacíos (excluyendo
  `__init__.py` vacíos) o si algún `__init__.py` no está vacío.
- **A3 `test_sql_is_parameterized`** — en `app/adapters/sqlite_repo.py`, el primer argumento de toda
  llamada `.execute`, `.executemany` y `.executescript` es un literal `str` o un `Name` que refiere a una
  constante de módulo asignada a un literal `str`, o una lectura del archivo `.sql` del paquete. Nunca
  `JoinedStr`, `BinOp` ni `Call(...format)`.
- **A4 `test_no_float_in_money_layers`** — en `app/domain.py` y `app/application.py` no aparece el `Name`
  `float` ni ningún literal `float`.
- **A5 `test_sql_only_in_repo`** — ningún literal `str` que empiece (ignorando espacios y mayúsculas) con
  `SELECT`, `INSERT`, `UPDATE`, `DELETE`, `CREATE` o `PRAGMA` fuera de `app/adapters/sqlite_repo.py`.
- **A6 `test_no_print_outside_entrypoints`** — `print(` solo en `app/cli.py` y `evals/run_evals.py`.

Las reglas sobre archivos que todavía no existen pasan trivialmente; no se debe modificar este archivo en
slices posteriores.

## Verificación
```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q tests/test_domain.py tests/test_architecture.py
```

## Foco de revisión
Aritmética entera, precedencia de decisiones, completitud de razones, `domain.py` sin dependencias, que
el test de arquitectura realmente falle ante una violación (el reporte debe mostrar una prueba manual de
falla de A1 y A3, revertida antes del commit) y que `uv run pytest` funcione sin el scaffold `src/`.
