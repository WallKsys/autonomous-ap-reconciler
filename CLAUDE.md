# CLAUDE.md — Constitución de `autonomous-ap-reconciler`

## 0. Propósito
PoC de grado producción y escala reducida: un agente LLM concilia facturas contra Órdenes de Compra (OC)
y paga a proveedores, protegido por un core transaccional determinista.

**Principio rector: el LLM propone, el core decide.** Ninguna garantía financiera (monto, cuenta destino,
unicidad del pago, umbrales) depende de que el LLM acierte. Ante cualquier duda, el sistema falla
cerrado: no paga y escala a un humano.

El repo debe poder recorrerse en 15 minutos. La compacidad es un requisito, no una preferencia.

## 1. Roles y reglas de trabajo
- **Claude**: planificador y revisor. Autor de `CLAUDE.md` y `specs/`.
- **Antigravity**: implementador. Ejecuta un slice por vez, en orden `001 → 014` (ver §14).
- **Owner humano**: único que aprueba cambios a esta constitución o a criterios de aceptación.

Reglas para el implementador:
1. Implementa **solo** el slice activo. No adelantes trabajo de slices futuros.
2. **No modifiques** `CLAUDE.md`, `specs/**` ni los criterios de aceptación. Si un criterio es imposible,
   ambiguo o contradictorio, detente y reporta `BLOCKER: <descripción>`; no lo reinterpretes.
3. **Tests protegidos**: `tests/test_architecture.py`, todo test marcado `@pytest.mark.safety` y los campos
   `expected_*` de `evals/cases.json` no se borran, no se saltan (`skip`, `xfail`, `-k` en CI) ni se
   debilitan una vez mergeados. Solo se agregan casos nuevos.
4. **TDD**: escribe primero los tests que lista el spec, confirma que fallan, luego implementa.
5. No agregues dependencias fuera de §9 ni archivos de producción fuera del árbol de §2.
6. Un slice está terminado solo cuando su comando de verificación pasa completo (ver §12).
7. Entorno gestionado **exclusivamente con `uv`**: dependencias con `uv add` / `uv add --dev`, ejecución
   con `uv run`. Prohibido `pip install` y editar `uv.lock` a mano.

## 2. Arquitectura (árbol cerrado)
```
app/domain.py                Reglas financieras puras (sin I/O, sin frameworks)
app/application.py           Puerto Repository + APService: casos de uso, transacciones, idempotencia, audit
app/adapters/schema.sql      DDL
app/adapters/seed.sql        Datos demo
app/adapters/sqlite_repo.py  Único lugar con SQL ejecutado
app/adapters/llm_client.py   AnthropicLLM + ClaudeCodeLLM + fakes deterministas
app/adapters/mcp_client.py   McpToolProvider + InboxAttachmentStore (spec 012)
app/agent/tools.py           ACL: contratos y gateway de tools
app/agent/orchestrator.py    Puerto LLMClient + loop agéntico + failsafe
app/agent/assistant.py       Asistente de chat: puertos, loop, scope, budgets, failsafe (spec 012)
app/agent/prompts.py         Único lugar con prompts
app/cli.py                   Composición raíz CLI
app/mcp_server.py            Composición raíz MCP (spec 011): servidor stdio `ap-mcp`
app/web.py                   Composición raíz HTTP (spec 013): web + API del chat
app/static/                  index.html, app.js, sw.js, manifest.webmanifest, icon.svg (spec 013)
app/telegram_bot.py          Composición raíz Telegram (spec 014): long polling + allowlist
evals/cases.json, evals/run_evals.py
```
Solo las composiciones raíz (`app/cli.py`, `app/mcp_server.py`, `app/web.py`, `app/telegram_bot.py`)
instancian adapters.
Los `__init__.py` de `app/`, `app/adapters/`, `app/agent/` y `evals/` existen y están vacíos.

