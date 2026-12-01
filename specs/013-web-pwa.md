# Spec 013 — Web responsive + PWA

**Depende de:** 012 mergeado. Enmienda aprobada por el owner: CLAUDE.md §2 (límite de 15 a 21
archivos), §6.14 y §10, más una ampliación de `tests/test_architecture.py` (archivos permitidos y
límite).

## Objetivo
Una web mobile-first que se instala como app (PWA) en el celular y le da una cara al asistente del
slice 012: un chat, un botón para adjuntar el PDF, el saldo y la traza de cada factura.

La web **no tiene lógica propia ni acceso directo a la DB**. Todo pasa por `AssistantSession` →
`McpToolProvider` → `ap-mcp` → core. Una web que puede pagar se trata como superficie de ataque:
token obligatorio, sin CORS, defensa contra CSRF y DNS rebinding, y salida siempre como texto (nunca
HTML).

## Archivos
| Acción | Ruta |
|---|---|
| Crear | `app/web.py` (composición raíz HTTP, `http.server` de stdlib) |
| Crear | `app/static/index.html` (estructura y CSS, sin JS inline) |
| Crear | `app/static/app.js` (UI del chat) |
| Crear | `app/static/sw.js` (service worker: cachea solo el shell) |
| Crear | `app/static/manifest.webmanifest`, `app/static/icon.svg` |
| Modificar | `tests/test_architecture.py` (agregar los 6 archivos a `ALLOWED_FILES`; `MAX_NON_EMPTY_PRODUCTION_FILES` de 15 a 21) |
| Modificar | `README.md`, `README.es.md` (sección "Use it from your phone") |
| Crear | `tests/test_web.py` |

Quedan 21 archivos de producción no vacíos. Sin dependencias nuevas. Los estáticos se leen con
`importlib.resources` desde `app.static`; si `uv_build` no los incluye en el paquete → `BLOCKER`.

## Fuera de alcance
TLS propio (se usa un túnel), usuarios y contraseñas, multiusuario real, push notifications, modo
offline funcional (sin red solo se muestra "offline") y Telegram (014).

## Servidor (`app/web.py`)
- **Ejecución**:
  `uv run python -m app.web [--host 127.0.0.1] [--port 8765] [--token T] [--public-host H ...] [--db …] [--inbox …] [--llm B] [--run-llm B]`.
  El default de `--llm` y `--run-llm` es `fake`. Los flags tienen fallback a env (`AP_WEB_TOKEN`,
  `AP_DB_PATH`, `AP_INBOX_DIR`, `AP_LLM`).
- Usa `http.server.ThreadingHTTPServer` con un timeout de socket de 300 s.
- Mantiene **un** `McpToolProvider` compartido (un solo subproceso `ap-mcp`, que ya serializa las
  llamadas) y un `AssistantSession` por sesión web.
- Al arrancar, escribe en **stderr con `logging`** (no `print`, §10) la URL de acceso con el token en el
  fragmento: `http://127.0.0.1:8765/#token=…`.
- **Token siempre obligatorio** en `/api/*`, como `Authorization: Bearer <token>`, comparado con
  `hmac.compare_digest`.
  - Sin `--token`: en loopback se genera uno al azar (`secrets.token_urlsafe(32)`); en un host que no
    es loopback, el servidor **no arranca** (exit 1).
  - Motivo: sin token, cualquier página abierta en el navegador podría hacer POST a `localhost` y
    escribir "pay INV-001" (CSRF).
- **Defensas por request**:
  - `Host` fuera del allowlist → 421. El allowlist es `localhost`, `127.0.0.1`, el `--host` y cada
    `--public-host`; esto defiende contra DNS rebinding.
  - Un `Origin` presente y distinto del propio → 403.
  - `POST` sin `Content-Type: application/json` → 415.
  - Sin headers CORS: el navegador bloquea cualquier llamada cross-origin.
- **Límites**: body de hasta 7 MB (el PDF en base64), texto de hasta 4 000 caracteres, un adjunto por
  mensaje, hasta 5 sesiones vivas, TTL de 30 min por inactividad (se descarta la menos usada) y un
  mensaje en curso por sesión (otro simultáneo → 409).
- **Headers en todas las respuestas**:
  - `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`;
  - `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` y `Cache-Control: no-store`
    en `/api/*`.
- **Errores**: siempre un JSON genérico `{"error": {"code", "message"}}`, nunca un traceback.

