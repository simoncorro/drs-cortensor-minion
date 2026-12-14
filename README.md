# Verifiable autonomous agent on the OpenMinion SDK (Cortensor Hackathon #5)

Give it a goal. It splits the goal into subtasks, runs each one through the `openminion` SDK (Cortensor
provider), accepts an answer only if it passes schema and consistency checks, and survives node failures by
pausing and resuming from an atomic checkpoint. SDK faults are written to [SDK_FEEDBACK.md](SDK_FEEDBACK.md).

**Status:** verified offline (simulated SDK replies and fault injection). It has **not** been run against a live
Cortensor router or the Portal yet.

## Install from scratch

Python 3.11+ (tested with 3.12 on Windows 11).

```powershell
git clone https://github.com/simoncorro/drs-cortensor-minion.git
cd drs-cortensor-minion
python -m venv .venv
.venv\Scripts\Activate.ps1          # Linux/macOS (untested): source .venv/bin/activate
python -m pip install -r requirements.txt
```

## Try it (no network, no quota, no .env)

```powershell
python -m src.agent "Audit Cortensor node latency and stability" --dry-run
python -m src.agent "Audit Cortensor node latency and stability" --dry-run --chaos
python -m pytest -q
```

`--chaos` injects a node failure, a timeout and malformed replies; the run should still end with
`"status": "done"`. Dry-run output is **simulated** and marked `[simulated]`; nothing is written to the project.

## How the OpenMinion SDK is used

1. **Config.** `src/cortensor_adapter.py` writes its own `data/minion/openminion.json` (`providers.cortensor`)
   and points `OPENMINION_HOME` / `OPENMINION_DATA_ROOT` there, so SDK state never touches your home folder.
2. **Agent.** One `openminion.Agent(instructions=..., config_path=..., agent_id="minion")` per run.
3. **Call.** Every step is `agent.run(prompt, timeout_seconds=..., session_id=...)`, wrapped in a watchdog,
   exponential backoff with jitter and a circuit breaker (`core/`).
4. **Telemetry.** Each call goes through `src/sdk_telemetry.py`, which records faults with secrets and local
   paths removed.
5. **Plan, execute, synthesize.** `src/orchestrator.py` asks for a plan, runs subtasks in dependency order,
   validates each answer (re-asking with the exact problems) and builds a report that must cite every subtask.

## Real run

You need access to a Cortensor router or the Portal. Put the settings in `.env` (`copy .env.example .env`).

| Variable | Required? | Meaning |
|---|---|---|
| `CORTENSOR_API_URL` | Yes, unless a router listens on `http://127.0.0.1:8080` | Router or Portal URL |
| `CORTENSOR_API_KEY` | Only if the endpoint requires it | Sent as `Authorization: Bearer` |
| `CORTENSOR_SESSION_ID` | Router only; default `1` | Router session |
| `CORTENSOR_MODEL` | No | Default: `oss-20b` for the Portal URL, else `gpt-oss-20b` |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | No (both or neither) | Progress messages |

The other variables in `.env.example` (`API_KEY`, `SUBMIT_URL`, `MARKETS_URL`, `SOURCE_URLS`, ...) belong to the
`core/` daemons. **The agent does not need them.** Other `CORTENSOR_*` settings read by the SDK are listed there.

```powershell
python -m src.agent "your goal" --run-id real-1 --timeout 400 --feedback evidence/real-1/sdk_feedback.md
```

- `--timeout 400`: the SDK asks the router for up to 360 s per call; the default deadline (120 s) is shorter.
- `--feedback`: keeps the versioned `SDK_FEEDBACK.md` unchanged.
- One agent step can produce several HTTP requests (20 for 5 steps in a local stub check).
- Portal: the agent uses the SDK's `cortensor` provider in chat-completions mode, while the SDK's own Portal
  preset uses its `openai` provider. Untested against the live Portal.

## Resume, exit codes and options

Exit codes: `0` done, `1` failed, `2` paused (node unreachable, checkpoint intact), `130` interrupted.
Without `--run-id` the id is derived from the goal, so repeating the same command resumes from
`data/minion/checkpoints/<run_id>.json` without redoing validated subtasks; a finished run returns its stored
report without calling the SDK. Other options: `--max-subtasks N`, `--state-dir DIR`.

## Hackathon notes

- [BUILDING_BLOCKS_TESTED.md](BUILDING_BLOCKS_TESTED.md): what was used, what worked, what did not.
- [WHAT_WE_LEARNED.md](WHAT_WE_LEARNED.md): product feedback for OpenMinion and Cortensor.
- [SDK_FEEDBACK.md](SDK_FEEDBACK.md): 12 findings with reproduction, expected and actual behaviour.
  `python scripts/repro_sdk_findings.py` reproduces #1-#7, #11 and #12; tests cover #8-#10.

## Layout

`src/agent.py` CLI · `src/orchestrator.py` plan, execution, validation · `src/cortensor_adapter.py` SDK wrapper ·
`src/sdk_telemetry.py` fault report · `src/dry_run.py` simulated SDK · `core/`, `config/`, `scripts/healthcheck.py`,
`new_track.py` reusable daemon template the agent's resilience layer comes from.

## Dependencies and license

[openminion](https://github.com/openminion/openminion) (Apache-2.0), pydantic, python-dotenv, pytest; see
`requirements.txt`. This project is under the [MIT License](LICENSE). Developed with AI assistance.
