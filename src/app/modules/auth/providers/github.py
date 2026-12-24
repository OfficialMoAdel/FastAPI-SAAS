from typing import Any

import httpx

from src.app.modules.auth.providers.base import BaseOAuthProvider, SSOProviderResponseError


class GitHubProvider(BaseOAuthProvider):
    """GitHub OAuth2 Provider implementation."""

    @property
    def provider_name(self) -> str:
        return "github"

    @property
    def authorization_endpoint(self) -> str:
        return "https://github.com/login/oauth/authorize"

    @property
    def token_endpoint(self) -> str:
        return "https://github.com/login/oauth/access_token"

    @property
    def userinfo_endpoint(self) -> str:
        return "https://api.github.com/user"

    def get_default_scopes(self) -> list[str]:
        return ["read:user", "user:email"]

    @property
    def is_oidc_compliant(self) -> bool:
        return False

    def requires_verified_email(self) -> bool:
        return True

    async def exchange_code_for_token(self, code: str) -> dict[str, Any]:
        """Exchange authorization code for access token."""
        # GitHub requires Accept header for JSON response
        response_data = await self._http_post(
            self.token_endpoint,
            data={
                "code": code,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "redirect_uri": self.redirect_uri,
            },
            headers={"Accept": "application/json"},
        )
        return response_data

    async def get_user_info(self, access_token: str, id_token: str | None = None) -> Any:
        """Get user info from GitHub.

        ``id_token`` accepted for base-class signature parity; not used by this provider.
        """
        # GitHub returns user email only with user:email scope, and it's a separate endpoint
        # Get basic user info first
        data = await self._http_get(
            self.userinfo_endpoint,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github.v3+json",
            },
        )

        # P1-A (25.3) / P1-13: Validate required provider ID before normalizing so missing
        # IDs never collapse into literal "None" and surface as upstream 502.
        raw_id = data.get("id")
        if raw_id is None or not str(raw_id).strip():
            raise SSOProviderResponseError("GitHub userinfo response missing required 'id' field")
        provider_user_id = str(raw_id).strip()

        # Try to get user emails (requires user:email scope)
        email_verified = False
        try:
            # GitHub emails endpoint returns a list, not a dict
            # We need to use the shared SSO HTTP client directly and handle the list response
            from src.app.modules.auth.http_client import get_sso_http_client

            client = await get_sso_http_client()
            emails_response = await client.get(
                "https://api.github.com/user/emails",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/vnd.github.v3+json",
                },
            )
            emails_response.raise_for_status()
            try:
                emails_data = emails_response.json()
            except ValueError as exc:
                raise SSOProviderResponseError("GitHub emails endpoint returned invalid JSON") from exc
            if not isinstance(emails_data, list):
                raise SSOProviderResponseError("GitHub emails endpoint returned unexpected payload")
            # Find primary verified email
            primary_email = None
            for email_obj in emails_data:
                if isinstance(email_obj, dict) and email_obj.get("primary", False) and email_obj.get("verified", False):
                    primary_email = email_obj.get("email")
                    email_verified = True
                    break
            if primary_email:
                data["email"] = primary_email
            data["email_verified"] = email_verified
        except httpx.HTTPStatusError as exc:
            # P1-A (25.3) / P1-13: Only treat non-rate-limited 403/404 (missing user:email
            # scope or unavailable email resource) as non-fatal. Rate-limited 403s
            # (x-ratelimit-remaining: 0 or Retry-After), 5xx, 401, 429, and network errors
            # propagate so callers surface retryable 502/504 instead of 400.
            rate_limited = exc.response.headers.get("x-ratelimit-remaining") == "0" or bool(
                exc.response.headers.get("retry-after")
            )
            if exc.response.status_code not in (403, 404) or rate_limited:
                raise
            data["email"] = None
            data["email_verified"] = False

        # Normalize to internal structure
        class UserInfo:
            def __init__(self, data: dict[str, Any], user_id: str):
                self.provider_user_id = user_id
                self.email = data.get("email")
                self.email_verified = data.get("email_verified")
                self.name = data.get("name") or data.get("login")  # Use login if name is None
                self.picture = data.get("avatar_url")

        return UserInfo(data, provider_user_id)
