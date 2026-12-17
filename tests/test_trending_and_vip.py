"""Tests for automated trending discovery, duplicate-skipping, and multi-platform affiliates."""

from unittest.mock import AsyncMock

import pytest

from app.config import Settings
from app.db import ShardedDatabase
from app.db.sqlite import SQLiteDatabase
from app.handlers.delivery import _build_promo_markup
from app.services import trending_pipeline
from app.services.media_pipeline import IngestResult


@pytest.mark.asyncio
async def test_multi_platform_affiliate_footer() -> None:
    db = SQLiteDatabase(":memory:")
    await db.init()
    try:
        pid = await db.add_affiliate_product(
            "https://vt.tiktok.com/abc",
            "Headset Gaming RGB",
            "headset,rgb",
            priority=5,
            platform="tiktok",
        )
        prod = await db.get_affiliate_product(pid)
        assert prod is not None
        assert prod.platform == "tiktok"

        markup = await _build_promo_markup(db, Settings(video_footer_promo=True))
        assert markup is not None
        assert markup.inline_keyboard[0][0].text.startswith("Promo TikTok Shop:")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_trending_sync_skips_existing_and_ingests_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = ShardedDatabase([SQLiteDatabase(":memory:"), SQLiteDatabase(":memory:")])
    await db.init()
    try:
        await db.add_movie("Existing Hit", 2025, "Action", "720p", "fid1", 101)
        assert await db.movie_exists_by_title("existing hit")
        assert not await db.movie_exists_by_title("New Trending Film")

        candidates = [
            trending_pipeline.TrendingCandidate(
                url="https://example.com/1",
                title="Existing Hit",
                formatted_caption="Existing Hit (2025) | Action | 720p",
            ),
            trending_pipeline.TrendingCandidate(
                url="https://example.com/2",
                title="New Trending Film",
                formatted_caption="New Trending Film (2025) | Sci-Fi | 720p",
            ),
        ]

        async def fake_discover(settings: Settings, limit: int = 5):
            return candidates

        async def fake_ingest(bot, db, settings, url, custom_title=None, preset=None, translate_sub=None, playlist_item=1):
            return IngestResult(
                movie_id=200,
                title="New Trending Film",
                channel_message_id=202,
                preset_used="fast",
                subtitle_translated=False,
            )

        monkeypatch.setattr(trending_pipeline, "discover_trending_items", fake_discover)
        monkeypatch.setattr(trending_pipeline, "ingest_url_to_channel", fake_ingest)

        results = await trending_pipeline.run_trending_sync(
            bot=AsyncMock(),
            db=db,
            settings=Settings(storage_channel_id=-100123),
            limit=2,
        )
        assert len(results) == 1
        assert results[0].title == "New Trending Film"
    finally:
        await db.close()


def test_trailer_junk_and_title_matching_filters() -> None:
    assert trending_pipeline._is_trailer_or_junk("Official Movie Trailer (2025)", 120)
    assert trending_pipeline._is_trailer_or_junk("Train to Busan Film Explained", 1093)
    assert trending_pipeline._is_trailer_or_junk("Short Clip", 180)
    assert not trending_pipeline._is_trailer_or_junk("The Roundup Punishment Sub Indo", 6168)

    assert trending_pipeline._title_matches_query("The Roundup Punishment (2024) Sub Indo", "The Roundup Punishment")
    assert not trending_pipeline._title_matches_query("Going Seventeen 2022 Ep 47 Runner", "Lovely Runner")


def test_interleave_sources_round_robin_and_dedup() -> None:
    s1 = [
        trending_pipeline.TrendingCandidate("https://dm/1", "Film A", "Film A | Drakor | 720p"),
        trending_pipeline.TrendingCandidate("https://dm/2", "Film B", "Film B | Anime | 720p"),
    ]
    s2 = [
        trending_pipeline.TrendingCandidate("https://vm/1", "Film A", "Film A | Indie | 720p"),
        trending_pipeline.TrendingCandidate("https://vm/2", "Film C", "Film C | Indie | 720p"),
    ]
    merged = trending_pipeline._interleave_sources([s1, s2], limit=5)
    assert [m.title for m in merged] == ["Film A", "Film B", "Film C"]


def test_extract_titles_from_id_html_filters_noise_and_suffixes() -> None:
    sample_html = """
    <html><body>
      <h2 class="entry-title"><a href="https://v21.kuramanime.how/anime/1">Solo Leveling Episode 12 Sub Indo</a></h2>
      <h3 class="title"><a href="https://z4.idlixku.com/movie/2">Exhuma (2024) Subtitle Indonesia</a></h3>
      <h2 class="entry-title"><a href="https://v21.kuramanime.how/genre">Kuramanime Slot Gacor</a></h2>
      <a title="Official Trailer 2025" href="https://example.com/trailer">Official Trailer</a>
      <a title="Moving (2023) Ep 5 Sub Indo" href="https://nodrakor.id/moving">Moving</a>
    </body></html>
    """
    titles = trending_pipeline.extract_titles_from_id_html(sample_html, limit=10)
    assert titles == ["Solo Leveling", "Exhuma", "Moving"]


def test_settings_sync_defaults() -> None:
    s = Settings(storage_channel_id=-100123)
    assert s.prowlarr_url == "http://127.0.0.1:9696"
    assert s.qbittorrent_url == "http://127.0.0.1:8099"
    assert s.enable_id_site_sync is True
    assert s.enable_prowlarr_sync is True
