import json
import unittest

from agent.client import HttpClient, HttpError, JsonRpcClient, RpcError


class Transport:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, headers, body))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def ok(value, status=200, headers=None):
    return status, headers or {}, json.dumps(value).encode()


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.slept = []

    async def sleep(self, seconds):
        self.slept.append(seconds)

    def client(self, *replies, **kwargs):
        self.transport = Transport(*replies)
        return HttpClient("https://api.example/v1/", transport=self.transport, sleep=self.sleep, **kwargs)


class HttpTest(Base):
    async def test_get_retries_network_and_server_errors(self):
        client = self.client(OSError("down"), ok({}, 503), ok({"a": 1}))
        self.assertEqual((await client.get("/x")).json(), {"a": 1})
        self.assertEqual(self.slept, [2, 4])
        self.assertEqual(self.transport.calls[0][1], "https://api.example/v1/x")

    async def test_post_is_not_repeated(self):
        client = self.client(OSError("down"))
        with self.assertRaises(OSError):
            await client.post("/x", {"a": 1})
        self.assertEqual(len(self.transport.calls), 1)

    async def test_post_with_a_key_is_repeated_with_the_same_bytes(self):
        client = self.client(ok({}, 502), ok({}))
        await client.post("/x", {"a": 1}, idempotency_key="k")
        first, second = self.transport.calls
        self.assertEqual((first[2], first[3]), (second[2], second[3]))
        self.assertEqual(first[2]["Idempotency-Key"], "k")

    async def test_429_honours_retry_after(self):
        client = self.client(ok({}, 429, {"retry-after": "7"}), ok({}))
        await client.get("/x")
        self.assertEqual(self.slept, [7])

    async def test_long_retry_after_is_returned_to_the_caller(self):
        client = self.client(ok({}, 429, {"Retry-After": "3600"}))
        reply = await client.get("/x")
        self.assertEqual((reply.status, reply.retry_after, self.slept), (429, 3600, []))

    async def test_last_server_error_is_returned(self):
        client = self.client(*[ok({}, 500)] * 4)
        reply = await client.get("/x")
        self.assertEqual(reply.status, 500)
        with self.assertRaises(HttpError):
            reply.json()

    async def test_limiter_runs_before_every_attempt(self):
        class Limiter:
            count = 0

            async def acquire(self):
                Limiter.count += 1

        await self.client(ok({}, 500), ok({}), limiter=Limiter()).get("/x")
        self.assertEqual(Limiter.count, 2)

    async def test_secrets_stay_out_of_repr_and_errors(self):
        client = HttpClient("https://rpc.example/v2/SECRET", headers={"Authorization": "Bearer SECRET"},
                            transport=Transport(ok({}, 401)))
        self.assertNotIn("SECRET", repr(client))
        with self.assertRaises(HttpError) as caught:
            (await client.get("")).json()
        self.assertNotIn("SECRET", str(caught.exception))

    def test_no_credentials_over_plain_http(self):
        with self.assertRaises(ValueError):
            HttpClient("http://api.example", headers={"Authorization": "Bearer k"})
        HttpClient("http://localhost:8545", headers={"Authorization": "Bearer k"})

    def test_base_url_must_be_http(self):
        with self.assertRaises(ValueError):
            HttpClient("file:///etc/passwd")


class RpcTest(Base):
    async def test_result_is_unwrapped(self):
        rpc = JsonRpcClient(self.client(ok({"jsonrpc": "2.0", "id": 1, "result": "0x10"})))
        self.assertEqual(await rpc.read("eth_blockNumber"), "0x10")
        self.assertEqual(json.loads(self.transport.calls[0][3]),
                         {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []})

    async def test_rpc_error_is_raised(self):
        rpc = JsonRpcClient(self.client(ok({"id": 1, "error": {"code": -32000, "message": "nonce too low"}})))
        with self.assertRaises(RpcError) as caught:
            await rpc.send("eth_sendRawTransaction", ["0x"])
        self.assertEqual(caught.exception.code, -32000)

    async def test_send_is_never_repeated(self):
        rpc = JsonRpcClient(self.client(OSError("down")))
        with self.assertRaises(OSError):
            await rpc.send("sendTransaction", ["abc"])
        self.assertEqual(len(self.transport.calls), 1)

    async def test_read_is_retried(self):
        rpc = JsonRpcClient(self.client(OSError("down"), ok({"id": 1, "result": 5})))
        self.assertEqual(await rpc.read("getSlot"), 5)

    async def test_reply_without_result_is_an_error(self):
        rpc = JsonRpcClient(self.client(ok({"id": 1})))
        with self.assertRaises(HttpError):
            await rpc.read("getSlot")


if __name__ == "__main__":
    unittest.main()
