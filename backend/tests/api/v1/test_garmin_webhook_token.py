"""Garmin webhooks are authenticated by a secret token in the callback path."""

from collections.abc import Generator
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.utils.webhook_callback import callback_token, callback_url, redact_callback_url

ENDPOINT = "/api/v1/providers/garmin/webhooks"
LEGACY_ENDPOINT = "/api/v1/garmin/webhooks/push"
CLIENT_ID = "test-client-id"
HEADERS = {"garmin-client-id": CLIENT_ID}


@pytest.fixture(autouse=True)
def _configure_garmin_client_id() -> Generator[None, None, None]:
    with patch.object(settings, "garmin_client_id", CLIENT_ID):
        yield


@pytest.fixture(autouse=True)
def celery() -> Generator[MagicMock, None, None]:
    with patch("app.services.providers.garmin.webhook_handler.celery_app") as mock:
        mock.send_task.return_value = MagicMock(id="task-id")
        yield mock


def token_endpoint() -> str:
    return f"{ENDPOINT}/{callback_token('garmin').get_secret_value()}"


@pytest.mark.parametrize("accept_without_token", [True, False])
def test_token_url_is_accepted(client: TestClient, db: Session, accept_without_token: bool) -> None:
    with patch.object(settings, "garmin_accept_webhooks_without_token", accept_without_token):
        response = client.post(token_endpoint(), headers=HEADERS, json={"activities": []})

    assert response.status_code == 200


@pytest.mark.parametrize("accept_without_token", [True, False])
def test_wrong_token_is_refused(client: TestClient, db: Session, celery: MagicMock, accept_without_token: bool) -> None:
    with patch.object(settings, "garmin_accept_webhooks_without_token", accept_without_token):
        response = client.post(f"{ENDPOINT}/not-the-token", headers=HEADERS, json={"activities": []})

    assert response.status_code == 401
    celery.send_task.assert_not_called()


@pytest.mark.parametrize("endpoint", [ENDPOINT, LEGACY_ENDPOINT])
def test_urls_without_token_work_until_switched_off(client: TestClient, db: Session, endpoint: str) -> None:
    with patch.object(settings, "garmin_accept_webhooks_without_token", True):
        assert client.post(endpoint, headers=HEADERS, json={"activities": []}).status_code == 200
    with patch.object(settings, "garmin_accept_webhooks_without_token", False):
        assert client.post(endpoint, headers=HEADERS, json={"activities": []}).status_code == 401


def test_token_alone_is_not_enough_without_the_client_id(client: TestClient, db: Session) -> None:
    assert client.post(token_endpoint(), json={"activities": []}).status_code == 401


def test_providers_without_a_token_have_no_token_url(client: TestClient, db: Session) -> None:
    response = client.post("/api/v1/providers/strava/webhooks/anything", json={})

    assert response.status_code == 404


def test_printed_url_ends_in_the_token() -> None:
    token = callback_token("garmin").get_secret_value()

    assert callback_url("garmin") == f"{settings.api_base_url}{ENDPOINT}/{token}"
    assert settings.secret_key not in callback_url("garmin")


def test_token_is_redacted_but_the_management_routes_are_not() -> None:
    assert redact_callback_url(token_endpoint()) == f"{ENDPOINT}/redacted"
    assert redact_callback_url(f"{ENDPOINT}/subscriptions") == f"{ENDPOINT}/subscriptions"


def test_rejected_request_does_not_log_the_token(client: TestClient, db: Session) -> None:
    with patch("app.services.providers.templates.base_webhook_handler.log_structured") as log:
        assert client.post(token_endpoint(), json={"activities": []}).status_code == 401

    assert log.call_args.kwargs["path"] == f"{ENDPOINT}/redacted"
