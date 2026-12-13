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

## Stress findings (tests/test_sdk_edge_cases.py, openminion 0.1.26, Windows 11, Python 3.12, node down)

Every item is reproduced by a test in `tests/test_sdk_edge_cases.py` that asserts the raw SDK behaviour, so a
fixed SDK makes it fail and the entry can be retired. Cortensor node at 127.0.0.1:8080 was refusing connections
during this run (external: not started/unreachable, not a configuration fault); tests use a dead port on purpose.

### #12 - Two processes booting on one state dir fail with `database is locked` (Severity: High)

`configure_connection()` runs `PRAGMA journal_mode=WAL` **before** `PRAGMA busy_timeout`, so the busy timeout is
still 0 when the WAL switch needs a lock: no waiting, immediate failure. Any restart overlap (supervisor starting
the new daemon before the old one exits, two workers sharing `OPENMINION_HOME`) hits it. Intermittent: it is a
timing race (failed 5/5 in the pytest harness, 0/6 in a shell loop with a fresh directory).

Reproduce: `python -m pytest tests/test_sdk_edge_cases.py -k two_processes` (spawns two interpreters that call
`Agent._ensure_runtime` on the same home at once).

```text
  File ".../openminion/modules/telemetry/storage/store.py", line 350, in __init__
  File ".../openminion/modules/storage/runtime/module_store.py", line 72, in __init__
    self._record_store = RecordStoreSQLite(
  File ".../openminion/modules/storage/record_store.py", line 335, in __init__
    configure_connection(
  File ".../openminion/modules/storage/record_store.py", line 54, in configure_connection
    connection.execute("PRAGMA journal_mode=WAL")
sqlite3.OperationalError: database is locked
```

Earlier occurrences of the same race surfaced through `storage/migrations/runner.py:292 _migrate_impl ->
backup.py:105 restore_snapshot`, i.e. a failed migration tries to restore a snapshot while the other process uses
the files (corruption risk, not just a failed start).
Suggested fix: set `busy_timeout` first, retry the WAL switch, and take a process lock around migrations.
Workaround: `bootstrap_lock()` in `src/cortensor_adapter.py` serialises the bootstrap across processes with an OS
file lock (released even if the holder is killed); `sqlite3.Error` is also retryable.

### #8 - `connect_database()` leaks a raw `sqlite3.OperationalError` and the open connection (Severity: Medium)

On a locked database the helper raises `sqlite3.OperationalError` (after ~7.6 s here, longer than the documented
5 s busy timeout), not the `StorageError` its `except sqlite3.Error` branch suggests, because only
`sqlite3.connect()` is wrapped; `configure_connection()` is outside the `try`. The half-configured connection is
never closed: on Windows the file stays locked and cannot even be deleted (`PermissionError [WinError 32]`).

Reproduce: `python -m pytest tests/test_sdk_edge_cases.py -k locked_database_leaks`.

```text
held: OperationalError database is locked 7.63 s
```

Workaround: `RETRYABLE` in the adapter includes `sqlite3.Error`, so the lock is retried with backoff instead of
being treated as a non-retryable bug.

### #9 - Lone surrogate in a prompt raises a raw `UnicodeEncodeError` (a `ValueError`) (Severity: Medium)

`Agent.run("x" + chr(0xD800) + "y")` fails in the SDK's UTF-8 encoding with `UnicodeEncodeError`, which is a
`ValueError`: callers that reserve `ValueError` for output validation (as `AgentOutputValidationError` is) misread
bad input as bad model output. The memory subsystem logs the same error as a WARNING and swallows it
(`memory.build_context_with_metadata failed`), so the failure happens twice.

```text
WARNING openminion.memory.minion.v2_adapter: memory.build_context_with_metadata failed agent_id=minion
  session_id=808658cc... error='utf-8' codec can't encode character '\ud800' in position 1: surrogates not allowed
surrogate -> UnicodeEncodeError 'utf-8' codec can't encode character '\ud800' in position 589: surrogates not allowed
```

