"""Minimal local OIDC provider for 星环 Chat development and tests.

只实现 SSO 登录闭环所需的最小集合：

- ``/.well-known/openid-configuration`` + ``/jwks.json``
- ``GET /authorize``（默认自动同意，方便本地/测试跑通）
- ``POST /token``（authorization_code + PKCE S256，client_secret_post）

运行：``python -m webchat.oidc_idp --port 9200``
启动后会打印 webchat 侧需要的环境变量。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .util import new_id

KID = "local-idp-rs256"
CODE_TTL_SECONDS = 300
TOKEN_TTL_SECONDS = 3600


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_int(value: int) -> str:
    return _b64url(value.to_bytes((value.bit_length() + 7) // 8, "big"))


DEFAULT_USERS: dict[str, dict[str, str]] = {
    "carol": {
        "sub": "idp-carol",
        "name": "Carol",
        "password": "carol1234",
        "department": "产品部",
        "email": "carol@example.com",
    },
    "david": {
        "sub": "idp-david",
        "name": "David",
        "password": "david1234",
        "department": "研发部",
        "email": "david@example.com",
    },
}


LOGIN_PAGE = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'self'; style-src 'unsafe-inline'">
<title>SSO 登录 · 本地测试 IdP</title>
<style>
  body {{ font-family: -apple-system, "PingFang SC", sans-serif; background: #0b0e14;
         color: #e6ebf4; display: grid; place-items: center; min-height: 100vh; margin: 0; }}
  .card {{ background: #111722; border: 1px solid rgba(140,166,255,.35); border-radius: 14px;
          padding: 28px 26px; width: 300px; }}
  h1 {{ font-size: 17px; margin: 0 0 6px; }}
  p.sub {{ color: #7c899d; font-size: 11.5px; margin: 0 0 18px; }}
  label {{ display: block; font-size: 11px; color: #7c899d; margin: 10px 0 4px; }}
  input {{ width: 100%; box-sizing: border-box; padding: 9px 11px; border-radius: 8px;
          border: 1px solid #2a3446; background: #0b0e14; color: #e6ebf4; font-size: 13px; }}
  button {{ width: 100%; margin-top: 18px; padding: 10px; border: 0; border-radius: 8px;
           background: #8ca6ff; color: #10141d; font-weight: 600; font-size: 13px; cursor: pointer; }}
  .err {{ color: #ff8494; font-size: 11.5px; margin: 10px 0 0; min-height: 14px; }}
</style></head>
<body><form class="card" method="post" action="/authorize">
  <h1>星环 SSO</h1>
  <p class="sub">本地测试 IdP · {client_id}</p>
  {hidden}
  <label>用户名</label><input name="username" autocomplete="username" required>
  <label>密码</label><input name="password" type="password" autocomplete="current-password" required>
  <p class="err">{error}</p>
  <button type="submit">登录并授权</button>
</form></body></html>"""