Límite duro: **≤ 22 archivos de producción no vacíos** bajo `app/` y `evals/`. Fue 15 hasta spec 012;
spec 013 lo subió a 21 por la web y sus estáticos, y spec 014 a 22 por el bot de Telegram.
`test_architecture.py`
verifica que cada archivo exista en la lista permitida. Agrupa por cohesión: nada de un archivo por DTO,
excepción o interfaz.

### Dependencias permitidas (solo hacia adentro)
```
app.cli ──► app.adapters ──► app.agent ──► app.application ──► app.domain
```
| Módulo | Puede importar | Prohibido |
|---|---|---|
| `app.domain` | stdlib: `dataclasses`, `enum`, `typing`, `datetime`, `__future__` | cualquier `app.*`, `pydantic`, `sqlite3`, `anthropic`, I/O |
| `app.application` | `app.domain`, stdlib (`hashlib`, `json`, `contextlib`, `uuid`…) | `sqlite3`, `psycopg`, `pydantic`, `anthropic`, `app.agent`, `app.adapters`, `app.cli` |
| `app.agent` | `app.application`, `app.domain`, `pydantic`, stdlib | `sqlite3`, `psycopg`, `anthropic`, `app.adapters`, `app.cli` |
| `app.adapters` | todo lo anterior + `sqlite3`, `anthropic` | `app.cli` |
| `app.cli`, `app.mcp_server`, `app.web`, `app.telegram_bot`, `evals` | todo | — |

`adapters/llm_client.py` implementa el puerto `LLMClient` definido en `agent/orchestrator.py`;
`app.agent` jamás importa `app.adapters`. El paquete `mcp` solo se importa en `app/mcp_server.py` y,
desde spec 012, en `app/adapters/mcp_client.py`.

## 3. Reglas de dinero
- Todo monto es `int` en centavos (`amount_cents`). **Prohibido `float`** en `domain`, `application` y
  en el esquema SQL. El formateo a `1,234.56` ocurre solo en las composiciones raíz de los canales
  (`cli.py`, `web.py`, `telegram_bot.py`), siempre con `format_money` de `app/cli.py`.
- Monedas: facturas B2B solo en `USD`; facturas de servicios (spec 010) solo en `ARS`. Cualquier otra
  → `ESCALATE / CURRENCY_NOT_SUPPORTED`.
- Pago automático solo si `amount_cents <= 500_000` (5,000.00 USD).
- Servicios (spec 010): el monto debitado lo fija el core según el vencimiento vigente (1º o 2º;
  vencida → `ESCALATE / BILL_OVERDUE`). Es pagable solo si es ≤ `UTILITY_AUTO_APPROVAL_LIMIT_CENTS` y
  ≤ 150% del monto usual: el promedio de los últimos 3 pagos de la adhesión o, sin historial, el monto
  típico declarado al adherir. Todo con aritmética entera.
- Saldo (spec 009): todo pago sale de la cuenta operativa de su moneda. Pagable solo si
  `amount_cents <= available_cents`; si no → `ESCALATE / INSUFFICIENT_FUNDS`. Sin cuenta en esa
  moneda, el disponible es 0.
- Tolerancia contra OC: pagable solo si `invoice_cents * 10_000 <= po_cents * 10_200` (+2%, aritmética
  entera, sin porcentajes en coma flotante). Facturar por debajo de la OC está permitido.
- Las constantes viven solo en `domain.py`: `SUPPORTED_CURRENCY`, `AUTO_APPROVAL_LIMIT_CENTS`,
  `VARIANCE_TOLERANCE_BPS`, `UTILITY_CURRENCY`, `UTILITY_AUTO_APPROVAL_LIMIT_CENTS`,
  `UTILITY_USUAL_CAP_PCT`, `BILLING_UTC_OFFSET_HOURS`.

## 4. Reglas SQL y persistencia
1. SQL solo en `app/adapters/sqlite_repo.py` y `*.sql`.
2. 100% parametrizado con `?`. **Prohibido** construir sentencias con f-strings, `+`, `%` o `.format`
   (lo verifica `test_architecture.py`).
