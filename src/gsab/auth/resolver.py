"""Credential resolution for GSAB."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import webbrowser
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from platformdirs import user_config_dir
from requests.exceptions import RequestException

from ..exceptions.custom_exceptions import AuthError
from ..exceptions.custom_exceptions import ConnectionError as GSABConnectionError
from ..utils.links import parse_sheet_link

DEFAULT_SCOPES = ("https://www.googleapis.com/auth/drive.file",)

FULL_SCOPES = (
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
)

ENV_SERVICE_ACCOUNT = "GSAB_SERVICE_ACCOUNT"
ENV_CLIENT_SECRETS = "GSAB_CLIENT_SECRETS"

CONFIG_DIR = Path(user_config_dir("gsab"))
TOKEN_PATH = CONFIG_DIR / "token.json"
PICKER_SECONDS = 600
TOKEN_EXCHANGE_SECONDS = 60


def _scopes(scopes: Sequence[str] | None) -> list:
    return list(scopes) if scopes else list(DEFAULT_SCOPES)


def _service_account_file(explicit: str | None = None) -> str | None:
    if explicit:
        if not Path(explicit).exists():
            raise AuthError(
                f"Service-account file not found: {explicit}. Check the path, or omit it "
                "to use cached OAuth / gcloud ADC credentials instead."
            )
        return explicit
    path = os.getenv(ENV_SERVICE_ACCOUNT) or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    return path if path and Path(path).exists() else None


def _bundled_client_secret() -> str | None:
    """Path to the GSAB-shipped OAuth client, if this build includes one (easy mode)."""
    try:
        from importlib.resources import files

        p = files("gsab.auth").joinpath("client_secret.json")
        return str(p) if p.is_file() else None
    except Exception:
        return None


def _client_secrets(explicit: str | None = None) -> str | None:
    for cand in (explicit, os.getenv(ENV_CLIENT_SECRETS), str(CONFIG_DIR / "client_secret.json")):
        if cand and Path(cand).exists():
            return cand
    return _bundled_client_secret()


_KEYRING_SERVICE = "gsab"
_KEYRING_USER = "oauth-token"


def _keyring():
    """Return a usable keyring backend (OS keychain), or None to fall back to a file."""
    if os.getenv("GSAB_NO_KEYRING") not in (None, "", "0"):
        return None
    try:
        import keyring
        from keyring.backends.fail import Keyring as FailKeyring

        if isinstance(keyring.get_keyring(), FailKeyring):
            return None
        return keyring
    except Exception:
        return None


def _write_private(path: Path, text: str) -> None:
    """Write a file in CONFIG_DIR atomically, readable by this user only."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(CONFIG_DIR, 0o700)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.stem}.", dir=CONFIG_DIR)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as temp_file:
            temp_file.write(text)
        fd = -1
        os.replace(temp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


def _save(creds: Credentials) -> None:
    """Store the token in the OS keychain when available, else an atomic 0600 file."""
    data = creds.to_json()
    kr = _keyring()
    if kr:
        try:
            kr.set_password(_KEYRING_SERVICE, _KEYRING_USER, data)
            TOKEN_PATH.unlink(missing_ok=True)
            return
        except Exception:
            pass
    try:
        _write_private(TOKEN_PATH, data)
    except OSError as e:
        raise AuthError(f"Could not save your sign-in: {e}. Check that you can write there.") from e


def _read_token() -> str | None:
    """Return the stored token JSON (keychain first, then file), or None."""
    kr = _keyring()
    if kr:
        try:
            data = kr.get_password(_KEYRING_SERVICE, _KEYRING_USER)
            if data:
                return data
        except Exception:
            pass
    try:
        return TOKEN_PATH.read_text(encoding="utf-8") if TOKEN_PATH.exists() else None
    except OSError as e:
        raise AuthError(f"Could not read your saved sign-in: {e}. Check the file's access.") from e


def _scope_covers(granted: str, required: str) -> bool:
    """Whether one granted OAuth scope semantically covers a required scope."""
    if granted == required:
        return True
    return (
        required == "https://www.googleapis.com/auth/drive.file"
        and granted == "https://www.googleapis.com/auth/drive"
    )


def _scope_set(scopes: str | Sequence[str] | None) -> set[str]:
    return set(scopes.split() if isinstance(scopes, str) else scopes or [])


def _validate_cached_scopes(creds: Credentials, scopes: Sequence[str] | None) -> None:
    """Ensure a cached token really covers the scopes the caller is asking for."""
    granted = _scope_set(getattr(creds, "scopes", None))
    if not granted:
        return
    missing = [
        required
        for required in _scopes(scopes)
        if not any(_scope_covers(one, required) for one in granted)
    ]
    if missing:
        raise AuthError(
            "Your cached Google token does not cover the requested scope(s): "
            f"{', '.join(missing)}. Run `gsab auth login --full` to grant broader access."
        )


def _load_cached(scopes: Sequence[str] | None) -> Credentials | None:
    data = _read_token()
    if not data:
        return None
    try:
        token_info = json.loads(data)
    except json.JSONDecodeError as e:
        raise AuthError(
            f"Your cached Google token at {TOKEN_PATH} is not valid JSON. "
            "Run `gsab auth login` to sign in again."
        ) from e
    if not isinstance(token_info, dict):
        raise AuthError(
            f"Your cached Google token at {TOKEN_PATH} is malformed. "
            "Run `gsab auth login` to sign in again."
        )
    try:
        creds = Credentials.from_authorized_user_info(token_info)
    except (ValueError, TypeError, AttributeError) as e:
        raise AuthError(
            f"Your cached Google token at {TOKEN_PATH} is malformed. "
            "Run `gsab auth login` to sign in again."
        ) from e
    if creds:
        _validate_cached_scopes(creds, scopes)
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise AuthError(
                "Your saved Google session has expired or was revoked. "
                "Run `gsab auth login` to sign in again."
            ) from e
        except TransportError as e:
            raise GSABConnectionError(
                f"Could not reach Google to refresh your session ({e}). Check your connection."
            ) from e
        if _cached_token_info().get("refresh_token") == token_info["refresh_token"]:
            _save(creds)
    return creds if creds and creds.valid else None


def _try_adc(scopes: Sequence[str] | None) -> Credentials | None:
    try:
        import google.auth

        creds, _ = google.auth.default(scopes=_scopes(scopes))
        return creds
    except Exception:
        return None


def resolve_credentials(
    scopes: Sequence[str] | None = None,
    *,
    service_account_file: str | None = None,
    interactive: bool = False,
) -> Credentials:
    """Resolve Google credentials from the best available source."""
    sa = _service_account_file(service_account_file)
    if sa:
        return service_account.Credentials.from_service_account_file(sa, scopes=_scopes(scopes))

    cached = _load_cached(scopes)
    if cached:
        return cached

    adc = _try_adc(scopes)
    if adc:
        return adc

    if interactive:
        return login(scopes)

    raise AuthError(
        "No Google credentials found. Do one of:\n"
        "  • run `gsab auth login` (browser sign-in), or\n"
        "  • run `gcloud auth application-default login`, or\n"
        f"  • set {ENV_SERVICE_ACCOUNT} to a service-account JSON file."
    )


def _load_client_config(path: str) -> dict:
    """Read an OAuth client-secrets JSON file, tolerating a UTF-8 BOM."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            config = json.load(f)
        if not isinstance(config, dict):
            raise ValueError("it is not a JSON object")
        return config
    except (OSError, ValueError) as e:
        raise AuthError(
            f"Could not read OAuth client secrets at {path}: {e}. "
            "The file must be valid JSON for an installed/Desktop OAuth client."
        ) from e


def _share_client_with_gsab_js(config: dict) -> None:
    """Copy the bundled client to where gsab-js looks for it; a failure is not an error.

    The name is not client_secret.json: _client_secrets() prefers that file, so an old copy
    would outlive a rotated client.
    """
    with contextlib.suppress(OSError):
        _write_private(CONFIG_DIR / "bundled_client.json", json.dumps(config))


def login(
    scopes: Sequence[str] | None = None,
    *,
    client_secrets: str | None = None,
    no_browser: bool = False,
) -> Credentials:
    """Run the interactive browser sign-in and cache the token for reuse."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    config, bundled = _client_config(client_secrets)
    creds = _run_in_browser(
        _flow(InstalledAppFlow, config, _scopes(scopes)),
        open_browser=not no_browser,
        success_message="You can close this tab. Your terminal shows the result.",
    )
    _save(creds)
    if bundled:
        _share_client_with_gsab_js(config)
    return creds


def open_sheets(
    links: str | Sequence[str] | None = None, *, no_browser: bool = False, quiet: bool = False
) -> list[str]:
    """Let the user choose existing sheets in Google's file window; GSAB can then use them.

    Args:
        links: The sheets to offer, as one link or id or several. Without it, all of theirs.
        no_browser: Print the address instead of opening a browser.
        quiet: Print nothing, for callers that own stdout.

    Returns:
        The ids of the chosen sheets.

    Raises:
        AuthError: If nothing was chosen, or this sign-in does not choose sheets this way.
    """
    if isinstance(links, str):
        links = [links] if links.strip() else []
    offered = [parse_sheet_link(link)[0] for link in links or []]
    service_account_path = _service_account_file()
    if service_account_path:
        email = _load_client_config(service_account_path).get("client_email", "its email address")
        raise AuthError(
            f"GSAB is using a service account. Share the sheet with {email} in Google Sheets "
            "(the Share button), then use its link."
        )
    token = _cached_token_info()
    if _is_full(token):
        if offered:
            return offered
        raise AuthError(
            "Your sign-in already reaches every sheet you can open. Use the sheet's link."
        )
    if not token and _try_adc(None):
        raise AuthError(
            "GSAB is using your gcloud sign-in, and Google's window cannot add sheets to it. "
            "Run `gsab auth login` once, then open the sheet again. To stay with gcloud, "
            "share the sheet with that account instead."
        )
    if token.get("client_id") and token.get("client_secret"):
        config, bundled = _installed_client(token["client_id"], token["client_secret"]), False
    else:
        config, bundled = _client_config()
    flow = _flow(_picker_flow(offered), config, list(DEFAULT_SCOPES))
    options = {"authorization_prompt_message": None} if quiet else {}
    if offered:
        options["file_ids"] = ",".join(offered)
    if len(offered) != 1:
        options["allow_multiple"] = "true"
    creds = _run_in_browser(
        flow,
        open_browser=not no_browser,
        success_message="Done. You can close this tab.",
        timeout_seconds=PICKER_SECONDS,
        prompt="consent",
        trigger_onepick="true",
        mimetypes="application/vnd.google-apps.spreadsheet",
        **options,
    )
    _save_picked(creds)
    if bundled:
        _share_client_with_gsab_js(config)
    return flow.picked


def _picker_flow(offered: list[str]):
    from google_auth_oauthlib.flow import InstalledAppFlow

    class PickerFlow(InstalledAppFlow):
        def fetch_token(self, **kwargs):
            answer = parse_qs(urlsplit(kwargs["authorization_response"]).query)
            self.picked = [one for one in answer.get("picked_file_ids", [""])[0].split(",") if one]
            if "code" in answer and not self.picked:
                raise AuthError("No sheet was chosen, so nothing changed. Run it again to choose.")
            if offered and not set(self.picked) <= set(offered):
                raise AuthError("A different sheet was chosen. Nothing was saved. Run it again.")
            return super().fetch_token(**kwargs)

    return PickerFlow


def _save_picked(creds: Credentials) -> None:
    """Save the sign-in, unless a better or a different one was made while the window was open."""
    now = _cached_token_info()
    if _is_full(now):
        return
    if now.get("client_id", creds.client_id) != creds.client_id:
        raise AuthError(
            "You signed in with another Google client while the window was open. "
            "Run it again to choose the sheet with that one."
        )
    _save(creds)


def _is_full(token: dict) -> bool:
    return not _scope_set(FULL_SCOPES).isdisjoint(_scope_set(token.get("scopes")))


def _cached_token_info() -> dict:
    try:
        info = json.loads(_read_token() or "{}")
    except json.JSONDecodeError:
        return {}
    return info if isinstance(info, dict) else {}


def _installed_client(client_id: str, client_secret: str) -> dict:
    return {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    }


def _client_config(explicit: str | None = None) -> tuple[dict, bool]:
    secrets = _client_secrets(explicit)
    if not secrets:
        raise AuthError(
            "OAuth client secrets not found. Create a Desktop OAuth client in the "
            "Google Cloud Console, download the JSON, then either:\n"
            "  • pass --client-secrets PATH, or\n"
            f"  • set {ENV_CLIENT_SECRETS}, or\n"
            f"  • place it at {CONFIG_DIR / 'client_secret.json'}.\n"
            "Alternatively, skip this and use `gcloud auth application-default login`."
        )
    return _load_client_config(secrets), secrets == _bundled_client_secret()


def _flow(kind, config: dict, scopes: list[str]):
    try:
        return kind.from_client_config(config, scopes)
    except ValueError as e:
        raise AuthError(
            f"The OAuth client secrets are not usable: {e} "
            "Download the JSON of a Desktop OAuth client again."
        ) from e


def _run_in_browser(flow, **options) -> Credentials:
    from google_auth_oauthlib.flow import WSGITimeoutError
    from oauthlib.oauth2.rfc6749.errors import AccessDeniedError, OAuth2Error

    # Its INFO log holds the address Google returns to, with the sign-in code in it.
    logging.getLogger("google_auth_oauthlib.flow").setLevel(logging.WARNING)
    flow.fetch_token = partial(flow.fetch_token, timeout=TOKEN_EXCHANGE_SECONDS)
    try:
        return flow.run_local_server(port=0, **options)
    except webbrowser.Error as e:
        raise AuthError(
            "No browser could be opened here. Run it again in a terminal with --no-browser "
            "and open the printed address on this computer."
        ) from e
    except WSGITimeoutError as e:
        raise AuthError(
            "Nobody answered in the browser in time. Nothing was saved. If no window opened, "
            "run it in a terminal with --no-browser."
        ) from e
    except AccessDeniedError as e:
        raise AuthError("Sign-in was cancelled in the browser. Nothing was saved.") from e
    except OAuth2Error as e:
        raise AuthError(f"Google refused the sign-in: {e}. Run it again.") from e
    except RequestException as e:
        raise GSABConnectionError(
            f"Could not reach Google to finish signing in ({e}). "
            "Check your connection and try again."
        ) from e


def status(scopes: Sequence[str] | None = None) -> dict:
    """Report available credential sources (no network calls beyond ADC lookup)."""
    token = _read_token()
    info = {
        "storage": "keyring" if _keyring() else "file",
        "token_cache": str(TOKEN_PATH),
        "logged_in": token is not None,
        "service_account": _service_account_file(),
        "client_secrets": _client_secrets(),
        "adc_available": _try_adc(scopes) is not None,
        "valid": False,
    }
    if token:
        try:
            creds = Credentials.from_authorized_user_info(json.loads(token), _scopes(scopes))
            info["valid"] = bool(creds and (creds.valid or creds.refresh_token))
        except Exception:
            info["valid"] = False
    return info


def logout() -> bool:
    """Delete the cached token from the keychain and/or file. True if anything was removed."""
    removed = False
    kr = _keyring()
    if kr:
        try:
            if kr.get_password(_KEYRING_SERVICE, _KEYRING_USER):
                kr.delete_password(_KEYRING_SERVICE, _KEYRING_USER)
                removed = True
        except Exception:
            pass
    if TOKEN_PATH.exists():
        TOKEN_PATH.unlink()
        removed = True
    return removed
