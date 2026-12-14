"""Reproduce SDK_FEEDBACK.md findings #1-#7, #11 and #12 against the installed openminion package.

    python scripts/repro_sdk_findings.py          all of them
    python scripts/repro_sdk_findings.py 3 7      only those

Runs offline: the SDK state goes to temporary folders and the provider URL is a local port with nothing
listening. #8-#10 are reproduced by tests/test_sdk_edge_cases.py.
"""
import inspect
import logging
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
DEAD_URL = "http://127.0.0.1:9/api/v2/completions"  # discard port


def finding_1():
    import openminion
    print("hasattr(openminion, 'OpenMinion') =", hasattr(openminion, "OpenMinion"))
    print("exports:", ", ".join(sorted(openminion.__all__)))


def finding_2():
    from openminion import Agent
    for name in ("run", "run_stream", "arun"):
        method = getattr(Agent, name, None)
        print(f"Agent.{name}:", "missing" if method is None else
              f"async={inspect.iscoroutinefunction(method) or inspect.isasyncgenfunction(method)}")


def _new_agent(tmp):
    from openminion import Agent
    from src.cortensor_adapter import AGENT_ID, write_sdk_config
    paths = write_sdk_config(tmp, base_url=DEAD_URL, timeout_seconds=15)
    os.environ.update(OPENMINION_HOME=str(paths["home"]), OPENMINION_DATA_ROOT=str(paths["data"]),
                      OPENMINION_CONFIG_PATH=str(paths["config"]))
    return Agent(config_path=str(paths["config"]), agent_id=AGENT_ID)


def finding_3():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        agent = _new_agent(tmp)
        print("SQLite files after Agent():", len(list(Path(tmp).rglob("*.db"))))
        started = time.perf_counter()
        agent._ensure_runtime()  # private: what the first run() does before sending anything
        print(f"runtime bootstrap: {time.perf_counter() - started:.2f} s,",
              "SQLite files:", len(list(Path(tmp).rglob("*.db"))))
        print("public warm-up method:", [n for n in dir(agent) if "warm" in n.lower() and n[0] != "_"] or "none")
        agent.close()


def finding_4():
    from openminion import Agent, APIRuntime
    print("Agent.__init__:", ", ".join(inspect.signature(Agent.__init__).parameters))
    print("APIRuntime.from_config_path:", ", ".join(inspect.signature(APIRuntime.from_config_path).parameters))


def finding_5():
    from openminion import Agent
    lines = inspect.getsource(Agent._ensure_runtime).splitlines()
    print("in Agent._ensure_runtime:", *[line.strip() for line in lines if "logging_mode" in line])
    print("'logging_mode' accepted by Agent():", "logging_mode" in inspect.signature(Agent.__init__).parameters)


def finding_6():
    from openminion import AgentOutputValidationError, ProviderError, TurnTimeoutError
    for error in (ProviderError, TurnTimeoutError, AgentOutputValidationError):
        print(f"{error.__name__}:", " -> ".join(c.__name__ for c in error.__mro__[1:-2]))


def finding_7():
    started = time.perf_counter()
    try:
        socket.create_connection(("127.0.0.1", 9), timeout=10)
    except OSError as err:
        print(f"one raw TCP connect: {type(err).__name__} after {time.perf_counter() - started:.2f} s")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        agent = _new_agent(tmp)
        agent._ensure_runtime()
        started = time.perf_counter()
        try:
            agent.run("Reply OK", timeout_seconds=15)
        except Exception as err:  # noqa: BLE001 - the exception is the finding
            print(f"Agent.run: {type(err).__name__} after {time.perf_counter() - started:.2f} s")
            print("message:", str(err))
        finally:
            agent.close()


def finding_11(rounds=5):
    """Raw SDK, without this project's bootstrap_lock: two processes warm up the same new state folder."""
    code = ("import sys; from openminion import Agent\n"
            "a = Agent(config_path=sys.argv[1], agent_id='minion'); a._ensure_runtime(); a.close()\n")
    from src.cortensor_adapter import write_sdk_config
    failed = 0
    for _ in range(rounds):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            paths = write_sdk_config(tmp, base_url=DEAD_URL, timeout_seconds=15)
            env = dict(os.environ, OPENMINION_HOME=str(paths["home"]), OPENMINION_DATA_ROOT=str(paths["data"]))
            procs = [subprocess.Popen([sys.executable, "-c", code, str(paths["config"])], env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                     for _ in range(2)]
            errors = [p.communicate(timeout=120)[1] for p in procs]
            failed += any("database is locked" in e for e in errors)
    print(f"rounds with 'database is locked': {failed}/{rounds} (timing race: the count varies)")


def finding_12():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        agent = _new_agent(tmp)
        agent._ensure_runtime()
        started = time.perf_counter()
        try:
            agent.run("A" * 2_000_000, timeout_seconds=8)
            print("accepted and answered")
        except Exception as err:  # noqa: BLE001 - the exception is the finding
            print(f"{type(err).__name__} after {time.perf_counter() - started:.2f} s: {str(err)[:160]}")
        finally:
            agent.close()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    for number in sys.argv[1:] or (1, 2, 3, 4, 5, 6, 7, 11, 12):
        print(f"\n=== Finding #{number}")
        globals()[f"finding_{int(number)}"]()