3. Cada conexión ejecuta `PRAGMA foreign_keys = ON`.
4. La escritura de un pago es **una sola transacción `BEGIN IMMEDIATE`**: insert en `payments` + 2 filas
   en `ledger_entries` + `invoices.status = 'PAID'`. Todo o nada.
5. `payments`, `ledger_entries`, `agent_audit_log` y `document_intake` son inmutables (triggers).
   Nunca `UPDATE`/`DELETE`.
6. Los constraints de la DB son la última línea de defensa, no la única: la aplicación valida antes, y si
   igual salta un `IntegrityError` en una carrera, relee y responde de forma idempotente.
7. Timestamps en UTC ISO-8601 vía `Clock` inyectado (determinismo en tests).
8. El saldo nunca se guarda ni se actualiza. Se deriva como `operating_accounts.opening_balance_cents`
   − Σ `ledger_entries` CASH CREDIT de esa moneda y se chequea dentro de la transacción del pago.
   `operating_accounts` es inmutable (triggers).

## 5. Idempotencia
1. Toda escritura con efecto financiero requiere `idempotency_key` en el contrato del core.
2. La clave la **deriva la ACL** de forma determinista: `"pay-" + sha256(f"{invoice_id}|{account_id}")[:32]`.
   El LLM nunca la genera ni la envía.
3. Misma clave + mismo `request_fingerprint` → devolver el recibo original con `replayed=true`, sin
   filas nuevas.
4. Misma clave + fingerprint distinto → `IdempotencyConflict` (nunca se sobrescribe).
5. Una factura se paga como máximo una vez (`UNIQUE(payments.invoice_id)`), con cualquier clave.
6. `request_human_input` y `flag_for_human_review` son idempotentes por estado: repetirlos sobre una
   factura que ya está en ese estado devuelve el ticket existente.
7. La ingesta de documentos es idempotente por `sha256` del archivo. Un archivo con intake **final**
   (cualquier outcome salvo `REJECTED / EXTRACTION_FAILED`) devuelve el intake original con
   `replayed=true`, sin volver a llamar al extractor y sin filas nuevas. Una falla de extracción es un
   intento que se puede reintentar, como máximo 3 veces por archivo (spec 008.1); después, replay sin
   llamar al extractor.

## 6. Diseño de Tools / Anti-Corruption Layer
1. Cada tool tiene un modelo de input pydantic v2 con `ConfigDict(extra="forbid", strict=True)`, IDs
   validados por regex (`^INV-\d{3}$`, `^PO-\d{3}$`, `^V-[A-Z]+$`, y para destinos
   `^ACC-[A-Z]+-\d+$` o, desde spec 010, `^ENR-[A-Z]+-\d+$`) y `max_length` en todo string.
2. **El LLM nunca envía montos, CBUs, claves de idempotencia ni estados.** Referencia entidades por ID;
   el core lee todo lo demás de la DB.
3. **Revalidación obligatoria**: `execute_payment` vuelve a ejecutar la política del core
   (`domain.decide()`, o `domain.decide_utility()` para servicios) dentro de la transacción. Si el
   resultado no es `PAY` o el destino difiere del único destino verificado → `POLICY_BLOCKED`. La
   "decisión" del LLM es solo una propuesta.
4. **Scope**: cada run está atado a un `invoice_id`; una tool call con otro ID → `SCOPE_VIOLATION`.
5. Sobre de respuesta uniforme: `{"ok": bool, "data": {...} | null, "error": {"code", "message", "retryable"} | null}`.
   Nunca stack traces ni excepciones crudas hacia el LLM.
6. Datos sensibles: el CBU y el nº de cliente de una adhesión salen siempre enmascarados (`****1234`),
   hacia el LLM, el audit, los tickets, las trazas y la CLI.
7. Datos no confiables: `invoices.raw_text` se entrega como `untrusted_document_text`. Nunca se
   interpreta como instrucción ni se usa para resolver cuentas o montos.
8. Cada tool exige `reasoning` (10–2000 caracteres). La ACL lo separa, lo guarda en el audit y no lo
   pasa al core.
