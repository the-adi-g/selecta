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


def test_analysis_doc_documents_the_tag_mapping() -> None:
    text = (ROOT / "docs" / "analysis.md").read_text()
    assert "Camelot" in text  # key handling is the doc's core subject
    assert "genre_vocab" in text  # the controlled vocabulary hook
    assert "Reload Tags" in text  # rekordbox workflow merged in


def test_analysis_doc_explains_why_energy_and_mood_went() -> None:
    """A reader finding no energy/mood must learn it was deliberate, not missing."""
    text = (ROOT / "docs" / "analysis.md").read_text()
    assert "Retired: energy and mood" in text
    assert "FUTURE.md" in text


def test_future_holds_removed_features() -> None:
    text = (ROOT / "FUTURE.md").read_text()
    for needle in ("Telegram", "Mixed In Key", "M3U"):
        assert needle in text, needle


def test_superseded_docs_are_gone() -> None:
    for rel in ("PRD.md", "VERIFY.md", "THIRD_PARTY.md",
                "docs/architecture.md", "docs/ingestion.md", "docs/rekordbox.md"):
        assert not (ROOT / rel).exists(), rel
