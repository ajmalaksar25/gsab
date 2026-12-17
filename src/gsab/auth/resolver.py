"""Credential resolution for GSAB.

Auto-detect order (first match wins):
  1. Explicit service account  (arg / GSAB_SERVICE_ACCOUNT / GOOGLE_APPLICATION_CREDENTIALS)
  2. Cached user token         (saved by ``gsab auth login``)
  3. gcloud ADC                (``gcloud auth application-default login``)
  4. Interactive browser OAuth (login only)

Service accounts suit servers/CI; the cached-token + gcloud + browser tiers
cover a person signing in on their own machine.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Optional, Sequence

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from platformdirs import user_config_dir

from ..exceptions.custom_exceptions import AuthError
from ..exceptions.custom_exceptions import ConnectionError as GSABConnectionError

# Easy mode (default): non-sensitive. GSAB only touches the sheets it creates or
# the user explicitly opens — no app-verification wall, no scary consent screen.
DEFAULT_SCOPES = ("https://www.googleapis.com/auth/drive.file",)

# DIY / "connect my existing sheets": broader, sensitive+restricted scopes. Opt-in.
FULL_SCOPES = (
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
)

ENV_SERVICE_ACCOUNT = "GSAB_SERVICE_ACCOUNT"
ENV_CLIENT_SECRETS = "GSAB_CLIENT_SECRETS"

CONFIG_DIR = Path(user_config_dir("gsab"))
TOKEN_PATH = CONFIG_DIR / "token.json"


def _scopes(scopes: Optional[Sequence[str]]) -> list:
    return list(scopes) if scopes else list(DEFAULT_SCOPES)


def _service_account_file(explicit: Optional[str] = None) -> Optional[str]:
    if explicit:
        if not Path(explicit).exists():
            raise AuthError(
                f"Service-account file not found: {explicit}. Check the path, or omit it "
                "to use cached OAuth / gcloud ADC credentials instead."
            )
        return explicit
    path = os.getenv(ENV_SERVICE_ACCOUNT) or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    return path if path and Path(path).exists() else None


def _bundled_client_secret() -> Optional[str]:
    """Path to the GSAB-shipped OAuth client, if this build includes one (easy mode)."""
    try:
        from importlib.resources import files

        p = files("gsab.auth").joinpath("client_secret.json")
        return str(p) if p.is_file() else None
    except Exception:
        return None


def _client_secrets(explicit: Optional[str] = None) -> Optional[str]:
    for cand in (explicit, os.getenv(ENV_CLIENT_SECRETS), str(CONFIG_DIR / "client_secret.json")):
        if cand and Path(cand).exists():
            return cand
    return _bundled_client_secret()


_KEYRING_SERVICE = "gsab"
_KEYRING_USER = "oauth-token"


def _keyring():
    """Return a usable keyring backend (OS keychain), or None to fall back to a file.

    Set ``GSAB_NO_KEYRING=1`` to skip the OS keychain entirely and use the 0600 token
    file. This avoids macOS Keychain re-prompting for the password on every command
    (the prompt fires when the invoking binary isn't in the keychain item's ACL).
    """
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
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError:
        pass
    fd, temp_name = tempfile.mkstemp(prefix=".token.", dir=CONFIG_DIR)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as temp_file:
            temp_file.write(data)
        fd = -1  # os.fdopen's context manager owns and closes the descriptor now.
        os.replace(temp_name, TOKEN_PATH)
        os.chmod(TOKEN_PATH, 0o600)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _read_token() -> Optional[str]:
    """Return the stored token JSON (keychain first, then file), or None."""
    kr = _keyring()
    if kr:
        try:
            data = kr.get_password(_KEYRING_SERVICE, _KEYRING_USER)
            if data:
                return data
        except Exception:
            pass
    if TOKEN_PATH.exists():
        return TOKEN_PATH.read_text()
    return None


def _scope_covers(granted: str, required: str) -> bool:
    """Whether one granted OAuth scope semantically covers a required scope."""
    if granted == required:
        return True
    # The broad Drive scope includes access to files created/opened by the app; treat it
    # as covering the narrower drive.file scope rather than forcing a redundant login.
    return (
        required == "https://www.googleapis.com/auth/drive.file"
        and granted == "https://www.googleapis.com/auth/drive"
    )


def _validate_cached_scopes(creds: Credentials, scopes: Optional[Sequence[str]]) -> None:
    """Ensure a cached token really covers the scopes the caller is asking for."""
    granted_value = getattr(creds, "scopes", None) or []
    granted = set(granted_value.split()) if isinstance(granted_value, str) else set(granted_value)
    if not granted:
        return  # Very old token files may not record scopes; refreshing remains the check.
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


def _load_cached(scopes: Optional[Sequence[str]]) -> Optional[Credentials]:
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
        _save(creds)
    return creds if creds and creds.valid else None


def _try_adc(scopes: Optional[Sequence[str]]) -> Optional[Credentials]:
    try:
        import google.auth

        creds, _ = google.auth.default(scopes=_scopes(scopes))
        return creds
    except Exception:
        return None


def resolve_credentials(
    scopes: Optional[Sequence[str]] = None,
    *,
    service_account_file: Optional[str] = None,
    interactive: bool = False,
) -> Credentials:
    """Resolve Google credentials from the best available source.

    Raises :class:`AuthError` with actionable guidance when nothing is found
    and ``interactive`` is False.
    """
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
    """Read an OAuth client-secrets JSON file, tolerating a UTF-8 BOM.

    google-auth-oauthlib's own loader uses plain ``json.load``, which rejects a
    leading BOM (some editors/tools add one). Reading as ``utf-8-sig`` strips it.
    """
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise AuthError(
            f"Could not read OAuth client secrets at {path}: {e}. "
            "The file must be valid JSON for an installed/Desktop OAuth client."
        ) from e


def login(
    scopes: Optional[Sequence[str]] = None,
    *,
    client_secrets: Optional[str] = None,
    no_browser: bool = False,
) -> Credentials:
    """Run the interactive browser sign-in and cache the token for reuse."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    secrets = _client_secrets(client_secrets)
    if not secrets:
        raise AuthError(
            "OAuth client secrets not found. Create a Desktop OAuth client in the "
            "Google Cloud Console, download the JSON, then either:\n"
            "  • pass --client-secrets PATH, or\n"
            f"  • set {ENV_CLIENT_SECRETS}, or\n"
            f"  • place it at {CONFIG_DIR / 'client_secret.json'}.\n"
            "Alternatively, skip this and use `gcloud auth application-default login`."
        )

    flow = InstalledAppFlow.from_client_config(_load_client_config(secrets), _scopes(scopes))
    creds = flow.run_local_server(port=0, open_browser=not no_browser)
    _save(creds)
    return creds


def status(scopes: Optional[Sequence[str]] = None) -> dict:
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