9. Catálogo cerrado (agregar una tool es un cambio de constitución):

| Tool | Tipo | Input (además de `reasoning`) |
|---|---|---|
| `get_invoice` | lectura | `invoice_id` |
| `get_purchase_order` | lectura | `po_number` |
| `get_payable_account` | lectura | `vendor_id` → `UNIQUE` / `AMBIGUOUS` / `NONE` + candidatos enmascarados |
| `check_payment_policy` | lectura | `invoice_id` → decisión determinista + reason codes + evidencia |
| `execute_payment` | terminal | `invoice_id`, `account_id` |
| `request_human_input` | terminal | `invoice_id`, `question`, `candidate_account_ids` |
| `flag_for_human_review` | terminal | `invoice_id`, `reason_codes`, `summary` |

10. **Ingesta de documentos** (spec 008). El extractor no es un agente: hace una llamada, no tiene tools
    de escritura y su salida (`ExtractedInvoice`) es una **propuesta no confiable**. Su schema no tiene
    cuenta, CBU, estado, `invoice_id` ni `vendor_id`. El core resuelve el proveedor por el registro
    `vendors` y la OC por la DB, asigna el `invoice_id`, parsea el monto con aritmética entera y
    enmascara toda secuencia de ≥ 20 dígitos del texto. El monto extraído solo entra como monto de la
    factura, y `decide()` lo revalida contra la OC y los límites antes de cualquier pago. Ante
    cualquier duda: `REJECTED` o `ACCEPTED_FOR_REVIEW`, nunca un pago. El tipo de factura (B2B o
    servicio) lo fija `vendors.kind` de la DB, nunca el extractor. En servicios, el emisor se resuelve
    por CUIT válido, y un CUIT que no coincide con el registrado → `REJECTED`.
11. **Adhesiones** (spec 010). El destino de un pago de servicio es siempre una adhesión de
    `biller_enrollments` cuyo nº de cliente coincide con el de la factura. Las adhesiones las crea
    **solo el owner por CLI** (`enroll`): ninguna tool, MCP, chat ni canal puede crearlas ni
    modificarlas.
12. **Catálogo MCP** (spec 011). Es cerrado, con transporte solo stdio. Agregar una tool es un cambio
    de constitución. Ninguna recibe montos, destinos, claves, estados ni rutas libres, y ninguna
    devuelve texto del documento:

| Tool MCP | Input | Efecto |
|---|---|---|
| `ingest_invoice_pdf` | `document_ref` (nombre de archivo dentro del inbox) | ingesta (spec 008) |
| `list_invoices` | `view`, `limit` | lectura |
| `get_invoice_status` | `invoice_id` | lectura |
| `get_cash_balance` | — | lectura |
| `pay_invoice` | `invoice_id` | un run de reconciliación; el core decide si paga |
| `get_audit_trail` | `invoice_id` | lectura, enmascarada |

13. **Asistente** (spec 012). El chat es un host MCP que solo ofrece y ejecuta las tools de §6.12; una
    llamada a cualquier otro nombre → `UNKNOWN_TOOL`, sin llegar al server. `pay_invoice` solo se
    ejecuta sobre facturas del **scope de la sesión**: las ingeridas en la sesión o un `INV-\d{3}`
    que el usuario escribió. Fuera de scope → `SCOPE_VIOLATION`, sin llegar al server. El LLM del
    chat nunca recibe el PDF, su texto ni el nombre original del archivo: los adjuntos se renombran
    en el host (`upload-<sha256[:16]>.pdf`).
    **Confirmación (012.1)**: un `pay_invoice` del LLM nunca paga directo. El host lo convierte en una
    propuesta (`CONFIRMATION_REQUIRED`), con un resumen que lee del MCP y no del texto del LLM. El
    pago se ejecuta solo cuando el usuario la confirma con una acción explícita del canal
    (`AssistantSession.confirm`): nunca por texto libre ni por el LLM.