Reproduce: `python -m pytest tests/test_sdk_edge_cases.py -k lone_surrogate_with_raw`.
Workaround: `sanitize_prompt()` replaces lone surrogates with U+FFFD and drops NUL before every call.

### #11 - Empty message is a `RuntimeError` subclass, indistinguishable from transient faults (Severity: Low)

`Agent.run("")` (also whitespace-only) raises `TurnRequestError` after the runtime is built. It subclasses
`RuntimeError`, like `ProviderError`/`TurnTimeoutError`, so a generic retry policy repeats a deterministic client
error: 3 attempts, 10.8 s wasted, then `AllProvidersFailed`.

```text
WARNING resilience: provider cortensor failed: `message` is required and must be a non-empty string.
empty -> AllProvidersFailed cortensor: TurnRequestError: `message` is required and must be a non-empty string. 10.8s
```

Reproduce: `python -m pytest tests/test_sdk_edge_cases.py -k empty_message_error`.
Workaround: `sanitize_prompt()` raises `ValueError` before any SDK call (no retries, no quota).

### #13 - No payload size limit; oversize prompt ends as a timeout, plus one shutdown race (Severity: Low, partly unconfirmed)

A 2,000,000-character prompt is accepted and the call ends as `TurnTimeoutError: Turn execution timed out after
8.00 seconds.` (19.0 s with retries) instead of a size error, so the cause is hidden. In one of two runs the
interpreter additionally printed `RuntimeError: cannot schedule new futures after interpreter shutdown` from the
abandoned SDK thread at exit; **not reproduced in the second run**, so treat it as intermittent.
Workaround: prompts are capped at 200,000 characters (`MAX_PROMPT_CHARS`); the watchdog abandons hung calls.

### Checked and found sound

16 threads opening `connect_database()` on one fresh file and writing 20 rows each: no errors, `integrity_check`
ok. Three open/warm-up/close cycles on one state dir: all databases pass `integrity_check`. Hard kill of the agent
mid-task (TerminateProcess): no lock survives, WAL databases reopen, checkpoint stays loadable.

## Runtime entries

<!-- entries -->

## 2026-12-11T18:51:32.039Z · `Agent.run` · provider_error

- **Latency:** 6496.2 ms
- **SDK version:** 0.1.26
- **Error:** `ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una co... [301 chars]`
- **Params (sanitized):**

```json
{
  "label": "plan",
  "prompt": "[[TASK:plan]]\nBreak the goal into 2 to 6 independent, verifiable subtasks. Reply with ONE JSON object: {\"subtasks\": [{\"id\": \"t1\", \"title\": \"...\", \"instruction\": \"...\", \"depends_on\": []}]}. Ids are low... [320 chars]",
  "session_id": null,
  "timeout_seconds": 30.0
}
```

<details><summary>Traceback</summary>

