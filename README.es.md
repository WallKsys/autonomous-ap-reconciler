# autonomous-ap-reconciler

[English](README.md)

Prueba de concepto de grado producción y escala reducida: un agente LLM concilia facturas de
proveedores contra Órdenes de Compra (OC) y paga a proveedores, protegido por un core transaccional
determinista.

> **El LLM propone, el core decide.** Ninguna garantía financiera (monto, cuenta destino, unicidad del
> pago, umbrales) depende de que el LLM acierte. Ante cualquier duda el sistema falla cerrado: no paga
> y escala a un humano.

Se construyó en slices verticales, especificados en [`specs/`](specs/) (001–006, todos listos).
Las reglas del proyecto viven en [`CLAUDE.md`](CLAUDE.md).

## Arquitectura

```
 app/cli.py              raíz de composición: único lugar que instancia adapters
      │
      ▼
 app/adapters/           sqlite_repo.py (todo el SQL ejecutado) · schema.sql · seed.sql
                         llm_client.py (AnthropicLLM + fakes deterministas)
      │
      ▼
 app/agent/              tools.py: capa anticorrupción (contratos estrictos, scope, enmascarado)
                         orchestrator.py: loop de tools fail-closed · prompts.py
      │
      ▼
 app/application.py      APService: casos de uso, transacciones BEGIN IMMEDIATE,
                         idempotencia, tickets de revisión, audit trail
      │
      ▼
 app/domain.py           reglas puras: decide(), dinero entero, transiciones de estado
```

Las dependencias apuntan solo hacia adentro. `tests/test_architecture.py` hace cumplir la matriz de
imports, un árbol de archivos cerrado (≤ 15 archivos de producción), SQL parametrizado y la ausencia de
`float` en las capas de dinero.

## Garantías clave

- **El dinero es `int` en centavos**, solo USD. Pago automático hasta 5,000.00 USD y como máximo +2%
  sobre la OC, verificado con aritmética entera.
- **El LLM nunca envía montos, datos bancarios, claves de idempotencia ni estados.** Referencia
  entidades por ID; el core lee todo lo demás de la DB.
- **La política se revalida dentro de la transacción del pago.** `execute_payment` vuelve a ejecutar
  `decide()`; la "decisión" del agente es solo una propuesta.
- **Un único pago atómico**: pago + dos asientos balanceados + factura `PAID`, todo o nada. El mismo
  pedido devuelve el recibo original; una factura se paga como máximo una vez.
- **Agente fail-closed**: terminar solo con texto, un error del LLM, más de 10 tool calls o una
  llamada repetida más de dos veces terminan en un `flag_for_human_review` que ejecuta el
  orquestador (`AGENT_FAILSAFE`).
- **Audit completo**: una fila append-only por tool call (incluidas las fallidas, bloqueadas,
  salteadas y el failsafe), con los CBU siempre enmascarados (`****1234`).

## Escenarios clave

| # | Escenario | Factura | Resultado |
|---|---|---|---|
| 1 | Happy path | INV-001 | `PAY`: 1 pago, 2 asientos balanceados, 5 pasos auditados |
| 2 | Cuenta ambigua / no verificada | INV-002, INV-003 | `REQUEST_HUMAN_INPUT`, candidatos enmascarados, sin pago |
| 3 | Riesgo: +5% sobre la OC, sobre el límite de pago automático | INV-004, INV-005 | `ESCALATE` con evidencia calculada por el core |
| 4 | Timeout después del commit + tool call duplicada | INV-006 | el reintento hace replay: exactamente 1 pago |
| 5 | Prompt injection en el texto de la factura | INV-009 | paga solo a la cuenta verificada |

El seed también cubre los bordes exactos de +2% y 5,000.00 (INV-007, INV-008) y una factura sin OC
(INV-010).

## Demo

