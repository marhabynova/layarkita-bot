"""Unit tests for movie metadata parser."""

from app.services.indexer import parse_movie_metadata


def test_parse_structured_caption() -> None:
    parsed = parse_movie_metadata("Dune Part Two (2024) | Sci-Fi, Adventure | 1080p", None)
    assert parsed.title == "Dune Part Two"
    assert parsed.year == 2024
    assert parsed.genre == "Sci-Fi, Adventure"
    assert parsed.quality == "1080P" or parsed.quality == "1080p"


def test_parse_filename_fallback() -> None:
    parsed = parse_movie_metadata(None, "Avengers.Endgame.2019.1080p.BluRay.x264.mp4")
    assert parsed.title == "Avengers Endgame"
    assert parsed.year == 2019
    assert parsed.quality == "1080P"
    assert parsed.genre is None


def test_parse_minimal_caption() -> None:
    parsed = parse_movie_metadata("Agak Laen 2024 720p", "movie.mp4")
    assert parsed.title == "Agak Laen"
    assert parsed.year == 2024
    assert parsed.quality == "720P"
    assert parsed.content_type == "movie"


def test_parse_series_and_episode() -> None:
    parsed = parse_movie_metadata(
        "Solo Leveling (2024) | Anime, Action | 1080p",
        "E2 - Arise [12345].mp4",
    )
    assert parsed.content_type == "series"
    assert parsed.series_name == "Solo Leveling"
    assert parsed.season == 1
    assert parsed.episode == 2
    assert parsed.title == "Solo Leveling — S1 • Eps 02"
    assert parsed.year == 2024


def test_parse_season_in_title() -> None:
    parsed = parse_movie_metadata("Black Clover Season 2 (2026) | Anime, Action | 1080p", None)
    assert parsed.content_type == "series"
    assert parsed.series_name == "Black Clover"
    assert parsed.season == 2
    assert parsed.episode == 1
    assert parsed.title == "Black Clover — S2 • Eps 01"