```text
t()
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 79, in await_with_cancel
    return await _await_cancellable(awaitable, cancel_event)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 57, in _await_cancellable
    return task.result()
           ^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\runtime\ingress\gateway_call.py", line 50, in run_gateway_once_impl
    return await gateway.run_once(**filtered_kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 619, in run_once
    return await self.handle_message(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 273, in handle_message
    return await self._handle_message_once(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 574, in _handle_message_once
    return await self._turn_runner.run(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\__init__.py", line 142, in run
    response = await self._execute_agent(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\flow_agent.py", line 358, in _execute_agent
    response = await self._agent.run_turn(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 586, in run_turn
    step_out = await asyncio.to_thread(
               ^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\asyncio\threads.py", line 25, in to_thread
    return await loop.run_in_executor(None, func_call)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\concurrent\futures\thread.py", line 59, in run
    result = self.fn(*self.args, **self.kwargs)
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 486, in _execute_turn
    return run_with_autonomous_continuation(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\continuation.py", line 396, in run_with_autonomous_continuation
    result = runner.run(
             ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 573, in run
    result = run_until_idle_runner_lifecycle(
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 172, in run_until_idle
    last = _start_run(
           ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 293, in _start_run
    return runner.step(
           ^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 663, in step
    result = run_step(
             ^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 360, in run_step
    return _dispatch_tick_entry(
           ^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 234, in _dispatch_tick_entry
    return dispatch_entry(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\entry.py", line 140, in dispatch
    return _dispatch_impl(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 47, in dispatch
    return _dispatch_request(
           ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 99, in _dispatch_request
    request.decision = _run_decide_phase(
                       ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 269, in _run_decide_phase
    return _runner_delegate(
           ^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\delegation.py", line 4, in _runner_delegate
    return override(*args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 818, in _delegate
    return RUNNER_DELEGATES[name](self, *args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\orchestration.py", line 713, in decide
    raise provider_error from exc
openminion.modules.llm.providers.contracts.ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una conexión ya que el equipo de destino denegó expresamente dicha cone...). Please retry or switch models.

```

</details>

## 2026-12-11T18:51:36.959Z · `Agent.run` · provider_error

- **Latency:** 4628.4 ms
- **SDK version:** 0.1.26
- **Error:** `ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una co... [301 chars]`
- **Params (sanitized):**

```json
{
  "label": "plan",
  "prompt": "[[TASK:plan]]\nBreak the goal into 2 to 6 independent, verifiable subtasks. Reply with ONE JSON object: {\"subtasks\": [{\"id\": \"t1\", \"title\": \"...\", \"instruction\": \"...\", \"depends_on\": []}]}. Ids are low... [320 chars]",
  "session_id": null,
  "timeout_seconds": 30.0
}
```

<details><summary>Traceback</summary>

```text
t()
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 79, in await_with_cancel
    return await _await_cancellable(awaitable, cancel_event)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 57, in _await_cancellable
    return task.result()
           ^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\runtime\ingress\gateway_call.py", line 50, in run_gateway_once_impl
    return await gateway.run_once(**filtered_kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 619, in run_once
    return await self.handle_message(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 273, in handle_message
    return await self._handle_message_once(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 574, in _handle_message_once
    return await self._turn_runner.run(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\__init__.py", line 142, in run
    response = await self._execute_agent(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\flow_agent.py", line 358, in _execute_agent
    response = await self._agent.run_turn(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 586, in run_turn
    step_out = await asyncio.to_thread(
               ^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\asyncio\threads.py", line 25, in to_thread
    return await loop.run_in_executor(None, func_call)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\concurrent\futures\thread.py", line 59, in run
    result = self.fn(*self.args, **self.kwargs)
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 486, in _execute_turn
    return run_with_autonomous_continuation(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\continuation.py", line 396, in run_with_autonomous_continuation
    result = runner.run(
             ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 573, in run
    result = run_until_idle_runner_lifecycle(
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 172, in run_until_idle
    last = _start_run(
           ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 293, in _start_run
    return runner.step(
           ^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 663, in step
    result = run_step(
             ^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 360, in run_step
    return _dispatch_tick_entry(
           ^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 234, in _dispatch_tick_entry
    return dispatch_entry(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\entry.py", line 140, in dispatch
    return _dispatch_impl(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 47, in dispatch
    return _dispatch_request(
           ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 99, in _dispatch_request
    request.decision = _run_decide_phase(
                       ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 269, in _run_decide_phase
    return _runner_delegate(
           ^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\delegation.py", line 4, in _runner_delegate
    return override(*args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 818, in _delegate
    return RUNNER_DELEGATES[name](self, *args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\orchestration.py", line 713, in decide
    raise provider_error from exc
openminion.modules.llm.providers.contracts.ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una conexión ya que el equipo de destino denegó expresamente dicha cone...). Please retry or switch models.

```

</details>

## 2026-12-11T18:51:43.464Z · `Agent.run` · provider_error

