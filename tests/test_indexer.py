"""Unit tests for movie metadata parser."""

from app.config import Settings
from app.services.channel_setup import resolve_category_key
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


def test_resolve_category_and_target_channel_routing() -> None:
    assert resolve_category_key("Anime, Action", "Solo Leveling") == "anime"
    assert resolve_category_key("Drama, Romance", "My Demon (Drakor)") == "drakor"
    assert resolve_category_key("Action", "One Piece Dub Indo") == "dubindo"
    assert resolve_category_key("Action, Adventure", "John Wick") == "action"
    assert resolve_category_key("Documentary", "Planet Earth") == "main"

    cfg = Settings(
        storage_channel_id=-100999,
        category_channels={
            "anime": -100111,
            "drakor": -100222,
            "dubindo": -100333,
            "main": -100444,
        },
    )
    assert cfg.get_target_channel_id("Anime", "Solo Leveling") == -100111
    assert cfg.get_target_channel_id("Kdrama", "Queen of Tears") == -100222
    assert cfg.get_target_channel_id("Anime", "Naruto Dub Indo") == -100333
    assert cfg.get_target_channel_id("Action", "Mad Max") == -100444
    assert cfg.all_storage_channel_ids == {-100999, -100111, -100222, -100333, -100444}

    fallback_cfg = Settings(storage_channel_id=-100999, category_channels={})
    assert fallback_cfg.get_target_channel_id("Action", "Mad Max") == -100999
