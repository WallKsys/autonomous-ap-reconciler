# Política de pago

La política vive en `app/domain.py`, en dos funciones puras: `decide()` para facturas B2B y `decide_utility()`
para facturas de servicios. Las constantes están solo ahí, y todo monto es un `int` en centavos.

## Facturas B2B (USD)

Una factura B2B es pagable si se cumple todo esto:

| Regla | Condición | Si no se cumple |
|---|---|---|
| OC | existe, es del mismo proveedor y está abierta | `ESCALATE` · `PO_NOT_FOUND`, `PO_VENDOR_MISMATCH`, `PO_NOT_OPEN` |
| Moneda | USD, igual a la de la OC | `ESCALATE` · `CURRENCY_NOT_SUPPORTED`, `CURRENCY_MISMATCH` |
| Tolerancia | `invoice_cents * 10_000 <= po_cents * 10_200` (+2%) | `ESCALATE` · `AMOUNT_VARIANCE_OVER_TOLERANCE` |
| Límite automático | `amount_cents <= 500_000` (5,000.00 USD) | `ESCALATE` · `AMOUNT_OVER_AUTO_LIMIT` |
| Saldo | `amount_cents <= available_cents` de la cuenta operativa en USD | `ESCALATE` · `INSUFFICIENT_FUNDS` |
| Cuenta destino | exactamente una cuenta verificada del proveedor | `REQUEST_HUMAN_INPUT` · `ACCOUNT_AMBIGUOUS`, `NO_VERIFIED_ACCOUNT` |

- Facturar por debajo de la OC está permitido.
- Si hay motivos de escalada y de input humano a la vez, gana `ESCALATE`.
- Una factura ya pagada da `ALREADY_PAID`, y una que no está en `RECEIVED`, `ESCALATE` con `INVOICE_NOT_PAYABLE`.

## Facturas de servicios de Argentina (ARS)

Luz, gas e internet. El tipo de factura lo fija `vendors.kind` en la DB, nunca el extractor.

| Regla | Condición | Si no se cumple |
|---|---|---|
| Moneda | ARS | `ESCALATE` · `CURRENCY_NOT_SUPPORTED` |
| Vencimiento | el monto lo fija el core según el vencimiento vigente: 1º o 2º (con recargo) | vencida → `ESCALATE` · `BILL_OVERDUE` |
| Límite automático | monto ≤ `UTILITY_AUTO_APPROVAL_LIMIT_CENTS` (500,000.00 ARS) | `ESCALATE` · `AMOUNT_OVER_AUTO_LIMIT` |
| Monto usual | ≤ 150% del promedio de los últimos 3 pagos de la adhesión o, sin historial, del monto típico declarado al adherir | `ESCALATE` · `AMOUNT_ABOVE_USUAL` |
| Saldo | monto ≤ saldo disponible en ARS | `ESCALATE` · `INSUFFICIENT_FUNDS` |
| Destino | una adhesión verificada cuyo nº de cliente coincide con el de la factura | `CUSTOMER_REF_MISMATCH` o `NO_VERIFIED_ACCOUNT` |

- **Adhesiones.** El destino de un pago de servicio es siempre una adhesión de `biller_enrollments`. Las crea
  **solo el owner por CLI** (`enroll`). Ninguna tool, MCP, chat ni canal puede crearlas ni modificarlas.
- **Fecha de facturación.** Los vencimientos se evalúan en la zona horaria de Argentina
  (`BILLING_UTC_OFFSET_HOURS = -3`) con un reloj inyectado, así que los tests son deterministas.
- **Emisor.** Se resuelve por CUIT válido. Un CUIT que no coincide con el registrado → la ingesta da `REJECTED`.

## Saldo de la cuenta operativa

Todo pago sale de la cuenta operativa de su moneda. El saldo no se guarda: se calcula como el saldo inicial
menos los créditos de caja de esa moneda, y se vuelve a calcular dentro de la transacción del pago. Sin cuenta en
esa moneda, el disponible es 0.

## Reason codes

| Grupo | Códigos |
|---|---|
| OC y moneda | `PO_NOT_FOUND`, `PO_VENDOR_MISMATCH`, `PO_NOT_OPEN`, `PO_ALREADY_INVOICED`, `CURRENCY_MISMATCH`, `CURRENCY_NOT_SUPPORTED` |
| Montos y saldo | `AMOUNT_OVER_AUTO_LIMIT`, `AMOUNT_VARIANCE_OVER_TOLERANCE`, `AMOUNT_ABOVE_USUAL`, `INSUFFICIENT_FUNDS` |
| Destino | `ACCOUNT_AMBIGUOUS`, `NO_VERIFIED_ACCOUNT`, `CUSTOMER_REF_MISMATCH` |
| Servicios | `BILL_OVERDUE`, `BILL_PERIOD_ALREADY_INVOICED` |
| Ingesta | `DOCUMENT_UNREADABLE`, `EXTRACTION_FAILED`, `VENDOR_UNKNOWN`, `DUPLICATE_VENDOR_INVOICE` |
| Estado y agente | `INVOICE_NOT_PAYABLE`, `AGENT_FAILSAFE` |

## Datos demo

`seed` carga 10 facturas (`INV-001` a `INV-010`) que cubren el camino feliz, las cuentas ambiguas o no
verificadas, los riesgos de monto, los bordes exactos (+2% y 5,000.00 USD), un timeout después del commit, una
factura sin OC y una prompt injection en el texto. También crea las cuentas operativas: 20,000.00 USD y
1,000,000.00 ARS. Los PDFs de ejemplo, incluidos los de servicios, están en `tests/fixtures/invoices/`.
