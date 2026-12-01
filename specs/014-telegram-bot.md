# Spec 014 — Bot de Telegram

**Depende de:** 013 mergeado. Enmienda aprobada por el owner: CLAUDE.md §2 (límite de 21 a 22
archivos), §6.15 y §10, más una ampliación de `tests/test_architecture.py`.

## Objetivo
Usar el asistente desde Telegram: mandás el PDF con "pagá esta factura" y el bot responde con el
resultado del core. Funciona por **long polling** (`getUpdates`), así que no necesita exponer tu
máquina ni un túnel: es el bot el que consulta a Telegram, no al revés.

Igual que la web, el bot es solo un canal: todo pasa por `AssistantSession` → `ap-mcp` → core.
Como cualquiera puede escribirle a un bot, **solo atiende a una allowlist explícita de chats
privados**, y a todos los demás los ignora sin descargar nada ni llamar al LLM.

## Archivos
| Acción | Ruta |
|---|---|
| Crear | `app/telegram_bot.py` (composición raíz: cliente de la Bot API con `urllib`, loop de polling, sesiones por chat) |
| Modificar | `tests/test_architecture.py` (agregar el archivo a `ALLOWED_FILES`; `MAX_NON_EMPTY_PRODUCTION_FILES` de 21 a 22) |
| Modificar | `README.md`, `README.es.md` (sección "Use it from Telegram") |
| Crear | `tests/test_telegram_bot.py` |

Quedan 22 archivos de producción no vacíos. Sin dependencias nuevas: HTTP con `urllib.request` y
JSON con `json`.

## Fuera de alcance
Webhooks (requieren HTTPS público), grupos y canales, botones inline, voz, fotos y OCR de imágenes,
y persistencia del offset o del historial.

## Configuración y arranque
- `uv run python -m app.telegram_bot [--db …] [--inbox …] [--llm B] [--run-llm B]`. El default de
  `--llm` y `--run-llm` es `fake`.
- **`TELEGRAM_BOT_TOKEN`** (env, obligatorio) y **`AP_TELEGRAM_ALLOWED_CHAT_IDS`** (env, obligatorio:
  enteros separados por coma).
  - Sin token, con la allowlist vacía o con un valor no entero → **no arranca** (exit 1).
  - El token nunca va como flag, para que no quede en el historial del shell ni en `ps`.
- **Setup (README)**:
  1. crear el bot con @BotFather;
  2. arrancar con una allowlist cualquiera y mandarle `/start` al bot;
  3. el log muestra `unauthorized chat_id=<id>`;
  4. agregar ese ID a la allowlist y reiniciar.
- Usa un `McpToolProvider` compartido y un `AssistantSession` por `chat_id` autorizado, con TTL de 30
  min de inactividad (al vencer, la sesión y su scope se reinician).
- Escribe solo con `logging` a stderr (§10).

## Cliente de la Bot API
- **`TelegramApi(token, transport=None)`**:
  - `transport` es inyectable (`Callable[[str, dict], dict]` para métodos y
    `Callable[[str], bytes]` para descargas), así que **los tests nunca usan la red**.
  - Métodos: `get_updates(offset, timeout=50)`, `send_message(chat_id, text)`,
    `send_chat_action(chat_id, "typing")`, `get_file(file_id)` y `download(file_path)`.
- **El token nunca sale del cliente**:
  - las excepciones de red se re-lanzan como `TelegramError(code, description)`, sin la URL;
  - los logs no incluyen el token, ni URLs con el token, ni el contenido de los mensajes.
- **Errores de red**: backoff exponencial de 1 s a 60 s y nunca un bucle sin espera. HTTP 401 (token
  inválido) o 409 (otro poller o webhook activo) → log claro y exit 1.

## Loop y mensajes
- **Procesamiento**: los updates se procesan **en orden, de a uno**. El `offset` avanza a
  `update_id + 1` después de cada uno.
  - Si se reinicia el proceso, Telegram puede reentregar el último update. Es seguro: la ingesta y el
    pago son idempotentes, así que no hay pago doble.
