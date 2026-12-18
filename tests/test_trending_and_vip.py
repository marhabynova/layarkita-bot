"""Tests for automated trending discovery, duplicate-skipping, and multi-platform affiliates."""

from pathlib import Path
from typing import Self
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
            settings=Settings(storage_channel_id=-100123, enable_prowlarr_sync=False),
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


def test_interleave_sources_picks_best_quality_on_duplicate_title() -> None:
    dm_low = trending_pipeline.TrendingCandidate(
        "https://www.dailymotion.com/video/x1",
        "Solo Leveling",
        "Solo Leveling | Anime | 480p",
    )
    opl_best = trending_pipeline.TrendingCandidate(
        "https://oploverz.xin/series/solo-leveling",
        "Solo Leveling",
        "Solo Leveling | Anime, Sub Indo | 1080p",
    )
    merged = trending_pipeline._interleave_sources([[dm_low], [opl_best]], limit=5)
    assert len(merged) == 1
    assert merged[0].url == opl_best.url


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
    s = Settings(storage_channel_id=-100123, _env_file=None)
    assert s.prowlarr_url == "http://127.0.0.1:9696"
    assert s.qbittorrent_url == "http://127.0.0.1:8099"
    assert s.enable_id_site_sync is True
    assert s.enable_prowlarr_sync is False


async def test_discover_from_id_sites_scans_multiple_sites_concurrently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeResp:
        def __init__(self, html: str) -> None:
            self.status_code = 200
            self.text = html + (" " * 5500)

    site1_html = "".join(
        f'<h2 class="entry-title"><a href="https://s1/{i}">SiteOne Title {i}</a></h2>'
        for i in range(1, 9)
    )
    site2_html = '<h2 class="entry-title"><a href="https://s2/1">SiteTwo Exclusive</a></h2>'

    class _FakeSession:
        def __init__(self, **_: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, url: str, **_: object) -> _FakeResp:
            if "site1" in url:
                return _FakeResp(site1_html)
            return _FakeResp(site2_html)

    async def _fake_bstation(_session: object, title: str) -> str:
        return f"https://www.bilibili.tv/id/play/{title.replace(' ', '_')}"

    monkeypatch.setattr(trending_pipeline, "AsyncSession", _FakeSession)
    monkeypatch.setattr(
        trending_pipeline,
        "_ID_SITE_SOURCES",
        {"anime": ("Anime, Action", ("https://site1.test/", "https://site2.test/"))},
    )
    monkeypatch.setattr(trending_pipeline, "_find_verified_bstation_url", _fake_bstation)

    results = await trending_pipeline._discover_from_id_sites(
        Settings(storage_channel_id=-100123, enable_id_site_sync=True, _env_file=None),
        limit=12,
    )
    titles = [r.title for r in results]
    assert "SiteOne Title 1" in titles
    assert "SiteTwo Exclusive" in titles


async def test_discover_archive_movies_by_genre_returns_diverse_genres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeResp:
        def __init__(self, payload: dict[str, object]) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeSession:
        def __init__(self, **_: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, url: str, **_: object) -> _FakeResp:
            for genre in ("horror", "sci-fi", "action"):
                if genre in url.lower():
                    return _FakeResp(
                        {
                            "response": {
                                "docs": [
                                    {
                                        "identifier": f"sample_{genre}_1",
                                        "title": f"Classic {genre.title()} Movie",
                                        "year": "1968",
                                    }
                                ]
                            }
                        }
                    )
            return _FakeResp({"response": {"docs": []}})

    monkeypatch.setattr(trending_pipeline, "AsyncSession", _FakeSession)
    results = await trending_pipeline._discover_archive_movies_by_genre(limit=6)
    urls = [r.url for r in results]
    assert any("archive.org/details/sample_horror_1" in u for u in urls)
    assert any("archive.org/details/sample_action_1" in u for u in urls)