- **Latency:** 4653.0 ms
- **SDK version:** 0.1.26
- **Error:** `ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una co... [301 chars]`
- **Params (sanitized):**

```json
{
  "label": "plan",
  "prompt": "[[TASK:plan]]\nBreak the goal into 2 to 6 independent, verifiable subtasks. Reply with ONE JSON object: {\"subtasks\": [{\"id\": \"t1\", \"title\": \"...\", \"instruction\": \"...\", \"depends_on\": []}]}. Ids are low... [320 chars]",
  "session_id": null,
  "timeout_seconds": 30.0
}
```

<details><summary>Traceback</summary>

```text
t()
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 79, in await_with_cancel
    return await _await_cancellable(awaitable, cancel_event)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 57, in _await_cancellable
    return task.result()
           ^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\runtime\ingress\gateway_call.py", line 50, in run_gateway_once_impl
    return await gateway.run_once(**filtered_kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 619, in run_once
    return await self.handle_message(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 273, in handle_message
    return await self._handle_message_once(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 574, in _handle_message_once
    return await self._turn_runner.run(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\__init__.py", line 142, in run
    response = await self._execute_agent(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\flow_agent.py", line 358, in _execute_agent
    response = await self._agent.run_turn(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 586, in run_turn
    step_out = await asyncio.to_thread(
               ^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\asyncio\threads.py", line 25, in to_thread
    return await loop.run_in_executor(None, func_call)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\concurrent\futures\thread.py", line 59, in run
    result = self.fn(*self.args, **self.kwargs)
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 486, in _execute_turn
    return run_with_autonomous_continuation(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\continuation.py", line 396, in run_with_autonomous_continuation
    result = runner.run(
             ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 573, in run
    result = run_until_idle_runner_lifecycle(
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 172, in run_until_idle
    last = _start_run(
           ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 293, in _start_run
    return runner.step(
           ^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 663, in step
    result = run_step(
             ^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 360, in run_step
    return _dispatch_tick_entry(
           ^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 234, in _dispatch_tick_entry
    return dispatch_entry(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\entry.py", line 140, in dispatch
    return _dispatch_impl(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 47, in dispatch
    return _dispatch_request(
           ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 99, in _dispatch_request
    request.decision = _run_decide_phase(
                       ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 269, in _run_decide_phase
    return _runner_delegate(
           ^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\delegation.py", line 4, in _runner_delegate
    return override(*args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 818, in _delegate
    return RUNNER_DELEGATES[name](self, *args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\orchestration.py", line 713, in decide
    raise provider_error from exc
openminion.modules.llm.providers.contracts.ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una conexión ya que el equipo de destino denegó expresamente dicha cone...). Please retry or switch models.

```

</details>

## 2026-12-11T18:52:18.136Z · `Agent.run` · provider_error

- **Latency:** 4652.2 ms
- **SDK version:** 0.1.26
- **Error:** `ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una co... [301 chars]`
- **Params (sanitized):**

```json
{
  "label": "plan",
  "prompt": "[[TASK:plan]]\nBreak the goal into 2 to 6 independent, verifiable subtasks. Reply with ONE JSON object: {\"subtasks\": [{\"id\": \"t1\", \"title\": \"...\", \"instruction\": \"...\", \"depends_on\": []}]}. Ids are low... [320 chars]",
  "session_id": null,
  "timeout_seconds": 30.0
}
```

<details><summary>Traceback</summary>

