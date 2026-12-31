import asyncio
import errno
import http.client
import json
import socket
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock

import pytest

import gsab.utils.errors as errors_module
from gsab.exceptions import ConnectionError as GSABConnectionError
from gsab.exceptions import NotFoundError, PermissionDeniedError, QuotaExceededError
from tests.conftest import FailingThenOK, http_error


async def test_execute_runs_blocking_request_off_loop_and_requests_can_run_concurrently():
    main_thread = threading.get_ident()
    seen_threads = []

    class Request:
        def execute(self):
            seen_threads.append(threading.get_ident())
            return {"ok": True}

    assert await errors_module.execute(Request()) == {"ok": True}
    assert seen_threads and seen_threads[0] != main_thread

    class SlowRequest:
        def execute(self):
            time.sleep(0.1)
            return {"ok": True}

    start = time.monotonic()
    await asyncio.gather(errors_module.execute(SlowRequest()), errors_module.execute(SlowRequest()))
    assert time.monotonic() - start < 0.18


async def test_execute_uses_per_call_authorized_http_only_for_real_google_requests(monkeypatch):
    from google.auth.credentials import Credentials as GoogleCredentials

    class Credentials(GoogleCredentials):
        def refresh(self, request):
            return None

    credentials = Credentials()
    replacement_http = object()
    seen = {}

    class OriginalHttp:
        def __init__(self):
            self.credentials = credentials

    class Request:
        http = OriginalHttp()

        def execute(self, http=None):
            seen["http"] = http
            return {"ok": True}

    monkeypatch.setattr(
        errors_module,
        "AuthorizedHttp",
        lambda creds, http=None: replacement_http if creds is credentials else None,
    )
    assert await errors_module.execute(Request()) == {"ok": True}
    assert seen["http"] is replacement_http

    plain = MagicMock()
    plain.execute.return_value = {"ok": True}
    assert await errors_module.execute(plain) == {"ok": True}
    plain.execute.assert_called_once_with()


async def test_execute_retries_rate_limit_403_and_final_failure_maps_to_quota(monkeypatch):
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(errors_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(errors_module.random, "uniform", lambda start, stop: 0.25)
    req = FailingThenOK(
        http_error(
            403,
            "User rate limit exceeded",
            reason="userRateLimitExceeded",
            retry_after=2,
        )
    )
    assert await errors_module.execute(req, retries=1, base_delay=0.5) == {"ok": True}
    assert (req.calls, sleeps) == (2, [2.25])

    failing = FailingThenOK(http_error(403, "Forbidden", reason="rateLimitExceeded"), fails=2)
    with pytest.raises(QuotaExceededError):
        await errors_module.execute(failing, retries=1, base_delay=0)
    assert failing.calls == 2


async def test_execute_does_not_retry_non_rate_limit_403():
    req = FailingThenOK(http_error(403, "The caller does not have permission"), fails=10)
    with pytest.raises(PermissionDeniedError, match="Access denied"):
        await errors_module.execute(req, retries=3)
    assert req.calls == 1


async def test_retryable_network_errors_are_retried_and_non_idempotent_writes_are_not():
    assert http.client.IncompleteRead in errors_module._RETRYABLE_NETWORK
    req = FailingThenOK(http.client.IncompleteRead(b"partial"))
    assert await errors_module.execute(req, retries=1, base_delay=0) == {"ok": True}
    assert req.calls == 2

    httplib2 = pytest.importorskip("httplib2")
    assert httplib2.ServerNotFoundError in errors_module._RETRYABLE_NETWORK
    dns = FailingThenOK(httplib2.ServerNotFoundError("dns unavailable"))
    assert await errors_module.execute(dns, retries=1, base_delay=0) == {"ok": True}

    offline = FailingThenOK(OSError(errno.ENETUNREACH, "Network is unreachable"))
    assert await errors_module.execute(offline, retries=1, base_delay=0) == {"ok": True}
    tls = FailingThenOK(ssl.SSLError("handshake failure"), fails=3)
    with pytest.raises(GSABConnectionError, match="Check your connection"):
        await errors_module.execute(tls, retries=1, base_delay=0)

    write = FailingThenOK(http.client.IncompleteRead(b"partial"), fails=3)
    with pytest.raises(GSABConnectionError):
        await errors_module.execute(write, retries=3, base_delay=0, idempotent=False)
    assert write.calls == 1


@pytest.mark.parametrize("idempotent", [True, False])
async def test_certificate_failure_is_not_retried_and_names_the_certificate(idempotent):
    cause = ssl.SSLCertVerificationError(1, "certificate verify failed: self-signed certificate")
    req = FailingThenOK(cause)
    with pytest.raises(GSABConnectionError, match="certificate.*self-signed") as caught:
        await errors_module.execute(req, retries=3, base_delay=0, idempotent=idempotent)
    assert req.calls == 1
    assert caught.value.__cause__ is cause
    assert "Check your connection" not in str(caught.value)
    assert "may have applied" not in str(caught.value)


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("ca-bundle.pem"),
        PermissionError("ca-bundle.pem"),
        IsADirectoryError("ca-bundle.pem"),
        NotADirectoryError("ca-bundle.pem"),
    ],
)
async def test_local_file_errors_pass_through_without_a_retry(error):
    req = FailingThenOK(error)
    with pytest.raises(type(error), match="ca-bundle.pem"):
        await errors_module.execute(req, retries=3, base_delay=0)
    assert req.calls == 1


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENETUNREACH, "Network is unreachable"),
        ConnectionResetError("reset by peer"),
        TimeoutError("timed out"),
        ssl.SSLEOFError("EOF occurred in violation of protocol"),
    ],
)
async def test_dropped_connections_are_retried_unless_the_write_could_repeat(error):
    read = FailingThenOK(error)
    assert await errors_module.execute(read, retries=1, base_delay=0) == {"ok": True}
    assert read.calls == 2

    write = FailingThenOK(error)
    with pytest.raises(GSABConnectionError, match="may have applied it already"):
        await errors_module.execute(write, retries=3, base_delay=0, idempotent=False)
    assert write.calls == 1


