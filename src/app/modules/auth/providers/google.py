from typing import Any

from src.app.modules.auth.providers.base import BaseOAuthProvider


class GoogleProvider(BaseOAuthProvider):
    """Google OAuth2 Provider implementation."""

    @property
    def provider_name(self) -> str:
        return "google"

    @property
    def authorization_endpoint(self) -> str:
        return "https://accounts.google.com/o/oauth2/v2/auth"

    @property
    def token_endpoint(self) -> str:
        return "https://oauth2.googleapis.com/token"

    @property
    def userinfo_endpoint(self) -> str:
        return "https://www.googleapis.com/oauth2/v3/userinfo"

    def get_default_scopes(self) -> list[str]:
        return ["openid", "email", "profile"]

    @property
    def is_oidc_compliant(self) -> bool:
        return True

    def requires_verified_email(self) -> bool:
        return True

    async def exchange_code_for_token(self, code: str) -> dict[str, Any]:
        """Exchange authorization code for access token."""
        return await self._http_post(
            self.token_endpoint,
            data={
                "code": code,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "redirect_uri": self.redirect_uri,
                "grant_type": "authorization_code",
            },
            headers={"Accept": "application/json"},
        )

    async def get_user_info(self, access_token: str, id_token: str | None = None) -> Any:
        """Get user info from Google.

        ``id_token`` accepted for base-class signature parity; not used by this provider.
        """
        data = await self._http_get(
            self.userinfo_endpoint,
            headers={"Authorization": f"Bearer {access_token}"},
        )

        # P1-A (25.3) / P1-13: Require a non-empty OIDC subject claim ('sub') and
        # classify malformed provider payloads as upstream 502 faults.
        from src.app.modules.auth.providers.base import SSOProviderResponseError

        raw_sub = data.get("sub")
        if raw_sub is None or not str(raw_sub).strip():
            raise SSOProviderResponseError("Google userinfo response missing required 'sub' field")
        provider_user_id = str(raw_sub).strip()

        # Normalize to internal structure (using a simple object for now as per test expectation)
        class UserInfo:
            def __init__(self, data: dict[str, Any], user_id: str):
                self.provider_user_id = user_id
                self.email = data.get("email")
                self.email_verified = data.get("email_verified")
                self.name = data.get("name")
                self.picture = data.get("picture")

        return UserInfo(data, provider_user_id)
