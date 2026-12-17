import asyncio
import threading
from typing import Optional, Sequence

from googleapiclient.discovery import build

from ..auth.resolver import DEFAULT_SCOPES, resolve_credentials
from ..exceptions.custom_exceptions import ConnectionError, GSABError


class SheetConnection:
    """Manages the connection to the Google Sheets API.

    Credentials are auto-resolved (cached `gsab auth login` token -> gcloud ADC
    -> service account). Inject your own with `credentials`, or point at a
    service-account file with `service_account_file` for servers/CI.
    """

    def __init__(
        self,
        credentials_path: Optional[str] = None,
        *,
        credentials=None,
        service_account_file: Optional[str] = None,
        scopes: Optional[Sequence[str]] = None,
        interactive: bool = False,
    ):
        self.credentials = credentials
        # `credentials_path` kept as a positional alias for service_account_file.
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
        """Return a persistent AuthorizedSession for gviz queries.

        ``AuthorizedSession`` creation is cheap but not free; keeping one per connection
        preserves Google-auth's connection pooling instead of opening a fresh session for
        every server-side query.
        """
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
