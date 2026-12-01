"""Spotify auth flow: URL building, state checks, and .env persistence."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from selecta.cli import app
from selecta.config import Secrets
from selecta.spotify_auth import REDIRECT_URI, SCOPES, AuthError, build_authorize_url, run_auth_flow

runner = CliRunner()

_SECRETS = Secrets(spotify_client_id="cid", spotify_client_secret="sec")


def test_build_authorize_url_contains_scopes_and_redirect() -> None:
    url = build_authorize_url("cid", "st4te")
    assert url.startswith("https://accounts.spotify.com/authorize?")
    for scope in SCOPES:
        assert scope.replace("-", "-") in url
    assert "127.0.0.1%3A48721" in url and "state=st4te" in url


def test_run_auth_flow_happy_path() -> None:
    opened: list[str] = []

    def opener(url: str) -> None:
        opened.append(url)

    def waiter(expected_state: str) -> tuple[str, str]:
        return "th3code", expected_state

    def exchanger(code: str, secrets: Secrets) -> dict:
        assert code == "th3code"
        return {"refresh_token": "rt-123", "scope": " ".join(SCOPES)}

    token, granted = run_auth_flow(
        _SECRETS, opener=opener, code_waiter=waiter, exchanger=exchanger
    )
    assert token == "rt-123" and "playlist-read-private" in granted
    assert opened and "accounts.spotify.com" in opened[0]


def test_run_auth_flow_state_mismatch() -> None:
    with pytest.raises(AuthError, match="State mismatch"):
        run_auth_flow(
            _SECRETS,
            opener=lambda url: None,
            code_waiter=lambda expected: ("c", "WRONG"),
            exchanger=lambda code, s: {"refresh_token": "x"},
        )


def test_run_auth_flow_missing_refresh_token() -> None:
    with pytest.raises(AuthError, match="no refresh_token"):
        run_auth_flow(
            _SECRETS,
            opener=lambda url: None,
            code_waiter=lambda expected: ("c", expected),
            exchanger=lambda code, s: {"access_token": "only"},
        )


def test_run_auth_flow_requires_client_credentials() -> None:
    with pytest.raises(AuthError, match="SPOTIFY_CLIENT_ID"):
        run_auth_flow(Secrets(), opener=lambda url: None,
                      code_waiter=lambda e: ("c", e),
                      exchanger=lambda c, s: {})


def test_cli_spotify_auth_merges_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import selecta.spotify_auth as auth_mod

    config = tmp_path / "config"
    config.mkdir()
    (config / ".env").write_text(
        "SLSK_USER=me\nSPOTIFY_CLIENT_ID=cid\nSPOTIFY_CLIENT_SECRET=sec\n", encoding="utf-8"
    )
    flags = ["--config", str(config), "--data", str(tmp_path / "data")]

    def fake_flow(secrets: Secrets, **kwargs) -> tuple[str, str]:
        return "rt-new", " ".join(SCOPES)

    monkeypatch.setattr(auth_mod, "run_auth_flow", fake_flow)
    result = runner.invoke(app, [*flags, "spotify-auth"])
    assert result.exit_code == 0, result.output
    text = (config / ".env").read_text(encoding="utf-8")
    assert "SPOTIFY_REFRESH_TOKEN=rt-new" in text
    assert "SLSK_USER=me" in text  # merge preserved unmanaged keys
    if os.name == "posix":
        assert (config / ".env").stat().st_mode & 0o777 == 0o600


def test_redirect_uri_is_the_whitelisted_loopback() -> None:
    assert REDIRECT_URI == "http://127.0.0.1:48721/callback"
