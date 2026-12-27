"""Google credentials for a local desktop installation."""
import json
import os
from functools import partial
from pathlib import Path

from .storage import ensure_private_directory, ensure_private_file

SCOPES = ["https://www.googleapis.com/auth/documents"]


class AuthorizationRequired(RuntimeError):
    """The OAuth profile needs consent from the local user."""


def _private_parent(path):
    ensure_private_directory(path.parent)


def _save_token(path, credentials):
    _private_parent(path)
    temporary = path.with_name(path.name + ".tmp")
    ensure_private_file(temporary)
    temporary.write_text(credentials.to_json(), encoding="utf-8")
    if os.name != "nt":
        os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    if os.name != "nt":
        os.chmod(path, 0o600)


def authorized_session(*, service_account=None, oauth_client=None,
                       token_file=None, scopes=None):
    """Return an authorized requests session for a Google transport."""
    try:
        from google.auth.transport.requests import AuthorizedSession
    except ImportError:
        raise RuntimeError(
            'install Google dependencies with: pip install "primus-gateway[docs]"'
        ) from None
    return AuthorizedSession(get_credentials(
        service_account=service_account, oauth_client=oauth_client,
        token_file=token_file, scopes=scopes,
    ))


def get_credentials(*, service_account=None, oauth_client=None, token_file=None, scopes=None,
                    interactive=True, reconnect=False):
    """Load a service account or perform/reuse installed-app OAuth consent."""
    scopes = list(SCOPES if scopes is None else scopes)
    if not scopes:
        raise ValueError("at least one scope required")
    if bool(service_account) == bool(oauth_client):
        raise ValueError("choose exactly one Google authentication method")
    if oauth_client and not token_file:
        raise ValueError("OAuth requires a token cache path")
    try:
        from google.oauth2.service_account import Credentials as ServiceCredentials
    except ImportError:
        raise RuntimeError('install Google dependencies with: pip install "primus-gateway[docs]"') from None

    if service_account:
        return ServiceCredentials.from_service_account_file(
            str(Path(service_account).expanduser().resolve(strict=True)),
            scopes=scopes,
        )

    try:
        from google.auth.transport.requests import Request
        from google.auth.exceptions import RefreshError
        from google.oauth2.credentials import Credentials as UserCredentials
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        raise RuntimeError('install OAuth dependencies with: pip install "primus-gateway[docs]"') from None

    client_path = Path(oauth_client).expanduser().resolve(strict=True)
    token_path = Path(token_file).expanduser().resolve()
    if not client_path.is_file():
        raise ValueError("OAuth desktop client file is not a regular file")
    _private_parent(token_path)
    if token_path.is_file():
        ensure_private_file(token_path)
    credentials = None
    if token_path.is_file() and not reconnect:
        saved = json.loads(token_path.read_text(encoding="utf-8"))
        if set(saved.get("scopes") or []) != set(scopes):
            raise ValueError("token scope mismatch; select a separate token cache")
        credentials = UserCredentials.from_authorized_user_file(str(token_path), scopes)

    if credentials and credentials.expired and credentials.refresh_token:
        try:
            credentials.refresh(partial(Request(), timeout=15))
        except RefreshError as exc:
            if "invalid_grant" not in str(exc).lower():
                raise
            credentials = None

    if not credentials or not credentials.valid:
        if not interactive:
            raise AuthorizationRequired("Connect this Google account in the desktop panel")
        flow = InstalledAppFlow.from_client_secrets_file(str(client_path), scopes)
        credentials = flow.run_local_server(
            host="localhost", port=0, open_browser=True,
            **({"timeout_seconds": 180} if reconnect else {}),
            authorization_prompt_message="Open this URL to authorize Primus Gateway: {url}",
            success_message="Primus Gateway is authorized. You can close this browser tab.",
        )

    _save_token(token_path, credentials)
    return credentials
