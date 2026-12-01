"""Documentation + licensing are present and cover the key topics."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_license_is_full_agpl() -> None:
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in text
    assert "Version 3" in text


def test_readme_covers_required_sections() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for needle in ("Legal & licensing", "AGPL-3.0", "Prerequisites", "CLI reference",
                   "guide", "320 kbps", "What selecta owns"):
        assert needle in text, needle


def test_licenses_file_records_the_subprocess_tools() -> None:
    text = (ROOT / "LICENSES.md").read_text(encoding="utf-8")
    assert "AGPL-3.0" in text
    assert "sockseek" in text  # subprocess tool recorded


def test_docs_pages_exist_with_headings() -> None:
    pages = {
        "docs/configuration.md": "# Configuration",
        "docs/spotify.md": "# Spotify",
        "docs/troubleshooting.md": "# Troubleshooting",
    }
    for rel, heading in pages.items():
        assert (ROOT / rel).read_text(encoding="utf-8").startswith(heading), rel


def test_future_holds_removed_features() -> None:
    text = (ROOT / "FUTURE.md").read_text(encoding="utf-8")
    for needle in ("Telegram", "Audio analysis", "M3U"):
        assert needle in text, needle


def test_superseded_docs_are_gone() -> None:
    for rel in ("PRD.md", "VERIFY.md", "THIRD_PARTY.md",
                "docs/architecture.md", "docs/ingestion.md", "docs/rekordbox.md",
                "docs/analysis.md"):
        assert not (ROOT / rel).exists(), rel


def test_readme_points_non_coders_at_the_release_zips() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "Not a coder? Start here" in text
    assert "https://github.com/the-adi-g/selecta/releases/latest" in text
    # Near the top: before the feature list a newcomer would scroll past.
    assert text.index("Not a coder? Start here") < text.index("## Features")
    assert "platform-Linux%20%7C%20macOS%20%7C%20Windows" in text  # the badge


def test_licenses_file_records_uv_as_fetched_not_bundled() -> None:
    text = (ROOT / "LICENSES.md").read_text(encoding="utf-8")
    assert "**uv**" in text and "MIT OR Apache-2.0" in text


def test_future_records_moving_the_library() -> None:
    assert "Move library folder" in (ROOT / "FUTURE.md").read_text(encoding="utf-8")
