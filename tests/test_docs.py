"""Documentation + licensing are present and cover the key topics."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_license_is_full_agpl() -> None:
    text = (ROOT / "LICENSE").read_text()
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in text
    assert "Version 3" in text


def test_readme_covers_required_sections() -> None:
    text = (ROOT / "README.md").read_text()
    for needle in ("rekordbox", "Legal & licensing", "AGPL-3.0", "Prerequisites",
                   "CLI reference", "guide"):
        assert needle in text, needle


def test_licenses_file_lists_essentia_agpl() -> None:
    text = (ROOT / "LICENSES.md").read_text()
    assert "essentia" in text.lower()
    assert "AGPL-3.0" in text
    assert "sockseek" in text  # subprocess tool recorded


def test_docs_pages_exist_with_headings() -> None:
    pages = {
        "docs/configuration.md": "# Configuration",
        "docs/analysis.md": "# Analysis",
        "docs/spotify.md": "# Spotify",
        "docs/troubleshooting.md": "# Troubleshooting",
    }
    for rel, heading in pages.items():
        assert (ROOT / rel).read_text().startswith(heading), rel


def test_analysis_doc_documents_energy_formula() -> None:
    text = (ROOT / "docs" / "analysis.md").read_text()
    assert "arousal" in text  # the primary model-based energy source
    assert "energy_from_arousal" in text
    assert "loudness_db + 16" in text  # the fallback composite's club window
    assert "Reload Tags" in text  # rekordbox workflow merged in


def test_future_holds_removed_features() -> None:
    text = (ROOT / "FUTURE.md").read_text()
    for needle in ("Telegram", "LLM", "rekordbox.xml"):
        assert needle in text, needle


def test_superseded_docs_are_gone() -> None:
    for rel in ("PRD.md", "VERIFY.md", "THIRD_PARTY.md",
                "docs/architecture.md", "docs/ingestion.md", "docs/rekordbox.md"):
        assert not (ROOT / rel).exists(), rel
