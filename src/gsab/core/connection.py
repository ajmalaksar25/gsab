import asyncio
import threading
from collections import deque
from collections.abc import Sequence
from time import monotonic

from googleapiclient.discovery import build

from ..auth.resolver import DEFAULT_SCOPES, resolve_credentials
from ..exceptions.custom_exceptions import ConnectionError, GSABError, ValidationError


class _MinuteBudget:
    """Admit attempts in arrival order, keeping the last minute across event loops."""

    def __init__(self, limit: int, name: str):
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValidationError(f"{name} must be a positive integer.")
        self.limit = limit
        self._attempts: deque[float] = deque()
        self._loop = None

    async def acquire(self) -> None:
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            self._loop = loop
            self._lock = asyncio.Lock()

        # Only the first waiter sleeps. Cancellation passes the lock on without a charge.
        async with self._lock:
            while True:
                now = monotonic()
                while self._attempts and self._attempts[0] + 60 <= now:
                    self._attempts.popleft()
                if len(self._attempts) < self.limit:
                    self._attempts.append(now)
                    return
                await asyncio.sleep(self._attempts[0] + 60 - now)


class SheetConnection:
    """Manages the connection to the Google Sheets API.

    Args:
        reads_per_minute: Optional Sheets read budget shared by all managers.
        writes_per_minute: Separate optional write budget. Each retry counts.

    Raises:
        ValidationError: If a supplied budget is not a positive integer.
    """

    def __init__(
        self,
        credentials_path: str | None = None,
        *,
        credentials=None,
        service_account_file: str | None = None,
        scopes: Sequence[str] | None = None,
        interactive: bool = False,
        reads_per_minute: int | None = None,
        writes_per_minute: int | None = None,
    ):
        self._reads = (
            _MinuteBudget(reads_per_minute, "reads_per_minute")
            if reads_per_minute is not None
            else None
        )
        self._writes = (
            _MinuteBudget(writes_per_minute, "writes_per_minute")
            if writes_per_minute is not None
            else None
        )
        self.credentials = credentials
        self.service_account_file = service_account_file or credentials_path
        self.scopes = list(scopes) if scopes else list(DEFAULT_SCOPES)
        self.interactive = interactive
        self.service = None
        self._authorized_session = None
        self._authorized_session_lock = threading.Lock()

    async def connect(self) -> None:
        """Resolve credentials (if needed) and build the Sheets service off the event loop."""
        try:
            if self.credentials is None:
                self.credentials = await asyncio.to_thread(
                    resolve_credentials,
                    self.scopes,
                    service_account_file=self.service_account_file,
                    interactive=self.interactive,
                )
            self.service = await asyncio.to_thread(
                build, "sheets", "v4", credentials=self.credentials
            )
        except GSABError:
            raise
        except Exception as e:
            raise ConnectionError(f"Failed to connect to Google Sheets API: {e}") from e

    def authorized_session(self):
        """Return a persistent AuthorizedSession for gviz queries."""
        if self.credentials is None:
            raise ConnectionError("Not connected yet — call `await connection.connect()` first.")
        with self._authorized_session_lock:
            if self._authorized_session is None:
                from google.auth.transport.requests import AuthorizedSession

                self._authorized_session = AuthorizedSession(self.credentials)
            return self._authorized_session

    def is_connected(self) -> bool:
        """Return True once the service has been built."""
        return self.service is not None

    async def close(self) -> None:
        """Close cached transport resources without deleting or altering any sheet data."""
        session = self._authorized_session
        self._authorized_session = None
        if session is not None:
            close = getattr(session, "close", None)
            if callable(close):
                await asyncio.to_thread(close)
