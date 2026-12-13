# Agente autonomo de tareas verificables (Cortensor Hackathon #5)

Recibe un objetivo, lo divide en subtareas, las ejecuta con el SDK `openminion` (proveedor Cortensor),
valida esquema y consistencia de cada salida antes de avanzar y se recupera solo ante cortes o fallos de nodo.
Los fallos del SDK quedan en `SDK_FEEDBACK.md`.

## Requisitos
```
.venv\Scripts\python.exe -m pip install python-dotenv    # el SDK openminion ya esta en .venv
copy .env.example .env                                   # solo si usas Telegram o variables CORTENSOR_*
```

## Comandos
| Para | Comando |
|---|---|
| Simular todo (sin red ni cuota, no escribe en el proyecto) | `python -m src.agent "tu objetivo" --dry-run` |
| Simular con fallos inyectados (nodo caido, timeouts, respuestas malformadas) | `python -m src.agent "tu objetivo" --dry-run --chaos` |
| Correr de verdad (necesita un nodo/router Cortensor) | `python -m src.agent "tu objetivo"` |
| Reanudar tras `paused` | repetir **exactamente el mismo comando** |
| Reanudar con id explicito | `python -m src.agent "tu objetivo" --run-id mi-run` (usar el mismo `--run-id` siempre) |
| Tests | `python -m pytest -q` |

Codigos de salida: `0` terminado, `1` fallido, `2` pausado (nodo inalcanzable; checkpoint intacto).

Sin `--run-id`, el id se deriva del objetivo, asi que repetir el comando continua desde
`data/minion/checkpoints/<run_id>.json` sin rehacer subtareas ya validadas; un run terminado devuelve su reporte
sin llamar al SDK. Opciones utiles: `--timeout SEGUNDOS` (por llamada, default 120), `--max-subtasks N`,
`--state-dir DIR`, `--feedback RUTA`.

## Variables de entorno que lee el SDK (openminion 0.1.26)
El SDK lee solo el entorno del proceso; en modo real `src.agent` carga las `CORTENSOR_*` desde `.env`
(las del sistema tienen prioridad).

| Variable | Para que |
|---|---|
| `CORTENSOR_API_URL` | URL del nodo/router (default `http://127.0.0.1:8080/api/v2/completions`) |
| `CORTENSOR_API_KEY` | API key (opcional: el proveedor no la exige) |
| `CORTENSOR_API_MODE`, `CORTENSOR_SESSION_ID`, `CORTENSOR_SESSION_IDS`, `CORTENSOR_SESSION_POOL`, `CORTENSOR_DEDICATED_SESSION_IDS`, `CORTENSOR_EPHEMERAL_SESSION_IDS`, `CORTENSOR_SESSION_PARALLEL_REQUESTS`, `CORTENSOR_SESSION_RETRY_ROUNDS`, `CORTENSOR_MAX_TOKENS` | modo de API, sesiones y limites del router |
| `OPENMINION_HOME`, `OPENMINION_DATA_ROOT`, `OPENMINION_CONFIG_PATH` | el adaptador las fija hacia `data/minion/` para aislar el estado del SDK (no hace falta tocarlas) |

El **modelo** (`gpt-oss-20b` por defecto) y los **timeouts** del proveedor no son variables de entorno:
estan en `data/minion/openminion.json`, generado por el adaptador.

## Resiliencia (base `v2-core`)
Sobre la base de `v2-core` (`core/`: circuit breaker, backoff exponencial con jitter, watchdog, escrituras atomicas) el
agente nunca muere por un nodo caido: `ProviderChain` reintenta, el orquestador pausa la corrida con checkpoint y
reintenta cada 30 s, y `SIGINT`/`SIGTERM`/Ctrl+Break guardan el checkpoint y salen con codigo 130 sin dejar locks.
Endurecimiento frente al SDK (`tests/test_sdk_edge_cases.py`):
- Lock entre procesos alrededor del arranque del SDK (`bootstrap_lock`): evita `database is locked` al solapar reinicios.
- `sqlite3.Error` es reintentable; prompts vacios/no-str se rechazan sin llamar al SDK; NUL y surrogates sueltos se limpian;
  prompts > 200 000 caracteres se recortan.
- Hallazgos nuevos del SDK (#8, #9, #11, #12, #13) con reproduccion y traceback en `SDK_FEEDBACK.md`; el mas grave:
  `PRAGMA journal_mode=WAL` antes de `busy_timeout` rompe el arranque de dos procesos sobre el mismo estado.
- Si el nodo en `127.0.0.1:8080` rechaza conexiones es externo (no levantado): el agente queda en pausa y reanuda solo.

## Telegram
`TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` en `.env` (los dos o ninguno). En `--dry-run` los mensajes solo se imprimen.

## Estructura
`src/agent.py` flujo principal · `src/orchestrator.py` plan/ejecucion/validacion · `src/cortensor_adapter.py`
reintentos, circuit breaker, aislamiento y checkpoints · `src/sdk_telemetry.py` reporte `SDK_FEEDBACK.md` ·
`src/dry_run.py` SDK simulado · `core/` base de resiliencia del template.
