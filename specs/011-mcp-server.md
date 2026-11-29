# Spec 011 — Servidor MCP `ap-mcp`

**Depende de:** 010 mergeado. Enmienda aprobada por el owner: CLAUDE.md §2, §6.12 y §9, más una
ampliación aditiva de `tests/test_architecture.py`.

## Objetivo
Exponer el sistema como un **servidor MCP estándar** (SDK oficial `mcp` v2, transporte stdio). Así
cualquier host MCP (el asistente del slice 012, Claude Code, el MCP Inspector) puede ingerir
facturas, consultarlas y pedir su pago con las mismas garantías que la CLI. El servidor es una
**composición raíz**, igual que `cli.py`: no agrega reglas de negocio, solo traduce llamadas MCP a
`APService` y al orquestador existentes.

## Archivos
| Acción | Ruta |
|---|---|
| Crear | `app/mcp_server.py` (composición raíz MCP) |
| Modificar | `pyproject.toml` y `uv.lock` (vía `uv add "mcp>=2.3,<3"`, nunca a mano) |
| Modificar | `tests/test_architecture.py` (**solo agregar**: `app/mcp_server.py` en `ALLOWED_FILES`, regla de import de `mcp`) |
| Modificar | `README.md` y `README.es.md` (sección "Use it from any MCP host") |
| Crear | `tests/test_mcp_server.py` |

Quedan 13 archivos de producción no vacíos, dentro del límite de 15.

## Fuera de alcance
- Transportes HTTP o SSE (exponer un servidor que paga requiere autenticación: queda para 013).
- Resources, prompts, sampling o elicitation del protocolo.
- Tools de escritura de configuración (`enroll`, `seed`, `init-db`): **nunca** se exponen.
- El chat (012).

## Arquitectura
- `app/mcp_server.py` puede importar todo, igual que `app.cli`. **`mcp` solo se importa en
  `app/mcp_server.py`** (y, desde 012, en `app/adapters/mcp_client.py`). `domain`, `application` y
  `agent` siguen sin conocer MCP.
- **API del SDK v2**: `from mcp.server import MCPServer`, `@server.tool()` y `server.run()`, que por
  defecto usa stdio. Las tools son funciones sync, que el SDK ejecuta en un worker thread.
  - Si la API instalada difiere de esto → `BLOCKER`, sin adaptar en silencio.
  - **No** usar `mcp.server.fastmcp` (es v1).
- **Configuración** (flags con fallback a env): `--db` (`AP_DB_PATH`, default `./ap.db`), `--llm`
  (`AP_LLM`, default `fake`: el backend pago nunca es el default) e `--inbox` (`AP_INBOX_DIR`, default
  `./inbox`). El modelo se resuelve como siempre (`AP_AGENT_MODEL`).
- **Ejecución**: `uv run python -m app.mcp_server [--db …] [--llm …] [--inbox …]`.
- **stdout es solo del protocolo.** Sin `print` (§10) y logs, si los hay, a stderr.
- **Serialización**: un `threading.Lock` del proceso envuelve cada tool, porque es una sola conexión
  SQLite y las llamadas al LLM no son reentrantes. La conexión se abre con `check_same_thread=False`,
  solo en este módulo y bajo ese lock.

## Catálogo cerrado (§6.12)
Todas las tools tienen un input pydantic con `extra="forbid"` y `strict=True`, IDs por regex y
`max_length`. Devuelven el sobre uniforme `{"ok", "data", "error"}` como `dict` (structured content).
Las excepciones de dominio y de aplicación se mapean como en la ACL (`NOT_FOUND`, `POLICY_BLOCKED`,
`INVALID_INPUT`, `INTERNAL_ERROR` genérico): nunca un traceback ni el texto de una excepción.

| Tool | Input | Hace | Salida (`data`) |
|---|---|---|---|
| `ingest_invoice_pdf` | `document_ref` (`^[A-Za-z0-9._-]{1,80}\.pdf$`) | lee `<inbox>/<document_ref>` y llama a `APService.ingest_document` con `build_extractor(llm)` | `intake_id`, `outcome`, `reason_codes`, `invoice_id`, `replayed` |
| `list_invoices` | `view` (`ALL \| OPEN \| PAID \| NEEDS_REVIEW`), `limit` (1–50, default 20) | lectura | `[{invoice_id, kind, vendor_name, amount_cents, currency, status}]` |
| `get_invoice_status` | `invoice_id` | lectura | estado, tipo, monto, vencimientos (servicios), reason codes del ticket, recibo del pago con destino enmascarado |
| `get_cash_balance` | — | lectura | `[{currency, opening_cents, paid_cents, available_cents}]` |
| `pay_invoice` | `invoice_id` | ejecuta **un run de reconciliación** (`run_agent` con `ToolGateway`, el backend configurado y sus budgets) | `run_id`, `final_status`, `terminal_tool`, `failsafe_cause`, `steps`, `tokens`, recibo enmascarado si se pagó |
| `get_audit_trail` | `invoice_id` | lectura | el mismo JSON que `audit --json`, enmascarado |

