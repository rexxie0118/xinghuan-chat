"""安全基线测试：登录限速 / 注册限速 / 安全响应头 / Secure cookie。"""

from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from webchat.config import ROOT, Settings
from webchat.main import create_app
from webchat.ratelimit import SlidingWindowLimiter


def settings_for(tmp: Path, **overrides) -> Settings:
    values = dict(
        root=ROOT,
        data_dir=tmp,
        db_path=tmp / "webchat.sqlite3",
        kb_path=tmp / "kb.sqlite3",
        kb_config_path=ROOT / "kb.config.json",
        knowledge_dir=ROOT / "knowledge",
        static_dir=ROOT / "static",
        agent_url=None,
        agent_token=None,
        agent_timeout=10,
        session_days=7,
        secure_cookie=False,
        kb_provider="mock",
        seed_demo_users=True,
    )
    values.update(overrides)
    return Settings(**values)


class SecurityBaselineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="webchat-baseline-test-"))
        cls.settings = settings_for(
            cls.tmp,
            login_rate_limit=3,
            login_rate_window=1,
            register_rate_limit=2,
            register_rate_window=3600,
        )
        cls.app = create_app(cls.settings)
        cls.web = TestClient(cls.app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.web.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_login_rate_limit_and_window_expiry(self):
        # 3 次错误 → 401；第 4 次 → 429；正确密码也被挡；窗口过期后恢复
        for _ in range(3):
            r = self.web.post(
                "/api/auth/login",
                json={"username": "demo", "password": "wrong-password"},
            )
            self.assertEqual(r.status_code, 401)
        blocked = self.web.post(
            "/api/auth/login", json={"username": "demo", "password": "wrong-password"}
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("秒", blocked.json()["detail"])
        even_correct = self.web.post(
            "/api/auth/login", json={"username": "demo", "password": "demo1234"}
        )
        self.assertEqual(even_correct.status_code, 429)
        time.sleep(1.1)  # window = 1s
        ok = self.web.post(
            "/api/auth/login", json={"username": "demo", "password": "demo1234"}
        )
        self.assertEqual(ok.status_code, 200)

    def test_failed_login_does_not_block_other_users(self):
        r = self.web.post(
            "/api/auth/login", json={"username": "alice", "password": "alice1234"}
        )
        self.assertEqual(r.status_code, 200)

    def test_register_rate_limit(self):
        r1 = self.web.post(
            "/api/auth/register",
            json={"username": "rl_user1", "password": "password1", "department": "产品部"},
        )
        self.assertEqual(r1.status_code, 200)
        r2 = self.web.post(
            "/api/auth/register",
            json={"username": "rl_user2", "password": "password2", "department": "研发部"},
        )
        self.assertEqual(r2.status_code, 200)
        r3 = self.web.post(
            "/api/auth/register",
            json={"username": "rl_user3", "password": "password3", "department": "人事部"},
        )
        self.assertEqual(r3.status_code, 429)

    def test_security_headers(self):
        r = self.web.get("/api/meta")
        self.assertEqual(r.headers["Strict-Transport-Security"], "max-age=15552000; includeSubDomains")
        self.assertEqual(r.headers["Permissions-Policy"], "camera=(), microphone=(), geolocation=()")
        self.assertEqual(r.headers["Cross-Origin-Opener-Policy"], "same-origin")
        # 原有头仍然在
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])


class SecureCookieTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="webchat-secure-cookie-test-"))
        cls.app = create_app(settings_for(cls.tmp, secure_cookie=True))
        cls.web = TestClient(cls.app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.web.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_session_cookie_is_secure_httponly_samesite(self):
        r = self.web.post(
            "/api/auth/login", json={"username": "demo", "password": "demo1234"}
        )
        self.assertEqual(r.status_code, 200)
        cookie = r.headers.get("set-cookie", "")
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=lax", cookie)


class RateLimiterUnitTest(unittest.TestCase):
    def test_window_expiry_and_reset(self):
        limiter = SlidingWindowLimiter(max_events=2, window_seconds=1)
        self.assertFalse(limiter.blocked("k"))
        limiter.record("k")
        limiter.record("k")
        self.assertTrue(limiter.blocked("k"))
        self.assertGreater(limiter.blocked_for("k"), 0)
        time.sleep(1.05)
        self.assertFalse(limiter.blocked("k"))
        self.assertEqual(limiter.blocked_for("k"), 0)
        limiter.record("k")
        limiter.reset("k")
        self.assertFalse(limiter.blocked("k"))


if __name__ == "__main__":
    unittest.main()
