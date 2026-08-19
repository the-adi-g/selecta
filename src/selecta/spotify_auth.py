# SPDX-License-Identifier: AGPL-3.0-or-later
"""One-time Spotify user authorization (authorization-code flow, loopback)."""

from __future__ import annotations

import secrets as pysecrets
import webbrowser
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

from selecta.config import Secrets

__all__ = [
    "AuthError",
    "REDIRECT_PORT",
    "REDIRECT_URI",
    "SCOPES",
    "build_authorize_url",
    "exchange_code",
    "run_auth_flow",
    "wait_for_code",
]

REDIRECT_PORT = 48721
# Must match the redirect URI whitelisted in the Spotify app settings exactly.
REDIRECT_URI = f"http://127.0.0.1:{REDIRECT_PORT}/callback"
SCOPES: tuple[str, ...] = (
    "playlist-read-private",
    "playlist-read-collaborative",
    "user-library-read",
    "user-top-read",
)

# (expected_state) -> (code, state) once the browser hits the callback.
CodeWaiter = Callable[[str], tuple[str, str]]
# (code, secrets) -> token payload from accounts.spotify.com.
Exchanger = Callable[[str, Secrets], dict[str, Any]]


class AuthError(RuntimeError):
    """The authorization flow could not complete."""


def build_authorize_url(client_id: str, state: str) -> str:
    query = urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": REDIRECT_URI,
            "scope": " ".join(SCOPES),
            "state": state,
        }
    )
    return f"https://accounts.spotify.com/authorize?{query}"


def wait_for_code(  # pragma: no cover - real localhost server; tested via fakes
    expected_state: str, *, timeout: float = 300.0
) -> tuple[str, str]:
    """Serve one loopback request and return the ``(code, state)`` it carried."""
    import errno
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlparse

    captured: dict[str, str] = {}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            params = parse_qs(urlparse(self.path).query)
            captured["code"] = params.get("code", [""])[0]
            captured["state"] = params.get("state", [""])[0]
            captured["error"] = params.get("error", [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("Authorized — you can close this tab.".encode())

        def log_message(self, *args: object) -> None:  # silence request logging
            return

    try:
        server = HTTPServer(("127.0.0.1", REDIRECT_PORT), _Handler)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            raise AuthError(
                f"Port {REDIRECT_PORT} is busy (another auth flow or sockseek login "
                "running?). Close it and retry."
            ) from exc
        raise
    server.timeout = timeout
    try:
        server.handle_request()  # one shot: the callback redirect
    finally:
        server.server_close()
    if captured.get("error"):
        raise AuthError(f"Spotify authorization was declined: {captured['error']}")
    if not captured.get("code"):
        raise AuthError("Timed out waiting for the Spotify callback (5 minutes).")
    return captured["code"], captured.get("state", "")


def exchange_code(  # pragma: no cover - live network
    code: str, secrets: Secrets
) -> dict[str, Any]:
    """Trade an authorization code for a token payload (mirrors the refresh grant)."""
    import base64
    import json
    from urllib.request import Request, urlopen

    basic = base64.b64encode(
        f"{secrets.spotify_client_id}:{secrets.spotify_client_secret}".encode()
    ).decode()
    body = urlencode(
        {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI}
    ).encode()
    request = Request(  # noqa: S310 - fixed https endpoint
        "https://accounts.spotify.com/api/token",
        data=body,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            payload: dict[str, Any] = json.loads(response.read())
    except Exception as exc:
        raise AuthError(f"Token exchange failed: {exc}") from exc
    return payload


def run_auth_flow(
    secrets: Secrets,
    *,
    opener: Callable[[str], object] = webbrowser.open,
    code_waiter: CodeWaiter = wait_for_code,
    exchanger: Exchanger = exchange_code,
) -> tuple[str, str]:
    """Drive the browser flow; return ``(refresh_token, granted_scope)``.

    All I/O seams are injectable so tests never open a browser, a port, or a
    socket. Raises :class:`AuthError` on any failure — nothing is written.
    """
    if not (secrets.spotify_client_id and secrets.spotify_client_secret):
        raise AuthError(
            "SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET missing — set them in .env "
            "(or run init) first."
        )
    state = pysecrets.token_urlsafe(16)
    opener(build_authorize_url(secrets.spotify_client_id, state))
    code, returned_state = code_waiter(state)
    if not pysecrets.compare_digest(returned_state, state):
        raise AuthError("State mismatch in the Spotify callback — try again.")
    payload = exchanger(code, secrets)
    refresh_token = payload.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise AuthError("Spotify returned no refresh_token; re-run the authorization.")
    return refresh_token, str(payload.get("scope", ""))
