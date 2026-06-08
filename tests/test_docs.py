"""Phase 10: documentation + licensing are present and cover the key topics."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_license_is_full_agpl() -> None:
    text = (ROOT / "LICENSE").read_text()
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in text
    assert "Version 3" in text


def test_readme_covers_required_sections() -> None:
    text = (ROOT / "README.md").read_text()
    for needle in ("rekordbox", "Legal & licensing", "AGPL-3.0", "Prerequisites", "CLI reference"):
        assert needle in text, needle


def test_third_party_lists_essentia_agpl() -> None:
    text = (ROOT / "THIRD_PARTY.md").read_text()
    assert "essentia" in text.lower()
    assert "AGPL-3.0" in text
    assert "sldl" in text  # subprocess tool recorded


def test_docs_pages_exist_with_headings() -> None:
    pages = {
        "docs/architecture.md": "# Architecture",
        "docs/configuration.md": "# Configuration",
        "docs/analysis.md": "# Analysis",
        "docs/rekordbox.md": "# rekordbox",
    }
    for rel, heading in pages.items():
        assert (ROOT / rel).read_text().startswith(heading), rel


def test_analysis_doc_documents_energy_formula() -> None:
    text = (ROOT / "docs" / "analysis.md").read_text()
    assert "Energy formula" in text
    assert "loudness_db + 60" in text  # the documented normalization


def test_ingestion_doc_covers_v02_and_generic_llm() -> None:
    text = (ROOT / "docs" / "ingestion.md").read_text()
    for needle in ("queue", "Telegram", "OpenAI-compatible", "Ollama"):
        assert needle in text, needle