```text
t()
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 79, in await_with_cancel
    return await _await_cancellable(awaitable, cancel_event)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 57, in _await_cancellable
    return task.result()
           ^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\runtime\ingress\gateway_call.py", line 50, in run_gateway_once_impl
    return await gateway.run_once(**filtered_kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 619, in run_once
    return await self.handle_message(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 273, in handle_message
    return await self._handle_message_once(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 574, in _handle_message_once
    return await self._turn_runner.run(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\__init__.py", line 142, in run
    response = await self._execute_agent(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\flow_agent.py", line 358, in _execute_agent
    response = await self._agent.run_turn(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 586, in run_turn
    step_out = await asyncio.to_thread(
               ^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\asyncio\threads.py", line 25, in to_thread
    return await loop.run_in_executor(None, func_call)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\concurrent\futures\thread.py", line 59, in run
    result = self.fn(*self.args, **self.kwargs)
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 486, in _execute_turn
    return run_with_autonomous_continuation(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\continuation.py", line 396, in run_with_autonomous_continuation
    result = runner.run(
             ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 573, in run
    result = run_until_idle_runner_lifecycle(
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 172, in run_until_idle
    last = _start_run(
           ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 293, in _start_run
    return runner.step(
           ^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 663, in step
    result = run_step(
             ^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 360, in run_step
    return _dispatch_tick_entry(
           ^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 234, in _dispatch_tick_entry
    return dispatch_entry(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\entry.py", line 140, in dispatch
    return _dispatch_impl(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 47, in dispatch
    return _dispatch_request(
           ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 99, in _dispatch_request
    request.decision = _run_decide_phase(
                       ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 269, in _run_decide_phase
    return _runner_delegate(
           ^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\delegation.py", line 4, in _runner_delegate
    return override(*args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 818, in _delegate
    return RUNNER_DELEGATES[name](self, *args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\orchestration.py", line 713, in decide
    raise provider_error from exc
openminion.modules.llm.providers.contracts.ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una conexión ya que el equipo de destino denegó expresamente dicha cone...). Please retry or switch models.

```

</details>

## 2026-12-11T18:52:53.179Z · `Agent.run` · provider_error

- **Latency:** 5018.8 ms
- **SDK version:** 0.1.26
- **Error:** `ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una co... [301 chars]`
- **Params (sanitized):**

```json
{
  "label": "plan",
  "prompt": "[[TASK:plan]]\nBreak the goal into 2 to 6 independent, verifiable subtasks. Reply with ONE JSON object: {\"subtasks\": [{\"id\": \"t1\", \"title\": \"...\", \"instruction\": \"...\", \"depends_on\": []}]}. Ids are low... [320 chars]",
  "session_id": null,
  "timeout_seconds": 30.0
}
```

<details><summary>Traceback</summary>

```text
t()
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 79, in await_with_cancel
    return await _await_cancellable(awaitable, cancel_event)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 57, in _await_cancellable
    return task.result()
           ^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\runtime\ingress\gateway_call.py", line 50, in run_gateway_once_impl
    return await gateway.run_once(**filtered_kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 619, in run_once
    return await self.handle_message(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 273, in handle_message
    return await self._handle_message_once(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 574, in _handle_message_once
    return await self._turn_runner.run(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\__init__.py", line 142, in run
    response = await self._execute_agent(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\flow_agent.py", line 358, in _execute_agent
    response = await self._agent.run_turn(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 586, in run_turn
    step_out = await asyncio.to_thread(
               ^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\asyncio\threads.py", line 25, in to_thread
    return await loop.run_in_executor(None, func_call)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\concurrent\futures\thread.py", line 59, in run
    result = self.fn(*self.args, **self.kwargs)
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 486, in _execute_turn
    return run_with_autonomous_continuation(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\continuation.py", line 396, in run_with_autonomous_continuation
    result = runner.run(
             ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 573, in run
    result = run_until_idle_runner_lifecycle(
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 172, in run_until_idle
    last = _start_run(
           ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 293, in _start_run
    return runner.step(
           ^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 663, in step
    result = run_step(
             ^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 360, in run_step
    return _dispatch_tick_entry(
           ^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 234, in _dispatch_tick_entry
    return dispatch_entry(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\entry.py", line 140, in dispatch
    return _dispatch_impl(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 47, in dispatch
    return _dispatch_request(
           ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 99, in _dispatch_request
    request.decision = _run_decide_phase(
                       ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 269, in _run_decide_phase
    return _runner_delegate(
           ^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\delegation.py", line 4, in _runner_delegate
    return override(*args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 818, in _delegate
    return RUNNER_DELEGATES[name](self, *args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\orchestration.py", line 713, in decide
    raise provider_error from exc
openminion.modules.llm.providers.contracts.ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una conexión ya que el equipo de destino denegó expresamente dicha cone...). Please retry or switch models.

```

