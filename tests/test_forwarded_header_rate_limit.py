"""Rate-limit key is the socket peer on a direct connection.

The hosted server caps requests per client IP. These tests speak the
streamable HTTP MCP endpoint the container and the documented
``RECALL_RADAR_TRANSPORT=streamable-http`` command actually serve, from a
TCP peer that is not a trusted proxy. A client-supplied ``X-Forwarded-For``
header must not mint a new bucket.

They fail while the server uses that header as the rate-limit key. They pass
once a direct connection is limited by the socket peer.

Run:
    python3 -m unittest tests.test_forwarded_header_rate_limit -v
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import unittest

import httpx

# Documentation ranges (TEST-NET, RFC 5737). Not live addresses.
_CAP = 60  # config.RATE_LIMIT_REQUESTS default
_WINDOW = 60  # config.RATE_LIMIT_WINDOW_SECONDS default
_LIMIT_BODY = {
    "error": "rate limit exceeded",
    "retry_after_seconds": _WINDOW,
}


def _direct_peer_ip() -> str:
    """Local address a remote-style client uses to reach a process on this host.

    Uvicorn's proxy-header middleware trusts ``127.0.0.1`` by default
    (``FORWARDED_ALLOW_IPS``) and would rewrite ``scope["client"]`` for a
    loopback peer. The published server does not set that variable and is the
    first hop for anyone who connects to the container. Connecting to this
    host's own non-loopback address keeps the TCP peer outside that default
    trust list, which is the direct-connection case.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        ip = probe.getsockname()[0]
    finally:
        probe.close()
    if ip.startswith("127."):
        raise RuntimeError(f"need a non-loopback peer address, got {ip}")
    return ip


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("0.0.0.0", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class DirectServer:
    """The real ``recall-radar-server`` process, streamable HTTP, all interfaces."""

    def __init__(self, max_requests: int | None = None) -> None:
        self.max_requests = max_requests
        self.ip = _direct_peer_ip()
        self.port = _free_port()
        self.proc: subprocess.Popen[bytes] | None = None

    @property
    def mcp_url(self) -> str:
        return f"http://{self.ip}:{self.port}/mcp"

    @property
    def root_url(self) -> str:
        return f"http://{self.ip}:{self.port}/"

    def __enter__(self) -> DirectServer:
        env = os.environ.copy()
        env["RECALL_RADAR_TRANSPORT"] = "streamable-http"
        env["RECALL_RADAR_HOST"] = "0.0.0.0"
        env["RECALL_RADAR_PORT"] = str(self.port)
        env["RECALL_RADAR_RATE_LIMIT_WINDOW"] = str(_WINDOW)
        env.pop("FORWARDED_ALLOW_IPS", None)
        # No trust-proxy setting exists; do not invent one. The image doesn't either.
        if self.max_requests is None:
            env.pop("RECALL_RADAR_RATE_LIMIT_REQUESTS", None)
        else:
            env["RECALL_RADAR_RATE_LIMIT_REQUESTS"] = str(self.max_requests)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "recall_radar.server"],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 20
        last_error = ""
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                err = self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else ""
                raise RuntimeError(f"server exited early: {err}")
            try:
                with socket.create_connection((self.ip, self.port), timeout=0.2):
                    return self
            except OSError as exc:
                last_error = str(exc)
                time.sleep(0.05)
        raise RuntimeError(f"server did not accept connections on {self.ip}:{self.port}: {last_error}")

    def __exit__(self, *exc: object) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.proc.stderr is not None:
            self.proc.stderr.close()


def _tool_call(request_id: int, name: str, arguments: dict) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _open_session(client: httpx.Client, url: str, xff: str | None) -> str:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if xff is not None:
        headers["X-Forwarded-For"] = xff
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "rate-limit-test", "version": "0"},
        },
    }
    response = client.post(url, headers=headers, json=init)
    if response.status_code != 200:
        raise AssertionError(f"initialize failed: {response.status_code} {response.text[:300]}")
    session = response.headers.get("mcp-session-id")
    if not session:
        raise AssertionError("initialize did not return a session id")
    noted = dict(headers)
    noted["Mcp-Session-Id"] = session
    if xff is not None:
        noted["X-Forwarded-For"] = xff
    note = client.post(url, headers=noted, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    if note.status_code not in (200, 202):
        raise AssertionError(f"initialized notification failed: {note.status_code} {note.text[:300]}")
    return session


def _post_tool(
    client: httpx.Client,
    url: str,
    session: str,
    request_id: int,
    name: str,
    arguments: dict,
    xff: str | None,
) -> httpx.Response:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Mcp-Session-Id": session,
    }
    if xff is not None:
        headers["X-Forwarded-For"] = xff
    return client.post(url, headers=headers, json=_tool_call(request_id, name, arguments))


