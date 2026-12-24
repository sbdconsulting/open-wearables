from datetime import datetime, timedelta, timezone
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import RedirectResponse

from app.config import settings
from app.constants.provider_urls import from_url_slug
from app.database import DbSession
from app.schemas.enums import ProviderName
from app.schemas.model_crud.credentials import AuthorizationURLResponse
from app.schemas.model_crud.data_priority import (
    BulkProviderSettingsUpdate,
    ProviderSettingRead,
    ProviderSettingUpdate,
)
from app.services import DeveloperDep, user_connection_service
from app.services.provider_settings_service import ProviderSettingsService
from app.services.providers.base_strategy import BaseProviderStrategy
from app.services.providers.factory import ProviderFactory
from app.services.providers.templates.base_oauth import (
    ProviderAccountNotLinkedError,
    ProviderConnectionRefusedError,
)
from app.utils.auth import CombinedAuthDep
from app.utils.redirect_allowlist import is_allowed_redirect

router = APIRouter()
factory = ProviderFactory()
settings_service = ProviderSettingsService()


def resolve_provider(slug: str) -> ProviderName:
    # 400 rather than 404 keeps the response the enum-typed parameter used to give.
    try:
        return ProviderName(from_url_slug(slug))
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Unknown provider: '{slug}'")


def get_oauth_strategy(provider: ProviderName) -> BaseProviderStrategy:
    """Helper to get provider strategy and ensure it supports OAuth."""
    strategy = factory.get_provider(provider.value)

    if not strategy.oauth:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Provider '{provider.value}' does not support OAuth",
        )
    return strategy


@router.get(
    "/{provider}/authorize",
    summary="Get Provider Authorization URL",
    response_model=AuthorizationURLResponse,
    tags=["External: Providers"],
)
def authorize_provider(
    provider: str,
    auth: CombinedAuthDep,
    user_id: Annotated[UUID, Query(description="User ID to connect")],
    redirect_uri: Annotated[str | None, Query(description="Optional redirect URI after authorization")] = None,
):
    """
    Initiate OAuth flow for a provider.

    Returns authorization URL where user should be redirected to log in.

    Requires an API key, a developer token, or an SDK user token scoped to `user_id`.
    """
    if auth.auth_type == "sdk_token" and auth.user_id != user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Token does not match user_id")

    if redirect_uri is not None and not is_allowed_redirect(redirect_uri):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "redirect_uri is not allowed; add it to OAUTH_REDIRECT_ALLOWLIST"
        )

    strategy = get_oauth_strategy(resolve_provider(provider))

    assert strategy.oauth
    auth_url, state = strategy.oauth.get_authorization_url(user_id, redirect_uri)
    return AuthorizationURLResponse(authorization_url=auth_url, state=state)


@router.get("/{provider}/callback", tags=["System: OAuth"])
def oauth_callback(
    provider: str,
    db: DbSession,
    code: Annotated[str | None, Query(description="Authorization code from provider")] = None,
    state: Annotated[str | None, Query(description="State parameter for CSRF protection")] = None,
    error: Annotated[str | None, Query()] = None,
    error_description: Annotated[str | None, Query()] = None,
):
    """
    OAuth callback endpoint.

    Provider redirects here after user authorizes. Exchanges code for tokens.
    """
    if error:
        return RedirectResponse(
            url=f"/api/v1/oauth/error?message={error}:+{error_description or 'Unknown+error'}",
            status_code=303,
        )

    if not code or not state:
        return RedirectResponse(
            url="/api/v1/oauth/error?message=Missing+OAuth+parameters",
            status_code=303,
        )

    provider_name = resolve_provider(provider)
    strategy = get_oauth_strategy(provider_name)

    assert strategy.oauth
    try:
        oauth_state = strategy.oauth.handle_callback(db, code, state)
    except ProviderConnectionRefusedError as e:
        return _connection_refused_redirect(provider_name, e)

    # Stamp last_synced_at=now so the first periodic sync uses the connection
    # timestamp as its live-sync cursor and won't attempt to pull all history.
    user_connection_service.stamp_last_synced_at(db, oauth_state.user_id, provider_name.value)

    # Grace-period flag: automatically kick off a historical sync so integrators
    # who haven't yet adopted the explicit /sync/historical call still get backfill.
    # Controlled by HISTORICAL_SYNC_ON_CONNECT (default: true).
    if settings.historical_sync_on_connect:
        caps = strategy.capabilities
        if caps.webhook_callback:
            # this code is going to be removed later, so leave inner imports heres
            from app.integrations.celery.tasks import start_garmin_full_backfill

            start_garmin_full_backfill.delay(str(oauth_state.user_id))
        elif caps.rest_pull:
            from app.integrations.celery.tasks import sync_vendor_data

            now = datetime.now(timezone.utc)
            start_date = (now - timedelta(days=90)).isoformat()
            sync_vendor_data.delay(
                user_id=str(oauth_state.user_id),
                start_date=start_date,
                end_date=now.isoformat(),
                providers=[provider_name.value],
                is_historical=True,
            )

    # If a specific redirect_uri was requested (e.g. by frontend), redirect there
    if oauth_state.redirect_uri:
        return RedirectResponse(url=oauth_state.redirect_uri, status_code=303)

    # Otherwise, redirect to internal success page
    return RedirectResponse(
        url=f"/api/v1/oauth/success?provider={provider_name.value}&user_id={oauth_state.user_id}",
        status_code=303,
    )