</details>

## 2026-12-11T18:53:27.948Z · `Agent.run` · provider_error

- **Latency:** 4721.7 ms
- **SDK version:** 0.1.26
- **Error:** `ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una co... [301 chars]`
- **Params (sanitized):**

```json
{
  "label": "plan",
  "prompt": "[[TASK:plan]]\nBreak the goal into 2 to 6 independent, verifiable subtasks. Reply with ONE JSON object: {\"subtasks\": [{\"id\": \"t1\", \"title\": \"...\", \"instruction\": \"...\", \"depends_on\": []}]}. Ids are low... [320 chars]",
  "session_id": null,
  "timeout_seconds": 30.0
}
```

<details><summary>Traceback</summary>

```text
t()
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 79, in await_with_cancel
    return await _await_cancellable(awaitable, cancel_event)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\runtime\sync.py", line 57, in _await_cancellable
    return task.result()
           ^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\runtime\ingress\gateway_call.py", line 50, in run_gateway_once_impl
    return await gateway.run_once(**filtered_kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 619, in run_once
    return await self.handle_message(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 273, in handle_message
    return await self._handle_message_once(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\service.py", line 574, in _handle_message_once
    return await self._turn_runner.run(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\__init__.py", line 142, in run
    response = await self._execute_agent(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\gateway\turn\flow_agent.py", line 358, in _execute_agent
    response = await self._agent.run_turn(
               ^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 586, in run_turn
    step_out = await asyncio.to_thread(
               ^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\asyncio\threads.py", line 25, in to_thread
    return await loop.run_in_executor(None, func_call)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\Users\estudiante\AppData\Local\Programs\Python\Python312\Lib\concurrent\futures\thread.py", line 59, in run
    result = self.fn(*self.args, **self.kwargs)
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\services\brain\post_execution\mixin.py", line 486, in _execute_turn
    return run_with_autonomous_continuation(
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\continuation.py", line 396, in run_with_autonomous_continuation
    result = runner.run(
             ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 573, in run
    result = run_until_idle_runner_lifecycle(
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 172, in run_until_idle
    last = _start_run(
           ^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\lifecycle.py", line 293, in _start_run
    return runner.step(
           ^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 663, in step
    result = run_step(
             ^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 360, in run_step
    return _dispatch_tick_entry(
           ^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\tick\orchestrator.py", line 234, in _dispatch_tick_entry
    return dispatch_entry(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\entry.py", line 140, in dispatch
    return _dispatch_impl(
           ^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 47, in dispatch
    return _dispatch_request(
           ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 99, in _dispatch_request
    request.decision = _run_decide_phase(
                       ^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\runtime\turn\dispatch.py", line 269, in _run_decide_phase
    return _runner_delegate(
           ^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\execution\delegation.py", line 4, in _runner_delegate
    return override(*args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\runner\coordinator.py", line 818, in _delegate
    return RUNNER_DELEGATES[name](self, *args, **kwargs)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "C:\hackathons\drs-cortensor-minion\.venv\Lib\site-packages\openminion\modules\brain\loop\orchestration.py", line 713, in decide
    raise provider_error from exc
openminion.modules.llm.providers.contracts.ProviderError: PROVIDER_ERROR: The configured model provider failed before it could return a decision (Cortensor request failed: session_id=1: cortensor request failed: [WinError 10061] No se puede establecer una conexión ya que el equipo de destino denegó expresamente dicha cone...). Please retry or switch models.

```

</details>
