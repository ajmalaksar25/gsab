from __future__ import annotations

import socket
import webbrowser
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer
from threading import Event, Thread
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from google.oauth2.credentials import Credentials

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
            if open_browser:
                webbrowser.get().open(url, new=1)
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
        self.answer: str | None = None
        self._answered = Event()
        super().__init__(("127.0.0.1", 0), _Page)

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def is_answer(self, path: str) -> bool:
        fields = parse_qs(urlsplit(path).query)
        state = fields.get("state", [None])[0]
        if "error" in fields:
            return state in (self.state, None)
        return "code" in fields and state == self.state

    def take(self, path: str) -> None:
        if not self._answered.is_set():
            self.answer = path
            self._answered.set()

    def wait(self, seconds: float | None) -> str:
        end = None if seconds is None else monotonic() + seconds
        # Short waits, because Ctrl+C cannot interrupt a long one on Windows.
        while not self._answered.wait(0.2):
            if end is not None and monotonic() > end:
                raise TimeoutError("Google did not answer in time")
        return self.answer


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        answered = self.server.is_answer(self.path)
        text = (ANSWERED if answered else WAITING).encode()
        self.send_response(200 if answered else 404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text)
        if answered:
            self.server.take(self.path)

    def log_message(self, *args) -> None:
        """Print nothing: the address holds the sign-in code."""