async def test_seed_prowlarr_popular_catalog_queues_best_seeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[dict[str, object]] = []

    class _FakeResp:
        def __init__(self, payload: object, status: int = 200) -> None:
            self.status_code = status
            self._payload = payload

        def json(self) -> object:
            return self._payload

    class _FakeSession:
        def __init__(self, **_: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, url: str, **_: object) -> _FakeResp:
            if "/api/v2/torrents/info" in url:
                return _FakeResp([])
            return _FakeResp(
                [
                    {
                        "title": "Huge Pack (2025) 1080p",
                        "seeders": 99,
                        "size": 5_000_000_000,
                        "magnetUrl": "magnet:?xt=urn:btih:huge",
                    },
                    {
                        "title": "Dune Awakening (2025) 1080p WEB-DL",
                        "seeders": 25,
                        "size": 950_000_000,
                        "magnetUrl": "magnet:?xt=urn:btih:good1",
                    },
                ]
            )

        async def post(self, url: str, data: dict[str, object] | None = None, **_: object) -> _FakeResp:
            posted.append({"url": url, "data": data})
            return _FakeResp({}, status=200)

    class _FakeDB:
        async def movie_exists_by_title(self, _t: str) -> bool:
            return False

    monkeypatch.setattr(trending_pipeline, "AsyncSession", _FakeSession)
    queued = await trending_pipeline._seed_prowlarr_popular_catalog(
        _FakeDB(),  # type: ignore[arg-type]
        Settings(
            storage_channel_id=-100123,
            enable_prowlarr_sync=True,
            prowlarr_api_key="test-key",
            _env_file=None,
        ),
        max_queue=2,
    )
    assert queued >= 1
    assert any("magnet:?xt=urn:btih:good1" in str(p["data"]) for p in posted)
    assert not any("huge" in str(p["data"]) for p in posted)


async def test_fetch_live_viral_titles_extracts_itunes_and_anilist() -> None:
    class _FakeResp:
        def __init__(self, payload: object) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> object:
            return self._payload

    class _FakeSession:
        async def get(self, url: str, **_: object) -> _FakeResp:
            if "itunes.apple.com" in url:
                return _FakeResp(
                    {
                        "feed": {
                            "entry": [
                                {"im:name": {"label": "Spider-Man: Brand New Day"}},
                                {"im:name": {"label": "Paper Tiger"}},
                            ]
                        }
                    }
                )
            if "tvmaze.com" in url:
                return _FakeResp([{"show": {"name": "Viral K-Drama"}}])
            return _FakeResp([])

        async def post(self, _url: str, **_: object) -> _FakeResp:
            return _FakeResp(
                {
                    "data": {
                        "Page": {
                            "media": [
                                {"title": {"english": "Solo Leveling Season 2"}},
                            ]
                        }
                    }
                }
            )

    items = await trending_pipeline._fetch_live_viral_titles(_FakeSession())  # type: ignore[arg-type]
    assert ("film", "2000", "Spider-Man: Brand New Day") in items
    assert ("drakor", "5000", "Viral K-Drama") in items
    assert ("anime", "5070", "Solo Leveling Season 2") in items


async def test_ingest_qbit_defers_too_long_movies_without_botapi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vid = tmp_path / "Long.Movie.2026.mp4"
    vid.write_bytes(b"x")
    posted: list[dict[str, object]] = []

    class _FakeResp:
        def __init__(self, payload: object, status: int = 200) -> None:
            self.status_code = status
            self._payload = payload

        def json(self) -> object:
            return self._payload

    class _FakeSession:
        def __init__(self, **_: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, _url: str, **_: object) -> _FakeResp:
            return _FakeResp(
                [
                    {
                        "hash": "abc123",
                        "category": "layarkita_film",
                        "progress": 1.0,
                        "content_path": str(vid),
                    }
                ]
            )

        async def post(self, url: str, data: dict[str, object] | None = None, **_: object) -> _FakeResp:
            posted.append({"url": url, "data": data})
            return _FakeResp({}, status=200)

    async def _too_long(**_kw: object) -> object:
        raise ValueError("Durasi 5000s terlalu panjang untuk batas 50MB Bot API")

    monkeypatch.setattr(trending_pipeline, "AsyncSession", _FakeSession)
    monkeypatch.setattr(trending_pipeline, "ingest_local_file_to_channel", _too_long)

    res = await trending_pipeline.ingest_completed_qbit_downloads(
        bot=AsyncMock(),
        db=AsyncMock(),
        settings=Settings(
            storage_channel_id=-100123,
            enable_prowlarr_sync=True,
            _env_file=None,
        ),
        limit=2,
    )
    assert res == []
    assert any("setCategory" in str(p["url"]) and "deferred_2gb" in str(p["data"]) for p in posted)


