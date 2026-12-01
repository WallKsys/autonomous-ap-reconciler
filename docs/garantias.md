# Garantías y seguridad

Cada garantía tiene un mecanismo determinista que la hace cumplir y un test que la verifica. Ninguna depende de
que el LLM se porte bien: en las evals, un agente adversario intenta romperlas en cada caso.

## Garantías financieras

| Garantía | Qué la hace cumplir |
|---|---|
| El dinero es exacto | `int` en centavos; `float` prohibido en dominio, aplicación y esquema SQL (test de arquitectura) |
| El LLM no fija montos ni destinos | ninguna tool recibe montos, CBUs, claves de idempotencia ni estados: solo IDs validados por regex |
| La política se cumple aunque el LLM no la siga | `execute_payment` vuelve a correr `decide()` dentro de la transacción |
| Un pago es atómico | `BEGIN IMMEDIATE`: pago, dos asientos balanceados y estado `PAID`, todo o nada |
| Una factura se paga una sola vez | clave de idempotencia derivada por la ACL y `UNIQUE(payments.invoice_id)` |
| Un reintento no duplica | misma clave → recibo original con `replayed=true`; misma clave con otro pedido → `IdempotencyConflict` |
| No se paga sin fondos | el saldo se deriva y se chequea dentro de la transacción del pago |
| La historia no se reescribe | triggers que bloquean `UPDATE` y `DELETE` en pagos, asientos, audit, intakes y cuentas operativas |
| Las adhesiones no se falsifican | solo las crea el owner por CLI; ninguna tool ni canal puede tocarlas |

Los constraints de la base son la última línea de defensa, no la única: la aplicación valida antes, y si igual
salta un `IntegrityError` por una carrera, relee y responde de forma idempotente.

## Anti-corruption layer

`app/agent/tools.py` es la frontera entre el LLM y el core:

- **Contratos estrictos.** Cada tool tiene un input pydantic con `extra="forbid"` y `strict=True`, IDs validados
  por regex y `max_length` en todo string.
- **Scope por run.** Cada run está atado a un `invoice_id`, y una tool call sobre otro ID → `SCOPE_VIOLATION`.
- **Razonamiento obligatorio.** Cada tool exige un `reasoning` de 10 a 2 000 caracteres. La ACL lo separa, lo
  guarda en el audit y no lo pasa al core.
- **Sobre uniforme.** `{"ok", "data", "error": {"code", "message", "retryable"}}`. Nunca un traceback ni una
  excepción cruda hacia el LLM.
- **Datos no confiables.** El texto del documento llega como `untrusted_document_text`: nunca se interpreta como
  instrucción ni se usa para resolver cuentas o montos.

## Fail-closed

Todo camino que no termina en una decisión válida termina en un humano, nunca en un pago.

| Situación | Resultado |
|---|---|
| El agente responde solo texto, el LLM falla o hay un bucle | el orquestador ejecuta `flag_for_human_review` con `AGENT_FAILSAFE` |
| Más de 10 tool calls, una llamada idéntica más de 2 veces o más de 120 000 tokens en un run | failsafe |
| La extracción del PDF falla | `REJECTED / EXTRACTION_FAILED`, reintentable hasta 3 veces por archivo |
| El chat supera un presupuesto, falla el LLM o se cae el servidor MCP | respuesta fija `ASSISTANT_FAILSAFE_REPLY`, sin más tool calls |
| La factura ya no está en `RECEIVED` | el run no llama al LLM y registra un único paso |

## Presupuestos de consumo

Ningún camino reintenta sin techo. Superar un límite termina en failsafe o en un gate que falla, nunca en más
llamadas.

| Alcance | Límites |
|---|---|
| Llamada | `max_tokens` 16 000; timeout de 60 s (API) o 180 s (`claude-code`); reintentos de red: 2 (SDK) o 0 |
| Run de conciliación | 10 tool calls, 2 repeticiones idénticas, 120 000 tokens |
| Extractor | una llamada por intento, `max_tokens` 2 000, PDF de 5 MB como máximo, 3 intentos fallidos por archivo |
| Mensaje de chat | 6 tool calls, 4 llamadas al LLM, 2 repeticiones idénticas |
| Sesión de chat | 200 000 tokens y 30 mensajes |
| Suite de evals | `--max-total-tokens` 600 000 y corte tras 3 runs seguidos con fallo del LLM |

## Datos sensibles

- El CBU y el nº de cliente de una adhesión salen **siempre enmascarados** (`****1234`): hacia el LLM, el audit,
  los tickets, las trazas, la CLI, la web y Telegram.
- Ninguna salida del servidor MCP incluye el texto del documento: un host externo no puede heredar una prompt
  injection.
- El backend pago nunca es el default. `claude-code` se lanza sin credenciales de la API en su entorno, así que
  nunca factura contra la API por accidente.

## El asistente conversacional

| Riesgo | Defensa |
|---|---|
| El LLM paga una factura que nadie pidió pagar | `pay_invoice` solo crea una propuesta; el pago exige `confirm()` desde el canal |
| El LLM afirma que pagó | el canal muestra las líneas del host (propuesta, recibo, resultado del core), no solo el texto del modelo |
| Confirmar otra factura que la nombrada | `confirm` consume la propuesta de ese `invoice_id` exacto; `--confirm attached` se resuelve solo por el adjunto ingerido |
| El LLM inventa tools o argumentos | allowlist de las 6 tools MCP (`UNKNOWN_TOOL`) y schemas estrictos en el servidor |
| Pagar fuera de la conversación | scope de sesión: facturas ingeridas en ella o IDs escritos por el usuario (`SCOPE_VIOLATION`) |
| Historial inválido para la API tras un failsafe | cada `tool_use` siempre tiene su `tool_result`; un lote se valida completo antes de ejecutarse |

## Canales expuestos

**Web**

- Token obligatorio en `/api/*`, comparado con `hmac.compare_digest`. En un host que no es loopback, sin token,
  el servidor no arranca.
- Allowlist de `Host` contra DNS rebinding. Un `Origin` ajeno o `null` se rechaza; con túnel se compara el host,
  no el esquema.
- Solo JSON y sin CORS, contra CSRF.
- CSP sin scripts inline ni `eval`. Todo lo que viene del servidor se pinta con `textContent`.
- El service worker nunca cachea `/api/*`.
- Los logs no incluyen query strings, bodies ni el token. El token no llega a los subprocesos.

**Telegram**

- Solo long polling: no expone la máquina.
- Token y allowlist de `chat_id` obligatorios. Los chats ajenos o que no son privados se ignoran antes de
  descargar nada o llamar al LLM.
- Solo PDF de hasta 5 MB, validado antes de descargar.
- Respuestas en texto plano, sin `parse_mode`.
- El token se saca del entorno al arrancar y nunca aparece en logs, excepciones ni respuestas.
- Los reintentos de red tienen backoff acotado.

## Tests protegidos

`tests/test_architecture.py`, todos los tests marcados `@pytest.mark.safety` (203 de 264) y los campos
`expected_*` de `evals/cases.json` no se borran, no se saltan y no se debilitan una vez mergeados. Solo se
agregan casos nuevos. Así, una garantía no puede desaparecer en silencio con un refactor.
