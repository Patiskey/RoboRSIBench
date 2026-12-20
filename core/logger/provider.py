"""Routing and account status for the operator-owned Codex meter."""

import json
import os
from pathlib import Path
from typing import Any

EPISODE_HEADER = "X-RoboRSIBench-Episode"
PROVIDER = "roborsibench_meter"


ACCOUNT_QUOTA_ERRORS = frozenset({"usage_limit_reached", "insufficient_quota"})
ACCOUNT_AUTH_ERRORS = dict.fromkeys(
    (
        "authentication_error",
        "authentication_failed",
        "unauthorized",
        "invalid_api_key",
        "invalid_token",
        "invalid_access_token",
        "access_token_expired",
        "expired_token",
        "token_expired",
        "invalid_grant",
        "refresh_token_expired",
        "refresh_token_invalid",
        "refresh_token_reused",
        "refresh_token_revoked",
        "invalid_refresh_token",
    ),
    401,
)
ACCOUNT_AUTH_ERRORS.update(
    dict.fromkeys(("forbidden", "permission_denied", "permission_error"), 403)
)


def model_account_auth_error(http_status: Any, detail: Any) -> str | None:
    """Spot fixed upstream credentials being rejected in HTTP or a structured model error."""
    if isinstance(detail, dict):
        for field in ("code", "type"):
            code = detail.get(field)
            if isinstance(code, str) and code.lower() in ACCOUNT_AUTH_ERRORS:
                return code.lower()
    reported = [http_status]
    if isinstance(detail, dict):
        reported.extend(
            detail.get(field) for field in ("http_status", "status_code", "status")
        )
    for status in reported:
        if isinstance(status, (int, str)) and str(status) in {"401", "403"}:
            return f"http_{status}"
    return None


def host_auth_headers() -> dict[str, str]:
    """Read the host credential for the configured upstream. Never return refresh tokens."""
    token = os.environ.get("CODEX_API_KEY")
    account = None
    if not token:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        try:
            saved = json.loads((home / "auth.json").read_text())
        except FileNotFoundError:
            saved = {}
        tokens = saved.get("tokens") or {}
        token = saved.get("OPENAI_API_KEY")
        if not token:
            token = tokens.get("access_token")
            account = tokens.get("account_id")
        token = token or os.environ.get("OPENAI_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if account and token:
        headers["ChatGPT-Account-Id"] = account
    return headers


def provider_settings(
    base_url: str, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    """Codex ``model_providers`` entry that keeps the saved credential."""
    settings: dict[str, Any] = {
        "name": "RoboRSIBench metered upstream",
        "base_url": base_url,
        "wire_api": "responses",
        # Use the credential saved by `codex login` (API key or account login).
        "requires_openai_auth": True,
        # The meter proxies HTTP and SSE only.
        "supports_websockets": False,
    }
    if headers:
        settings["http_headers"] = dict(headers)
    return settings


def config_overrides(
    base_url: str, headers: dict[str, str] | None = None, *, host_authenticated=False
) -> list[str]:
    """``-c`` arguments for ``codex exec``; they also apply with ``--ignore-user-config``."""
    settings = {"model_provider": PROVIDER}
    provider = provider_settings(base_url, headers)
    if host_authenticated:
        provider["requires_openai_auth"] = False
    for key, value in provider.items():
        if isinstance(value, dict):
            settings.update(
                {f"model_providers.{PROVIDER}.{key}.{k}": v for k, v in value.items()}
            )
        else:
            settings[f"model_providers.{PROVIDER}.{key}"] = value
    return [
        part
        for key, value in settings.items()
        for part in ("-c", key + "=" + json.dumps(value))
    ]