def _assert_limited(test: unittest.TestCase, response: httpx.Response) -> None:
    test.assertEqual(response.status_code, 429, response.text[:300])
    test.assertEqual(response.headers.get("retry-after"), str(_WINDOW))
    test.assertEqual(response.json(), _LIMIT_BODY)


def _unique_xff(n: int) -> str:
    return f"203.0.113.{n}"


class ForwardedHeaderRateLimitTests(unittest.TestCase):
    def test_rotating_forwarded_header_still_hits_peer_cap(self) -> None:
        """A new X-Forwarded-For on every search must not reset the 60/min cap."""
        with DirectServer() as server, httpx.Client(timeout=30) as client:
            session = _open_session(client, server.mcp_url, _unique_xff(1))
            # initialize and the initialized notification already consumed two
            # peer slots once the header is ignored. Fill through the shipped
            # cap with real searches, then one more.
            successes = []
            for n in range(3, _CAP + 1):
                response = _post_tool(
                    client,
                    server.mcp_url,
                    session,
                    n,
                    "search_recalls",
                    {"query": "milk", "limit": 1},
                    _unique_xff(n),
                )
                successes.append(response.status_code)
                self.assertNotEqual(
                    response.status_code,
                    429,
                    f"search {n} was limited before the peer cap of {_CAP}",
                )
                self.assertEqual(response.status_code, 200, response.text[:300])
                self.assertIn("jsonrpc", response.text)
                self.assertIn("result", response.text)
            self.assertIn(200, successes)

            overflow = _post_tool(
                client,
                server.mcp_url,
                session,
                _CAP + 1,
                "search_recalls",
                {"query": "milk", "limit": 1},
                _unique_xff(_CAP + 1),
            )
            _assert_limited(self, overflow)

            # Every other hosted operation shares RateLimitMiddleware.__call__.
            shared: list[tuple[str, httpx.Response]] = []
            shared.append(
                (
                    "search_recalls-ipv6",
                    _post_tool(
                        client,
                        server.mcp_url,
                        session,
                        200,
                        "search_recalls",
                        {"query": "milk", "limit": 1},
                        "2001:db8::61",
                    ),
                )
            )
            for name, arguments, request_id in (
                ("get_recall", {"recall_id": "1"}, 201),
                ("list_active_recalls", {"limit": 1}, 202),
                ("get_company_profile", {"company": "milk"}, 203),
                ("brands_to_avoid", {}, 204),
                ("recall_timeline", {"days": 1}, 205),
                ("dataset_stats", {}, 206),
            ):
                shared.append(
                    (
                        name,
                        _post_tool(
                            client,
                            server.mcp_url,
                            session,
                            request_id,
                            name,
                            arguments,
                            _unique_xff(request_id),
                        ),
                    )
                )
            shared.append(
                (
                    "GET /mcp",
                    client.get(
                        server.mcp_url,
                        headers={
                            "Accept": "application/json, text/event-stream",
                            "X-Forwarded-For": _unique_xff(207),
                        },
                    ),
                )
            )
            shared.append(
                (
                    "DELETE /mcp",
                    client.delete(server.mcp_url, headers={"X-Forwarded-For": _unique_xff(208)}),
                )
            )
            shared.append(
                (
                    "GET /",
                    client.get(server.root_url, headers={"X-Forwarded-For": _unique_xff(209)}),
                )
            )
            for label, response in shared:
                with self.subTest(operation=label):
                    _assert_limited(self, response)

    def test_rotating_last_forwarded_address_still_hits_peer_cap(self) -> None:
        """The address after the last comma is still client input on a direct hop."""
        cap = 4
        with DirectServer(max_requests=cap) as server, httpx.Client(timeout=30) as client:
            session = _open_session(client, server.mcp_url, "192.0.2.1, 203.0.113.1")
            response = _post_tool(
                client,
                server.mcp_url,
                session,
                3,
                "search_recalls",
                {"query": "milk", "limit": 1},
                "192.0.2.1, 203.0.113.3",
            )
            self.assertEqual(response.status_code, 200, response.text[:300])
            # Fourth request is still inside a cap of 4 (init, notify, search, search).
            response = _post_tool(
                client,
                server.mcp_url,
                session,
                4,
                "list_active_recalls",
                {"limit": 1},
                "192.0.2.8, 198.51.100.4",
            )
            self.assertEqual(response.status_code, 200, response.text[:300])
            blocked = _post_tool(
                client,
                server.mcp_url,
                session,
                5,
                "dataset_stats",
                {},
                "192.0.2.9, 198.51.100.5, 203.0.113.5",
            )
            _assert_limited(self, blocked)

    def test_repeated_forwarded_header_lines_still_hit_peer_cap(self) -> None:
        """Every X-Forwarded-For line is client input; a later line is not a new client."""
        cap = 4
        with DirectServer(max_requests=cap) as server:
            statuses = []
            bodies = []
            for n in range(1, cap + 2):
                status, body = _raw_post(
                    server.ip,
                    server.port,
                    b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"t","version":"0"}}}',
                    [
                        ("Content-Type", "application/json"),
                        ("Accept", "application/json, text/event-stream"),
                        ("X-Forwarded-For", f"198.51.100.{n}"),
                        ("X-Forwarded-For", f"203.0.113.{n}"),
                    ],
                )
                statuses.append(status)
                bodies.append(body)
            self.assertEqual(statuses[:cap], [200] * cap, bodies[:cap])
            self.assertEqual(statuses[cap], 429, bodies[cap])
            self.assertEqual(json.loads(bodies[cap]), _LIMIT_BODY)

    def test_peer_without_forwarded_header_is_capped(self) -> None:
        """The same socket with no forwarding header is limited. This already holds."""
        cap = 4
        with DirectServer(max_requests=cap) as server, httpx.Client(timeout=30) as client:
            session = _open_session(client, server.mcp_url, None)
            inside = _post_tool(
                client,
                server.mcp_url,
                session,
                3,
                "search_recalls",
                {"query": "milk", "limit": 1},
                None,
            )
            self.assertEqual(inside.status_code, 200, inside.text[:300])
            also_inside = _post_tool(
                client,
                server.mcp_url,
                session,
                4,
                "search_recalls",
                {"query": "milk", "limit": 1},
                None,
            )
            self.assertEqual(also_inside.status_code, 200, also_inside.text[:300])
            blocked = _post_tool(
                client,
                server.mcp_url,
                session,
                5,
                "search_recalls",
                {"query": "milk", "limit": 1},
                None,
            )
            _assert_limited(self, blocked)

    def test_repeated_same_forwarded_header_is_capped(self) -> None:
        """One stable header value shares one bucket, so the limiter is active."""
        cap = 4
        xff = "203.0.113.50"
        with DirectServer(max_requests=cap) as server, httpx.Client(timeout=30) as client:
            session = _open_session(client, server.mcp_url, xff)
            for request_id in (3, 4):
                response = _post_tool(
                    client,
                    server.mcp_url,
                    session,
                    request_id,
                    "search_recalls",
                    {"query": "milk", "limit": 1},
                    xff,
                )
                self.assertEqual(response.status_code, 200, response.text[:300])
            blocked = _post_tool(
                client,
                server.mcp_url,
                session,
                5,
                "search_recalls",
                {"query": "milk", "limit": 1},
                xff,
            )
            _assert_limited(self, blocked)


