"""OIDC authorization-code + PKCE client (RS256 ID tokens only).

设计目标：

- 不引入重型 SSO 框架；discovery / token / JWKS 走 httpx；
- state / nonce / PKCE 存在 HttpOnly 签名 Cookie 里，多 Worker 无共享内存也能工作；
- ID token 只接受 RS256，校验 iss / aud / exp / nonce；
- 本地新用户不可用密码登录（password_hash 是不可校验的 oidc 标记）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from . import repository as repo
from .config import Settings
from .security import token_digest

STATE_COOKIE = "wc_oidc_state"
STATE_TTL_SECONDS = 600
LEEWAY_SECONDS = 10
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.\-\u4e00-\u9fff]{3,24}$")


class OIDCError(Exception):
    """SSO 流程里任何一步失败都抛这个；路由层转成 400/502。"""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


@dataclass(frozen=True)
class AuthorizationRequest:
    state: str
    nonce: str
    code_verifier: str
    redirect_uri: str
    location: str


def state_secret(settings: Settings) -> str:
    return (
        f"oidc:{settings.oidc_client_id}:"
        f"{settings.oidc_client_secret}:{settings.oidc_issuer}"
    )


def encode_state(payload: dict[str, Any], secret: str) -> str:
    body = _b64url(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signature = _b64url(hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{signature}"


def decode_state(token: str | None, secret: str) -> dict[str, Any] | None:
    """返回 None 表示 Cookie 缺失 / 被篡改 / 过期。"""
    if not token or "." not in token:
        return None
    try:
        body, signature = token.split(".", 1)
        expected = _b64url(
            hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(signature, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        expired = float(payload.get("exp") or 0) <= time.time()
    except (TypeError, ValueError):
        return None
    if expired:
        return None
    return payload


class OIDCClient:
    """每个 app 实例一个；JWKS / discovery 结果进程内缓存。"""

    def __init__(self, settings: Settings, http: httpx.Client | None = None) -> None:
        self.settings = settings
        self._http = http
        self._well_known: dict[str, Any] | None = None
        self._jwks: dict[str, Any] | None = None

    @property
    def enabled(self) -> bool:
        return bool(
            self.settings.oidc_enabled
            and self.settings.oidc_issuer
            and self.settings.oidc_client_id
            and self.settings.oidc_client_secret
        )

    def http(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(timeout=10.0, follow_redirects=False)
        return self._http

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    # ------------------------------------------------------------ discovery

    def well_known(self) -> dict[str, Any]:
        if self._well_known is None:
            url = f"{self.settings.oidc_issuer}/.well-known/openid-configuration"
            try:
                resp = self.http().get(url)
            except httpx.HTTPError as exc:
                raise OIDCError(f"无法访问 IdP 发现文档：{exc}") from exc
            if resp.status_code != 200:
                raise OIDCError(f"IdP 发现文档请求失败：HTTP {resp.status_code}")
            try:
                doc = resp.json()
            except ValueError as exc:
                raise OIDCError("IdP 发现文档不是合法 JSON") from exc
            for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not doc.get(key):
                    raise OIDCError(f"IdP 发现文档缺少 {key}")
            self._well_known = doc
        return self._well_known

    def jwks(self) -> dict[str, Any]:
        if self._jwks is None:
            url = self.well_known()["jwks_uri"]
            try:
                resp = self.http().get(url)
            except httpx.HTTPError as exc:
                raise OIDCError(f"无法获取 JWKS：{exc}") from exc
            if resp.status_code != 200:
                raise OIDCError(f"JWKS 请求失败：HTTP {resp.status_code}")
            self._jwks = resp.json()
        return self._jwks

    # -------------------------------------------------------- auth requests

    def begin(self, redirect_uri: str) -> AuthorizationRequest:
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        verifier, challenge = _pkce_pair()
        params = {
            "response_type": "code",
            "client_id": self.settings.oidc_client_id,
            "redirect_uri": redirect_uri,
            "scope": self.settings.oidc_scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        location = f"{self.well_known()['authorization_endpoint']}?{urlencode(params)}"
        return AuthorizationRequest(
            state=state,
            nonce=nonce,
            code_verifier=verifier,
            redirect_uri=redirect_uri,
            location=location,
        )

    def exchange(
        self, *, code: str, redirect_uri: str, code_verifier: str
    ) -> dict[str, Any]:
        doc = self.well_known()
        try:
            resp = self.http().post(
                doc["token_endpoint"],
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": self.settings.oidc_client_id,
                    "client_secret": self.settings.oidc_client_secret,
                    "code_verifier": code_verifier,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.HTTPError as exc:
            raise OIDCError(f"token 请求失败：{exc}") from exc
        if resp.status_code != 200:
            raise OIDCError(f"token 请求被拒绝：HTTP {resp.status_code}")
        tokens = resp.json()
        if not tokens.get("id_token"):
            raise OIDCError("token 响应缺少 id_token")
        return tokens

    def verify_id_token(
        self, token: str, *, nonce: str | None = None
    ) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise OIDCError("ID token 无法解析") from exc
        if header.get("alg") != "RS256":
            raise OIDCError("ID token 只接受 RS256")
        kid = header.get("kid")
        key = None
        for jwk in self.jwks().get("keys", []):
            if jwk.get("kid") == kid:
                key = jwt.PyJWK.from_dict(jwk).key
                break
        if key is None:
            raise OIDCError("ID token 的 kid 不在 JWKS 中")
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                audience=self.settings.oidc_client_id,
                issuer=self.settings.oidc_issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise OIDCError(f"ID token 校验失败：{exc}") from exc
        if nonce and not hmac.compare_digest(str(claims.get("nonce") or ""), nonce):
            raise OIDCError("ID token nonce 不匹配")
        return claims

    # -------------------------------------------------------------- users

    def claims_to_username(self, claims: dict[str, Any]) -> str:
        raw = str(
            claims.get("preferred_username")
            or claims.get("email")
            or claims.get("sub")
            or ""
        ).strip()
        username = raw.split("@", 1)[0] if "@" in raw else raw
        if not USERNAME_RE.match(username):
            raise OIDCError(f"IdP 返回的用户名不可用：{raw!r}")
        return username

    def upsert_user(
        self,
        conn,
        *,
        claims: dict[str, Any],
        allowed_departments: list[str] | None = None,
    ) -> dict[str, Any]:
        username = self.claims_to_username(claims)
        row = repo.find_user_by_username(conn, username)
        if row is not None:
            return repo.user_public(row)
        claim_department = str(
            claims.get(self.settings.oidc_department_claim) or ""
        ).strip()
        if allowed_departments and claim_department in allowed_departments:
            department = claim_department
        else:
            department = self.settings.oidc_default_department
        display_name = str(claims.get("name") or username)[:30]
        # password_hash 故意存成不可校验的标记：SSO 用户不允许本地密码登录。
        password_hash = f"oidc${token_digest(str(claims.get('sub') or username))}"
        return repo.create_user(
            conn,
            username=username,
            display_name=display_name,
            password_hash=password_hash,
            department=department,
        )
