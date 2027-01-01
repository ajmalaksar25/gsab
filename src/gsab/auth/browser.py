from __future__ import annotations

import contextlib
import socket
import webbrowser
from http.server import BaseHTTPRequestHandler
from queue import Empty, SimpleQueue
from socketserver import ThreadingTCPServer
from threading import Thread
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from google.oauth2.credentials import Credentials

from ..exceptions.custom_exceptions import AuthError

if TYPE_CHECKING:
    from google_auth_oauthlib.flow import InstalledAppFlow

ANSWERED = "You can close this tab. The result is where you started GSAB."
WAITING = "GSAB is still waiting for Google. Finish in the tab where you sign in."


def authorize(
    flow: InstalledAppFlow,
    *,
    open_browser: bool = True,
    quiet: bool = False,
    timeout_seconds: float | None = None,
    **parameters: str,
) -> Credentials:
    with _LocalAddress() as address:
        flow.redirect_uri = f"http://127.0.0.1:{address.server_address[1]}/"
        url, address.state = flow.authorization_url(**parameters)
        Thread(target=address.serve_forever, args=(0.1,), daemon=True).start()
        try:
            opened = open_browser and webbrowser.get().open(url, new=1)
            if quiet and not opened:
                raise webbrowser.Error("the browser did not start")
            if not quiet:
                print(f"Please visit this URL to authorize this application: {url}", flush=True)
            answer = address.wait(timeout_seconds)
        finally:
            address.shutdown()
    flow.fetch_token(authorization_response=f"https://127.0.0.1{answer}")
    return flow.credentials


class _LocalAddress(ThreadingTCPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self):
        self.state: str | None = None
        self.answers: SimpleQueue[str] = SimpleQueue()
        super().__init__(("127.0.0.1", 0), _Page)

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def is_answer(self, path: str) -> bool:
        fields = parse_qs(urlsplit(path).query)
        return fields.get("state") == [self.state] and ("code" in fields or "error" in fields)

    def wait(self, seconds: float | None) -> str:
        end = None if seconds is None else monotonic() + seconds
        while end is None or monotonic() < end:
            # Short waits, because Ctrl+C cannot interrupt a long one on Windows.
            with contextlib.suppress(Empty):
                return self.answers.get(timeout=0.2)
        raise AuthError(
            "Nobody answered in the browser in time. Nothing was saved. If no window opened, "
            "run it in a terminal with --no-browser."
        )


class _Page(BaseHTTPRequestHandler):
    timeout = 5

    def do_GET(self) -> None:
        answered = self.server.is_answer(self.path)
        try:
            self._show(200 if answered else 404, ANSWERED if answered else WAITING)
        except OSError:
            self.close_connection = True
        finally:
            if answered:
                self.server.answers.put(self.path)

    def _show(self, status: int, text: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, *args) -> None:
        """Print nothing: the address holds the sign-in code."""