def _raw_post(ip: str, port: int, body: bytes, headers: list[tuple[str, str]]) -> tuple[int, str]:
    head = "".join(f"{name}: {value}\r\n" for name, value in [("Host", f"{ip}:{port}"), *headers])
    payload = (
        f"POST /mcp HTTP/1.1\r\n{head}Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode("ascii") + body
    with socket.create_connection((ip, port), timeout=10) as sock:
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    raw = b"".join(chunks)
    header_blob, _, rest = raw.partition(b"\r\n\r\n")
    status_line = header_blob.split(b"\r\n", 1)[0].decode("latin-1")
    parts = status_line.split(" ")
    status = int(parts[1])
    # Chunked or identity body. The 429 path is a small JSON body; initialize is SSE.
    header_text = header_blob.decode("latin-1").lower()
    if "transfer-encoding: chunked" in header_text:
        body_text = _decode_chunks(rest).decode("utf-8", "replace")
    else:
        body_text = rest.decode("utf-8", "replace")
    return status, body_text


def _decode_chunks(data: bytes) -> bytes:
    out = bytearray()
    view = data
    while view:
        line, sep, view = view.partition(b"\r\n")
        if not sep:
            break
        size_token = line.split(b";", 1)[0].strip()
        if not size_token:
            continue
        size = int(size_token, 16)
        if size == 0:
            break
        out.extend(view[:size])
        view = view[size:]
        if view.startswith(b"\r\n"):
            view = view[2:]
    return bytes(out)


if __name__ == "__main__":
    unittest.main()
