"""K2.1 ACP client tests.

Test the JSON-RPC framing, auth/capability handling, and session lifecycle
using an in-process fake kiro-cli (subprocess replaced with a pair of queues).
"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "common")]

from jarvis_backend.acp.client import AcpClient, AcpError
from jarvis_backend.acp.protocol import PROTOCOL_VERSION


# ---------------------------------------------------------------------------
# Fake kiro-cli subprocess
# ---------------------------------------------------------------------------

class _FakeKiro:
    """Simulates the JSON-RPC wire: a pair of asyncio pipes."""

    def __init__(self):
        self._stdin_r, self._stdin_w = None, None
        self._stdout_r, self._stdout_w = None, None
        self._tasks: list[asyncio.Task] = []

    async def start(self):
        self._stdin_r, self._stdin_w = os.pipe()
        self._stdout_r, self._stdout_w = os.pipe()
        # Wrap in asyncio streams
        loop = asyncio.get_running_loop()
        # For tests we just use a queue-pair instead
        self.in_q: asyncio.Queue = asyncio.Queue()   # client -> fake kiro
        self.out_q: asyncio.Queue = asyncio.Queue()  # fake kiro -> client

    def send(self, obj: dict) -> None:
        """fake kiro sends a message to the client."""
        self.out_q.put_nowait(json.dumps(obj) + "\n")

    async def recv(self) -> dict:
        """fake kiro reads what the client sent."""
        line = await asyncio.wait_for(self.in_q.get(), 5.0)
        return json.loads(line)


import os


def _make_client(fake: "_FakeKiro") -> AcpClient:
    client = AcpClient()
    # Patch _spawn to hook up the queue-based fake
    async def _fake_spawn(self_):
        self_._running = True
        self_._reader = asyncio.create_task(_fake_read(self_, fake))
        await self_._initialize()

    async def _fake_send(self_, obj: dict) -> None:
        await fake.in_q.put(json.dumps(obj) + "\n")

    client._spawn = lambda: _fake_spawn(client)
    client._send = lambda obj: _fake_send(client, obj)
    return client


async def _fake_read(client: AcpClient, fake: "_FakeKiro") -> None:
    while client._running:
        try:
            line = await asyncio.wait_for(fake.out_q.get(), 1.0)
        except asyncio.TimeoutError:
            continue
        if line:
            try:
                await client._dispatch(json.loads(line.strip()))
            except Exception:
                pass


def _make_init_response(rid: int = 1) -> dict:
    return {
        "jsonrpc": "2.0", "id": rid,
        "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": True, "embeddedContext": True},
                "mcpCapabilities": {"http": True, "sse": True},
                "sessionCapabilities": {"list": {}, "close": {}, "fork": {}},
            },
            "authMethods": [{"id": "aws-builder-id", "name": "AWS Builder ID"}],
        }
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class ProtocolFramingTests(unittest.IsolatedAsyncioTestCase):

    async def test_initialize_sends_correct_shape(self):
        fake = _FakeKiro()
        await fake.start()
        client = _make_client(fake)

        async def auto_reply():
            msg = await fake.recv()
            self.assertEqual(msg["method"], "initialize")
            self.assertEqual(msg["params"]["protocolVersion"], PROTOCOL_VERSION)
            caps = msg["params"]["clientCapabilities"]
            self.assertNotIn("fs", caps, "fs capability must NOT be declared")
            self.assertNotIn("terminal", caps, "terminal capability must NOT be declared")
            fake.send(_make_init_response(msg["id"]))

        reply_task = asyncio.create_task(auto_reply())
        await client.start()
        await reply_task
        self.assertIn("loadSession", client.agent_capabilities)
        await client.stop()

    async def test_auth_getAccessToken_answered_with_error(self):
        """_kiro/auth/getAccessToken must be answered, never left pending."""
        fake = _FakeKiro()
        await fake.start()
        client = _make_client(fake)

        answered = asyncio.Event()

        async def script():
            # Service the initialize
            msg = await fake.recv()
            fake.send(_make_init_response(msg["id"]))
            # Now send getAccessToken
            fake.send({"jsonrpc": "2.0", "id": 99, "method": "_kiro/auth/getAccessToken",
                        "params": {}})
            # Expect an error response (not a stall)
            resp = await fake.recv()
            self.assertEqual(resp["id"], 99)
            self.assertIn("error", resp)
            answered.set()

        script_task = asyncio.create_task(script())
        await client.start()
        await asyncio.wait_for(answered.wait(), 5.0)
        await script_task
        await client.stop()

    async def test_unknown_agent_request_answered_not_stalled(self):
        """An unknown agent->client method returns a JSON-RPC error, never stalls."""
        fake = _FakeKiro()
        await fake.start()
        client = _make_client(fake)

        answered = asyncio.Event()

        async def script():
            msg = await fake.recv()
            fake.send(_make_init_response(msg["id"]))
            fake.send({"jsonrpc": "2.0", "id": 55, "method": "_kiro/unknown_method",
                        "params": {}})
            resp = await fake.recv()
            self.assertEqual(resp["id"], 55)
            self.assertIn("error", resp)
            answered.set()

        script_task = asyncio.create_task(script())
        await client.start()
        await asyncio.wait_for(answered.wait(), 5.0)
        await script_task
        await client.stop()


class SessionLifecycleTests(unittest.IsolatedAsyncioTestCase):

    async def test_new_session_sends_mcp_server(self):
        fake = _FakeKiro()
        await fake.start()
        client = AcpClient(mcp_server_command=["python", "-m", "jarvis_backend.mcpbridge.server"],
                           mcp_token="test-tok")
        client._spawn = lambda: _do_spawn(client, fake)
        async def _send_via_queue(obj): await fake.in_q.put(json.dumps(obj) + "\n")
        client._send = _send_via_queue

        async def _do_spawn(c, f):
            c._running = True
            c._reader = asyncio.create_task(_fake_read(c, f))
            await c._initialize()

        new_session_params = {}

        async def script():
            # init
            msg = await fake.recv()
            fake.send(_make_init_response(msg["id"]))
            # session/new
            msg = await fake.recv()
            self.assertEqual(msg["method"], "session/new")
            new_session_params.update(msg["params"])
            fake.send({"jsonrpc": "2.0", "id": msg["id"],
                        "result": {"sessionId": "sess_test_001"}})

        script_task = asyncio.create_task(script())
        await client.start()
        sid = await client.new_session()
        await script_task

        self.assertEqual(sid, "sess_test_001")
        self.assertEqual(client.session_id, "sess_test_001")
        mcp_servers = new_session_params.get("mcpServers", [])
        self.assertEqual(len(mcp_servers), 1)
        entry = mcp_servers[0]
        self.assertEqual(entry["name"], "jarvis")
        # env must be an array of {name, value} dicts
        for ev in entry["env"]:
            self.assertIn("name", ev)
            self.assertIn("value", ev)
        # token value must not be empty; must not appear in the name
        token_entry = next(e for e in entry["env"] if e["name"] == "JARVIS_MCP_TOKEN")
        self.assertTrue(token_entry["value"], "MCP token must not be empty")
        await client.stop()

    async def test_cancel_sends_notification(self):
        fake = _FakeKiro()
        await fake.start()
        client = _make_client(fake)
        client._session_id = "sess_cancel_test"

        async def script():
            msg = await fake.recv()
            fake.send(_make_init_response(msg["id"]))

        script_task = asyncio.create_task(script())
        await client.start()
        await script_task
        # cancel should send a notification (no id, no reply)
        await client.cancel()
        msg = await asyncio.wait_for(fake.recv(), 3.0)
        self.assertEqual(msg["method"], "session/cancel")
        self.assertEqual(msg["params"]["sessionId"], "sess_cancel_test")
        self.assertNotIn("id", msg)   # notification: no request id
        await client.stop()


class ChunkStreamingTests(unittest.IsolatedAsyncioTestCase):

    async def test_agent_message_chunks_fire_callback(self):
        fake = _FakeKiro()
        await fake.start()
        chunks = []
        client = _make_client(fake)
        client.on_chunk = chunks.append

        async def script():
            msg = await fake.recv()
            fake.send(_make_init_response(msg["id"]))
            # Fake a session/update with an agent_message_chunk
            fake.send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "hello from kiro"},
                    }
                }
            })

        script_task = asyncio.create_task(script())
        await client.start()
        await script_task
        await asyncio.sleep(0.1)  # let dispatch run
        self.assertIn("hello from kiro", chunks)
        await client.stop()

    async def test_permission_request_fires_callback(self):
        fake = _FakeKiro()
        await fake.start()
        permissions_seen = []
        async def on_perm(params):
            permissions_seen.append(params)
            return {"outcome": {"outcome": "selected", "optionId": "accept"}}
        client = _make_client(fake)
        client.on_permission = on_perm

        response_id = None

        async def script():
            msg = await fake.recv()
            fake.send(_make_init_response(msg["id"]))
            fake.send({"jsonrpc": "2.0", "id": 7, "method": "session/request_permission",
                        "params": {"sessionId": "s", "toolCall": {"toolCallId": "c1"},
                                   "options": [{"optionId": "accept", "name": "Allow", "kind": "allow_once"}]}})
            # Read the client's response to the permission request
            resp = await fake.recv()
            response_id = resp.get("id")
            self.assertEqual(resp["id"], 7)
            self.assertIn("result", resp)
            self.assertEqual(resp["result"]["outcome"]["optionId"], "accept")

        script_task = asyncio.create_task(script())
        await client.start()
        await script_task
        await asyncio.sleep(0.1)
        self.assertEqual(len(permissions_seen), 1)
        await client.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