def create_idp(
    *,
    configured_client_id: str = "xinghuan-chat",
    configured_client_secret: str = "xinghuan-dev-secret",
    redirect_uris: list[str] | None = None,
    users: dict[str, dict[str, str]] | None = None,
    auto_consent: bool = False,
) -> FastAPI:
    app = FastAPI(title="星环本地测试 IdP", docs_url=None, redoc_url=None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_numbers = key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": KID,
        "n": _b64url_int(public_numbers.n),
        "e": _b64url_int(public_numbers.e),
    }
    codes: dict[str, dict[str, Any]] = {}
    used_codes: set[str] = set()
    users = users or DEFAULT_USERS
    redirect_uris = redirect_uris or [
        "http://127.0.0.1:8787/api/auth/oidc/callback",
        "http://localhost:8787/api/auth/oidc/callback",
    ]

    def issuer_of(request: Request) -> str:
        return str(request.base_url).rstrip("/").rstrip("/")

    @app.get("/.well-known/openid-configuration")
    def discovery(request: Request) -> dict[str, Any]:
        issuer = issuer_of(request)
        return {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/authorize",
            "token_endpoint": f"{issuer}/token",
            "jwks_uri": f"{issuer}/jwks.json",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "code_challenge_methods_supported": ["S256"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "token_endpoint_auth_methods_supported": ["client_secret_post"],
            "scopes_supported": ["openid", "profile", "email"],
            "subject_type": "public",
        }

    @app.get("/jwks.json")
    def jwks() -> dict[str, Any]:
        return {"keys": [jwk]}

    def _validate_authorize(
        request: Request,
        response_type: str = "",
        client_id: str = "",
        redirect_uri: str = "",
        scope: str = "openid",
        state: str = "",
        nonce: str = "",
        code_challenge: str = "",
        code_challenge_method: str = "",
    ) -> dict[str, str] | None:
        if response_type != "code":
            return {"error": "unsupported_response_type"}
        if client_id != configured_client_id:
            return {"error": "unknown_client"}
        if redirect_uri not in redirect_uris:
            return {"error": "invalid_redirect_uri"}
        if not code_challenge or code_challenge_method != "S256":
            return {"error": "pkce_required"}
        return None

    def _login_form(request: Request, **params: str) -> Any:
        error = params.pop("error", "")
        hidden = "".join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
            for k, v in params.items()
        )
        return HTMLResponse(
            LOGIN_PAGE.format(
                client_id=html.escape(configured_client_id),
                hidden=hidden,
                error=html.escape(error),
            )
        )

    def _issue_code(
        request: Request,
        response_type: str,
        client_id: str,
        redirect_uri: str,
        scope: str,
        state: str,
        nonce: str,
        code_challenge: str,
        code_challenge_method: str,
        username: str,
    ) -> Any:
        issuer = issuer_of(request)
        code = secrets.token_urlsafe(24)
        codes[code] = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "username": username or next(iter(users)),
            "exp": time.time() + CODE_TTL_SECONDS,
        }
        params: dict[str, str] = {"code": code}
        if state:
            params["state"] = state
        return RedirectResponse(f"{redirect_uri}?{urlencode(params)}", status_code=302)

    @app.get("/authorize")
    def authorize(
        request: Request,
        response_type: str = "",
        client_id: str = "",
        redirect_uri: str = "",
        scope: str = "openid",
        state: str = "",
        nonce: str = "",
        code_challenge: str = "",
        code_challenge_method: str = "",
        username: str = "",
    ) -> Any:
        error = _validate_authorize(
            request, response_type, client_id, redirect_uri, scope, state,
            nonce, code_challenge, code_challenge_method,
        )
        if error is not None:
            return error
        if auto_consent and username:
            return _issue_code(
                request, response_type, client_id, redirect_uri, scope, state,
                nonce, code_challenge, code_challenge_method, username,
            )
        return _login_form(
            request,
            response_type=response_type,
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            state=state,
            nonce=nonce,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
        )

    @app.post("/authorize")
    def authorize_consent(
        request: Request,
        response_type: str = Form(""),
        client_id: str = Form(""),
        redirect_uri: str = Form(""),
        scope: str = Form("openid"),
        state: str = Form(""),
        nonce: str = Form(""),
        code_challenge: str = Form(""),
        code_challenge_method: str = Form(""),
        username: str = Form(""),
        password: str = Form(""),
    ) -> Any:
        error = _validate_authorize(
            request, response_type, client_id, redirect_uri, scope, state,
            nonce, code_challenge, code_challenge_method,
        )
        if error is not None:
            return error
        user = users.get(username.strip())
        stored = str(user.get("password") or "") if user else ""
        if not user or not secrets.compare_digest(stored, password):
            return _login_form(
                request,
                error="用户名或密码不正确",
                response_type=response_type,
                client_id=client_id,
                redirect_uri=redirect_uri,
                scope=scope,
                state=state,
                nonce=nonce,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
            )
        return _issue_code(
            request, response_type, client_id, redirect_uri, scope, state,
            nonce, code_challenge, code_challenge_method, username.strip(),
        )

    @app.post("/token")
    def token(
        request: Request,
        grant_type: str = Form(""),
        code: str = Form(""),
        redirect_uri: str = Form(""),
        client_id: str = Form(""),
        client_secret: str = Form(""),
        code_verifier: str = Form(""),
    ) -> dict[str, Any]:
        issuer = issuer_of(request)
        if grant_type != "authorization_code":
            return {"error": "unsupported_grant_type"}
        if client_id != configured_client_id or client_secret != configured_client_secret:
            return {"error": "invalid_client"}
        payload = codes.get(code)
        if payload is None or code in used_codes:
            return {"error": "invalid_grant", "error_description": "code unknown or reused"}
        if time.time() > float(payload["exp"]):
            codes.pop(code, None)
            return {"error": "invalid_grant", "error_description": "code expired"}
        if payload["client_id"] != client_id or payload["redirect_uri"] != redirect_uri:
            return {"error": "invalid_grant", "error_description": "binding mismatch"}
        challenge = _b64url(hashlib.sha256(code_verifier.encode("ascii")).digest())
        if not secrets.compare_digest(challenge, str(payload["code_challenge"])):
            return {"error": "invalid_grant", "error_description": "pkce mismatch"}
        codes.pop(code, None)
        used_codes.add(code)
        user = users.get(str(payload["username"]), next(iter(users.values())))
        now = int(time.time())
        id_token = jwt.encode(
            {
                "iss": issuer,
                "sub": user["sub"],
                "aud": client_id,
                "exp": now + TOKEN_TTL_SECONDS,
                "iat": now,
                "nonce": payload["nonce"],
                "preferred_username": payload["username"],
                "name": user.get("name", payload["username"]),
                "department": user.get("department", "产品部"),
                "email": user.get("email", ""),
            },
            private_pem,
            algorithm="RS256",
            headers={"kid": KID},
        )
        return {
            "access_token": secrets.token_urlsafe(24) + "_" + new_id("at")[-6:],
            "token_type": "Bearer",
            "expires_in": TOKEN_TTL_SECONDS,
            "id_token": id_token,
            "scope": "openid profile email",
        }

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="星环本地测试 IdP")
    parser.add_argument("--host", default=os.getenv("WEBCHAT_IDP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("WEBCHAT_IDP_PORT", "9200")))
    parser.add_argument("--client-id", default=os.getenv("WEBCHAT_OIDC_CLIENT_ID", "xinghuan-chat"))
    parser.add_argument(
        "--client-secret",
        default=os.getenv("WEBCHAT_OIDC_CLIENT_SECRET", "xinghuan-dev-secret"),
    )
    parser.add_argument(
        "--redirect-uri",
        action="append",
        default=None,
        help="允许的回调地址，可重复；默认 127.0.0.1:8787 与 localhost:8787",
    )
    parser.add_argument(
        "--auto-consent",
        action="store_true",
        help="免登录自动同意（仅限本机测试；公网部署不要开）",
    )
    args = parser.parse_args()

    import uvicorn

    users_json = os.getenv("WEBCHAT_IDP_USERS_JSON", "").strip()
    users = None
    if users_json:
        raw = json.loads(users_json)
        users = {str(item["username"]): dict(item) for item in raw}

    redirect_uris = args.redirect_uri or None
    app = create_idp(
        configured_client_id=args.client_id,
        configured_client_secret=args.client_secret,
        redirect_uris=redirect_uris,
        users=users,
        auto_consent=args.auto_consent,
    )
    callback = f"http://{args.host}:{args.port}/api/auth/oidc/callback"
    issuer = f"http://{args.host}:{args.port}"
    print("星环本地测试 IdP 已就绪")
    print(f"  issuer: {issuer}")
    print("webchat 侧环境变量：")
    print(f'  export WEBCHAT_OIDC_ENABLED=1')
    print(f"  export WEBCHAT_OIDC_ISSUER={issuer}")
    print(f"  export WEBCHAT_OIDC_CLIENT_ID={args.client_id}")
    print(f"  export WEBCHAT_OIDC_CLIENT_SECRET={args.client_secret}")
    print(f"  export WEBCHAT_OIDC_REDIRECT_URI={callback}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