## API (JSON, todas con token)
| Método y ruta | Body | Respuesta |
|---|---|---|
| `POST /api/session` | `{}` | `{"session_id"}` (`secrets.token_urlsafe(24)`) |
| `POST /api/chat` | `{"session_id", "text", "attachment_b64"?}` | `Reply`: `text`, `tool_events: [{tool, ok, error_code}]`, `failsafe_cause` |
| `GET /api/balance?session_id=…` | — | salida de `get_cash_balance` vía MCP |
| `GET /api/invoices/<INV-\d{3}>/audit?session_id=…` | — | `get_audit_trail` vía MCP, **solo** para facturas en el scope de esa sesión (si no, 404) |

- Un adjunto se decodifica en el host y pasa por `AssistantSession.send(text, [bytes])`. La validación
  (`%PDF-`, 5 MB) es la del spec 012: si falla → 400, sin llamar al LLM.
- **Rutas estáticas**: `/`, `/app.js`, `/sw.js` (con `Service-Worker-Allowed: /`),
  `/manifest.webmanifest` y `/icon.svg`, servidas desde una tabla fija de nombres a content types.
  Cualquier otra ruta → 404, sin resolver paths del filesystem.

## UI (`index.html` + `app.js`)
- Mobile-first: barra superior con el saldo, el chat con burbujas, el botón para adjuntar
  (`<input type="file" accept="application/pdf">`) y el de enviar. Soporta modo oscuro con
  `prefers-color-scheme`. La UI está en inglés; el asistente responde en el idioma del usuario.
- El token sale de `#token=` en la primera carga, se guarda en `localStorage` (envuelto en
  `try/catch`) y se borra del fragmento con `history.replaceState`. Sin token, la UI pide pegarlo.
- Cada respuesta muestra chips con los `tool_events` (por ejemplo `ingest_invoice_pdf ✓`,
  `pay_invoice ✓` o `pay_invoice ✗ SCOPE_VIOLATION`). Al terminar se refresca el saldo.
- Cada factura en scope tiene un link "trace" que abre su audit resumido: origen, runs, ticket y pago.
- **Todo texto que viene del servidor se inserta con `textContent`**: prohibidos `innerHTML`,
  `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval` y `new Function`.

## PWA
- **`manifest.webmanifest`**: `name` "AP Assistant", `short_name` "AP", `start_url` "/",
  `display` "standalone", `background_color` y `theme_color`, y un ícono `icon.svg` con `sizes: any` y
  `purpose: any maskable`.
- **`sw.js`**: un cache versionado con el shell (`/`, `/app.js`, `/manifest.webmanifest`,
  `/icon.svg`); **`/api/*` se resuelve siempre de la red y nunca se cachea**. Sin red, el shell abre
  y el chat muestra "offline".
- **Instalación**:
  - en `localhost` funciona tal cual;
  - en el celular necesita HTTPS: `cloudflared tunnel --url http://127.0.0.1:8765` y
    `--public-host <host>.trycloudflare.com`;
  - en la Wi-Fi local por `http://<ip>` funciona como página y como acceso directo, sin service
    worker.

  El README documenta los tres casos y que **compartir la URL con el token equivale a dar acceso para
  pedir pagos**.

## Criterios de aceptación (`tests/test_web.py`)
El servidor corre en un hilo con puerto 0. Las requests usan `urllib`. El e2e usa el `ap-mcp` real con
`--llm fake`; el resto, un `ToolProvider` falso.

| # | Test | Marca |
|---|---|---|
| 1 | `test_api_requires_token_constant_time` (sin token o con uno incorrecto → 401 en cada ruta `/api/*`; usa `hmac.compare_digest`) | `safety` |
| 2 | `test_non_loopback_without_token_refuses_to_start` | `safety` |
| 3 | `test_host_origin_and_content_type_guards` (Host ajeno → 421; Origin ajeno → 403; POST sin JSON → 415; ninguna respuesta con headers CORS) | `safety` |
| 4 | `test_body_text_and_attachment_limits` (> 7 MB → 413; texto > 4 000 → 400; adjunto no PDF → 400 sin llamar al LLM) | `safety` |
| 5 | `test_e2e_chat_attach_pay_and_balance` (EV-11 + "pay this invoice" → `pay_invoice ✓`; saldo USD −250000) | — |
| 6 | `test_sessions_are_isolated` (la sesión B no puede pagar ni ver el audit de una factura ingerida en la sesión A) | `safety` |
| 7 | `test_one_inflight_message_per_session` (concurrente → 409) | `safety` |
| 8 | `test_session_cap_and_ttl_eviction` | — |
| 9 | `test_security_headers_on_every_response` (CSP sin `unsafe-eval` y con `script-src 'self'`; `nosniff`; `no-store` en `/api/*`) | `safety` |
| 10 | `test_app_js_never_renders_html` (análisis estático: ninguna de las APIs prohibidas en `app.js` ni scripts inline en `index.html`) | `safety` |
| 11 | `test_service_worker_never_caches_api` (la lista del cache es exactamente el shell y `/api/` es network-only) | `safety` |
| 12 | `test_manifest_is_installable` (JSON válido con los campos de arriba) | — |
| 13 | `test_static_routes_fixed_table_no_traversal` (`/../app/web.py`, `/static/../x`, `%2e%2e` → 404; content types correctos) | `safety` |
| 14 | `test_errors_are_generic_json` (excepción interna → sin traceback ni texto de la excepción) | `safety` |

