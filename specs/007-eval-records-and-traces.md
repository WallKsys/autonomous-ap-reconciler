# Spec 007 — Registro versionado de evals y trazas del agente

**Depende de:** 006 mergeado. Enmienda aprobada por el owner: CLAUDE.md §8.3.

## Objetivo
Que una corrida de evals deje evidencia revisable en el repo: el resultado por caso, gráficos que
GitHub renderiza sin servicios externos y **la traza completa de cada run** (cada tool call con su
razonamiento), reconstruida desde la DB. Hoy los evals corren sobre DBs en memoria y esa traza se
pierde al terminar.

## Archivos
| Acción | Ruta |
|---|---|
| Modificar | `evals/run_evals.py` (`--record DIR`, trazas, snapshot markdown) |
| Modificar | `app/cli.py` (`trail_json` pública, reutilizada por los evals) |
| Crear | `tests/test_eval_records.py` |
| Crear (generados) | `docs/evals/fake/`, `docs/evals/claude-code/` |

Sin dependencias ni archivos de producción nuevos. `docs/` queda fuera del árbol cerrado de §2.

## Contratos
- `uv run python -m evals.run_evals --llm X --record DIR` escribe:
  - `DIR/report.json`: el mismo reporte que `--out`, más los metadatos de la corrida.
  - `DIR/README.md`: snapshot legible con metadatos (fecha UTC, commit, backend, modelo, duración,
    presupuestos, comando), la tabla por caso, los totales y gráficos Mermaid `xychart-beta` de tokens
    y pasos por caso (una serie por agente).
  - `DIR/traces/<agent>-<case>.json`: caso, resultado medido y la traza (`trail_json`: factura, runs con
    sus pasos, pagos con sus asientos), leída de la DB del caso antes de cerrarla.
- `render_snapshot(report) -> str` es pura sobre el reporte, para poder testearla.
- Las trazas pasan por el mismo enmascarado del audit: ningún CBU completo del seed puede aparecer.
- `report.json` no incluye las trazas (van en `traces/`).

## Criterios de aceptación
| # | Test | Marca |
|---|---|---|
| 1 | `test_record_writes_report_snapshot_and_traces` (fake: 20 trazas, snapshot con tabla, gráficos y `GATES: PASS`) | — |
| 2 | `test_traces_rebuild_audit_and_never_leak_cbu` (traza de INV-009 con 5 pasos y reasoning; ningún CBU del seed en ningún archivo grabado) | `safety` |
| 3 | `test_render_snapshot_is_pure_and_reports_failures` (un reporte con violaciones y abort se refleja en el snapshot) | — |

## Verificación
```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q && uv run python -m evals.run_evals --llm fake --record docs/evals/fake
```
