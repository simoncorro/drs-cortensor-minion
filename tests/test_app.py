import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from agent.__main__ import main
from agent.app import collect_tasks
from agent.config import Config, load_env

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.env"


class Rpc:
    def __init__(self, value):
        self.value, self.methods = value, []

    async def read(self, method, params=None):
        self.methods.append(method)
        return self.value


class ConfigTest(unittest.TestCase):
    def test_defaults_are_a_dry_run(self):
        self.assertTrue(Config.from_env({}).dry_run)

    def test_example_file_parses(self):
        config = Config.from_env(load_env(EXAMPLE, {}))
        self.assertTrue(config.dry_run)
        self.assertEqual(config.limits.daily_budget, Decimal("100"))

    def test_real_environment_wins_over_the_file(self):
        self.assertEqual(load_env(EXAMPLE, {"AGENT_INTERVAL": "5"})["AGENT_INTERVAL"], "5")

    def test_only_an_explicit_off_value_leaves_dry_run(self):
        self.assertFalse(Config.from_env({"AGENT_DRY_RUN": "0"}).dry_run)
        for bad in ("", "nope", "flase"):
            with self.assertRaises(ValueError):
                Config.from_env({"AGENT_DRY_RUN": bad})

    def test_bad_numbers_are_refused(self):
        for key, value in (("AGENT_PER_HOUR", "-1"), ("AGENT_DAILY_BUDGET", "NaN"), ("AGENT_INTERVAL", "0")):
            with self.assertRaises(ValueError, msg=key):
                Config.from_env({key: value})

    def test_repr_hides_secrets(self):
        config = Config.from_env({"AGENT_API_KEY": "SECRET", "AGENT_RPC_URL": "https://r.example/SECRET"})
        self.assertNotIn("SECRET", repr(config))


class AppTest(unittest.IsolatedAsyncioTestCase):
    async def test_no_rpc_means_no_tasks(self):
        self.assertEqual(await collect_tasks(None, "evm"), [])

    async def test_evm_and_solana_heads(self):
        for chain, value, method in (("evm", "0x10", "eth_blockNumber"), ("solana", 16, "getSlot")):
            rpc = Rpc(value)
            tasks = await collect_tasks(rpc, chain)
            self.assertEqual((rpc.methods, tasks[0].payload["head"]), ([method], 16))


class CliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_once_runs_end_to_end_offline(self):
        with self.assertLogs("agent", "INFO"):
            code = main(["--once", "--root", str(self.root)], environ={})
        self.assertEqual(code, 0)

    def test_resolve(self):
        ledger = self.root / "data" / "ledger.json"
        ledger.parent.mkdir()
        ledger.write_text(json.dumps([{"task": "a", "state": "pending"}]), "utf-8")
        with self.assertLogs("agent", "INFO"):
            code = main(["--resolve", "a", "done", "--root", str(self.root)], environ={})
        self.assertEqual((code, json.loads(ledger.read_text("utf-8"))[0]["state"]), (0, "done"))


if __name__ == "__main__":
    unittest.main()
