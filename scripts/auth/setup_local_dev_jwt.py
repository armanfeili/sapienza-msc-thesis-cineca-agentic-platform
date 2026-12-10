"""
Generate a local RS256 JWKS file and valid Admin/User JWT tokens for offline
development and reproducible paper evaluation (no external Auth0 required).

Writes:
  - run/local_jwks.json  (RSA public JWK set consumed by FastAPI via OIDC_JWKS_URL)
  - Appends/updates OIDC_* and AUTH0_*_TOKEN entries in `.env` and `ui_agent/.env.local`
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from tests.fixtures.oidc import generate_rsa_keypair, mint_jwt, write_jwks

ISSUER = "https://local-dev.cineca-cap.internal/"
AUDIENCE = "api://cineca-agentic-platform"
TENANT = "tenant_cineca_bio"


def upsert_env(path: Path, updates: dict[str, str]) -> None:
    existing_lines: list[str] = []
    if path.exists():
        existing_lines = path.read_text(encoding="utf-8").splitlines()

    keys = set(updates.keys())
    kept = [
        line
        for line in existing_lines
        if not any(line.startswith(f"{k}=") for k in keys)
    ]
    for k, v in updates.items():
        kept.append(f"{k}={v}")
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")


def main() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    run_dir = repo_root / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    jwks_path = run_dir / "local_jwks.json"

    kp = generate_rsa_keypair(kid="cap-local-dev-1")
    write_jwks(jwks_path, kp["public_jwk"])

    ttl = 24 * 3600  # 24 hours

    admin_token = mint_jwt(
        kp["private_pem"],
        kid=kp["kid"],
        issuer=ISSUER,
        audience=AUDIENCE,
        sub="admin@cineca.it",
        scopes=["user:me", "tools:invoke:all", "admin:all"],
        roles=["admin"],
        lifetime_s=ttl,
        extra={"tenant": TENANT, "tenant_id": TENANT},
    )
    user_token = mint_jwt(
        kp["private_pem"],
        kid=kp["kid"],
        issuer=ISSUER,
        audience=AUDIENCE,
        sub="researcher@cineca.it",
        scopes=["user:me", "tools:invoke:basic"],
        roles=["user"],
        lifetime_s=ttl,
        extra={"tenant": TENANT, "tenant_id": TENANT},
    )

    jwks_uri = jwks_path.resolve().as_uri()
    upsert_env(
        repo_root / ".env",
        {
            "OIDC_ISSUER": ISSUER,
            "OIDC_AUDIENCE": AUDIENCE,
            "OIDC_JWKS_URL": jwks_uri,
            "AUTH0_ADMIN_TOKEN": admin_token,
            "AUTH0_USER_TOKEN": user_token,
            "LLM_PROVIDER": "ollama",
            "OLLAMA_BASE_URL": "http://localhost:11434/v1",
            "DEFAULT_MODEL_NAME": "qwen2.5:1.5b",
            "DB_HOST": "localhost",
            "MG_HOST": "localhost",
            "REDIS_URL": "redis://localhost:6379/0",
        },
    )
    upsert_env(
        repo_root / "ui_agent" / ".env.local",
        {
            "NEXT_PUBLIC_API_BASE_URL": "http://localhost:8000",
            "AUTH0_ADMIN_TOKEN": admin_token,
            "AUTH0_USER_TOKEN": user_token,
        },
    )
    print(json.dumps({"jwks_uri": jwks_uri, "tenant": TENANT, "admin_sub": "admin@cineca.it", "user_sub": "researcher@cineca.it"}, indent=2))


if __name__ == "__main__":
    main()