def _with_query(url: str, extra: dict[str, str]) -> str:
    """Append ``extra`` to ``url``'s query string, keeping what is already there."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in extra]
    query.extend(extra.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


def _connection_refused_redirect(
    provider_name: ProviderName, error: ProviderConnectionRefusedError
) -> RedirectResponse:
    """MyBya: send the athlete back to the app with a reason it can explain.

    ``ow_error`` (the error's ``reason``) / ``ow_provider`` are read by MyBya's
    Integrations page. Without a redirect_uri there is no app to return to, so
    fall back to the error page.
    """
    redirect_uri = error.oauth_state.redirect_uri if error.oauth_state else None
    if redirect_uri:
        url = _with_query(redirect_uri, {"ow_error": error.reason, "ow_provider": provider_name.value})
        return RedirectResponse(url=url, status_code=303)
    if isinstance(error, ProviderAccountNotLinkedError):
        message = f"Your {provider_name.value} account has no linked data source yet."
        if error.signup_url:
            message += f" Finish setup at {error.signup_url}, then connect again."
    else:
        message = (
            f"{provider_name.value} was not connected because some data permissions were left unticked. "
            "Connect again and allow all of them."
        )
    return RedirectResponse(url=f"/api/v1/oauth/error?{urlencode({'message': message})}", status_code=303)


@router.get("/success", tags=["System: OAuth"])
def oauth_success(
    provider: Annotated[str, Query()],
    user_id: Annotated[str, Query()],
) -> dict:
    """Simple success page after OAuth completion."""
    return {
        "success": True,
        "message": f"Successfully connected to {provider}",
        "user_id": user_id,
        "provider": provider,
    }


@router.get("/error", tags=["System: OAuth"])
def oauth_error(
    message: Annotated[str, Query()] = "OAuth authentication failed",
) -> dict:
    """OAuth error page."""
    return {
        "success": False,
        "message": message,
    }


@router.get("/providers", response_model=list[ProviderSettingRead], tags=["External: Providers"])
def get_providers(
    db: DbSession,
    enabled_only: Annotated[bool, Query(description="Return only enabled providers")] = False,
    cloud_only: Annotated[bool, Query(description="Return only cloud (OAuth) providers")] = False,
):
    """
    Get providers with their configuration and metadata.

    Query params:
    - enabled_only: Filter to only enabled providers (default: False, returns all)
    - cloud_only: Filter to only providers with cloud OAuth API (default: False)

    Returns full provider details including name, icon_url, has_cloud_api, is_enabled.
    """
    all_providers = settings_service.get_all_providers(db)

    return [p for p in all_providers if (not enabled_only or p.is_enabled) and (not cloud_only or p.has_cloud_api)]


@router.put("/providers/{provider}", response_model=ProviderSettingRead, tags=["Internal: Providers"])
def update_provider_setting(
    provider: str,
    update: ProviderSettingUpdate,
    db: DbSession,
    _developer: DeveloperDep,
):
    """Update is_enabled and/or live_sync_mode for a single provider."""
    try:
        return settings_service.update_provider_setting(db, provider, update)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.put("/providers", response_model=list[ProviderSettingRead], tags=["Internal: Providers"])
def bulk_update_providers(
    updates: BulkProviderSettingsUpdate,
    db: DbSession,
    _developer: DeveloperDep,
):
    """
    Bulk update provider settings.

    Accepts a map of provider_id -> is_enabled and updates all providers at once.
    This is the primary endpoint for the admin UI to save checkbox states.
    """
    return settings_service.bulk_update_providers(db, updates.providers)