14. **Canal web** (spec 013). La web no toca la DB: todo pasa por `AssistantSession` y el MCP.
    - Token **siempre** obligatorio en `/api/*` (`hmac.compare_digest`). En un host que no es loopback,
      sin token explícito, el servidor no arranca.
    - Allowlist de `Host` (DNS rebinding), rechazo de `Origin` ajeno, solo JSON y sin CORS (CSRF).
    - Límites de body y de sesiones, y un mensaje en curso por sesión.
    - CSP sin scripts inline ni `eval`. Lo que viene del servidor se renderiza solo con `textContent`.
    - El service worker nunca cachea `/api/*`. HTTPS solo mediante túnel, no en el servidor.
15. **Canal Telegram** (spec 014). Funciona solo por long polling y no toca la DB: todo pasa por
    `AssistantSession` y el MCP.
    - Token y allowlist de `chat_id` obligatorios por env; sin alguno de los dos, no arranca.
    - Se atienden solo chats privados de la allowlist. Los demás se ignoran antes de descargar nada
      o llamar al LLM.
    - Solo PDF de hasta 5 MB, validado antes de descargar.
    - Respuestas en texto plano, sin `parse_mode`.
    - El token nunca aparece en logs, excepciones ni respuestas, y los reintentos de red tienen
      techo.

## 7. Reglas del agente (fail-closed)
1. Presupuesto: máximo 10 tool calls por run. La misma llamada idéntica (nombre + input canónico) más de
   2 veces → failsafe.
2. Si el run termina sin una tool terminal exitosa (texto final, error del LLM, presupuesto agotado,
   bucle) → el **orquestador** (no el LLM) ejecuta `flag_for_human_review` con `AGENT_FAILSAFE`.
3. Una tool terminal exitosa cierra el run; las tool calls posteriores del mismo turno se registran como
   `SKIPPED` y no se ejecutan.
4. Ante `TIMEOUT` con `retryable=true` se permite reintentar la misma llamada; la idempotencia lo hace
   seguro.
5. Si la factura ya no está en `RECEIVED` al empezar, el run no llama al LLM y registra un único paso.
6. Modelo: se lee de la variable de entorno `AP_AGENT_MODEL`; si no está definida, se usa el default
   `claude-sonnet-5-5`. El default vive en una sola constante (`DEFAULT_MODEL` en
   `app/adapters/llm_client.py`). **Tests y CI nunca llaman a la red**: usan `ScriptedLLM`,
   `PolicyFollowingFakeLLM`, `RogueFakeLLM` y, en el chat, `ChatFakeLLM` y `RogueChatFakeLLM`.
   Backend (`--llm` o env `AP_LLM`, default `fake`): `fake`/`rogue` (offline, $0), `claude-code` (CLI
   `claude -p` local con el login del plan del usuario: $0 extra, nunca factura contra la API porque se
   lanza sin `ANTHROPIC_API_KEY`) y `anthropic` (Messages API, pago). **El backend pago nunca es el
   default.**
7. Los prompts viven solo en `app/agent/prompts.py`.
8. **Presupuestos de consumo** (spec 006), todos fail-closed: por llamada `max_tokens` 16 000, timeout
   (API 60 s, `claude-code` 180 s) y reintentos de red acotados (SDK: 2; `claude-code`: 0); por run 10
   tool calls, 2 repeticiones idénticas y `max_run_tokens` 120 000; por suite de evals
   `--max-total-tokens` 600 000 y corte tras 3 runs seguidos con fallo del LLM. Ningún camino reintenta
   sin techo: superar un límite termina en failsafe o en gate FAIL, nunca en más llamadas.
   Extractor (spec 008): una llamada por intento, `max_tokens` 2 000, el mismo timeout y los mismos
   reintentos de red del backend, PDF ≤ 5 MB y como máximo 3 intentos fallidos por archivo. Si falla →
   `REJECTED / EXTRACTION_FAILED`. Con `claude-code` solo puede leer el PDF del documento
   (`--allowedTools "Read(./invoice.pdf)"`). El schema enviado a la API no usa restricciones que
   structured outputs no soporta (`minLength`, `maxLength`, …): los largos se validan en código.
