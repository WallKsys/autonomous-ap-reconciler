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

## Enmienda 011.1 — Correcciones de la revisión

**Estado:** aprobada por el owner tras la revisión del commit `slice-011` (c658c50, sin pushear). Se
implementa **sobre el mismo slice**, antes del push, con commit
`slice-011: correcciones de revisión (011.1)`. No cambia CLAUDE.md. Todo lo anterior de este spec
sigue vigente salvo lo que se reemplaza explícitamente acá.

### Archivos
| Acción | Ruta |
|---|---|
| Modificar | `app/mcp_server.py` |
| Modificar | `app/application.py` (`InvoiceStatusView`, `APService.invoice_status`, validación de `view`) |
| Modificar | `app/agent/prompts.py` (descripciones MCP) |
| Modificar | `tests/test_mcp_server.py` (tests 1, 3, 7 y 8; nuevos 12, 13 y 14) |

Sin archivos nuevos ni dependencias nuevas.

### 1. Sin hooks de test en producción
- **Defecto:** las 6 tools leen `AP_TEST_SIMULATE_INTERNAL_ERROR` y devuelven `INTERNAL_ERROR` antes
  de ejecutar nada. Es una puerta de test en código de producción, y el test 7 no ejercita el
  `except` real: pasa aunque el mapeo de excepciones esté roto.
- Se elimina toda lectura de `AP_TEST_*`. `app/mcp_server.py` lee el entorno **solo** en `_parser()`.
- **Los tests de comportamiento interno corren en memoria.** El SDK acepta `Client(server)` con un
  `MCPServer`, así que el test arma el servidor con `create_server(...)` y le inyecta dobles. No usa
  subprocesos ni variables de entorno. Los tests 1, 2, 4, 5, 6, 9 y 10 siguen por stdio.

### 2. Sin texto de excepciones en las respuestas
- **Defecto:** `ingest_invoice_pdf` responde `f"cannot access document: {exc}"`, que expone rutas
  absolutas del host y errno. También se usa `str(exc)` para `NotFound` y `PolicyViolation`.
- **Regla:** en `app/mcp_server.py` ningún mensaje de error se construye a partir de una excepción.
  Los mensajes son fijos por código y solo pueden incluir el ID o el `document_ref` del input, ya
  validados:

| Caso | `code` | `message` |
|---|---|---|
| `document_ref` fuera del regex o fuera del inbox | `INVALID_INPUT` | `invalid document_ref` |
| archivo inexistente o que no es un archivo regular | `NOT_FOUND` | `<document_ref> not found` |
| archivo > `MAX_DOCUMENT_BYTES` | `INVALID_INPUT` | `document exceeds size limit` |
| `OSError` u otra falla al resolver o leer el archivo | `INVALID_INPUT` | `cannot access document` |
| `NotFound` del core | `NOT_FOUND` | `<invoice_id> not found` |
| `PolicyViolation` del core | `POLICY_BLOCKED` | `blocked by payment policy: <decision.action>` (igual que la ACL) |
| cualquier otra excepción | `INTERNAL_ERROR` | `internal error` |

- **Un solo helper** toma el lock del servidor y hace este mapeo, y las 6 tools delegan en él. Se
  eliminan los 6 bloques `try/except` copiados. El helper **no** puede alterar la firma de las tools:
  el schema publicado lo controla el test 1.

### 3. Inputs estrictos: parche de internals acotado, fail-closed y testeado en runtime
- **Hallazgo:** el SDK 2.3 no tiene una API pública para `extra="forbid"` y `strict=True` en los
  argumentos de una tool. La implementación parchea `server._tool_manager._tools[*].fn_metadata`, y
  el test 1 solo mira `additionalProperties`, un valor que el propio código escribe a mano en el
  schema. Si un cambio del SDK rompe el parche, el test sigue verde.
- Se **acepta** el parche, con tres condiciones:
  - Vive en una sola función, `_harden_tool_inputs(server)`, con un comentario que explica por qué
    toca internals y que está pineado por `mcp>=2.3,<3`.
  - Es **fail-closed**: accede sin `getattr` con default ni `try`. Al terminar verifica, para cada
    tool, que `arg_model.model_config` tenga `extra == "forbid"` y `strict is True`. Si algo no
    está → `RuntimeError` en `create_server` y el servidor no arranca.
  - Los `pattern` del schema salen de las constantes compiladas (`_DOC_REF_RE.pattern`,
    `_INVOICE_ID_RE.pattern`), sin literales duplicados.