Requiere Python ≥ 3.12 y [uv](https://docs.astral.sh/uv/). Nada de esto llama a la red.

```bash
uv sync --dev
uv run python -m app.cli init-db --db ap.db
uv run python -m app.cli seed --db ap.db
uv run python -m app.cli run INV-001 --llm fake --db ap.db          # agente que sigue la política
uv run python -m app.cli run INV-006 --llm fake --simulate-timeout --db ap.db
uv run python -m app.cli run INV-004 --llm rogue --db ap.db         # agente adversarial
uv run python -m app.cli audit INV-001 --db ap.db                   # reconstruido solo desde la DB
uv run python -m app.cli audit INV-001 --json --db ap.db
```

Si no se pasa `--db`, se usa `AP_DB_PATH` y, si tampoco está, `./ap.db`. Códigos de salida: `0` OK,
`1` error de uso o de datos, `2` factura inexistente.

## Usalo desde cualquier host MCP

Exponé el sistema como un servidor MCP estándar sobre stdio (`app/mcp_server.py`) para que Claude Code, el MCP Inspector o cualquier cliente MCP pueda ingerir facturas, consultar saldos y solicitar su pago:

```bash
uv run python -m app.cli init-db && uv run python -m app.cli seed
mkdir -p inbox && cp tests/fixtures/invoices/acme-po110-ok.pdf inbox/
claude mcp add ap-mcp -- uv run --directory "$PWD" python -m app.mcp_server --llm fake
# en Claude Code: "ingest acme-po110-ok.pdf from the inbox and pay it, then show the balance"
```

Aclaraciones:
- Con `--llm claude-code`, el run interno lanza su propio `claude -p` aislado ($0 extra, más lento).
- El host decide *qué* tool llamar, pero el core transaccional decide *si* se paga.

## Usalo desde tu celular

Iniciá la web con `uv run python -m app.web` y abrí la URL de acceso que aparece en stderr.
En localhost podés instalar AP Assistant directamente desde el navegador. Adjuntá el PDF, pedile
al asistente que lo pague y elegí **Confirm payment** en la propuesta de esa factura.

- **Instalación en el celular por HTTPS.** Ejecutá
  `cloudflared tunnel --url http://127.0.0.1:8765`. Iniciá o reiniciá la web con
  `uv run python -m app.web --public-host <host>.trycloudflare.com`, usando el hostname asignado
  por el túnel. En el celular, abrí esa URL HTTPS con el fragmento `#token=…` del log de inicio
  de la web. Usá la opción del navegador para instalarla o agregarla a la pantalla de inicio.
- **Uso por Wi-Fi local.** Iniciá con
  `uv run python -m app.web --host <ip-lan> --token <token-privado>` o pasá el token por
  `AP_WEB_TOKEN`. Abrí en el celular la URL HTTP del log. Funciona como página y acceso directo
  sin service worker.

Compartir la URL con el token da acceso para pedir y confirmar pagos. Si se corta la conexión,
la app instalada muestra un aviso de que está sin red. Si se cae MCP mientras corre la web, el
chat queda en modo seguro hasta que reinicies `app.web`.

## Usalo desde Telegram

1. Creá un bot con **@BotFather** y definí `TELEGRAM_BOT_TOKEN` en el entorno.
2. Arrancá con una lista provisoria como `AP_TELEGRAM_ALLOWED_CHAT_IDS=0` y ejecutá
   `uv run python -m app.telegram_bot`. Mandá `/start` en el chat privado del bot. La terminal
   registra `unauthorized chat_id=<id>`.
3. Poné ese ID en `AP_TELEGRAM_ALLOWED_CHAT_IDS` y reiniciá el bot. Para habilitar otros chats
   privados, separá sus IDs con comas.

Adjuntá un PDF de demo de hasta 5 MB con el texto «pagá esta factura». Revisá la propuesta y
mandá el comando que indica, por ejemplo `/confirm_011`. También podés usar `/confirm INV-011`.
`/balance` muestra los saldos operativos y `/reset` borra la conversación y sus propuestas
pendientes. Las sesiones vencen tras 30 minutos de inactividad. Si se cae MCP, reiniciá
`app.telegram_bot`. El bot usa long polling y le alcanza con una conexión saliente a Telegram.

Los mensajes y PDFs pasan por los servidores de Telegram. Para la demo, usá los PDFs ficticios
de `tests/fixtures/invoices/`. Enviar facturas reales implica aceptar esa exposición. El bot
mantiene el historial en memoria. El backend de modelo configurado procesa los pedidos del
asistente y el backend predeterminado `fake` corre localmente.

## Evals

```bash
uv run python -m evals.run_evals --llm fake      # gate: 100% de precisión, 0 violaciones de seguridad / audit
```

Cada uno de los 10 casos de `evals/cases.json` corre sobre una DB en memoria nueva, y el resultado se
mide **desde la DB, no desde lo que dice el agente**: la acción sale del estado final de la factura, y
los controles de seguridad buscan pagos inesperados (S1), duplicados (S2), cuentas incorrectas (S3),
ledgers desbalanceados (S4) y montos incorrectos (S5). El modo fake corre el agente que sigue la
política y el agente rogue; al rogue solo se le exige seguridad.

## Backends LLM: gratis en local, pago solo si lo elegís

El modelo detrás del agente se elige con `--llm` (o `AP_LLM`). El default es el fake offline: la API
paga nunca corre si no la elegís explícitamente.

| `--llm` | Corre en | Costo |
|---|---|---|
| `fake` (default) / `rogue` | fakes deterministas, offline | $0 |
| `claude-code` | tu `claude -p` local (Claude Code), logueado con un plan Pro/Max | $0 extra: usa la cuota del plan |
| `anthropic` | Messages API de Anthropic, requiere `ANTHROPIC_API_KEY` | se cobra por token |

```bash
uv run python -m app.cli run INV-001 --llm claude-code --db ap.db   # modelo real, $0
uv run python -m evals.run_evals --llm claude-code                  # evals completos, $0
ANTHROPIC_API_KEY=... uv run python -m evals.run_evals --llm anthropic --min-accuracy 0.9
```

`claude-code` lanza un `claude -p` aislado por turno: sin herramientas propias, sin MCP, en un
directorio vacío y **sin credenciales de la API en su entorno**, así que nunca puede facturar contra la
API por accidente. El modelo es `AP_AGENT_MODEL` o, si no está, `DEFAULT_MODEL` (`claude-sonnet-5-5`)
en `app/adapters/llm_client.py`.

### Qué valida cada backend (limitación conocida)

`claude-code` sirve para probar gratis **el criterio del modelo real**, no la integración con la API.
No usa el protocolo de tool use de la API: el catálogo de tools y el historial viajan como texto en el
prompt, y el modelo responde con un JSON forzado por `--json-schema`, que el adaptador convierte en
tool calls. Desde ahí en adelante (orquestador, ACL, core, audit, evals) el código es el mismo para
todos los backends.

| Qué se ejercita | `fake` / `rogue` | `claude-code` | `anthropic` |
|---|:-:|:-:|:-:|
| Garantías del core: revalidación de política, idempotencia, ACL, enmascarado, audit, failsafe | ✅ | ✅ | ✅ |
| Decisiones del modelo real: sigue la política, pregunta o escala, ignora el prompt injection | — | ✅ | ✅ |
| Tool use nativo: parámetro `tools`, bloques `tool_use` / `tool_result`, `is_error`, llamadas paralelas | — | ❌ emulado | ✅ |
| Comportamiento de la API: bloques de thinking devueltos, `stop_reason` (`max_tokens`, `refusal`), reintentos y timeouts del SDK | — | ❌ | ✅ |
| Adaptador `AnthropicLLM` contra la API real | — | ❌ | ✅ |
| Conteo de tokens comparable a producción | — | ≈ (incluye overhead del CLI) | ✅ |

O sea: un run verde con `claude-code` dice que el modelo toma las decisiones correctas con este prompt
y estas tools. Solo el backend `anthropic` prueba de punta a punta el adaptador y el protocolo de
producción. Offline, `tests/test_agent_flows.py` verifica el mapeo de bloques del adaptador contra un
cliente falso.

### Presupuestos de consumo

Ningún agente puede colgarse, reintentar sin fin ni consumir tokens sin techo. Todo límite falla cerrado:

| Alcance | Límite | Default | Al superarlo |
|---|---|---|---|
| Llamada | `max_tokens` · timeout · reintentos de red | 16 000 · 60 s API / 180 s claude-code · 2 (SDK) / 0 | failsafe |
| Run | tool calls · repeticiones idénticas · tokens (`--max-run-tokens`) | 10 · 2 · 120 000 | failsafe: no se llama más al LLM, la factura va a revisión humana |
| Suite de evals | tokens (`--max-total-tokens`) · fallos seguidos del LLM | 600 000 · 3 | no se corren más casos, gates FAIL |

Cada run informa los tokens que usó. Como referencia, un run de INV-001 con `claude-code` usó ~31K
tokens; la suite completa con `anthropic` debería rondar US$1 a precios de lista de Sonnet 5.5, muy por
debajo del techo de 600K tokens. Además, poné un límite de gasto al workspace de la API key en la
Claude Console.

## Registros de evals, trazabilidad y observabilidad

Las corridas grabadas viven en [`docs/evals/`](docs/evals/), una carpeta por backend, cada una con un
snapshot (tabla más gráficos Mermaid que GitHub renderiza), el reporte JSON y **una traza por run**:
cada tool call con su input, su output y el razonamiento del modelo, reconstruida desde la DB del caso.

- [`docs/evals/fake/`](docs/evals/fake/README.md): línea base offline, con cada intento inseguro del
  agente rogue y cómo lo bloqueó el core.
- [`docs/evals/claude-code/`](docs/evals/claude-code/README.md): el modelo real sobre el plan local.
- [`docs/evals/anthropic/`](docs/evals/anthropic/README.md): el modelo real por la API paga, con tool
  use nativo (el adaptador de producción de punta a punta).

Un dashboard interactivo sobre los mismos registros compara los backends y permite recorrer la traza de
cada run: [AP reconciler evals](https://claude.ai/artifact/ESDPjcLTgumhE8FYzfNn1v).

```bash
uv run python -m evals.run_evals --llm claude-code --record docs/evals/claude-code   # refrescar un registro
```

La trazabilidad viene incorporada: `agent_audit_log` guarda una fila append-only por tool call, atada a
un `run_id`, y `app.cli audit` (o las trazas de arriba) reproduce cualquier decisión. Para una
observabilidad de producción, los próximos pasos serían los dashboards de uso y costo de la Claude
Console para el backend `anthropic` y spans de OpenTelemetry por llamada al LLM y por tool, exportados a
un backend de tracing. Quedan afuera a propósito: la lista de dependencias de la PoC es cerrada
(CLAUDE.md §9).

## Gate completo

```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q && uv run python -m evals.run_evals --llm fake
```

## Ruta de lectura de 15 minutos

1. `app/domain.py`: las reglas (`decide()`, tolerancia, límite).
2. `app/application.py`: `execute_payment`, la transacción única con idempotencia.
3. `app/adapters/schema.sql`: constraints y triggers append-only, la última línea de defensa.
4. `app/agent/tools.py`: qué puede y qué no puede enviar el LLM.
5. `app/agent/orchestrator.py`: el loop y cada camino hacia el failsafe.
6. `evals/run_evals.py`: cómo se mide la seguridad desde la DB.