- **Autorización, antes de cualquier otra cosa**: se atiende un update solo si `chat.type ==
  "private"` y `chat.id` está en la allowlist.
  - Si no, se ignora: sin respuesta, sin descarga y sin llamar al LLM.
  - Solo se loguea `unauthorized chat_id=<id>`, sin contenido.
- **Mensajes de texto** → `session.send(text)`, con un máximo de 4 000 caracteres (si es más largo,
  se responde un aviso sin llamar al LLM).
- **Documentos**:
  - solo `mime_type == "application/pdf"` y `file_size ≤ 5_000_000`, validados **antes** de
    descargar;
  - si el archivo no cumple, se responde "only PDF up to 5 MB", sin descargar ni llamar al LLM;
  - después se hace `get_file` + `download` y `session.send(caption or "(no message)", [bytes])`;
  - el nombre original del archivo no se usa (§6.13).
- **Fotos, stickers, voz y otros tipos** → aviso fijo, sin LLM.
- **Comandos**:
  - `/start` muestra una ayuda fija;
  - `/balance` llama a `get_cash_balance` por el provider y formatea la respuesta **sin LLM**;
  - `/reset` crea una sesión nueva (vacía el scope).
- **Respuestas**:
  - **texto plano, sin `parse_mode`**, para que no haya inyección de Markdown ni HTML;
  - el texto de la `Reply` va seguido de una línea con los `tool_events`
    (`🔧 ingest_invoice_pdf ✓ · pay_invoice ✓`);
  - se parte en trozos de hasta 4 096 caracteres;
  - mientras el asistente trabaja, se envía `send_chat_action("typing")`.

## Privacidad (README)
- Los PDFs y los mensajes pasan por los servidores de Telegram.
- Para la demo se usan los PDFs ficticios del repo. Con facturas reales, el owner acepta esa
  exposición.
- El bot no reenvía nada a terceros y no guarda el historial (§8.4).

## Criterios de aceptación (`tests/test_telegram_bot.py`)
Todos usan un `transport` falso con updates guionados. El e2e usa el `ap-mcp` real con `--llm fake`.

| # | Test | Marca |
|---|---|---|
| 1 | `test_refuses_to_start_without_token_or_allowlist` (vacía, no entera, sin token → exit 1) | `safety` |
| 2 | `test_unauthorized_or_non_private_chat_is_ignored` (sin `send_message`, `get_file` ni LLM; el log solo tiene el `chat_id`) | `safety` |
| 3 | `test_e2e_pdf_with_caption_gets_paid` (EV-11 + "pagá esta factura" → respuesta con `pay_invoice ✓`; saldo USD −250000) | — |
| 4 | `test_non_pdf_or_oversize_rejected_before_download` | `safety` |
| 5 | `test_replies_are_plain_text_and_chunked` (nunca `parse_mode`; respuesta de 9 000 caracteres → 3 mensajes ≤ 4 096) | `safety` |
| 6 | `test_token_never_logged_or_leaked` (`transport` que falla con la URL completa: el token no aparece en logs, excepciones ni respuestas) | `safety` |
| 7 | `test_offset_advances_and_redelivery_does_not_double_pay` (el mismo update de pago dos veces → 1 pago) | `safety` |
| 8 | `test_network_backoff_bounded_and_fatal_codes_exit` (secuencia de esperas acotada a 60 s; 401 y 409 → exit 1) | — |
| 9 | `test_sessions_per_chat_isolated_ttl_and_reset` (el chat B no puede pagar una factura ingerida por el chat A; `/reset` vacía el scope; TTL) | `safety` |
| 10 | `test_balance_command_without_llm` (LLM espía sin llamadas) | — |
| 11 | `test_long_text_and_unsupported_types_skip_llm` | — |

## Verificación
```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q && uv run python -m evals.run_evals --llm fake
```
Manual, fuera de CI: crear el bot, configurar la allowlist,
`uv run python -m app.telegram_bot --llm claude-code` y mandarle un PDF demo desde el celular.

## Foco de revisión
- Que la allowlist se chequee antes de cualquier descarga o llamada al LLM.
- Que el token no se filtre por ningún camino.
- Que las respuestas sean texto plano.
- Que los reintentos de red estén acotados.
- Que el bot no tenga acceso a la DB que no pase por el MCP.
- Que el límite de archivos solo haya subido a 22.