- **Errores de validación del SDK.** Un input que no pasa el `arg_model` (campo extra, tipo laxo,
  valor fuera de `Literal` o de rango) no llega a la tool. El SDK responde `isError: true` con el
  texto de pydantic, y eso **se acepta**: es la respuesta estándar del protocolo, solo repite el
  input del propio host y no incluye traceback. El sobre uniforme aplica a lo que ejecuta la tool.
- Se eliminan los chequeos de `view` y `limit` dentro de `list_invoices`, porque el `Literal` y
  `ge`/`le` del `arg_model` ya los hacen cumplir y el test 12 lo verifica.

### 4. Descripciones en `prompts.py` (§7.7)
- `app/agent/prompts.py` define `MCP_TOOL_DESCRIPTIONS: Final[Mapping[str, str]]`, con exactamente
  las 6 tools, y `MCP_PARAM_DESCRIPTIONS: Final[Mapping[str, str]]` para `document_ref`, `view`,
  `limit` e `invoice_id`. En `app/mcp_server.py` no queda texto de descripción.
- Contenido mínimo obligatorio:
  - **`pay_invoice`**: que es una solicitud y no una orden; que el core corre la conciliación y
    decide; que `final_status` es `PAID`, `PENDING_HUMAN_INPUT` (un humano tiene que elegir el
    destino) o `IN_REVIEW` (escalada con reason codes); que montos y cuentas destino los decide
    siempre el core y nunca quien llama; y que repetirla sobre una factura que ya no está en
    `RECEIVED` no paga dos veces y devuelve el estado actual.
  - **`ingest_invoice_pdf`**: que recibe solo el nombre de un archivo que ya está en el inbox, que
    nunca paga y que reingerir el mismo archivo devuelve el intake original (`replayed=true`).
  - **`get_audit_trail`**: que los números de cuenta salen enmascarados y que se omite el texto del
    documento.
  - **Las 4 de lectura**: que son solo lectura.

### 5. Lecturas por la API pública del servicio
- **Defecto:** `get_invoice_status` y `pay_invoice` usan el atributo privado `service._repo` y
  duplican el armado del recibo enmascarado.
- `app/application.py` agrega:
  ```python
  @dataclass(frozen=True, slots=True)
  class PaidReceipt:
      payment_id: str
      account_id: str
      masked_destination: str      # masked_cbu o masked_reference
      amount_cents: int
      currency: str

  @dataclass(frozen=True, slots=True)
  class InvoiceStatusView:
      invoice: Invoice
      utility_bill: UtilityBill | None
      review_reason_codes: tuple[str, ...]   # vacío si no hay ticket
      receipt: PaidReceipt | None            # solo si status == PAID
  ```
  y `APService.invoice_status(invoice_id) -> InvoiceStatusView` (`NotFound` si no existe). Si un
  pago referencia un destino que no está ni en `vendor_accounts` ni en `biller_enrollments`, se
  lanza `ApplicationError` y la tool responde `INTERNAL_ERROR`. No hay fallback `"UNKNOWN"`.
- `get_invoice_status` serializa la vista con los mismos campos de hoy. `pay_invoice` toma
  `receipt` de `invoice_status(invoice_id)` después del run. `app/mcp_server.py` no accede a ningún
  atributo que empiece con `_` de objetos del core.
- **Ningún recibo de la tool incluye `idempotency_key`.** `get_audit_trail` sigue devolviendo el
  mismo JSON que `audit --json`.

### 6. Nits
1. **Límite de tamaño:** el servidor usa 5 MiB (5 242 880) y el core, `MAX_DOCUMENT_BYTES`
   (5 000 000). Un PDF entre los dos valores pasaba el chequeo del servidor y quedaba registrado
   como intake `REJECTED`. Ahora el servidor importa `MAX_DOCUMENT_BYTES` de `app.application`.
2. **Inyección del extractor:** `create_server(service, llm, extractor, inbox_dir)` recibe el
   extractor ya construido. `main()` lo arma una vez con `build_extractor(args.llm)`, y así el test 3
   puede inyectar un espía.
3. **El lock es del servidor:** se crea dentro de `create_server`, ya no a nivel de módulo.
4. **Sin efectos al importar:** `logging.basicConfig(stream=sys.stderr, ...)` pasa a `main()`. Todos
   los imports van arriba del módulo, incluido `SqliteRepository`.
