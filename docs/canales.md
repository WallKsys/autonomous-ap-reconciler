# Canales

Todos los canales usan el mismo core y las mismas garantías. Requisitos: Python ≥ 3.12 y
[uv](https://docs.astral.sh/uv/). Salvo que elijas un backend real, nada llama a la red.

```bash
uv sync --dev
uv run python -m app.cli init-db
uv run python -m app.cli seed
```

`--db` cae en `AP_DB_PATH` y si no, en `./ap.db`.

## Backends de LLM

Se eligen con `--llm` (o `AP_LLM`). El default es el fake offline: el backend pago nunca corre si no lo pedís.

| `--llm` | Corre en | Costo |
|---|---|---|
| `fake` (default) / `rogue` | fakes deterministas, offline | $0 |
| `claude-code` | tu `claude -p` local, con la cuota de tu plan de Claude | $0 extra |
| `anthropic` | Messages API, con `ANTHROPIC_API_KEY` | se factura por token |

El modelo sale de `AP_AGENT_MODEL` o, si no está, de `DEFAULT_MODEL` (`claude-sonnet-5-5`). `claude-code` ejercita
el criterio del modelo real, pero no el protocolo de tool use de la API: el catálogo y el historial viajan como
texto y el modelo responde con JSON forzado por `--json-schema`. Solo `anthropic` prueba de punta a punta el
adaptador de producción.

## CLI

| Comando | Qué hace |
|---|---|
| `balance` | saldos de las cuentas operativas |
| `ingest <pdf> [--run]` | ingiere un PDF; con `--run`, corre la conciliación si quedó en `RECEIVED` |
| `run <INV-xxx> [--simulate-timeout]` | corre el agente sobre una factura |
| `audit <INV-xxx> [--json]` | reconstruye la historia de una factura solo desde la DB |
| `enroll --vendor-id … --name … --cuit … --customer-ref … --reference-amount …` | adhiere una empresa de servicios (solo el owner) |
| `chat` | el asistente conversacional |

```bash
uv run python -m app.cli run INV-001 --llm fake                  # agente que sigue la política
uv run python -m app.cli run INV-004 --llm rogue                 # agente adversario: el core lo bloquea
uv run python -m app.cli ingest tests/fixtures/invoices/acme-po110-ok.pdf --run
uv run python -m app.cli audit INV-001
```

Códigos de salida: `0` OK, `1` error de uso o de datos, `2` factura inexistente. En la CLI, quien corre `run` es
el owner operando directo: no hay propuesta ni confirmación, pero el core sigue decidiendo si se paga.

## Chat en la terminal

```bash
uv run python -m app.cli chat                                     # REPL: /attach <pdf>, /confirm INV-xxx, /quit
uv run python -m app.cli chat --once "pay this invoice" \
  --attach tests/fixtures/invoices/acme-po110-ok.pdf              # muestra la propuesta, no paga
uv run python -m app.cli chat --once "pay this invoice" \
  --attach tests/fixtures/invoices/acme-po110-ok.pdf --confirm attached
```

`--llm` elige el LLM del chat, y `--run-llm` el del run de conciliación dentro del servidor MCP (por default, el
mismo que `--llm`).

## Desde cualquier host MCP

`app/mcp_server.py` es un servidor MCP estándar por stdio:

```bash
mkdir -p inbox && cp tests/fixtures/invoices/acme-po110-ok.pdf inbox/
claude mcp add ap-mcp -- uv run --directory "$PWD" python -m app.mcp_server --llm fake
```

| Tool | Input | Efecto |
|---|---|---|
| `ingest_invoice_pdf` | `document_ref` (nombre de un archivo del inbox) | ingesta |
| `list_invoices` | `view`, `limit` | lectura |
| `get_invoice_status` | `invoice_id` | lectura |
| `get_cash_balance` | — | lectura |
| `pay_invoice` | `invoice_id` | un run de conciliación: el core decide si paga |
| `get_audit_trail` | `invoice_id` | lectura, enmascarada |

El catálogo es cerrado y no hay tools de configuración (`enroll`, `seed`, `init-db`). Desde un host externo,
`pay_invoice` corre la conciliación directamente; la confirmación es la del propio host (Claude Code pide permiso
por cada tool call). El host decide *qué* tool llamar, y el core decide *si* se paga.

## Web instalable (PWA)

```bash
uv run python -m app.web          # imprime en stderr la URL de acceso con #token=…
```

Chat con adjuntos, saldo, traza de cada factura y una tarjeta **Confirm payment** por cada propuesta.

- **En el celular por HTTPS:** `cloudflared tunnel --url http://127.0.0.1:8765` y después
  `uv run python -m app.web --public-host <host>.trycloudflare.com`. Se instala desde el navegador.
- **Por Wi-Fi local:** `uv run python -m app.web --host <ip-lan> --token <token-privado>` (o con `AP_WEB_TOKEN`).
  Funciona como página y como acceso directo, sin service worker.

Compartir la URL con el token equivale a dar acceso para pedir y confirmar pagos. Si el servidor MCP se cae, el
chat falla cerrado hasta reiniciar `app.web`.

## Telegram

1. Creá un bot con @BotFather y exportá `TELEGRAM_BOT_TOKEN`.
2. Arrancá con una allowlist cualquiera (`AP_TELEGRAM_ALLOWED_CHAT_IDS=0`):
   `uv run python -m app.telegram_bot`. Mandale `/start` al bot y tomá el `chat_id` que aparece en el log como
   `unauthorized chat_id=<id>`.
3. Poné ese ID en `AP_TELEGRAM_ALLOWED_CHAT_IDS` (varios, separados por coma) y reiniciá.

Mandá un PDF con el texto "pagá esta factura", revisá la propuesta y confirmá con el comando que muestra, por
ejemplo `/confirm_011`. También hay `/balance`, `/reset` y `/start`. Las sesiones vencen a los 30 minutos de
inactividad. Los mensajes y los PDFs pasan por los servidores de Telegram: para la demo, usá los PDFs ficticios del
repo.
