"""Configuration from environment variables, optionally backed by a .env file."""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .guard import Limits


def load_env(path, environ):
    """KEY=VALUE lines; '#' starts a comment only at the beginning of a line. The real environment wins."""
    values = {}
    path = Path(path)
    if path.exists():
        for line in path.read_text("utf-8-sig").splitlines():  # Notepad writes a BOM
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("\"'")
    return {**values, **environ}


def _number(env, key, default, kind=int, minimum=0):
    try:
        value = kind(env.get(key, default))
        if not Decimal(str(value)).is_finite() or value < minimum:
            raise ValueError
    except (ValueError, InvalidOperation):
        raise ValueError(f"{key} must be a number >= {minimum}") from None
    return value


def _flag(env, key, default):
    value = env.get(key, default).lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{key} must be 1 or 0")


@dataclass(frozen=True)
class Config:
    dry_run: bool
    interval: int
    max_attempts: int
    limits: Limits
    requests_per_second: float
    chain: str
    rpc_url: str = field(repr=False)  # provider URLs often embed the key
    api_url: str = field(repr=False)
    api_key: str = field(repr=False)
    monitor_urls: tuple = field(repr=False)  # query strings may hold keys
    monitor_ignore_keys: tuple

    @classmethod
    def from_env(cls, env):
        chain = env.get("AGENT_CHAIN", "evm").lower()
        if chain not in ("evm", "solana"):
            raise ValueError("AGENT_CHAIN must be 'evm' or 'solana'")
        return cls(
            dry_run=_flag(env, "AGENT_DRY_RUN", "1"),
            interval=_number(env, "AGENT_INTERVAL", 60, minimum=1),
            max_attempts=_number(env, "AGENT_MAX_ATTEMPTS", 3, minimum=1),
            limits=Limits(per_hour=_number(env, "AGENT_PER_HOUR", 60),
                          per_day=_number(env, "AGENT_PER_DAY", 500),
                          per_target_per_day=_number(env, "AGENT_PER_TARGET_PER_DAY", 50),
                          daily_budget=_number(env, "AGENT_DAILY_BUDGET", "100", Decimal)),
            requests_per_second=_number(env, "AGENT_REQUESTS_PER_SECOND", 5, float, 0.01),
            chain=chain,
            rpc_url=env.get("AGENT_RPC_URL", ""),
            api_url=env.get("AGENT_API_URL", ""),
            api_key=env.get("AGENT_API_KEY", ""),
            monitor_urls=tuple(env.get("AGENT_MONITOR_URLS", "").split()),
            monitor_ignore_keys=tuple(env.get("AGENT_MONITOR_IGNORE_KEYS", "").replace(",", " ").split()),
        )
