"""Fixture-only tests for the idle/claim API added to the voice host.

No audio model, microphone, Hex process or live service is touched: the
backend database and microphone state are fakes, and the server binds an
ephemeral loopback port for the duration of one test class.
"""
from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from opencode_voice_console import web


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeBackend:
    def __init__(self, pending=0):
        self.lock = threading.RLock()
        self.pending = pending
        self.db = self

    def execute(self, sql, params=()):
        assert "turns" in sql
        return self

    def fetchone(self):
        return (self.pending,)


class FakeMic:
    def __init__(self, busy=False):
        self.state = (busy, 1)


def activity(pending=0, mic_busy=False, audio=True):
    return web.VoiceActivity(FakeBackend(pending),
                             object() if audio else None,
                             FakeMic(mic_busy), Clock())


class ActivityTests(unittest.TestCase):
    def test_a_fresh_idle_backend_reports_the_contract_shape(self):
        monitor = activity()
        snapshot = monitor.snapshot()
        self.assertEqual(snapshot["version"], web.IDLE_API_VERSION)
        self.assertTrue(snapshot["audio"])
        self.assertEqual(snapshot["clients"], 0)
        self.assertFalse(snapshot["capturing"])
        self.assertEqual(snapshot["in_flight"], 0)
        self.assertEqual(snapshot["pending_turns"], 0)
        self.assertFalse(snapshot["rendering"])
        self.assertFalse(snapshot["mic_held"])
        self.assertFalse(snapshot["frozen"])

    def test_presence_and_capture_are_visible_then_expire(self):
        monitor = activity()
        monitor.heartbeat("tab-1", True)
        snapshot = monitor.snapshot()
        self.assertEqual(snapshot["clients"], 1)
        self.assertTrue(snapshot["capturing"])
        monitor.clock.advance(web.CLIENT_TTL_S + 1)
        snapshot = monitor.snapshot()
        self.assertEqual(snapshot["clients"], 0)
        self.assertFalse(snapshot["capturing"])

    def test_in_flight_work_blocks_a_claim(self):
        monitor = activity()
        self.assertTrue(monitor.enter(rendering=True))
        claim, reason = monitor.claim_now()
        self.assertIsNone(claim)
        self.assertIn("in flight", reason)
        monitor.exit(rendering=True)
        monitor.clock.advance(web.IDLE_SETTLE_S + 1)
        claim, reason = monitor.claim_now()
        self.assertIsNotNone(claim, reason)

    def test_recent_activity_blocks_a_claim(self):
        monitor = activity()
        monitor.touch()
        claim, reason = monitor.claim_now()
        self.assertIsNone(claim)
        self.assertIn("recent", reason)

    def test_pending_turns_block_a_claim(self):
        monitor = activity(pending=2)
        monitor.clock.advance(web.IDLE_SETTLE_S + 1)
        claim, reason = monitor.claim_now()
        self.assertIsNone(claim)
        self.assertIn("pending", reason)

    def test_a_held_microphone_blocks_a_claim(self):
        monitor = activity(mic_busy=True)
        monitor.clock.advance(web.IDLE_SETTLE_S + 1)
        claim, reason = monitor.claim_now()
        self.assertIsNone(claim)
        self.assertIn("microphone", reason)

    def test_a_claim_freezes_new_work_until_released_or_expired(self):
        monitor = activity()
        monitor.clock.advance(web.IDLE_SETTLE_S + 1)
        claim, reason = monitor.claim_now()
        self.assertIsNotNone(claim, reason)
        self.assertTrue(monitor.snapshot()["frozen"])
        self.assertFalse(monitor.enter())
        self.assertFalse(monitor.release("wrong"))
        monitor.clock.advance(web.CLAIM_TTL_S + 1)
        self.assertFalse(monitor.snapshot()["frozen"])
        self.assertTrue(monitor.enter())
        monitor.exit()

    def test_release_unfreezes_the_backend(self):
        monitor = activity()
        monitor.clock.advance(web.IDLE_SETTLE_S + 1)
        claim, _ = monitor.claim_now()
        self.assertTrue(monitor.release(claim["id"]))
        self.assertTrue(monitor.enter())
        monitor.exit()


class DummyWatcher:
    def __init__(self, events, stop_event):
        self.state = (False, 0)

    def start(self):
        pass


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.original = web.MicrophoneWatcher
        web.MicrophoneWatcher = DummyWatcher
        self.settle = web.IDLE_SETTLE_S
        web.IDLE_SETTLE_S = 0.0
        self.addCleanup(self.restore)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), web.make_handler(FakeBackend(), object()))
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def restore(self):
        self.server.shutdown()
        self.server.server_close()
        web.MicrophoneWatcher = self.original
        web.IDLE_SETTLE_S = self.settle

    def request(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        if data:
            headers["Origin"] = self.base
        request = urllib.request.Request(self.base + path, data=data,
                                         headers=headers,
                                         method="POST" if data else "GET")
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    def test_idle_endpoint_is_read_only_and_versioned(self):
        status, payload = self.request("/api/idle")
        self.assertEqual(status, 200)
        self.assertEqual(payload["version"], web.IDLE_API_VERSION)
        self.assertTrue(payload["audio"])
        self.assertEqual(payload["clients"], 0)

    def test_heartbeat_presence_blocks_claim_until_leave(self):
        status, _ = self.request("/api/client/heartbeat",
                                 {"id": "tab-1", "capturing": False})
        self.assertEqual(status, 200)
        _, snapshot = self.request("/api/idle")
        self.assertEqual(snapshot["clients"], 1)
        status, payload = self.request("/api/idle/claim", {})
        self.assertEqual(status, 409)
        self.assertIn("client", payload["reason"])
        self.assertEqual(self.request("/api/client/leave", {"id": "tab-1"})[0],
                         200)
        status, payload = self.request("/api/idle/claim", {})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["claim"])

    def test_claim_is_exclusive_and_releasable(self):
        status, payload = self.request("/api/idle/claim", {})
        self.assertEqual(status, 200, payload)
        claim = payload["claim"]
        _, snapshot = self.request("/api/idle")
        self.assertTrue(snapshot["frozen"])
        status, payload = self.request("/api/idle/claim", {})
        self.assertEqual(status, 409)
        status, _ = self.request("/api/idle/release", {"claim": "not-it"})
        self.assertEqual(status, 409)
        status, _ = self.request("/api/idle/release", {"claim": claim})
        self.assertEqual(status, 200)
        self.assertFalse(self.request("/api/idle")[1]["frozen"])

    def test_audio_work_is_refused_while_a_claim_is_held(self):
        status, payload = self.request("/api/idle/claim", {})
        self.assertEqual(status, 200, payload)
        status, payload = self.request("/api/speech", {"text": "hello"})
        self.assertEqual(status, 409)
        self.assertIn("pausing", payload["error"])

    def test_heartbeat_requires_a_client_id(self):
        status, payload = self.request("/api/client/heartbeat", {})
        self.assertEqual(status, 409)
        self.assertIn("client id", payload["error"])


if __name__ == "__main__":
    unittest.main()