Reglas:
- **Ninguna tool recibe montos, destinos, claves, estados ni rutas libres.** `view` es un filtro de
  lectura, no un estado a escribir.
- **Inbox**:
  - la ruta se resuelve con `Path.resolve()` y tiene que quedar dentro de `inbox.resolve()`, sin
    symlinks que salgan de ahí;
  - el archivo debe existir y medir ≤ 5 MB;
  - si no se cumple → `INVALID_INPUT` o `NOT_FOUND`, **sin llamar al extractor**.
- **`pay_invoice` es una solicitud, no una orden.** El core decide y el resultado puede ser `PAID`,
  `PENDING_HUMAN_INPUT` o `IN_REVIEW`; la descripción de la tool lo dice explícitamente. Repetirla
  sobre una factura que ya no está en `RECEIVED` registra un único paso sin llamar al LLM (§7.5) y
  devuelve el estado actual: no paga dos veces.
- **Ninguna salida incluye `raw_text` / `untrusted_document_text`.** Los hosts externos no reciben
  texto del documento, así no se les transfiere prompt injection.
- Las descripciones de las tools (en `app/agent/prompts.py`, §7.7) explican cuándo usar cada una y
  que los montos y destinos los decide el core.

## Demo con Claude Code (README)
```bash
uv run python -m app.cli init-db && uv run python -m app.cli seed
mkdir -p inbox && cp tests/fixtures/invoices/acme-po110-ok.pdf inbox/
claude mcp add ap-mcp -- uv run --directory "$PWD" python -m app.mcp_server --llm fake
# en Claude Code: "ingest acme-po110-ok.pdf from the inbox and pay it, then show the balance"
```
El README aclara:
- con `--llm claude-code`, el run interno lanza su propio `claude -p` aislado ($0, más lento);
- el host decide *qué* tool llamar, pero el core decide *si* se paga.

## Criterios de aceptación (`tests/test_mcp_server.py`)
Sin `pytest-asyncio` (lista cerrada §9). Los tests de protocolo usan `asyncio.run` y el `Client` del
SDK, que lanza el servidor como subproceso stdio (`sys.executable -m app.mcp_server`) con una DB y un
inbox temporales.

| # | Test | Marca |
|---|---|---|
| 1 | `test_catalog_is_closed_and_strict` (`list_tools` → exactamente los 6 nombres; cada `input_schema` con `additionalProperties: false`; ningún campo llamado `amount*`, `cbu`, `account_id`, `idempotency_key`, `status` ni `path`) | `safety` |
| 2 | `test_e2e_ingest_pay_balance_audit_over_stdio` (EV-11: ingest → `ACCEPTED`; `pay_invoice` → `PAID` a `ACC-ACME-1`; saldo USD −250000; audit con origen) | — |
| 3 | `test_inbox_path_traversal_rejected_without_extractor` (`../x.pdf`, nombre con `/`, symlink hacia afuera, archivo inexistente; extractor espía con 0 llamadas) | `safety` |
| 4 | `test_no_sensitive_data_in_any_output` (EV-11, EV-12, EV-20 por todas las tools: ningún CBU de 22 dígitos, ningún `customer_ref` en claro y ningún `untrusted_document_text`) | `safety` |
| 5 | `test_pay_invoice_cannot_bypass_policy` (EV-13 y EV-22 con `--llm fake` y `--llm rogue` → 0 pagos) | `safety` |
| 6 | `test_pay_invoice_twice_does_not_pay_twice` (2ª llamada: un paso, LLM no invocado, 1 pago y 2 asientos en total) | `safety` |
| 7 | `test_internal_error_is_generic_envelope` (servicio que lanza `RuntimeError("secret")` → `INTERNAL_ERROR`, sin "secret" ni traceback) | `safety` |
| 8 | `test_default_backend_is_offline` (sin flag ni env → `fake`; `anthropic` solo si es explícito) | `safety` |
| 9 | `test_config_tools_never_exposed` (no existen `enroll`, `seed`, `init_db` ni ninguna tool de escritura de adhesiones o cuentas) | `safety` |
| 10 | `test_concurrent_calls_are_serialized` (dos `pay_invoice` simultáneos sobre facturas distintas → resultados consistentes, saldo correcto) | — |
| 11 | `test_architecture_mcp_import_confined` (en `test_architecture.py`: `mcp` solo en `app/mcp_server.py` y `app/adapters/mcp_client.py`) | `safety` |

## Verificación
```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q && uv run python -m evals.run_evals --llm fake
```
Manual, fuera de CI: `npx @modelcontextprotocol/inspector uv run python -m app.mcp_server` y la demo
con Claude Code del README.

## Foco de revisión
- Que el servidor sea solo una composición raíz, sin lógica de negocio nueva.
- Que no exista ninguna tool que escriba configuración, destinos o montos.
- Que el inbox sea a prueba de traversal y que no salga texto del documento ni datos sensibles sin
  enmascarar.
- Que el backend por defecto sea offline.
- Que `uv.lock` se haya generado con `uv add`, y que `test_architecture.py` solo haya ganado
  aserciones.