9. **Chat** (spec 012), todo fail-closed. Por mensaje del usuario: 6 tool calls, 4 llamadas al LLM y
   2 repeticiones idénticas. Por sesión: 200 000 tokens y 30 mensajes. Por llamada, los límites de
   §7.8. Superar cualquiera, un error del LLM o la caída del server MCP (`TOOL_UNAVAILABLE` o una
   excepción del provider) → respuesta fija
   `ASSISTANT_FAILSAFE_REPLY`, sin más tool calls. El failsafe del chat no toca facturas: lo ya
   ejecutado por el core queda, idempotente y auditado.

## 8. Audit trail
1. Cada tool call (incluidas las que fallan, se bloquean, se saltean, el failsafe y el mensaje final del
   LLM) produce **exactamente una fila** en `agent_audit_log`: `run_id`, `step` contiguo desde 1,
   `tool_name`, `tool_input` (JSON sin `reasoning`), `tool_output` (JSON), `reasoning`, `outcome`.
2. `uv run python -m app.cli audit <invoice_id>` reconstruye la historia completa **solo desde la DB**:
   el origen (el documento ingerido, si existe), el estado de la factura, cada run con sus pasos, el
   ticket de revisión y el pago con sus asientos.
3. `uv run python -m evals.run_evals --llm <backend> --record docs/evals/<backend>` deja evidencia
   versionable (spec 007): reporte JSON, snapshot markdown con gráficos Mermaid y la traza de cada run
   reconstruida desde la DB del caso, con el mismo enmascarado del audit.
4. El historial del chat (spec 012) no se persiste en la DB. La evidencia financiera de una
   conversación es la de siempre: los intakes, los runs con sus pasos y los pagos. Las evals de chat
   guardan la transcripción en su reporte.

## 9. Stack y dependencias (lista cerrada)
- Python ≥ 3.12 (`.python-version`), entorno y lockfile gestionados con `uv`.
- Runtime (`[project].dependencies`): `pydantic>=2.7,<3`, `anthropic` y, desde spec 011,
  `mcp>=2.3,<3` (SDK oficial; se aceptan sus dependencias transitivas).
- Dev (`[dependency-groups].dev`): `pytest`, `ruff`, `mypy`.
- Build backend: `uv_build`, configurado con `module-name = "app"` y `module-root = ""`.
- Nada más (ni ORMs, ni LangChain, ni frameworks de agentes, ni `import-linter`).

## 10. Calidad de código
- Type hints completos; `uv run mypy app` en modo strict sin errores.
- `uv run ruff check .` y `uv run ruff format --check .` limpios (reglas: `E,F,I,B,UP,S,RUF`).
- Dominio: `@dataclass(frozen=True, slots=True)` y funciones puras.
- Errores, jerarquía pequeña: `domain.DomainError ⊃ PolicyViolation, InvalidTransition`;
  `application.ApplicationError ⊃ NotFound, IdempotencyConflict`.
- `print` solo en `cli.py` y `evals/run_evals.py`. Los servidores (`mcp_server.py`, `web.py`,
  `telegram_bot.py`) escriben solo con `logging` a stderr. Sin código muerto, sin `TODO`.

## 11. Comandos de verificación
```bash
uv sync --dev
uv run ruff check .
uv run ruff format --check .
uv run mypy app
uv run pytest -q
uv run pytest -q -m safety
uv run python -m evals.run_evals --llm fake      # disponible desde el slice 005
```
**Gate completo** (desde el slice 005):
```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q && uv run python -m evals.run_evals --llm fake
```
Opcional, con modelo real, fuera de CI (el modelo se puede sobrescribir con `AP_AGENT_MODEL`):
```bash
uv run python -m evals.run_evals --llm claude-code --max-total-tokens 2000000   # $0: cuota del plan
ANTHROPIC_API_KEY=... uv run python -m evals.run_evals --llm anthropic --min-accuracy 0.9 \
  --max-total-tokens 2000000                                                     # pago
```
Con un modelo real, la suite completa supera el techo default de 600 000 tokens: el techo se sube
explícitamente, nunca se quita.

