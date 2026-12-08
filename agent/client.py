"""Generic async HTTP and JSON-RPC client (stdlib: urllib in a worker thread).

Only requests that are safe to repeat are retried: GET/HEAD, calls with an Idempotency-Key and RPC reads.
"""
import asyncio
import http.client
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

NETWORK_ERRORS = (OSError, http.client.HTTPException)
MAX_BYTES = 10 * 1024 * 1024
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class HttpError(RuntimeError):
    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


class RpcError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(f"RPC error {code}: {message}")
        self.code = code


@dataclass(frozen=True)
class Reply:
    status: int
    headers: dict
    body: bytes
    host: str

    @property
    def retry_after(self):
        """Seconds from Retry-After; the HTTP-date form is ignored."""
        value = next((v for k, v in self.headers.items() if k.lower() == "retry-after"), "")
        return int(value) if value.strip().isdigit() else None

    def json(self):
        if not 200 <= self.status < 300:
            raise HttpError(f"HTTP {self.status} from {self.host}", self.status, self.retry_after)
        try:
            return json.loads(self.body)
        except ValueError as err:
            raise HttpError(f"non-JSON reply from {self.host}", self.status) from err


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # following one would forward the credentials to another host


def urllib_transport(method, url, headers, body, timeout):
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirects).open(request, timeout=timeout) as response:
            status, reply_headers, data = response.status, dict(response.headers), response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as err:
        with err:
            status, reply_headers, data = err.code, dict(err.headers), err.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HttpError("reply larger than 10 MB", status)
    return status, reply_headers, data


class HttpClient:
    def __init__(self, base_url, headers=None, transport=urllib_transport, sleep=asyncio.sleep, limiter=None,
                 retries=3, backoff=2, max_retry_after=60, timeout=30):
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("base_url must be an http(s) URL")
        self.headers = {"User-Agent": "agent-template/1.0", "Accept": "application/json", **(headers or {})}
        if "Authorization" in self.headers and parts.scheme == "http" and parts.hostname not in LOCAL_HOSTS:
            raise ValueError("refusing to send credentials over plain http")
        self.base_url, self.host = base_url, parts.hostname  # only the host is ever shown: URLs may hold keys
        self.transport, self.limiter = transport, limiter
        self.retries, self.backoff, self.max_retry_after, self.timeout = retries, backoff, max_retry_after, timeout
        self._sleep = sleep

    def __repr__(self):
        return f"HttpClient(host={self.host})"

    async def request(self, method, path="", payload=None, headers=None, idempotency_key=None, idempotent=None):
        """Return a Reply for any HTTP status; raise on network failure once retries are spent."""
        url = f"{self.base_url.rstrip('/')}/{path.lstrip('/')}" if path else self.base_url
        headers = {**self.headers, **(headers or {})}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if idempotent is None:
            idempotent = method in ("GET", "HEAD") or bool(idempotency_key)

        attempts = 1 + (self.retries if idempotent else 0)
        for attempt in range(1, attempts + 1):
            if self.limiter:
                await self.limiter.acquire()
            wait = self.backoff * 2 ** (attempt - 1)
            try:
                reply = Reply(*await asyncio.to_thread(self.transport, method, url, headers, body, self.timeout),
                              self.host)
            except NETWORK_ERRORS:
                if attempt == attempts:
                    raise
            else:
                if attempt == attempts or not (reply.status == 429 or reply.status >= 500):
                    return reply
                if reply.retry_after is not None:
                    if reply.retry_after > self.max_retry_after:
                        return reply  # too long to block here: the guard cools down instead
                    wait = reply.retry_after
            await self._sleep(wait)

    async def get(self, path="", **kwargs):
        return await self.request("GET", path, **kwargs)

    async def post(self, path="", payload=None, **kwargs):
        return await self.request("POST", path, payload, **kwargs)


class JsonRpcClient:
    """JSON-RPC 2.0 over an HttpClient: Solana, EVM or any other node."""

    def __init__(self, http_client):
        self.http = http_client
        self._id = 0

    async def read(self, method, params=None):
        """For calls with no side effects: retried."""
        return await self._call(method, params, True)

    async def send(self, method, params=None):
        """For calls that change state: sent exactly once."""
        return await self._call(method, params, False)

    async def _call(self, method, params, idempotent):
        self._id += 1
        message = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": [] if params is None else params}
        reply = await self.http.post("", message, idempotent=idempotent)
        data = None
        if reply.status != 429:
            try:
                data = json.loads(reply.body)
            except ValueError:
                pass
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            raise RpcError(data["error"].get("code"), data["error"].get("message"))
        data = reply.json()
        if not isinstance(data, dict) or "result" not in data:
            raise HttpError(f"reply without a result from {reply.host}", reply.status)
        return data["result"]
