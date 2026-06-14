"""
Local HTTP server that captures the Kite OAuth callback automatically.

Flow:
  1. Kite app redirect URL is set to http://localhost:9000/callback
  2. Server starts in a background thread before user clicks the login link
  3. After Kite login, browser is redirected to http://localhost:9000/callback?request_token=XXX
  4. Server captures the token, shows a "you can close this tab" page
  5. Streamlit auth page reads the token and generates the access token

Thread-safe: all shared state is inside _State, accessed under a lock.
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

from src.core.logger import get_logger

logger = get_logger(__name__)

_CALLBACK_PATH = "/callback"
_PORT = 9000

_SUCCESS_HTML = b"""<!DOCTYPE html>
<html>
<head>
  <title>Kite Login Successful</title>
  <style>
    body { font-family: sans-serif; display: flex; justify-content: center;
           align-items: center; height: 100vh; margin: 0; background: #0e1117; color: #fff; }
    .card { text-align: center; padding: 40px; border-radius: 12px;
            background: #1e2130; box-shadow: 0 4px 24px #0004; }
    h1 { color: #26a69a; }
    p  { color: #aaa; margin-top: 8px; }
  </style>
</head>
<body>
  <div class="card">
    <h1>&#10003; Login Successful</h1>
    <p>You can close this tab and return to the Algo Trade app.</p>
    <script>setTimeout(() => window.close(), 2000);</script>
  </div>
</body>
</html>"""

_FAIL_HTML = b"""<!DOCTYPE html>
<html>
<head><title>Login Failed</title></head>
<body style="font-family:sans-serif;background:#0e1117;color:#ef5350;
             display:flex;justify-content:center;align-items:center;height:100vh;">
  <div style="text-align:center">
    <h1>&#10007; Login Failed</h1>
    <p style="color:#aaa">No request_token received. Please try again in the app.</p>
  </div>
</body>
</html>"""


class _State:
    """Module-level shared state protected by a lock."""
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.request_token: Optional[str] = None
        self.error: Optional[str] = None
        self.received: bool = False

    def set_token(self, token: str) -> None:
        with self._lock:
            self.request_token = token
            self.received = True
            self.error = None

    def set_error(self, msg: str) -> None:
        with self._lock:
            self.error = msg
            self.received = True

    def get(self) -> tuple[Optional[str], Optional[str]]:
        with self._lock:
            return self.request_token, self.error

    def reset(self) -> None:
        with self._lock:
            self.request_token = None
            self.error = None
            self.received = False

    @property
    def is_received(self) -> bool:
        with self._lock:
            return self.received


_state = _State()
_server: Optional[HTTPServer] = None
_server_lock = threading.Lock()


class _CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path != _CALLBACK_PATH:
            self._respond(404, b"Not found")
            return

        params = parse_qs(parsed.query)
        token_list = params.get("request_token")

        if token_list:
            token = token_list[0]
            _state.set_token(token)
            logger.info("Kite callback received — request_token captured")
            self._respond(200, _SUCCESS_HTML, "text/html")
        else:
            _state.set_error("No request_token in callback URL")
            logger.warning("Kite callback received but no request_token in params")
            self._respond(400, _FAIL_HTML, "text/html")

    def _respond(self, code: int, body: bytes, ct: str = "text/plain") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_) -> None:  # suppress access log noise
        pass


# ── Public API ────────────────────────────────────────────────────────────────

def start(port: int = _PORT) -> bool:
    """
    Start the callback server in a daemon thread.
    Returns True if started, False if already running.
    """
    global _server
    with _server_lock:
        if _server is not None:
            return False
        try:
            _server = HTTPServer(("localhost", port), _CallbackHandler)
        except OSError as exc:
            logger.error("Could not bind callback server on port {}: {}", port, exc)
            _server = None
            return False

    _state.reset()
    thread = threading.Thread(target=_server.serve_forever, name="KiteCallback", daemon=True)
    thread.start()
    logger.info("Kite callback server listening on http://localhost:{}{}", port, _CALLBACK_PATH)
    return True


def stop() -> None:
    """Shut down the callback server."""
    global _server
    with _server_lock:
        if _server:
            _server.shutdown()
            _server = None
            logger.info("Kite callback server stopped")


def is_running() -> bool:
    with _server_lock:
        return _server is not None


def reset() -> None:
    """Clear captured token — call before each new login attempt."""
    _state.reset()


def get_token() -> Optional[str]:
    token, _ = _state.get()
    return token


def get_error() -> Optional[str]:
    _, error = _state.get()
    return error


def is_received() -> bool:
    return _state.is_received
