# SDK_FEEDBACK

Technical report on the behaviour of the `openminion` SDK observed by this agent. Entries below the
marker are appended automatically by `src/sdk_telemetry.py`: UTC timestamp, SDK method, sanitized
parameters, latency, failure category and traceback.


## Static findings (source review + measurements, openminion 0.1.26, Windows 11, Python 3.12)

| # | Finding | Evidence |
|---|---------|----------|
| 1 | There is no `OpenMinion` class. The public API is `Agent`, `APIRuntime`, `AgentRunResult`, `OpenMinionConfig`, `ProviderError`, `TurnTimeoutError`, `AgentOutputValidationError`. Easy to trip over when integrating from the project name. | `openminion/__init__.py` `_LAZY_EXPORTS` |
| 2 | `Agent.run()` / `run_stream()` are synchronous only. Callers that need a hard deadline must add their own watchdog thread; `timeout_seconds` alone is the only guard. | `api/agent.py` |
| 3 | The runtime is built lazily inside the first `Agent.run()`: ~2.95 s measured here and ~15 SQLite files created, counted against that call's timeout. There is no public warm-up (we call the private `_ensure_runtime`). | `Agent._ensure_runtime`, measured |
| 4 | `Agent(config_path=...)` has no `home_root` / `data_root` parameters although `APIRuntime.from_config_path` does. Isolating state needs the process-wide `OPENMINION_HOME` / `OPENMINION_DATA_ROOT` env vars; without them state goes under the user's home. | `api/agent.py:141-146`, `api/core/bootstrap.py:199` |
| 5 | `Agent._ensure_runtime` hard-codes `logging_mode="interactive"`, which is odd for a headless/daemon integration and is not overridable from `Agent`. | `api/agent.py:143-145` |
| 6 | No common base class: `ProviderError` and `TurnTimeoutError` are `RuntimeError`, `AgentOutputValidationError` is `ValueError`. Retry policies must enumerate types; classification here is by class name. | `modules/llm/providers/contracts.py`, `services/runtime/ingress/types.py`, `api/agent.py` |
| 7 | Cortensor node unreachable (connection refused on 127.0.0.1:8080) surfaces as `ProviderError` after ~4.2 s (internal retries); the message embeds the OS-locale error text. | measured |

## Runtime entries

<!-- entries -->
