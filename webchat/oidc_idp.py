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
import os
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse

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
        "department": "产品部",
        "email": "carol@example.com",
    },
    "david": {
        "sub": "idp-david",
        "name": "David",
        "department": "研发部",
        "email": "david@example.com",
    },
}


def create_idp(
    *,
    configured_client_id: str = "xinghuan-chat",
    configured_client_secret: str = "xinghuan-dev-secret",
    redirect_uris: list[str] | None = None,
    users: dict[str, dict[str, str]] | None = None,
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
        issuer = issuer_of(request)
        if response_type != "code":
            return {"error": "unsupported_response_type"}
        if client_id != configured_client_id:
            return {"error": "unknown_client"}
        if redirect_uri not in redirect_uris:
            return {"error": "invalid_redirect_uri"}
        if not code_challenge or code_challenge_method != "S256":
            return {"error": "pkce_required"}
        user = users.get(username) if username else None
        if user is None:
            user = next(iter(users.values()))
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
    args = parser.parse_args()

    import uvicorn

    redirect_uris = args.redirect_uri or None
    app = create_idp(
        configured_client_id=args.client_id,
        configured_client_secret=args.client_secret,
        redirect_uris=redirect_uris,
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