## Verificación
```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q && uv run python -m evals.run_evals --llm fake
```
Manual, fuera de CI: `uv run python -m app.web --llm claude-code`, abrir la URL del log, adjuntar un
PDF demo y "pay this invoice". Después, con un túnel, instalar la PWA en el celular.

## Foco de revisión
- Que no haya ninguna ruta a la DB que no pase por el MCP.
- Que el token sea obligatorio siempre y que funcionen las defensas contra CSRF y DNS rebinding.
- Que nada del servidor se renderice como HTML y que el service worker no cachee la API.
- Que el límite de archivos solo haya subido a 21, con los 6 archivos listados.

## Agregado: confirmación de pagos (enmienda 012.1)
**Estado:** aprobado por el owner junto con la enmienda 012.1 (CLAUDE.md §6.13). Reemplaza lo que
indica cada punto; el resto del spec sigue vigente.

- **API.** Se agrega una ruta, con las mismas guardas que `/api/chat` (token, Host, Origin, solo
  JSON, un mensaje en curso por sesión):

| Método y ruta | Body | Respuesta |
|---|---|---|
| `POST /api/confirm` | `{"session_id", "invoice_id"}` (`^INV-\d{3}$`; si no → 400) | `Reply`, igual que `/api/chat` |

- **`Reply` en JSON** (en `/api/chat` y `/api/confirm`) suma:
  - `proposals`: `[{invoice_id, vendor_name, kind, amount, currency, masked_customer_ref,
    due_date_1, due_date_2, amount_due_2}]`, donde `amount` y `amount_due_2` son strings formateados
    en `web.py` con `format_money` (§3);
  - `payment_result`: el `data` de `pay_invoice`, con el recibo enmascarado y el monto formateado.
- **UI.**
  - Cada propuesta se muestra como una tarjeta de confirmación: proveedor, monto, moneda, nº de
    cliente enmascarado y vencimientos (servicios), y un botón **"Confirm payment"** que llama a
    `/api/confirm`.
  - La tarjeta se arma **solo** con los campos de `proposals` (que vienen del host), nunca con el
    texto del LLM, y con `textContent`.
  - El botón se deshabilita al hacer clic. Al volver la respuesta se muestra su chip y se refresca el
    saldo.
  - El chip de una propuesta (`pay_invoice` con `CONFIRMATION_REQUIRED`) se ve como "awaiting
    confirmation", no como error.
- **Tests (reemplazos y agregados):**

| # | Test | Marca |
|---|---|---|
| 5 | `test_e2e_chat_attach_pay_and_balance`: EV-11 + "pay this invoice" → una propuesta con `vendor_name` y `amount` "2,500.00", **0 pagos**; `POST /api/confirm` → `pay_invoice ✓`, saldo USD −250000 | — |
| 6 | `test_sessions_are_isolated`: lo actual, y además la sesión B no puede confirmar una propuesta de la sesión A (`CONFIRMATION_NOT_FOUND_REPLY`, 0 pagos) | `safety` |
| 15 | `test_confirm_endpoint_guards`: sin token → 401; Origin ajeno → 403; sin JSON → 415; `invoice_id` inválido → 400; en paralelo con un `/api/chat` de la misma sesión → 409. En ningún caso hay llamadas al provider | `safety` |
| 16 | `test_confirmation_card_uses_proposal_fields_only` (análisis estático de `app.js`: la tarjeta lee solo campos de `proposals` y usa `textContent`) | `safety` |

## Agregado: ajustes antes de implementar (revisión del 2026-12-01)
**Estado:** aprobado por el owner antes de implementar el slice. Reemplaza lo que indica cada punto;
el resto del spec, incluido el agregado de confirmación, sigue vigente.

### A. `test_architecture.py`: el import de `app.web`
- **Problema:** la matriz de imports devuelve `False` para cualquier módulo que no conoce. Agregar
  `app/web.py` a `ALLOWED_FILES` sin una regla hace fallar `test_import_matrix`.
