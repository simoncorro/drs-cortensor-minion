"""Expected-value queue and strict send quotas."""
from .guard import Rejected

WINDOW = 3600  # seconds, rolling: no burst across a clock-hour boundary


def order(candidates):
    return sorted(candidates, key=lambda c: (-c["expected_value"], str(c.get("id", ""))))


class Limiter:
    def __init__(self, max_per_hour, max_per_market):
        self.max_per_hour, self.max_per_market = max_per_hour, max_per_market

    def check(self, sends, market, now):
        """sends: (market, timestamp, state). Refused attempts still used an hourly request."""
        if sum(ts > now.timestamp() - WINDOW for _, ts, _ in sends) >= self.max_per_hour:
            raise Rejected(f"hour quota of {self.max_per_hour} reached")
        if sum(m == market and state != "rejected" for m, _, state in sends) >= self.max_per_market:
            raise Rejected(f"market quota of {self.max_per_market} reached")