def test_retry_after_http_date_is_parsed():
    future = datetime.now(timezone.utc) + timedelta(seconds=30)
    value = errors_module.retry_after_seconds(format_datetime(future))
    assert 25 < value <= 30


@pytest.mark.parametrize(
    "status,error_type",
    [
        (401, "AuthError"),
        (404, "NotFoundError"),
        (429, "QuotaExceededError"),
        (400, "ValidationError"),
        (500, "APIError"),
        (418, "APIError"),
    ],
)
def test_status_mapping_includes_detail_and_hierarchy(status, error_type):
    from gsab import exceptions

    err = errors_module.error_for_status(status, "detail here")
    assert isinstance(err, getattr(exceptions, error_type))
    assert isinstance(err, exceptions.GSABError)
    assert "detail here" in str(err)


def test_error_mapping_reads_google_messages_and_splits_403_reasons():
    assert isinstance(
        errors_module.error_for_status(403, "User rate limit exceeded"), QuotaExceededError
    )
    assert isinstance(
        errors_module.error_for_status(403, "The caller does not have permission"),
        PermissionDeniedError,
    )
    err = errors_module.to_gsab_error(http_error(404, "Requested entity was not found."))
    assert type(err).__name__ == "NotFoundError"
    assert "Requested entity was not found." in str(err)


async def test_execute_retries_transient_status_network_and_maps_final_failures(monkeypatch):
    async def instant(delay):
        return None

    monkeypatch.setattr(errors_module.asyncio, "sleep", instant)
    transient = FailingThenOK(http_error(503, "transient"), fails=2)
    assert await errors_module.execute(transient, retries=3) == {"ok": True}
    assert transient.calls == 3

    quota = FailingThenOK(http_error(429, "transient"), fails=10)
    with pytest.raises(QuotaExceededError):
        await errors_module.execute(quota, retries=2)
    assert quota.calls == 3

    missing = FailingThenOK(http_error(404, "missing"), fails=10)
    with pytest.raises(NotFoundError, match="missing"):
        await errors_module.execute(missing, retries=5)
    assert missing.calls == 1

    network = FailingThenOK(ConnectionError("connection reset"), fails=2)
    assert await errors_module.execute(network, retries=3) == {"ok": True}
    timeout = FailingThenOK(TimeoutError("read timed out"), fails=10)
    with pytest.raises(GSABConnectionError):
        await errors_module.execute(timeout, retries=2)
    assert timeout.calls == 3


async def test_execute_maps_refresh_error_to_auth_without_retry():
    from google.auth.exceptions import RefreshError

    from gsab.exceptions import AuthError

    req = FailingThenOK(RefreshError("token revoked"))
    with pytest.raises(AuthError):
        await errors_module.execute(req, retries=3)
    assert req.calls == 1


async def test_write_is_sent_once_when_the_connection_closes_without_a_reply():
    from google.oauth2.credentials import Credentials
    from google_auth_httplib2 import AuthorizedHttp
    from googleapiclient.http import HttpRequest, build_http

    received = []
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def serve():
            while True:
                try:
                    client, _ = listener.accept()
                except OSError:
                    return
                with client:
                    received.append(client.recv(65536).split(b" ")[0])

        threading.Thread(target=serve, daemon=True).start()
        credentials = Credentials("token", expiry=datetime(2099, 1, 1))
        request = HttpRequest(
            AuthorizedHttp(credentials, http=build_http()),
            lambda response, content: json.loads(content),
            f"http://127.0.0.1:{listener.getsockname()[1]}/append",
            method="POST",
            body="{}",
        )
        with pytest.raises(GSABConnectionError, match="check the sheet before trying again"):
            await errors_module.execute(request, idempotent=False)
        assert received == [b"POST"]
        with pytest.raises(GSABConnectionError):
            await errors_module.execute(request, retries=1, base_delay=0)
        assert received == [b"POST"] * 3
