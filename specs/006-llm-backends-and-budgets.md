# Spec 006 — Backends LLM configurables y presupuestos de consumo

**Depende de:** 005 mergeado. Enmienda aprobada por el owner: CLAUDE.md §7.6 y §7.8.

## Objetivo
Poder probar el agente con un modelo real **sin gastar dinero** (Claude Code local con el plan del
usuario) o contra la **API de Anthropic** (pago), elegido por configuración. Y que ningún agente pueda
colgarse, reintentar sin fin ni consumir tokens sin techo: todo límite superado termina fail-closed.

## Archivos
| Acción | Ruta |
|---|---|
| Modificar | `app/agent/orchestrator.py` (`TokenUsage`, presupuesto de tokens por run, causa del failsafe) |
| Modificar | `app/agent/prompts.py` (prompt de turno para el backend `claude-code`) |
| Modificar | `app/adapters/llm_client.py` (`ClaudeCodeLLM`, límites del cliente Anthropic, usage) |
| Modificar | `app/cli.py`, `evals/run_evals.py` (selección de backend y presupuestos) |
| Crear | `tests/test_llm_backends_and_budgets.py` |

Sin dependencias nuevas (`subprocess`, `tempfile` y `shutil` son stdlib). Sin archivos de producción nuevos.

## Backends (`--llm`, o env `AP_LLM`; default `fake`)
| Backend | Dónde corre | Costo |
|---|---|---|
| `fake` / `rogue` | fakes deterministas, offline | $0 |
| `claude-code` | CLI `claude -p` local, con el login del plan (Pro/Max) | $0 extra: consume la cuota del plan |
| `anthropic` | Messages API, requiere `ANTHROPIC_API_KEY` | pago por tokens |

- El backend pago **nunca es el default**: hay que elegirlo explícitamente (flag o `AP_LLM`).
- El modelo de `claude-code` y `anthropic` se resuelve igual: `AP_AGENT_MODEL` > `DEFAULT_MODEL`.

### `ClaudeCodeLLM(model=None, timeout_s=180.0, runner=None)`
- Un proceso `claude -p` por turno, sin estado: el loop lo sigue controlando el orquestador.
- Aislamiento: `--tools ""` (sin herramientas propias), `--no-session-persistence`,
  `--strict-mcp-config`, `--disable-slash-commands`, `cwd` en un directorio temporal vacío (no carga el
  `CLAUDE.md` del repo) y entorno **sin** `ANTHROPIC_API_KEY` ni `ANTHROPIC_AUTH_TOKEN`, para que nunca
  facture contra la API.
- `--system-prompt SYSTEM_PROMPT`; el historial y el catálogo de tools van por stdin
  (`prompts.claude_code_turn_prompt`); `--json-schema` exige `{"text", "tool_calls": [{"name", "input"}]}`
  con `name` dentro del catálogo cerrado y como máximo 3 llamadas.
- Exit code ≠ 0, `is_error`, JSON inválido o timeout → excepción → el orquestador ejecuta el failsafe.
- `runner` inyectable: los tests nunca ejecutan `claude`.
- **Limitación conocida (documentada en el README):** el tool use se emula con JSON forzado por
  `--json-schema`. `claude-code` valida las decisiones del modelo real y todo el pipeline posterior, pero
  no el protocolo nativo (`tools`, bloques `tool_use`/`tool_result`, `stop_reason`, bloques de thinking,
  reintentos del SDK) ni el adaptador `AnthropicLLM` contra la API: eso solo lo prueba `anthropic`.

## Presupuestos (todos fail-closed)
| Nivel | Límite | Default | Al superarlo |
|---|---|---|---|
| Llamada | `max_tokens` | 16 000 | el modelo corta; sin tool call → failsafe |
| Llamada | timeout | API 60 s · `claude-code` 180 s | excepción → failsafe |
| Llamada | reintentos de red | API: 2 del SDK (429/5xx) · `claude-code`: 0 | excepción → failsafe |
| Run | tool calls (`max_steps`) | 10 | failsafe (ya existente) |
| Run | llamada idéntica repetida | 2 | failsafe (ya existente) |
| Run | tokens (`max_run_tokens`) | 120 000 | no se vuelve a llamar al LLM → failsafe |
| Suite de evals | tokens (`--max-total-tokens`) | 600 000 | no se corren más casos → gate FAIL |
| Suite de evals | runs seguidos con fallo del LLM | 3 | se corta la suite → gate FAIL |

- Tokens = entrada + escritura y lectura de cache + salida, según el `usage` que reporta cada backend.
- El presupuesto de un run se chequea **antes** de cada llamada al LLM: el peor caso de un run es
  `max_run_tokens` + una llamada; el de la suite, `max_total_tokens` + un run.
- `RunResult` agrega `tokens: int` y `failsafe_cause: str | None`. La CLI y los evals los reportan.

## Criterios de aceptación
| # | Test | Marca |
|---|---|---|
| 1 | `test_claude_code_command_is_isolated_and_never_bills_api` (argv, `cwd` fuera del repo, env sin API key aunque esté definida) | `safety` |
| 2 | `test_claude_code_maps_structured_output_and_usage` | — |
| 3 | `test_claude_code_failures_end_in_failsafe` (exit ≠ 0, `is_error`, JSON inválido, timeout → failsafe, 0 pagos) | `safety` |
| 4 | `test_run_token_budget_triggers_failsafe` | `safety` |
| 5 | `test_anthropic_client_limits_and_usage` (cliente con `max_retries=2`, `timeout=60`; usage mapeado) | — |
| 6 | `test_cli_backend_selection_defaults_offline` (sin flag ni env → `fake`; `AP_LLM`; `claude` ausente → exit 1) | `safety` |
| 7 | `test_evals_suite_token_budget_aborts_and_fails_gate` | `safety` |
| 8 | `test_evals_circuit_breaker_on_consecutive_llm_failures` | `safety` |

## Verificación
```bash
uv sync --dev && uv run ruff check . && uv run ruff format --check . && uv run mypy app \
  && uv run pytest -q && uv run python -m evals.run_evals --llm fake
```
Opcional, fuera de CI: `uv run python -m evals.run_evals --llm claude-code` ($0, cuota del plan) y
`--llm anthropic` (pago).

## Foco de revisión
Que ningún camino reintente sin techo; que el backend pago nunca se active por defecto; que
`claude-code` no pueda facturar contra la API ni leer el repo; que los fakes y los tests sigan offline.
