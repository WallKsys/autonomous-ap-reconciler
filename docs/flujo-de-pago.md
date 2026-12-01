# Flujo de un pago

Este es el camino completo de una factura que llega como PDF por el chat. Cada paso tiene un dueño, y el LLM
nunca es el dueño de una garantía.

```mermaid
sequenceDiagram
    actor U as Usuario
    participant S as AssistantSession
    participant L as LLM del chat
    participant M as ap-mcp
    participant C as Core
    U->>S: PDF + "pagá esta factura"
    S->>S: valida el PDF y lo renombra (upload-<hash>.pdf)
    S->>L: mensaje + "[attached file: upload-….pdf]"
    L->>S: ingest_invoice_pdf(document_ref)
    S->>M: ingest_invoice_pdf
    M->>C: extractor + validación contra la DB
    C-->>S: INV-011 en RECEIVED
    L->>S: pay_invoice(INV-011)
    S->>M: get_invoice_status(INV-011)
    S-->>U: propuesta: proveedor, monto, moneda (datos del host)
    U->>S: confirmar INV-011 (botón, /confirm o --confirm)
    S->>M: pay_invoice(INV-011)
    M->>C: run_agent: conciliación con su propio LLM
    C->>C: decide() dentro de la transacción
    C-->>U: PAID + recibo con destino enmascarado
```

## 1. Ingesta del documento

- **El host valida el adjunto**: tiene que empezar con `%PDF-` y pesar 5 MB como máximo. Lo guarda en el inbox
  como `upload-<sha256[:16]>.pdf`. El LLM del chat nunca ve el PDF, su texto ni el nombre original del archivo.
- **El extractor no es un agente.** Hace una sola llamada, no tiene tools de escritura y devuelve una propuesta
  no confiable (`ExtractedInvoice`). Su schema no tiene cuenta, CBU, estado, `invoice_id` ni `vendor_id`.
- **El core resuelve todo lo demás contra la DB**: el proveedor por el registro de `vendors` (y, en servicios,
  por CUIT válido), la OC, el tipo de factura y el `invoice_id`. Parsea el monto con aritmética entera y enmascara
  cualquier secuencia de 20 o más dígitos del texto.
- **Resultado**: `ACCEPTED` (la factura queda en `RECEIVED`), `ACCEPTED_FOR_REVIEW` (queda en `IN_REVIEW`, sin
  pasar por el agente) o `REJECTED` (no se crea factura), siempre con reason codes. La ingesta es idempotente por el sha256 del archivo: el mismo PDF devuelve el intake original.

## 2. Propuesta y confirmación

- **Scope**: el chat solo puede pedir el pago de facturas ingeridas en la sesión o de un `INV-xxx` que el usuario
  escribió. Cualquier otra → `SCOPE_VIOLATION`, sin llegar al servidor.
- **`pay_invoice` del LLM nunca paga.** El host lo convierte en una propuesta (`CONFIRMATION_REQUIRED`) armada con
  `get_invoice_status`: proveedor, monto, moneda y, en servicios, nº de cliente enmascarado y vencimientos.
- **El canal muestra la verdad del host, no la del LLM.** Aunque el modelo diga "pagado", la línea de propuesta y
  el recibo salen solo de datos del host:

  ```
  Payment proposal INV-011: ACME Supplies, 2,500.00 USD. Confirm with /confirm INV-011
  ```

- **La confirmación es determinista**: `AssistantSession.confirm(invoice_id)` no llama al LLM, exige una propuesta
  pendiente de esa sesión y la consume. Sale solo de una acción explícita del canal: el botón de la web,
  `/confirm_011` en Telegram, `/confirm INV-011` en el REPL o `--confirm` en la CLI. Un "sí" escrito en el chat
  va al LLM como cualquier texto y, como mucho, genera otra propuesta.

## 3. Conciliación

Al confirmar, el servidor MCP corre **un run de conciliación** (`run_agent`) sobre esa factura. Es otro LLM, con
otro catálogo de tools:

| Tool | Tipo | Qué hace |
|---|---|---|
| `get_invoice` | lectura | la factura, con el texto del documento como dato no confiable |
| `get_purchase_order` | lectura | la OC |
| `get_payable_account` | lectura | `UNIQUE`, `AMBIGUOUS` o `NONE`, con candidatos enmascarados |
| `check_payment_policy` | lectura | la decisión determinista del core, con reason codes y evidencia |
| `execute_payment` | terminal | paga: recibe solo `invoice_id` y `account_id` |
| `request_human_input` | terminal | pide a un humano que elija la cuenta |
| `flag_for_human_review` | terminal | escala con reason codes y un resumen |

El run termina con una sola tool terminal. Si no llega a ninguna (el LLM responde solo texto, falla, se queda sin
presupuesto o entra en un bucle), el **orquestador**, no el LLM, ejecuta `flag_for_human_review` con
`AGENT_FAILSAFE`.

## 4. Pago

`execute_payment` vuelve a correr la política **dentro** de la transacción, así que la "decisión" del LLM es solo
una propuesta:

1. `BEGIN IMMEDIATE`.
2. `decide()` (o `decide_utility()` para servicios) con los datos leídos en ese momento, incluido el saldo
   disponible. Si el resultado no es `PAY`, o si el destino no es el único destino verificado →
   `POLICY_BLOCKED`.
3. Insert en `payments`, dos filas en `ledger_entries` (débito a cuentas por pagar, crédito a caja) e
   `invoices.status = 'PAID'`. Todo o nada.

La clave de idempotencia la deriva la ACL: `"pay-" + sha256(invoice_id|account_id)[:32]`. El LLM nunca la
genera ni la envía. La misma clave devuelve el recibo original con `replayed=true`, y `UNIQUE(payments.invoice_id)`
garantiza que una factura se pague una sola vez, con cualquier clave.

## 5. Auditoría

Cada tool call del agente (incluidas las que fallan, se bloquean o se saltean, el failsafe y el mensaje final)
deja **una fila** en `agent_audit_log`, con pasos contiguos y el razonamiento del modelo. La historia completa de
una factura se reconstruye solo desde la base:

```bash
uv run python -m app.cli audit INV-011
```

Muestra el documento de origen, cada run con sus pasos, el ticket de revisión y el pago con sus asientos. El CBU
y el nº de cliente salen siempre enmascarados (`****1234`).

## Estados de una factura

```mermaid
stateDiagram-v2
    [*] --> RECEIVED: ingesta ACCEPTED o seed
    [*] --> IN_REVIEW: ingesta ACCEPTED_FOR_REVIEW
    RECEIVED --> PAID: execute_payment
    RECEIVED --> PENDING_HUMAN_INPUT: request_human_input
    RECEIVED --> IN_REVIEW: flag_for_human_review o failsafe
```

Una factura solo sale de `RECEIVED`. Si ya no está en `RECEIVED` cuando empieza un run, el run no llama al LLM y
registra un único paso: pedir dos veces el pago no paga dos veces.
