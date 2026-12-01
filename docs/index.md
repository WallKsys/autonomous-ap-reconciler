# AP Reconciler · Documentación

Un agente LLM concilia facturas de proveedores contra órdenes de compra (OC) y les paga. Lo protege un core
transaccional determinista. Es una prueba de concepto de **grado producción a escala reducida**: pocas piezas,
pero cada garantía financiera está implementada, testeada y medida.

> **El LLM propone, el core decide.** Ninguna garantía financiera (monto, cuenta destino, unicidad del pago,
> umbrales) depende de que el LLM acierte. Ante cualquier duda el sistema falla cerrado: no paga y escala a un
> humano.

Sobre ese core hay un asistente conversacional que recibe un PDF y "pagá esta factura". Se usa desde la terminal,
desde el celular (web instalable) o desde Telegram, y opera **solo a través de un servidor MCP propio**. Un pago
pedido por chat nunca se ejecuta sin que el usuario lo confirme.

## Por dónde empezar

| Si querés saber... | Leé |
|---|---|
| Cómo está armado y qué depende de qué | [Arquitectura](arquitectura.md) |
| Qué pasa desde que llega un PDF hasta que sale el pago | [Flujo de un pago](flujo-de-pago.md) |
| Cuándo se paga, cuándo se escala y con qué motivo | [Política de pago](politica.md) |
| Qué garantías hay y qué las hace cumplir | [Garantías y seguridad](garantias.md) |
| Cómo se usa: CLI, MCP, chat, web y Telegram | [Canales](canales.md) |
| Cómo se mide que el agente es seguro | [Evals](evals.md) |
| Cómo se construyó con dos agentes y un humano | [Proceso](proceso.md) |

Orden de lectura recomendado: **arquitectura → flujo de un pago → garantías**. La política y los canales sirven
de referencia.

## En números

| | |
|---|---|
| Archivos de producción | 22 como máximo (lo verifica `tests/test_architecture.py`) |
| Tests | 264, de los cuales 203 son de seguridad (`@pytest.mark.safety`) |
| Casos de eval | 26 de conciliación (EV) y 9 conversacionales (CH), cada uno con un agente que sigue la política y uno adversario |
| Dependencias de runtime | `pydantic`, `anthropic` y `mcp` |
| Costo de correr todo | $0: los tests y el gate usan LLMs falsos deterministas y nunca llaman a la red |

## Fuera de este sitio

El código, la constitución del proyecto ([`CLAUDE.md`](https://github.com/WallKsys/autonomous-ap-reconciler/blob/main/CLAUDE.md)),
las specs de cada slice y los registros de evals con sus trazas están en el
[repositorio](https://github.com/WallKsys/autonomous-ap-reconciler). El menú **En GitHub** los enlaza.

> **Fuente única.** Este sitio se genera desde la carpeta `docs/` del repositorio en cada push a `main` que la
> toque. No tiene contenido propio.
