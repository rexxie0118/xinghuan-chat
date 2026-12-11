"""OIDC SSO 端到端测试：webchat app + 内置本地 IdP（真实 uvicorn，随机端口）。"""

from __future__ import annotations

import shutil
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import uvicorn
from fastapi.testclient import TestClient

from webchat.config import ROOT, Settings
from webchat.main import create_app
from webchat.oidc import (
    OIDCClient,
    OIDCError,
    STATE_COOKIE,
    encode_state,
    state_secret,
)
from webchat.oidc_idp import create_idp

REDIRECT_URI = "http://testserver/api/auth/oidc/callback"
CLIENT_ID = "xinghuan-test"
CLIENT_SECRET = "test-secret"

IDP_USERS = {
    "carol": {"sub": "idp-carol", "name": "Carol", "password": "carol-test-pw", "department": "产品部", "email": "carol@example.com"},
    "david": {"sub": "idp-david", "name": "David", "password": "david-test-pw", "department": "研发部", "email": "david@example.com"},
    "erin": {"sub": "idp-erin", "name": "Erin", "password": "erin-test-pw", "department": "财务部", "email": "erin@example.com"},
}


def start_idp(users=None, redirect_uris=None, auto_consent=False):
    """后台线程里起真实 uvicorn IdP，端口随机，返回 (server, issuer)。"""
    app = create_idp(
        configured_client_id=CLIENT_ID,
        configured_client_secret=CLIENT_SECRET,
        redirect_uris=redirect_uris or [REDIRECT_URI],
        users=users,
        auto_consent=auto_consent,
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("local test IdP failed to start")
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}"


def base_settings(tmp: Path, **overrides) -> Settings:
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
        seed_demo_users=False,
    )
    values.update(overrides)
    return Settings(**values)


def idp_form_post(location: str, username: str, password: str):
    """走真实登录表单流程：GET 表单 → 带隐藏字段 POST 凭据 → 302。"""
    authorize = httpx.get(location, follow_redirects=False, timeout=10)
    assert authorize.status_code == 200  # 登录表单
    hidden = dict(
        re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', authorize.text)
    )
    assert "code_challenge" in hidden
    return httpx.post(
        location.split("?", 1)[0],
        data={**hidden, "username": username, "password": password},
        follow_redirects=False,
        timeout=10,
    )


class OidcSsoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="webchat-oidc-test-"))
        cls.idp_server, cls.issuer = start_idp(IDP_USERS)
        cls.settings = base_settings(
            cls.tmp,
            seed_demo_users=True,
            oidc_enabled=True,
            oidc_issuer=cls.issuer,
            oidc_client_id=CLIENT_ID,
            oidc_client_secret=CLIENT_SECRET,
            oidc_redirect_uri=REDIRECT_URI,
        )
        cls.app = create_app(cls.settings)
        cls.web = TestClient(cls.app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.web.close()
        cls.idp_server.should_exit = True
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ------------------------------------------------------------ helpers

    def sso_login(self, username: str):
        r = self.web.get("/api/auth/oidc/login", follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        location = r.headers["location"]
        self.assertTrue(location.startswith(self.issuer))
        authorize = idp_form_post(location, username, IDP_USERS[username]["password"])
        self.assertEqual(authorize.status_code, 302)
        callback = authorize.headers["location"]
        self.assertTrue(callback.startswith(REDIRECT_URI))
        return self.web.get(callback, follow_redirects=False)

    def assert_me(self, username: str, department: str | None = None):
        me = self.web.get("/api/auth/me")
        self.assertEqual(me.status_code, 200)
        user = me.json()["user"]
        self.assertEqual(user["username"], username)
        if department is not None:
            self.assertEqual(user["department"], department)
        return user

    def clear_cookies(self):
        self.web.cookies.clear()

    # ------------------------------------------------------------- tests

    def test_meta_exposes_sso_flag(self):
        data = self.web.get("/api/meta").json()
        self.assertTrue(data["sso"]["enabled"])

    def test_full_flow_creates_user_and_session(self):
        self.clear_cookies()
        response = self.sso_login("carol")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/")
        user = self.assert_me("carol", "产品部")
        self.assertEqual(user["role"], "member")
        # SSO 用户不能用本地密码登录
        local = self.web.post(
            "/api/auth/login", json={"username": "carol", "password": "whatever123"}
        )
        self.assertEqual(local.status_code, 401)
        self.clear_cookies()

    def test_wrong_idp_password_rejected(self):
        self.clear_cookies()
        r = self.web.get("/api/auth/oidc/login", follow_redirects=False)
        location = r.headers["location"]
        bad = idp_form_post(location, "carol", "wrong-password")
        self.assertEqual(bad.status_code, 200)
        self.assertIn("用户名或密码不正确", bad.text)
        self.assertNotIn("code=", bad.headers.get("location", ""))
        self.clear_cookies()

    def test_department_claim_mapping(self):
        self.clear_cookies()
        response = self.sso_login("david")
        self.assertEqual(response.status_code, 302)
        self.assert_me("david", "研发部")
        self.clear_cookies()

    def test_unknown_department_falls_back_to_default(self):
        self.clear_cookies()
        response = self.sso_login("erin")
        self.assertEqual(response.status_code, 302)
        self.assert_me("erin", "产品部")
        self.clear_cookies()

    def test_existing_user_reused(self):
        self.clear_cookies()
        first = self.sso_login("carol")
        self.assertEqual(first.status_code, 302)
        self.clear_cookies()
        second = self.sso_login("carol")
        self.assertEqual(second.status_code, 302)
        self.assert_me("carol")
        self.clear_cookies()

    def test_state_mismatch_rejected(self):
        self.clear_cookies()
        r = self.web.get("/api/auth/oidc/login", follow_redirects=False)
        location = r.headers["location"]
        authorize = idp_form_post(location, "carol", IDP_USERS["carol"]["password"])
        callback = authorize.headers["location"]
        parts = urlsplit(callback)
        query = parse_qs(parts.query)
        tampered = parts.path + "?code=" + query["code"][0] + "&state=wrong-state"
        response = self.web.get(tampered, follow_redirects=False)
        self.assertEqual(response.status_code, 400)
        self.clear_cookies()

    def test_expired_state_rejected(self):
        self.clear_cookies()
        expired = encode_state(
            {
                "state": "st",
                "nonce": "no",
                "verifier": "ve",
                "redirect_uri": REDIRECT_URI,
                "exp": time.time() - 10,
            },
            state_secret(self.settings),
        )
        self.web.cookies.set(STATE_COOKIE, expired)
        response = self.web.get(
            "/api/auth/oidc/callback?code=abc&state=st", follow_redirects=False
        )
        self.assertEqual(response.status_code, 400)
        self.clear_cookies()

    def test_missing_state_cookie_rejected(self):
        self.clear_cookies()
        response = self.web.get(
            "/api/auth/oidc/callback?code=abc&state=st", follow_redirects=False
        )
        self.assertEqual(response.status_code, 400)

    def test_oidc_disabled_returns_404(self):
        settings = base_settings(self.tmp, db_path=self.tmp / "disabled.sqlite3")
        app = create_app(settings)
        client = TestClient(app)
        try:
            self.assertEqual(
                client.get("/api/auth/oidc/login", follow_redirects=False).status_code,
                404,
            )
            self.assertEqual(
                client.get("/api/auth/oidc/callback", follow_redirects=False).status_code,
                404,
            )
            self.assertFalse(client.get("/api/meta").json()["sso"]["enabled"])
        finally:
            client.close()


class OidcClientUnitTest(unittest.TestCase):
    """直接打本地 IdP：discovery / PKCE / nonce / code 单次使用。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="webchat-oidc-unit-"))
        cls.idp_server, cls.issuer = start_idp(
            redirect_uris=["https://app.test/callback"], auto_consent=True
        )
        cls.settings = base_settings(
            cls.tmp,
            oidc_enabled=True,
            oidc_issuer=cls.issuer,
            oidc_client_id=CLIENT_ID,
            oidc_client_secret=CLIENT_SECRET,
            oidc_redirect_uri="https://app.test/callback",
        )
        cls.client = OIDCClient(cls.settings)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()
        cls.idp_server.should_exit = True
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_discovery_and_jwks(self):
        doc = self.client.well_known()
        self.assertEqual(doc["issuer"], self.issuer)
        self.assertIn("kid", self.client.jwks()["keys"][0])

    def test_pkce_and_nonce(self):
        redirect_uri = "https://app.test/callback"
        # 错误的 verifier 应被 IdP 拒绝
        auth = self.client.begin(redirect_uri)
        authorize = idp_form_post(auth.location, "carol", "carol1234")
        self.assertEqual(authorize.status_code, 302)
        code = parse_qs(urlsplit(authorize.headers["location"]).query)["code"][0]
        with self.assertRaises(OIDCError):
            self.client.exchange(
                code=code,
                redirect_uri=redirect_uri,
                code_verifier="wrong-verifier-wrong-verifier-wrong-verifier",
            )
        # 正确 verifier 换 token，验证 nonce
        auth2 = self.client.begin(redirect_uri)
        authorize = idp_form_post(auth2.location, "carol", "carol1234")
        self.assertEqual(authorize.status_code, 302)
        code2 = parse_qs(urlsplit(authorize.headers["location"]).query)["code"][0]
        tokens = self.client.exchange(
            code=code2, redirect_uri=redirect_uri, code_verifier=auth2.code_verifier
        )
        claims = self.client.verify_id_token(tokens["id_token"], nonce=auth2.nonce)
        self.assertEqual(claims["preferred_username"], "carol")
        with self.assertRaises(OIDCError):
            self.client.verify_id_token(tokens["id_token"], nonce="other-nonce")
        # code 单次使用：复用被拒绝
        with self.assertRaises(OIDCError):
            self.client.exchange(
                code=code2, redirect_uri=redirect_uri, code_verifier=auth2.code_verifier
            )

    def test_bad_username_claim_rejected(self):
        with self.assertRaises(OIDCError):
            self.client.claims_to_username({"preferred_username": "x"})


if __name__ == "__main__":
    unittest.main()
