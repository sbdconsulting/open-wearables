"""Starting a provider sign-in needs a credential, and may only return to known addresses."""

from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy.orm import Session

from app.config import settings
from app.services.sdk_token_service import create_sdk_user_token
from tests.factories import ApiKeyFactory, UserFactory
from tests.utils import api_key_headers

APP_CALLBACK = "openwearables://oauth/callback"


def authorize(
    client: TestClient, redirect_uri: str | None, headers: dict | None = None, user_id: str | None = None
) -> Response:
    params = {"user_id": user_id or str(uuid4())}
    if redirect_uri is not None:
        params["redirect_uri"] = redirect_uri
    headers = headers if headers is not None else api_key_headers(ApiKeyFactory().plain_key)
    return client.get("/api/v1/oauth/garmin/authorize", params=params, headers=headers)


class TestRedirectAllowlist:
    def test_app_callback_is_allowed(self, client: TestClient, db: Session) -> None:
        assert authorize(client, APP_CALLBACK).status_code == 200

    def test_frontend_origin_is_allowed_on_any_path(self, client: TestClient, db: Session) -> None:
        assert authorize(client, f"{settings.frontend_url}/settings?tab=integrations").status_code == 200

    def test_other_sites_are_refused(self, client: TestClient, db: Session) -> None:
        response = authorize(client, "https://evil.example.com/collect")

        assert response.status_code == 400
        assert "OAUTH_REDIRECT_ALLOWLIST" in response.json()["detail"]

    def test_other_app_links_are_refused(self, client: TestClient, db: Session) -> None:
        assert authorize(client, "openwearables://oauth/other").status_code == 400
        assert authorize(client, "javascript:alert(1)").status_code == 400

    def test_malformed_uri_is_refused(self, client: TestClient, db: Session) -> None:
        assert authorize(client, "http://[::1").status_code == 400

    def test_allowlist_is_configurable(self, client: TestClient, db: Session) -> None:
        with patch.object(settings, "oauth_redirect_allowlist", "acme://cb,https://partner.example.com"):
            assert authorize(client, "acme://cb?x=1").status_code == 200
            assert authorize(client, "https://partner.example.com/done").status_code == 200
            assert authorize(client, APP_CALLBACK).status_code == 400

    def test_no_redirect_uri_still_works(self, client: TestClient, db: Session) -> None:
        assert authorize(client, None).status_code == 200


class TestAuthorizeAuth:
    def test_no_credential_is_refused(self, client: TestClient, db: Session) -> None:
        assert authorize(client, None, headers={}).status_code == 401

    def test_wrong_api_key_is_refused(self, client: TestClient, db: Session) -> None:
        assert authorize(client, None, api_key_headers("sk-not-a-key")).status_code == 401

    def test_sdk_token_connects_its_own_user(self, client: TestClient, db: Session) -> None:
        user = UserFactory()
        headers = {"Authorization": f"Bearer {create_sdk_user_token('app', str(user.id))}"}

        assert authorize(client, APP_CALLBACK, headers, str(user.id)).status_code == 200

    def test_sdk_token_cannot_connect_another_user(self, client: TestClient, db: Session) -> None:
        headers = {"Authorization": f"Bearer {create_sdk_user_token('app', str(uuid4()))}"}

        assert authorize(client, APP_CALLBACK, headers).status_code == 403