- **Cambio autorizado, además de `ALLOWED_FILES` y `MAX_NON_EMPTY_PRODUCTION_FILES = 21`:**
  `app.web` se suma a la regla de `app.cli` y `evals` (puede importar todo salvo `mcp`).
- `test_architecture_mcp_import_confined` no cambia: `app/web.py` no importa `mcp`, y usa
  `McpToolProvider` y `build_stdio_params` de `app.adapters.mcp_client`.

### B. Estáticos sin `__init__.py`
- **`app/static/` no lleva `__init__.py`.** Es un namespace package. Se verificó con `uv` en este
  repo que `importlib.resources.files("app.static")` lo lee y que el wheel de `uv_build` incluye
  `app/static/*`.
- `ALLOWED_FILES` suma exactamente los 6 archivos del spec.

### C. Montos formateados solo en `web.py` (§3)
`app.js` **no** formatea montos ni hace aritmética de dinero: solo muestra strings que ya vienen
formateados. **Reemplaza** las respuestas de dos rutas:

| Ruta | Respuesta |
|---|---|
| `GET /api/balance` | `[{"currency", "available", "paid"}]`, con strings de `format_money` |
| `GET /api/invoices/<id>/audit` | resumen armado en `web.py`: `{"invoice_id", "status", "origin": {"filename", "outcome"} \| null, "runs": [{"run_id", "steps", "final_tool"}], "review_reasons": [...], "payment": {"payment_id", "amount", "masked_destination"} \| null}` |

En el resumen de audit, `amount` sale de `format_money`. Solo `web.py` toca los centavos.

### D. Reglas de `Host` y `Origin` precisas
- **`Host`:** se compara solo el nombre, sin el puerto, en minúsculas, contra el allowlist.
- **`Origin`:**
  - si viene, su `host[:port]` tiene que ser exactamente igual al header `Host` del request;
  - el esquema se ignora, porque con el túnel el navegador usa `https` y el servidor recibe `http`;
  - `Origin: null` → 403.
- **Tests:** el test 3 suma `Origin: https://<public-host>` con `Host: <public-host>` → permitido, y
  `Origin: null` → 403.

### E. Backends, arranque y caída del server MCP
- **Backends:** `--run-llm` tiene como default el valor de `--llm`, igual que `chat` (spec 012).
  `--llm` cae en `AP_LLM` y si no, en `fake`.
- **Arranque:** si el `McpToolProvider` no arranca → `error: MCP server failed to start` por
  `logging`, sin traceback, y exit 1.
- **Caída del server:** si el server MCP muere con la web corriendo, cada mensaje responde el
  failsafe del 012 (200 con `failsafe_cause: "TOOL_PROVIDER_ERROR"`). La web loguea una vez
  `MCP server unavailable; restart app.web` y no intenta relanzarlo (fail-closed). El README lo
  aclara.

### F. Sesiones y logs
- **Sesiones:**
  - un lock protege el diccionario de sesiones;
  - una sesión con un mensaje en curso nunca se descarta;
  - si las 5 están ocupadas, `POST /api/session` → 503.
- **Logs:** `log_message` se reemplaza por una línea `METHOD path status`, con el path **sin query
  string**, así `session_id` nunca llega a los logs. Nunca se loguean bodies, textos de chat ni el
  header `Authorization`.

### G. Test 16 concreto
**Reemplaza** la descripción del test 16 del agregado de confirmación:
- `app.js` arma la tarjeta en una única función `renderProposal(p)`.
- El test extrae el cuerpo de esa función y verifica:
  - que todos sus accesos `p.<campo>` estén en `{invoice_id, vendor_name, kind, amount, currency,
    masked_customer_ref, due_date_1, due_date_2, amount_due_2}`;
  - que no lea `.text` de la respuesta;
  - que el `invoice_id` del POST a `/api/confirm` salga de `p.invoice_id`.

### Criterios de aceptación agregados (`tests/test_web.py`)
| # | Test | Marca |
|---|---|---|
| 17 | `test_balance_and_audit_are_preformatted` (los montos llegan como strings `1,234.56`; `app.js` no contiene `/ 100`, `toFixed` ni `Intl.NumberFormat`) | `safety` |
| 18 | `test_request_logs_have_no_query_or_secrets` (después de un chat y de un balance, los logs no contienen `session_id=`, el token ni el texto del mensaje) | `safety` |
| 19 | `test_mcp_crash_returns_failsafe_and_startup_failure_exits` (un provider que devuelve `TOOL_UNAVAILABLE` → `failsafe_cause: "TOOL_PROVIDER_ERROR"`; `--run-llm anthropic` sin key → exit 1 sin `Traceback`) | `safety` |