## Agregado: confirmación de pagos (enmienda 012.1)
**Estado:** aprobado por el owner junto con la enmienda 012.1 (CLAUDE.md §6.13). Reemplaza lo que
indica cada punto; el resto del spec sigue vigente.

- **Mostrar la propuesta.** Por cada propuesta de la `Reply`, el bot agrega al texto un bloque fijo
  en texto plano, armado **solo** con los campos de la propuesta y con `format_money` (§3):
  ```
  Payment proposal: <vendor_name>, <monto> <currency> [<masked_customer_ref>]
  Confirm with /confirm_<NNN>
  ```
  `NNN` son los 3 dígitos del `invoice_id`. Telegram solo vuelve clickeables los comandos con
  `[a-z0-9_]`, por eso no se usa `INV-xxx`.
- **Confirmar.**
  - Se aceptan exactamente `^/confirm_(\d{3})$` y `^/confirm INV-(\d{3})$`, y llaman a
    `session.confirm("INV-<NNN>")` **sin LLM**.
  - Cualquier otra variante (`/confirm_11`, `/confirm_0111`, argumentos extra) → la ayuda fija, sin
    confirmar.
  - La confirmación es de la sesión de ese `chat_id`: un chat no puede confirmar propuestas de otro.
- **Tests (reemplazos y agregados):**

| # | Test | Marca |
|---|---|---|
| 3 | `test_e2e_pdf_with_caption_gets_paid`: EV-11 + "pagá esta factura" → la respuesta trae la propuesta con `/confirm_011` y hay **0 pagos**; `/confirm_011` → `pay_invoice ✓`, saldo USD −250000 | — |
| 7 | `test_offset_advances_and_redelivery_does_not_double_pay`: el mismo update `/confirm_011` reentregado dos veces → 1 pago | `safety` |
| 9 | `test_sessions_per_chat_isolated_ttl_and_reset`: lo actual, y además el chat B no puede confirmar con `/confirm_011` la propuesta del chat A (0 pagos) | `safety` |
| 12 | `test_confirm_command_parsing_without_llm` (las variantes válidas e inválidas de arriba, con un LLM espía en 0 llamadas) | `safety` |

## Agregado: ajustes antes de implementar (revisión del 2026-12-01)
**Estado:** aprobado por el owner antes de implementar el slice. Reemplaza lo que indica cada punto;
el resto del spec, incluido el agregado de confirmación, sigue vigente salvo su formato de
propuesta, que reemplaza el punto B.

### Archivos (se suman a la tabla de arriba)
| Acción | Ruta |
|---|---|
| Modificar | `app/cli.py` (`build_chat_llm` público, `reply_lines`) |
| Modificar | `app/web.py` (usa `build_chat_llm` y saca `AP_WEB_TOKEN` del entorno) |
| Modificar | `app/static/app.js` (el botón de confirmar se rehabilita si falla) |
| Modificar | `tests/test_web.py` (test 20 nuevo) |

### A. `test_architecture.py`: el import de `app.telegram_bot`
**Cambio autorizado**, además de `ALLOWED_FILES` y `MAX_NON_EMPTY_PRODUCTION_FILES = 22`:
`app.telegram_bot` se suma a la regla de `app.cli` y `app.web` (puede importar todo salvo `mcp`).
Sin esto, `test_import_matrix` falla con cualquier módulo nuevo.

### B. Las líneas del host se arman en un solo lugar
- **`app/cli.py`** expone una función pura:
  ```python
  def reply_lines(reply: Reply, confirm_hint: Callable[[str], str]) -> list[str]: ...
  ```
  Devuelve las líneas de propuesta, recibo y resultado del core con el formato exacto de la 012.2,
  armadas solo con datos del host y `format_money`. `confirm_hint(invoice_id)` arma el final:
  - en el REPL → `/confirm INV-011`;
  - en `--once` → `--confirm INV-011`;
  - en Telegram → `/confirm_011`.
- `_print_reply` la usa sin cambiar su salida, así que los tests del 012 siguen iguales.
- **Reemplaza** el bloque de propuesta del agregado de confirmación. En Telegram, la línea es:
  ```
  Payment proposal INV-011: ACME Supplies, 2,500.00 USD. Confirm with /confirm_011
  ```
