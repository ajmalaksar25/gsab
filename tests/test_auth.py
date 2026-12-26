import json
import os
import stat

import pytest

from gsab.auth import resolver
from gsab.auth.authenticator import AuthenticationError, GoogleAuthenticator
from gsab.auth.resolver import DEFAULT_SCOPES, FULL_SCOPES, resolve_credentials, status
from gsab.exceptions import AuthError, GSABError


class TokenCreds:
    def __init__(self, scopes):
        self.scopes = list(scopes)
        self.valid = True
        self.expired = False
        self.refresh_token = "refresh"

    def to_json(self):
        return json.dumps({"token": "cached", "scopes": self.scopes})


def cache_token(monkeypatch, creds):
    monkeypatch.delenv(resolver.ENV_SERVICE_ACCOUNT, raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr(
        resolver,
        "_read_token",
        lambda: json.dumps({"token": "cached", "refresh_token": "refresh", "scopes": creds.scopes}),
    )
    monkeypatch.setattr(
        resolver.Credentials, "from_authorized_user_info", staticmethod(lambda info: creds)
    )


def test_default_scopes_are_minimal_drive_file():
    assert DEFAULT_SCOPES == ("https://www.googleapis.com/auth/drive.file",)
    assert "https://www.googleapis.com/auth/spreadsheets" in FULL_SCOPES
    assert "https://www.googleapis.com/auth/drive" in FULL_SCOPES


def test_resolve_credentials_raises_autherror_when_nothing_available(monkeypatch):
    monkeypatch.setattr(resolver, "_service_account_file", lambda explicit=None: None)
    monkeypatch.setattr(resolver, "_load_cached", lambda scopes: None)
    monkeypatch.setattr(resolver, "_try_adc", lambda scopes: None)
    with pytest.raises(AuthError, match="gsab auth login"):
        resolve_credentials()


def test_status_reports_logged_out_shape(monkeypatch):
    monkeypatch.setattr(resolver, "_read_token", lambda: None)
    monkeypatch.setattr(resolver, "_try_adc", lambda scopes: None)
    info = status()
    assert info["logged_in"] is False
    assert info["valid"] is False
    assert {"storage", "logged_in", "service_account", "client_secrets"} <= set(info)


def test_missing_explicit_service_account_file_raises_autherror(tmp_path):
    with pytest.raises(AuthError, match="Service-account file not found"):
        resolver.resolve_credentials(service_account_file=str(tmp_path / "missing.json"))


def test_cached_token_scope_mismatch_tells_user_to_relogin_full(monkeypatch):
    cache_token(monkeypatch, TokenCreds(resolver.DEFAULT_SCOPES))
    with pytest.raises(AuthError, match="gsab auth login --full"):
        resolver.resolve_credentials(resolver.FULL_SCOPES)


def test_broader_cached_drive_scope_covers_default_drive_file(monkeypatch):
    creds = TokenCreds(resolver.FULL_SCOPES)
    cache_token(monkeypatch, creds)
    assert resolver.resolve_credentials(resolver.DEFAULT_SCOPES) is creds


@pytest.mark.parametrize("raw,message", [("{not-json", "not valid JSON"), ("{}", "malformed")])
def test_invalid_cached_token_raises_actionable_autherror(monkeypatch, raw, message):
    monkeypatch.delenv(resolver.ENV_SERVICE_ACCOUNT, raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr(resolver, "_read_token", lambda: raw)
    with pytest.raises(AuthError, match=message):
        resolver.resolve_credentials()


def test_token_file_is_written_atomically_with_private_permissions(tmp_path, monkeypatch):
    config_dir = tmp_path / "gsab-config"
    token_path = config_dir / "token.json"
    monkeypatch.setattr(resolver, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(resolver, "TOKEN_PATH", token_path)
    monkeypatch.setattr(resolver, "_keyring", lambda: None)
    replacements = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replacements.append((src, dst))
        return real_replace(src, dst)

    monkeypatch.setattr(resolver.os, "replace", spy_replace)
    resolver._save(TokenCreds(resolver.DEFAULT_SCOPES))
    assert token_path.exists()
    if os.name != "nt":  # Windows has no owner-only mode bits
        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    assert replacements and replacements[0][1] == token_path
    assert not list(config_dir.glob(".token.*"))


def test_authentication_error_is_in_gsab_hierarchy():
    assert issubclass(AuthenticationError, AuthError)
    assert issubclass(AuthenticationError, GSABError)


def test_google_authenticator_bad_path_raises_authentication_error():
    with pytest.raises(AuthenticationError):
        GoogleAuthenticator("definitely-not-a-real-file.json").authenticate()
