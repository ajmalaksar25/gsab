import pytest

import gsab.core.connection as connection_module
from gsab.core.connection import SheetConnection
from gsab.exceptions import AuthError


async def test_connection_resolves_credentials_and_builds_service_off_loop(monkeypatch):
    calls = []
    real_to_thread = connection_module.asyncio.to_thread

    async def spy_to_thread(fn, *args, **kwargs):
        calls.append(fn)
        return await real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(connection_module.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(connection_module, "resolve_credentials", lambda *a, **k: object())
    monkeypatch.setattr(connection_module, "build", lambda *a, **k: object())
    conn = SheetConnection()
    await conn.connect()
    assert calls == [connection_module.resolve_credentials, connection_module.build]
    assert conn.is_connected()


async def test_connection_preserves_auth_error_from_missing_service_account(monkeypatch):
    auth_error = AuthError("Service-account file not found")

    def fail(*args, **kwargs):
        raise auth_error

    monkeypatch.setattr(connection_module, "resolve_credentials", fail)
    with pytest.raises(AuthError) as exc:
        await SheetConnection().connect()
    assert exc.value is auth_error


def test_connection_authorized_session_is_persistent(monkeypatch):
    import google.auth.transport.requests as requests_transport

    created = []

    class FakeAuthorizedSession:
        def __init__(self, credentials):
            self.credentials = credentials
            created.append(self)

    monkeypatch.setattr(requests_transport, "AuthorizedSession", FakeAuthorizedSession)
    conn = SheetConnection(credentials=object())
    assert conn.authorized_session() is conn.authorized_session()
    assert len(created) == 1