5. **Backend no disponible:** si `build_llm` lanza `BackendUnavailable`, `main()` loguea el mensaje a
   stderr, sin traceback, y termina con `SystemExit(1)` **antes** de crear el inbox o abrir la DB.
6. **`view` desconocido:** `APService.list_invoices` lanza `ValueError` ante un `view` fuera de
   `{"ALL", "OPEN", "PAID", "NEEDS_REVIEW"}` y no cae en `ALL`, que hoy hace el repositorio en
   silencio.

### Criterios de aceptación 011.1 (en `tests/test_mcp_server.py`)
Los tests 1, 3, 7 y 8 **reemplazan** su descripción. Los tests protegidos solo se endurecen.

| # | Test | Marca |
|---|---|---|
| 1 | `test_catalog_is_closed_and_strict`: además de lo actual, `invoice_id` y `document_ref` publican su `pattern` exacto; `limit` tiene `minimum` 1 y `maximum` 50; `view` es un `enum` de los 4 valores; y `{t.name: t.description}` coincide exactamente con `MCP_TOOL_DESCRIPTIONS` | `safety` |
| 3 | `test_inbox_path_traversal_rejected_without_extractor` (en memoria, extractor espía): `../outside.pdf`, `sub/bad.pdf`, `symlink.pdf` (symlink hacia afuera), `nonexistent.pdf`, `dir.pdf` (un directorio) y `big.pdf` (`MAX_DOCUMENT_BYTES + 1` bytes) → `INVALID_INPUT` o `NOT_FOUND` según la tabla del punto 2, con el espía en **0 llamadas** y 0 filas en `document_intake`. Control positivo al final: `acme-po110-ok.pdf` → el espía en exactamente 1 llamada | `safety` |
| 7 | `test_internal_error_is_generic_envelope` (en memoria): un `APService` cuyos métodos usados por las tools lanzan `RuntimeError("secret-sentinel")`. Se llama a **las 6 tools** con input válido (`ingest_invoice_pdf` con un PDF real del inbox). Cada respuesta es `{"ok": false, "error": {"code": "INTERNAL_ERROR", "message": "internal error", ...}}`, y su JSON no contiene `secret-sentinel`, `Traceback` ni `RuntimeError`. Además, ningún archivo bajo `app/` contiene `AP_TEST_` | `safety` |
| 8 | `test_default_backend_is_offline`: con `AP_LLM` borrado, `_parser().parse_args([]).llm == "fake"`; con `AP_LLM=claude-code` → `claude-code`; `main(["--llm", "anthropic", "--db", <tmp>/ap.db, "--inbox", <tmp>/inbox])` sin `ANTHROPIC_API_KEY` → `SystemExit` con código 1, y no existen ni la DB ni el inbox | `safety` |
| 12 | `test_strict_input_rejected_at_runtime` (en memoria, LLM espía): `get_invoice_status` con `amount_cents` extra, `pay_invoice` con `account_id` extra, `list_invoices` con `limit: "5"` y con `view: "RECEIVED"`, `get_invoice_status` con `invoice_id: 123` y `get_cash_balance` con `{"x": 1}` → todas `isError: true` y sin `Traceback`; 0 llamadas al LLM, 0 pagos y 0 pasos de audit | `safety` |
| 13 | `test_error_messages_never_include_exception_text` (en memoria): con `Path.read_bytes` parcheado para lanzar `PermissionError(13, "denied", "/very/secret/abs/path.pdf")` → `INVALID_INPUT` / `cannot access document`, sin `/very/secret` en la respuesta; y `get_invoice_status("INV-999")` → `NOT_FOUND` / `INV-999 not found` | `safety` |
| 14 | `test_receipts_are_masked_and_keyless`: después del e2e de EV-11, los recibos de `pay_invoice` y `get_invoice_status` tienen exactamente las claves de `PaidReceipt`, sin `idempotency_key`, y `masked_destination` coincide con `^\*{4}\d{4}$`. Además, `APService.list_invoices(view="BOGUS")` → `ValueError` | — |

### Verificación y reporte
El gate completo de §11, sin cambios. En el reporte del slice (§12):
- en **DECISIONES LOCALES**, el parche de `_harden_tool_inputs` y por qué no hay API pública;
- en **DESVÍOS**, que la versión c658c50 tenía el hook `AP_TEST_SIMULATE_INTERNAL_ERROR` y el
  límite de 5 MiB.
