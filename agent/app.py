"""YOUR LOGIC GOES HERE. The rest of the package should not need changes.

The example reads the chain head over JSON-RPC and watches URLs for changes; it "processes" both by logging them.
"""
import logging

from .client import HttpClient, JsonRpcClient
from .guard import RateLimiter, Task
from .monitor import Monitor, MonitorError
from .runner import Result

log = logging.getLogger("agent")


async def collect_tasks(rpc, chain):
    """Return the work worth doing right now."""
    if not rpc:
        return []
    if chain == "solana":
        head = await rpc.read("getSlot")
    else:
        head = int(await rpc.read("eth_blockNumber"), 16)
    return [Task(id=f"{chain}-head-{head}", target=chain, payload={"head": head}, retry_safe=True)]


async def execute(task, idempotency_key):
    """Do one task. Pass the key to the remote API if it supports it."""
    log.info("task_executed", extra={"data": {"task": task.id, "payload": task.payload}})
    return Result("done")


def api_client(config):
    """Client for a REST API, if AGENT_API_URL is set."""
    if not config.api_url:
        return None
    headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
    return HttpClient(config.api_url, headers, limiter=RateLimiter(config.requests_per_second))


def setup(config, root):
    """Build the clients once and return (collect, execute)."""
    rpc = monitor = None
    if config.rpc_url:
        rpc = JsonRpcClient(HttpClient(config.rpc_url, limiter=RateLimiter(config.requests_per_second)))
    if config.monitor_urls:
        monitor = Monitor(config.monitor_urls, root, config.monitor_ignore_keys,
                          limiter=RateLimiter(config.requests_per_second))

    async def collect():
        tasks = await collect_tasks(rpc, config.chain)
        if monitor:
            try:
                tasks += await monitor.poll()
            except MonitorError:
                if not tasks:
                    raise  # nothing else to do: let the watcher back off
        return tasks

    return collect, execute