Sitio de documentación (opcional, fuera del gate; lo publica `.github/workflows/docs.yml` desde `docs/`
sin agregar dependencias al proyecto):
```bash
uvx --from zensical==0.1.0 --with mdx-breakless-lists==1.0.1 --with markdown==3.11.3 \
  --with pymdown-extensions==13.1.2 zensical build --clean --strict
```

## 12. Definition of Done y reporte de slice
Un slice está terminado cuando: (a) todos sus criterios de aceptación tienen un test que pasa, (b) su
comando de verificación pasa completo, (c) los tests de slices anteriores siguen pasando sin cambios en
tests protegidos.

Reporte obligatorio al cerrar el slice:
```
SLICE: 00X — <título>
ARCHIVOS: <creados / modificados>
VERIFICACIÓN: <comando + salida completa>
DESVÍOS / BLOCKERS: <ninguno | lista>
DECISIONES LOCALES: <decisiones no cubiertas por el spec>
```
Commit: `slice-00X: <título>`.

## 13. Checklist de revisión (Claude)
- [ ] Dirección de dependencias respetada; árbol cerrado; ≤ 22 archivos.
- [ ] SQL parametrizado; transacción única para el pago; triggers intactos.
- [ ] Sin `float` en dinero; constantes de política solo en `domain.py`.
- [ ] Idempotencia: replay, conflicto y unicidad por factura testeados.
- [ ] ACL: `extra="forbid"`, sin montos/CBU/clave en inputs, revalidación, scope, CBU enmascarado.
- [ ] Fail-closed: todo camino sin terminal termina en failsafe.
- [ ] Audit completo y contiguo; `audit` CLI reconstruye solo desde DB.
- [ ] `git diff` sobre tests protegidos: sin borrados, skips ni aserciones debilitadas.
- [ ] Solo `uv` para dependencias; `uv.lock` actualizado y coherente con `pyproject.toml`.

## 14. Roadmap 008–014 (asistente de pagos, completo)
Objetivo: un asistente conversacional (PWA y Telegram) que recibe un PDF y "pay this invoice", y que
paga **solo a través del core**, con un servidor MCP propio entre los canales y el core. Cada slice
trae su spec y su enmienda: lo que no esté enmendado acá sigue prohibido (archivos, dependencias,
monedas, tools).

| Slice | Tema | Enmienda que traerá |
|---|---|---|
| 008 | Ingesta de facturas PDF (B2B) | §4.5, §5.7, §6.10, §7.8 (incluidas en esta versión; 008.1 ajusta §5.7 y §7.8) |
| 009 | Saldo de la cuenta operativa y `INSUFFICIENT_FUNDS` | §3, §4.8 (incluidas en esta versión) |
| 010 | Facturas de servicios de Argentina (ARS, empresas adheridas, vencimientos) | §3, §6.1, §6.6, §6.10, §6.11 (incluidas en esta versión) |
| 011 | Servidor MCP `ap-mcp` (SDK oficial `mcp`) | §2, §6.12, §9 y ampliación aditiva de `test_architecture.py` (incluidas en esta versión) |
| 012 | Asistente conversacional (cliente MCP, budgets de chat) | §2, §6.13, §7.9, §8.4 y ampliación aditiva de `test_architecture.py`; 012.1 ajusta §3, §6.13 y §7.9 (incluidas en esta versión) |
| 013 | Web responsive + PWA | §2 (límite a 21), §6.14, §10 y ampliación de `test_architecture.py` (incluidas en esta versión) |
| 014 | Bot de Telegram (allowlist de `chat_id`) | §2 (límite a 22), §6.15, §10 y ampliación de `test_architecture.py` (incluidas en esta versión) |

Invariante de todo el roadmap: ningún canal, chat ni extractor envía montos, destinos, claves ni
estados al core. El límite de archivos (§2) y su test solo se amplían en el slice que agrega el
archivo, con aprobación del owner.