async def test_ingest_oploverz_series_refuses_gap_starting_at_ep11(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeResp:
        status_code = 200
        url = "https://oploverz.xin/series/test-show"
        text = '<a href="/series/test-show/episode/11">Ep 11</a>'

    class _FakeSession:
        def __init__(self, **_: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, _url: str, **_: object) -> _FakeResp:
            return _FakeResp()

    class _FakeDB:
        async def list_series_episodes(self, _name: str) -> list[object]:
            return []

    monkeypatch.setattr(trending_pipeline, "AsyncSession", _FakeSession)
    res = await trending_pipeline.ingest_oploverz_series(
        bot=AsyncMock(),
        db=_FakeDB(),  # type: ignore[arg-type]
        settings=Settings(storage_channel_id=-100123, _env_file=None),
        series_url="https://oploverz.xin/series/test-show",
        series_caption="Test Show | Anime, Sub Indo | 720p",
        max_episodes=4,
    )
    assert res == []


async def test_ingest_oploverz_series_skips_season_gt1_without_season1() -> None:
    class _FakeDB:
        async def list_series_episodes(self, _name: str) -> list[object]:
            return []

    res = await trending_pipeline.ingest_oploverz_series(
        bot=AsyncMock(),
        db=_FakeDB(),  # type: ignore[arg-type]
        settings=Settings(storage_channel_id=-100123, _env_file=None),
        series_url="https://oploverz.xin/series/iruma-s4",
        series_caption="Welcome To Demon School S4 | Anime, Sub Indo | 720p",
        max_episodes=4,
    )
    assert res == []


def test_clean_release_title_strips_torrent_tags() -> None:
    cleaned = trending_pipeline._clean_release_title(
        "The.Odyssey.-.The.Real.Story.2026.1080p.WEBRip.x264.AAC-[YTS.GG - YTS.BZ]"
    )
    assert cleaned == "The Odyssey - The Real Story (2026)"


async def test_seed_prowlarr_rejects_low_seed_mockbusters_and_cam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[dict[str, object]] = []

    class _FakeResp:
        def __init__(self, payload: object, status: int = 200) -> None:
            self.status_code = status
            self._payload = payload

        def json(self) -> object:
            return self._payload

    class _FakeSession:
        def __init__(self, **_: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, url: str, **_: object) -> _FakeResp:
            if "/api/v2/torrents/info" in url:
                return _FakeResp([])
            return _FakeResp(
                [
                    {
                        "title": "The Odyssey (NOT The Chris Nolan FILM) 1080p",
                        "seeders": 80,
                        "size": 900_000_000,
                        "magnetUrl": "magnet:?xt=urn:btih:mockbuster",
                    },
                    {
                        "title": "John Wick Chapter 4 (2023) 1080p CAM",
                        "seeders": 90,
                        "size": 900_000_000,
                        "magnetUrl": "magnet:?xt=urn:btih:camrip",
                    },
                    {
                        "title": "Exhuma (2024) 1080p BluRay",
                        "seeders": 8,
                        "size": 900_000_000,
                        "magnetUrl": "magnet:?xt=urn:btih:lowseed",
                    },
                ]
            )

        async def post(self, url: str, data: dict[str, object] | None = None, **_: object) -> _FakeResp:
            posted.append({"url": url, "data": data})
            return _FakeResp({}, status=200)

    class _FakeDB:
        async def movie_exists_by_title(self, _t: str) -> bool:
            return False

    monkeypatch.setattr(trending_pipeline, "AsyncSession", _FakeSession)
    queued = await trending_pipeline._seed_prowlarr_popular_catalog(
        _FakeDB(),  # type: ignore[arg-type]
        Settings(
            storage_channel_id=-100123,
            enable_prowlarr_sync=True,
            prowlarr_api_key="test-key",
            _env_file=None,
        ),
        max_queue=2,
    )
    assert queued == 0
    assert [p for p in posted if "torrents/add" in str(p["url"])] == []