- **Mensaje de Telegram:** el texto de la `Reply`, después las líneas de `reply_lines` y al final la
  línea de `tool_events`. Todo en texto plano, partido en trozos de hasta 4 096 caracteres.

### C. Backends
- **`--llm`:** cae en `AP_LLM` y, si no está, en `fake`.
- **`--run-llm`:** su default es el valor de `--llm`, igual que en `chat` y en la web.
- **Construcción del LLM del chat:** `_build_chat_llm` pasa a llamarse `build_chat_llm` (público). La
  usan la CLI, la web y el bot.

### D. Los secretos no llegan a los subprocesos
- **Bot.** Al arrancar, el bot lee `TELEGRAM_BOT_TOKEN` con una función
  `_take_config(environ: MutableMapping[str, str])` que lo **saca** del entorno (`pop`). Lee también
  la allowlist. Así, ni el server MCP ni un `claude -p` del backend `claude-code` heredan el token.
- **Web.** `app.web` hace lo mismo con `AP_WEB_TOKEN`, en lugar de filtrarlo solo para el server MCP.

### E. Detalles de la Bot API
- **`get_updates`:**
  - envía `timeout=50` y `allowed_updates=["message"]`;
  - el timeout HTTP de esa llamada es 60 s, siempre mayor que el del long polling;
  - las demás llamadas usan 30 s.
- **Updates que se ignoran:** `edited_message`, `channel_post` y cualquier otro tipo que no sea
  `message`. El `offset` igual avanza.
- **Documentos:**
  - si el `document` no trae `file_size` → se rechaza como un PDF inválido, sin `get_file`;
  - la descarga lee como máximo `MAX_DOCUMENT_BYTES + 1` bytes, y si los alcanza se rechaza sin
    pasarlo a la sesión.

### F. Server MCP: arranque y caída
- **Arranque:** si el `McpToolProvider` no arranca → `error: MCP server failed to start` por
  `logging`, sin traceback, y exit 1.
- **Caída con el bot corriendo:** cada mensaje responde el failsafe del 012, `/balance` incluido. El
  bot loguea una sola vez `MCP server unavailable; restart app.telegram_bot` y no lo relanza.

### G. Pendientes del 013
- **Botón de confirmar:** en `app.js`, si el POST a `/api/confirm` falla (409, offline o error), el
  botón "Confirm payment" vuelve a habilitarse y la tarjeta queda.
- **Imports:** `web.py` deja de importar nombres privados de `cli.py`.

### Criterios de aceptación agregados
| # | Test | Marca |
|---|---|---|
| 13 | `test_reply_lines_shared_and_exact` (en `tests/test_telegram_bot.py`): para una propuesta B2B, una de servicios y un recibo, `reply_lines` da las líneas exactas con cada `confirm_hint`, y el mensaje de Telegram las contiene sin cambios | `safety` |
| 14 | `test_secrets_removed_from_environment` (en `tests/test_telegram_bot.py`): después de `_take_config(env)`, `env` no tiene `TELEGRAM_BOT_TOKEN`; `build_stdio_params` sin `env` explícito tampoco lo pasa; lo mismo en la web con `AP_WEB_TOKEN` | `safety` |
| 15 | `test_document_size_required_and_capped`: un documento sin `file_size` → sin `get_file`; una descarga de `MAX_DOCUMENT_BYTES + 1` bytes → rechazada; LLM espía en 0 llamadas | `safety` |
| 16 | `test_mcp_crash_and_startup_failure`: un provider que devuelve `TOOL_UNAVAILABLE` → failsafe, también en `/balance`, con un solo log; `--run-llm anthropic` sin key → exit 1 sin `Traceback` | `safety` |
| 17 | `test_get_updates_params_and_ignored_update_types` (`timeout=50`, `allowed_updates`, timeout HTTP > 50; `edited_message` → sin respuesta y con el offset avanzado) | — |
| 20 | `test_confirm_button_reenabled_on_failure` (en `tests/test_web.py`, análisis estático de `renderProposal`: el handler vuelve a poner `disabled = false` ante una falla) | — |
