# Arquitectura

## Capas

Las dependencias apuntan solo hacia adentro. El dominio no conoce la base de datos, el agente no conoce los
adaptadores y ningún canal toca la base de datos directamente.

```mermaid
flowchart TB
    subgraph roots["Composiciones raíz (las únicas que instancian adaptadores)"]
        cli["app/cli.py<br/>CLI y chat"]
        mcp["app/mcp_server.py<br/>servidor MCP ap-mcp"]
        web["app/web.py + app/static/<br/>web PWA"]
        tg["app/telegram_bot.py<br/>bot de Telegram"]
    end
    subgraph adapters["app/adapters/"]
        repo["sqlite_repo.py<br/>todo el SQL ejecutado"]
        llm["llm_client.py<br/>Anthropic, claude-code y fakes"]
        mcpc["mcp_client.py<br/>cliente MCP e inbox"]
    end
    subgraph agent["app/agent/"]
        tools["tools.py<br/>ACL: contratos estrictos"]
        orch["orchestrator.py<br/>loop agéntico y failsafe"]
        asst["assistant.py<br/>sesión de chat y confirmación"]
        prompts["prompts.py<br/>único lugar con prompts"]
    end
    app["app/application.py<br/>casos de uso, transacciones, idempotencia, audit"]
    dom["app/domain.py<br/>reglas puras: decide(), dinero entero, estados"]
    roots --> adapters --> agent --> app --> dom
```

| Módulo | Puede importar | No puede importar |
|---|---|---|
| `app.domain` | `dataclasses`, `enum`, `typing`, `datetime` | cualquier `app.*`, `pydantic`, `sqlite3`, `anthropic`, I/O |
| `app.application` | `app.domain` y stdlib | `sqlite3`, `pydantic`, `anthropic`, `app.agent`, `app.adapters` |
| `app.agent` | `app.application`, `app.domain`, `pydantic`, stdlib | `sqlite3`, `anthropic`, `mcp`, `app.adapters` |
| `app.adapters` | lo anterior, `sqlite3`, `anthropic` (y `mcp` solo en `mcp_client.py`) | composiciones raíz |
| Composiciones raíz y `evals` | todo (`mcp` solo en `mcp_server.py`) | — |

`tests/test_architecture.py` hace cumplir esta matriz analizando el AST de cada archivo. También verifica que el
árbol de archivos sea cerrado (cada archivo de producción tiene que estar en una lista permitida), que haya como
máximo 22 archivos de producción no vacíos, que todo el SQL esté parametrizado y que no haya `float` en las
capas de dinero.

## Cómo viaja un pedido

Los canales conversacionales no conocen el core: hablan con un servidor MCP propio, el mismo que puede usar
cualquier host MCP externo.

```mermaid
flowchart LR
    user(("Usuario")) --> canal["CLI chat · web · Telegram"]
    canal --> sesion["AssistantSession<br/>scope, budgets, confirmación"]
    sesion --> llm2["LLM del chat"]
    sesion --> prov["McpToolProvider"]
    host["Host MCP externo<br/>(Claude Code, Inspector)"] --> server
    prov -- stdio --> server["ap-mcp<br/>6 tools"]
    server --> core["APService + run_agent<br/>core transaccional"]
    core --> db[("SQLite")]
```

- **`AssistantSession`** decide qué tools existen, qué facturas se pueden pedir pagar, cuántas llamadas se
  permiten y qué pasa si algo falla. El LLM del chat elige qué tool usar y cómo responder.
- **`ap-mcp`** expone un catálogo cerrado de 6 tools. Ninguna recibe montos, destinos, claves ni rutas libres.
- **`run_agent`** es el agente de conciliación: otro LLM, con su propio catálogo de 7 tools, que trabaja sobre
  una sola factura.

## Persistencia

SQLite, con el esquema en `app/adapters/schema.sql`.

| Tabla | Para qué | Mutabilidad |
|---|---|---|
| `vendors`, `vendor_accounts`, `purchase_orders` | proveedores, cuentas (CBU) verificadas y OC | datos de referencia |
| `invoices`, `utility_bills` | facturas y los datos de servicios (vencimientos, nº de cliente) | solo cambia `status` |
| `biller_enrollments` | adhesiones a empresas de servicios, creadas solo por el owner | datos de referencia |
| `payments`, `ledger_entries` | pagos y asientos de doble entrada | **inmutables** (triggers) |
| `agent_audit_log` | una fila por tool call del agente | **inmutable** (triggers) |
| `document_intake` | cada ingesta de PDF y su resultado | **inmutable** (triggers) |
| `operating_accounts` | saldo inicial por moneda | **inmutable** (triggers) |

El saldo nunca se guarda: se deriva como saldo inicial menos la suma de los asientos de caja, y se recalcula
dentro de la transacción de cada pago.

## Árbol de producción

```
app/domain.py                Reglas financieras puras
app/application.py           Puerto Repository + APService
app/adapters/schema.sql      DDL
app/adapters/seed.sql        Datos demo
app/adapters/sqlite_repo.py  Único lugar con SQL ejecutado
app/adapters/llm_client.py   AnthropicLLM, ClaudeCodeLLM y fakes deterministas
app/adapters/mcp_client.py   McpToolProvider e InboxAttachmentStore
app/agent/tools.py           ACL: contratos y gateway de tools
app/agent/orchestrator.py    Loop agéntico y failsafe
app/agent/assistant.py       Asistente de chat: scope, budgets, confirmación
app/agent/prompts.py         Único lugar con prompts
app/cli.py                   Composición raíz CLI
app/mcp_server.py            Composición raíz MCP
app/web.py                   Composición raíz HTTP
app/static/                  index.html, app.js, sw.js, manifest.webmanifest, icon.svg
app/telegram_bot.py          Composición raíz Telegram
evals/cases.json, evals/run_evals.py
```

## Stack

Python ≥ 3.12 gestionado solo con `uv`. Runtime: `pydantic`, `anthropic` y `mcp` (SDK oficial). Desarrollo:
`pytest`, `ruff` y `mypy` en modo estricto. La web y el bot usan solo la librería estándar (`http.server`,
`urllib`): sin frameworks, sin ORMs y sin frameworks de agentes.
