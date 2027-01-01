"""429 queue gate on the enqueue endpoint: metrics failures fail open.

``POST /api/jobs/agent/{conversation_id}`` rejects with 429 when the ready
queue is over ``max_queue``. That backpressure is a soft guard only: when the
queue's ``metrics()`` is missing, raises, or returns garbage, the job is still
enqueued (with a warning) because availability outranks overload protection.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from webchat.config import ROOT, Settings
from webchat.jobs import InMemoryJobQueue
from webchat.main import create_app


class _StubQueue(InMemoryJobQueue):
    """Queue whose metrics() can be made to fail on demand."""

    def __init__(self) -> None:
        super().__init__()
        self.metrics_error: Exception | None = None
        self.ready_override: int | None = None

    def metrics(self) -> dict[str, int]:
        if self.metrics_error is not None:
            raise self.metrics_error
        base = super().metrics()
        if self.ready_override is not None:
            base["ready"] = self.ready_override
        return base


def _settings(tmp: Path) -> Settings:
    return Settings(
        root=ROOT,
        data_dir=tmp,
        db_path=tmp / "webchat.sqlite3",
        kb_path=tmp / "kb.sqlite3",
        kb_config_path=ROOT / "kb.config.test.json",
        knowledge_dir=tmp / "knowledge_empty",
        static_dir=ROOT / "static",
        agent_url=None,
        agent_token=None,
        agent_timeout=10,
        session_days=7,
        secure_cookie=False,
        kb_provider="mock",
        seed_demo_users=True,
        # A queue_url makes create_app build a queue; the class is patched
        # below so no Redis is needed.
        queue_url="redis://stub",
        max_queue=2,
    )


class EnqueueGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # One app for the class: create_app builds the knowledge registry
        # (~20s); the stub queue's state is reset per test.
        cls.tmp = Path(tempfile.mkdtemp(prefix="xh-enqueue-gate-"))
        cls.queue = _StubQueue()
        with mock.patch("webchat.main.RedisJobQueue", return_value=cls.queue):
            cls.app = create_app(_settings(cls.tmp))
        cls.client = TestClient(cls.app)
        resp = cls.client.post(
            "/api/auth/login", json={"username": "demo", "password": "demo1234"}
        )
        assert resp.status_code == 200, resp.text
        conv = cls.client.post("/api/conversations", json={"mode": "agent"})
        assert conv.status_code == 200, conv.text
        cls.conv_id = conv.json()["conversation"]["id"]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.queue.metrics_error = None
        self.queue.ready_override = None
        self.queue._jobs.clear()
        self.queue._ready.clear()

    def _enqueue(self):
        return self.client.post(
            f"/api/jobs/agent/{self.conv_id}", json={"content": "hi", "mode": "agent"}
        )

    def test_full_queue_is_rejected_with_429(self):
        self.queue.ready_override = 3  # > max_queue=2
        with mock.patch("webchat.main.LOG") as log:
            resp = self._enqueue()
        self.assertEqual(resp.status_code, 429, resp.text)
        self.assertIn("队列已满", resp.json()["detail"])
        self.assertEqual(self.queue._ready, [])
        log.warning.assert_not_called()

    def test_queue_at_limit_is_accepted(self):
        self.queue.ready_override = 2  # == max_queue: only "over" is rejected
        resp = self._enqueue()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["job"]["status"], "queued")

    def test_metrics_exception_fails_open_with_warning(self):
        self.queue.metrics_error = RuntimeError("redis down")
        with mock.patch("webchat.main.LOG") as log:
            resp = self._enqueue()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["job"]["status"], "queued")
        self.assertEqual(self.queue._ready, [resp.json()["job"]["id"]])
        log.warning.assert_called_once()
        self.assertIn("backpressure", log.warning.call_args.args[0])

    def test_missing_metrics_method_fails_open(self):
        # A queue object without metrics at all (AttributeError on call).
        with mock.patch.object(self.queue, "metrics", None):
            with mock.patch("webchat.main.LOG") as log:
                resp = self._enqueue()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.queue._ready, [resp.json()["job"]["id"]])
        log.warning.assert_called_once()

    def test_malformed_metrics_fails_open(self):
        with mock.patch.object(self.queue, "metrics", return_value=None):
            with mock.patch("webchat.main.LOG") as log:
                resp = self._enqueue()
        self.assertEqual(resp.status_code, 200, resp.text)
        log.warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()
