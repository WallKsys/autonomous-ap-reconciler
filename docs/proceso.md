# Proceso

El proyecto se construyó con dos agentes de IA y un humano, cada uno con un rol fijo. La regla de fondo es la misma
que en el producto: **un agente propone y un mecanismo determinista decide**. Acá el mecanismo son los tests, el
gate y la revisión.

## Roles

| Rol | Quién | Qué hace |
|---|---|---|
| Planificador y revisor | Claude | escribe la constitución (`CLAUDE.md`) y las specs, y revisa cada slice |
| Implementador | Antigravity | implementa un slice por vez, con TDD, sin tocar la constitución ni las specs |
| Owner | humano | aprueba cada spec, cada enmienda, cada commit y cada push |

## Reglas para el implementador

- **Solo el slice activo.** Nada de adelantar trabajo de slices futuros.
- **Sin reinterpretar.** Si un criterio es imposible, ambiguo o contradictorio, se detiene y reporta
  `BLOCKER: <descripción>`.
- **TDD.** Primero los tests que lista el spec, confirmando que fallan, después la implementación.
- **Tests protegidos.** `tests/test_architecture.py`, los tests `@pytest.mark.safety` y los campos `expected_*` de
  las evals no se borran, no se saltan y no se debilitan. Solo se agregan casos nuevos.
- **Árbol y dependencias cerrados.** No se agregan archivos de producción ni dependencias fuera de la lista
  permitida. El entorno se gestiona solo con `uv`.
- **Definición de terminado.** El slice está terminado cuando cada criterio de aceptación tiene un test que pasa y
  el gate completo pasa.

```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q && uv run python -m evals.run_evals --llm fake
```

## Ciclo de un slice

```mermaid
flowchart LR
    spec["Spec + enmienda a<br/>CLAUDE.md"] --> ok1{"Owner<br/>aprueba"}
    ok1 --> impl["Antigravity<br/>implementa con TDD"]
    impl --> rev["Claude revisa:<br/>gate, diff, tests protegidos,<br/>prueba en vivo"]
    rev -->|defectos| enm["Enmienda X.1<br/>sobre el mismo slice"]
    enm --> impl
    rev -->|aprobado| push["Owner aprueba<br/>el push"]
```

Si la revisión encuentra un defecto, no se corrige en silencio: se escribe una **enmienda** (por ejemplo 010.1) que
se implementa sobre el mismo slice antes del push. Si el defecto está en el propio spec, también se corrige con una
enmienda. Antes de los slices 012, 013 y 014, además, se revisó el spec contra el estado real del repo y se le
agregó una sección de ajustes, para que el implementador no se trabara.

## Slices

| Slice | Tema | Enmiendas |
|---|---|---|
| 001 | Dominio puro y guardas de arquitectura | — |
| 002 | Persistencia y core transaccional idempotente | — |
| 003 | Capa de tools / anti-corruption layer | — |
| 004 | Orquestador agéntico, adaptadores LLM y audit trail | — |
| 005 | CLI, suite de evals y README | — |
| 006 | Backends LLM configurables y presupuestos de consumo | — |
| 007 | Registro versionado de evals y trazas del agente | — |
| 008 | Ingesta de facturas PDF (B2B) | 008.1 |
| 009 | Saldo de la cuenta operativa e `INSUFFICIENT_FUNDS` | 009.1 |
| 010 | Facturas de servicios de Argentina | 010.1 |
| 011 | Servidor MCP `ap-mcp` | 011.1 |
| 012 | Asistente conversacional (host MCP) | agregado previo, 012.1, 012.2 |
| 013 | Web responsive + PWA | agregado previo |
| 014 | Bot de Telegram | agregado previo |

## Qué encontraron las revisiones

Algunos ejemplos de defectos que el gate no detectaba y la revisión sí:

- **011.1.** El servidor MCP tenía una puerta trasera de test (`AP_TEST_SIMULATE_INTERNAL_ERROR`). El test que
  pretendía verificar el mapeo de errores pasaba aunque ese mapeo estuviera roto.
- **012.1.** Si el servidor MCP se caía a mitad de un turno, el error volvía al LLM en lugar de disparar el
  failsafe. Un failsafe a mitad de un lote, además, dejaba el historial inválido para la API. También apareció un
  hueco de diseño: el chat podía pagar una factura que el usuario solo había preguntado. De ahí salió la
  confirmación determinista.
- **012.2.** `--confirm attached` podía confirmar otra factura que la adjunta. Se reprodujo en vivo antes de
  corregirlo.
- **013 y 014, antes de implementar.** Faltaba una regla en la matriz de imports, el chequeo de `Origin` habría
  bloqueado el túnel HTTPS y el token del bot iba a quedar en el entorno de los subprocesos.

## La constitución

[`CLAUDE.md`](https://github.com/WallKsys/autonomous-ap-reconciler/blob/main/CLAUDE.md) es la fuente de verdad de
las reglas: arquitectura, reglas de dinero, persistencia, idempotencia, diseño de tools, reglas del agente, audit,
stack y calidad. Solo el owner aprueba cambios, y cada slice que necesitó uno trajo su enmienda.
