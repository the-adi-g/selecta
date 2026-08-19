"""Splitting "Artist - Title" strings.

Shared by the local-list feed and the CLI enqueue path, and the input is
whatever a user or a playlist happens to contain — so the interesting cases are
all the ways it is not a clean two-part string.
"""

from __future__ import annotations

import pytest

from selecta.naming import parse_artist_title


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Bicep - Glue", ("Bicep", "Glue")),
        ("Four Tet – Baby", ("Four Tet", "Baby")),  # en dash
        ("Floating Points — Vocoder", ("Floating Points", "Vocoder")),  # em dash
        ("  Bicep  -  Glue  ", ("Bicep", "Glue")),  # padding trimmed
    ],
)
def test_splits_on_each_separator(raw: str, expected: tuple[str, str]) -> None:
    assert parse_artist_title(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("just a title", (None, "just a title")),
        ("Untitled", (None, "Untitled")),
        ("", (None, None)),
        ("   ", (None, None)),
    ],
)
def test_a_string_without_a_separator_is_all_title(
    raw: str, expected: tuple[str | None, str | None]
) -> None:
    assert parse_artist_title(raw) == expected


def test_a_hyphen_without_spaces_is_not_a_separator() -> None:
    """Hyphenated names are common ("Jean-Michel Jarre"); only " - " splits."""
    assert parse_artist_title("Jean-Michel Jarre") == (None, "Jean-Michel Jarre")


def test_only_the_first_separator_splits() -> None:
    """A title may itself contain a dash — the artist is everything before the first."""
    assert parse_artist_title("Bicep - Glue - Extended Mix") == (
        "Bicep",
        "Glue - Extended Mix",
    )


def test_a_dangling_separator_leaves_the_whole_string_as_the_title() -> None:
    """Outer whitespace is stripped first, so " - Glue" no longer holds " - ".

    The result is a title with a stray dash rather than an empty artist, which
    is the safer of the two: the query still finds something.
    """
    assert parse_artist_title(" - Glue") == (None, "- Glue")
    assert parse_artist_title("Bicep - ") == (None, "Bicep -")


def test_extra_inner_padding_is_trimmed_from_both_sides() -> None:
    assert parse_artist_title("Bicep -  Glue") == ("Bicep", "Glue")
