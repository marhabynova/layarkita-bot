"""Automated multi-site high-rated movie, anime, drakor, and dracin discovery pipeline."""

import asyncio
import html
import logging
import re
from dataclasses import dataclass
from urllib.parse import quote_plus

import yt_dlp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from app.config import Settings
from app.db.base import Database
from app.services.indexer import format_episode_title, parse_movie_metadata
from app.services.media_pipeline import IngestResult, ingest_url_to_channel

logger = logging.getLogger(__name__)

_ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"
_BSTATION_ANIME_URL = "https://www.bilibili.tv/id/anime"
_BSTATION_SEARCH_URL = "https://www.bilibili.tv/id/search-result?q="
_TMDB_WEB_POPULAR_URL = "https://www.themoviedb.org/movie"
_TVMAZE_SHOWS_URL = "https://api.tvmaze.com/shows?page=0"

# High-demand blockbuster seeds combined with live scraped charts
_TOP_BOX_OFFICE_SEEDS: tuple[tuple[str, str], ...] = (
    ("The Roundup Punishment", "Action, Crime"),
    ("Ip Man", "Action, Martial Arts"),
    ("A Man Called Hero", "Action, Adventure"),
    ("Train to Busan", "Action, Horror"),
    ("Exhuma", "Horror, Mystery"),
    ("The Raid", "Action, Crime"),
    ("John Wick", "Action, Thriller"),
    ("Extraction", "Action, Thriller"),
    ("Venom", "Action, Sci-Fi"),
    ("Spider-Man", "Action, Adventure"),
    ("Deadpool", "Action, Comedy"),
    ("Godzilla", "Action, Sci-Fi"),
)

_TOP_DRAKOR_SEEDS: tuple[tuple[str, str], ...] = (
    ("Queen of Tears", "Drakor, Romance"),
    ("Lovely Runner", "Drakor, Romance"),
    ("Vincenzo", "Drakor, Action"),
    ("Business Proposal", "Drakor, Comedy"),
    ("Descendants of the Sun", "Drakor, Romance"),
    ("Goblin", "Drakor, Fantasy"),
    ("Taxi Driver", "Drakor, Action"),
    ("Moving", "Drakor, Sci-Fi"),
)

_TOP_DRACIN_DONGHUA_SEEDS: tuple[tuple[str, str], ...] = (
    ("Battle Through the Heavens", "Donghua, Action"),
    ("Soul Land", "Donghua, Fantasy"),
    ("Perfect World", "Donghua, Action"),
    ("A Mortal's Journey", "Donghua, Adventure"),
    ("Hidden Love", "Dracin, Romance"),
    ("Till the End of the Moon", "Dracin, Fantasy"),
)

_TRAILING_YEAR_RE = re.compile(r"\s*\((?:19|20)\d{2}\)\s*$")
_JUNK_KEYWORDS: tuple[str, ...] = (
    "trailer",
    "teaser",
    "promo",
    "preview",
    "behind the scenes",
    "official clip",
    "sneak peek",
    "explained",
    "alur cerita",
    "recap",
    "review",
    "reaction",
    "making of",
    "interview",
    "ost ",
    "music video",
    "mv ",
)


_NET_ERRS = (RequestException, OSError, ValueError, KeyError, TimeoutError)


@dataclass(slots=True)
class TrendingCandidate:
    """Discovered popular full movie/episode ready for ingestion."""

    url: str
    title: str
    formatted_caption: str


def _is_trailer_or_junk(title: str, duration_sec: int | None = None) -> bool:
    """Reject trailers, recaps, reactions, promos, and sub-5-minute clips."""
    lower = title.lower()
    if any(kw in lower for kw in _JUNK_KEYWORDS):
        return True
    return bool(duration_sec is not None and 0 < duration_sec < 300)


def _title_matches_query(video_title: str, target_title: str) -> bool:
    """Verify the discovered video actually matches the target famous title."""
    vt = re.sub(r"[^a-z0-9\s]", " ", video_title.lower())
    tt_tokens = [
        tok
        for tok in re.sub(r"[^a-z0-9\s]", " ", target_title.lower()).split()
        if len(tok) >= 3 and tok not in ("the", "and", "season", "sub", "indo", "movie", "full")
    ]
    if not tt_tokens:
        return True
    matched = sum(1 for tok in tt_tokens if tok in vt)
    required = len(tt_tokens) if len(tt_tokens) <= 2 else len(tt_tokens) - 1
    return matched >= required


async def _discover_top_anime_bstation(limit: int = 8) -> list[TrendingCandidate]:
    """Discover high-rated trending anime via AniList GraphQL (>=78) + live Bstation catalog."""
    candidates: list[TrendingCandidate] = []
    seen: set[str] = set()
    query_gql = """
    {
      trending: Page(perPage: 10) {
        media(type: ANIME, sort: TRENDING_DESC, averageScore_greater: 78) {
          title { english romaji }
          seasonYear
          genres
        }
      }
      popular: Page(perPage: 12) {
        media(type: ANIME, sort: POPULARITY_DESC, averageScore_greater: 80) {
          title { english romaji }
          seasonYear
          genres
        }
      }
    }
    """
    try:
        async with AsyncSession(impersonate="chrome") as session:
            # 1. Fetch live AniList high-rated trending & all-time popular anime
            anime_targets: list[tuple[str, str, str]] = []
            try:
                resp = await session.post(
                    _ANILIST_GRAPHQL_URL, json={"query": query_gql}, timeout=8
                )
                if resp.status_code == 200:
                    data = resp.json().get("data") or {}
                    raw_media = (
                        (data.get("trending") or {}).get("media", [])
                        + (data.get("popular") or {}).get("media", [])
                    )
                    for item in raw_media:
                        t_obj = item.get("title") or {}
                        name = str(t_obj.get("english") or t_obj.get("romaji") or "").strip()
                        if not name or name.lower() in seen:
                            continue
                        year = str(item.get("seasonYear") or "")
                        genres = [str(g) for g in (item.get("genres") or [])[:2]]
                        genre_str = ", ".join(["Anime", *genres]) if genres else "Anime, Action"
                        anime_targets.append((name, year, genre_str))
            except _NET_ERRS as exc:
                logger.warning("AniList GraphQL fetch failed: %s", exc)

            # Resolve top anime titles to official Bstation (/id/play/<id>) streams
            for name, year, genre_str in anime_targets:
                if len(candidates) >= limit:
                    break
                key = name.lower()
                if key in seen:
                    continue
                try:
                    s_resp = await session.get(
                        f"{_BSTATION_SEARCH_URL}{quote_plus(name)}", timeout=8
                    )
                    if s_resp.status_code != 200:
                        continue
                    play_ids = list(dict.fromkeys(re.findall(r"/id/play/(\d+)", s_resp.text)))
                    if not play_ids:
                        continue
                    seen.add(key)
                    year_part = f" ({year})" if year.isdigit() else ""
                    candidates.append(
                        TrendingCandidate(
                            url=f"https://www.bilibili.tv/id/play/{play_ids[0]}",
                            title=name,
                            formatted_caption=f"{name}{year_part} | {genre_str} | 1080p",
                        )
                    )
                except _NET_ERRS as exc:
                    logger.debug("Bstation search failed for %s: %s", name, exc)

            # 2. Supplement directly from Bstation /id/anime live featured carousel
            if len(candidates) < limit:
                try:
                    b_resp = await session.get(_BSTATION_ANIME_URL, timeout=8)
                    if b_resp.status_code == 200:
                        pairs = re.findall(r"/id/play/(\d+)[^>]*>([^<]{3,75})<", b_resp.text)
                        for pid, raw_t in pairs:
                            clean_t = html.unescape(raw_t).strip()
                            if (
                                not clean_t
                                or clean_t.lower() in seen
                                or _is_trailer_or_junk(clean_t)
                            ):
                                continue
                            seen.add(clean_t.lower())
                            candidates.append(
                                TrendingCandidate(
                                    url=f"https://www.bilibili.tv/id/play/{pid}",
                                    title=clean_t,
                                    formatted_caption=f"{clean_t} | Anime, Action | 1080p",
                                )
                            )
                            if len(candidates) >= limit:
                                break
                except _NET_ERRS as exc:
                    logger.debug("Bstation carousel fetch failed: %s", exc)
    except _NET_ERRS as exc:
        logger.warning("Anime discovery session failed: %s", exc)
    return candidates


async def _discover_box_office_movies(limit: int = 6) -> list[TrendingCandidate]:
    """Discover full-length (>=50m) famous Box Office & Action/Horror movies via TMDB + Dailymotion."""
    candidates: list[TrendingCandidate] = []
    seen: set[str] = set()
    targets: list[tuple[str, str]] = list(_TOP_BOX_OFFICE_SEEDS)

    try:
        async with AsyncSession(impersonate="chrome") as session:
            # Prepend live popular movie titles from TMDB public web page
            try:
                t_resp = await session.get(_TMDB_WEB_POPULAR_URL, timeout=8)
                if t_resp.status_code == 200:
                    live_titles = re.findall(
                        r'alt="([^"]{3,55})"[^>]*class="poster', t_resp.text
                    )
                    for lt in reversed(live_titles[:8]):
                        clean_lt = html.unescape(lt).strip()
                        if clean_lt:
                            targets.insert(0, (clean_lt, "Box Office, Action"))
            except _NET_ERRS as exc:
                logger.debug("TMDB live web scrape skipped: %s", exc)

            for movie_name, genre_str in targets:
                if len(candidates) >= limit:
                    break
                if movie_name.lower() in seen:
                    continue
                q = quote_plus(f"{movie_name} sub indo")
                dm_url = (
                    "https://api.dailymotion.com/videos"
                    f"?search={q}&sort=relevance"
                    "&longer_than=50&shorter_than=135"
                    "&limit=6&fields=id,title,duration,url"
                )
                try:
                    resp = await session.get(dm_url, timeout=8)
                    if resp.status_code != 200:
                        continue
                    for item in resp.json().get("list") or []:
                        v_title = str(item.get("title") or "").strip()
                        v_url = str(item.get("url") or "").strip()
                        dur = item.get("duration")
                        if (
                            not v_title
                            or not v_url
                            or _is_trailer_or_junk(v_title, dur)
                            or not _title_matches_query(v_title, movie_name)
                        ):
                            continue
                        clean_t = _TRAILING_YEAR_RE.sub("", movie_name).strip() or movie_name
                        seen.add(clean_t.lower())
                        candidates.append(
                            TrendingCandidate(
                                url=v_url,
                                title=clean_t,
                                formatted_caption=f"{clean_t} | {genre_str} | 720p",
                            )
                        )
                        break
                except _NET_ERRS as exc:
                    logger.debug("Box office search failed for %s: %s", movie_name, exc)
    except _NET_ERRS as exc:
        logger.warning("Box office discovery failed: %s", exc)
    return candidates


async def _discover_top_drakor(limit: int = 5) -> list[TrendingCandidate]:
    """Discover high-rated famous Korean Dramas (full episodes >=25m) via TVMaze/Seeds + Bstation/DM."""
    candidates: list[TrendingCandidate] = []
    seen: set[str] = set()
    targets: list[tuple[str, str]] = list(_TOP_DRAKOR_SEEDS)

    try:
        async with AsyncSession(impersonate="chrome") as session:
            # Check live TVMaze high-rated shows (>=8.2) for fresh top series
            try:
                tv_resp = await session.get(_TVMAZE_SHOWS_URL, timeout=7)
                if tv_resp.status_code == 200:
                    for show in tv_resp.json()[:40]:
                        score = float((show.get("rating") or {}).get("average") or 0)
                        lang = str(show.get("language") or "").lower()
                        s_name = str(show.get("name") or "").strip()
                        if score >= 8.2 and lang == "korean" and s_name:
                            genres = ", ".join(["Drakor", *(show.get("genres") or [])[:2]])
                            targets.insert(0, (s_name, genres))
            except _NET_ERRS as exc:
                logger.debug("TVMaze check skipped: %s", exc)

            for drama_name, genre_str in targets:
                if len(candidates) >= limit:
                    break
                if drama_name.lower() in seen:
                    continue

                # 1) Try official Bstation series play ID first
                resolved_url: str | None = None
                try:
                    b_resp = await session.get(
                        f"{_BSTATION_SEARCH_URL}{quote_plus(drama_name)}", timeout=7
                    )
                    if b_resp.status_code == 200:
                        pids = re.findall(r"/id/play/(\d+)", b_resp.text)
                        if pids:
                            resolved_url = f"https://www.bilibili.tv/id/play/{pids[0]}"
                except _NET_ERRS:
                    resolved_url = None

                # 2) Fallback to Dailymotion full episode (25-75 min) matching exact drama title
                if not resolved_url:
                    q = quote_plus(f"{drama_name} ep 1 sub indo")
                    dm_url = (
                        "https://api.dailymotion.com/videos"
                        f"?search={q}&sort=relevance"
                        "&longer_than=25&shorter_than=75"
                        "&limit=6&fields=id,title,duration,url"
                    )
                    try:
                        d_resp = await session.get(dm_url, timeout=8)
                        if d_resp.status_code == 200:
                            for item in d_resp.json().get("list") or []:
                                vt = str(item.get("title") or "").strip()
                                vu = str(item.get("url") or "").strip()
                                dur = item.get("duration")
                                if (
                                    vt
                                    and vu
                                    and not _is_trailer_or_junk(vt, dur)
                                    and _title_matches_query(vt, drama_name)
                                ):
                                    resolved_url = vu
                                    break
                    except _NET_ERRS:
                        resolved_url = None

                if resolved_url:
                    seen.add(drama_name.lower())
                    candidates.append(
                        TrendingCandidate(
                            url=resolved_url,
                            title=drama_name,
                            formatted_caption=f"{drama_name} | {genre_str} | 720p",
                        )
                    )
    except _NET_ERRS as exc:
        logger.warning("Drakor discovery failed: %s", exc)
    return candidates


async def _discover_top_dracin_donghua(limit: int = 5) -> list[TrendingCandidate]:
    """Discover popular Chinese Dramas & Donghua via Bstation official play IDs & Dailymotion."""
    candidates: list[TrendingCandidate] = []
    seen: set[str] = set()
    try:
        async with AsyncSession(impersonate="chrome") as session:
            for title_name, genre_str in _TOP_DRACIN_DONGHUA_SEEDS:
                if len(candidates) >= limit:
                    break
                if title_name.lower() in seen:
                    continue
                resolved_url: str | None = None
                try:
                    b_resp = await session.get(
                        f"{_BSTATION_SEARCH_URL}{quote_plus(title_name)}", timeout=7
                    )
                    if b_resp.status_code == 200:
                        pids = re.findall(r"/id/play/(\d+)", b_resp.text)
                        if pids:
                            resolved_url = f"https://www.bilibili.tv/id/play/{pids[0]}"
                except _NET_ERRS:
                    resolved_url = None

                if not resolved_url:
                    q = quote_plus(f"{title_name} sub indo")
                    dm_url = (
                        "https://api.dailymotion.com/videos"
                        f"?search={q}&sort=relevance"
                        "&longer_than=18&shorter_than=65"
                        "&limit=5&fields=id,title,duration,url"
                    )
                    try:
                        d_resp = await session.get(dm_url, timeout=8)
                        if d_resp.status_code == 200:
                            for item in d_resp.json().get("list") or []:
                                vt = str(item.get("title") or "").strip()
                                vu = str(item.get("url") or "").strip()
                                dur = item.get("duration")
                                if (
                                    vt
                                    and vu
                                    and not _is_trailer_or_junk(vt, dur)
                                    and _title_matches_query(vt, title_name)
                                ):
                                    resolved_url = vu
                                    break
                    except _NET_ERRS:
                        resolved_url = None

                if resolved_url:
                    seen.add(title_name.lower())
                    candidates.append(
                        TrendingCandidate(
                            url=resolved_url,
                            title=title_name,
                            formatted_caption=f"{title_name} | {genre_str} | 1080p",
                        )
                    )
    except _NET_ERRS as exc:
        logger.warning("Dracin/Donghua discovery failed: %s", exc)
    return candidates


def _interleave_sources(
    source_lists: list[list[TrendingCandidate]], limit: int
) -> list[TrendingCandidate]:
    """Round-robin interleave candidates across categories/sites and deduplicate."""
    merged: list[TrendingCandidate] = []
    seen: set[str] = set()
    max_len = max((len(lst) for lst in source_lists), default=0)
    for idx in range(max_len):
        for lst in source_lists:
            if idx >= len(lst):
                continue
            cand = lst[idx]
            key = cand.title.lower().strip()
            if not key or key in seen or _is_trailer_or_junk(cand.title):
                continue
            seen.add(key)
            merged.append(cand)
            if len(merged) >= limit:
                return merged
    return merged


async def discover_trending_items(
    settings: Settings, limit: int = 8
) -> list[TrendingCandidate]:
    """Discover top-rated popular Anime, Box Office Movies, Drakor, and Dracin across specialized sites."""
    _ = settings
    per_cat = max(3, (limit // 3) + 2)
    anime_items, movie_items, drakor_items, dracin_items = await asyncio.gather(
        _discover_top_anime_bstation(limit=per_cat),
        _discover_box_office_movies(limit=per_cat),
        _discover_top_drakor(limit=per_cat),
        _discover_top_dracin_donghua(limit=per_cat),
    )
    return _interleave_sources(
        [anime_items, movie_items, drakor_items, dracin_items], limit=limit
    )


def _sync_playlist_count(url: str, max_check: int = 24) -> int:
    """Return number of available playlist items (up to max_check) via yt-dlp flat extract."""
    opts: dict[str, object] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlistend": max_check,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            entries = [e for e in (info or {}).get("entries", []) if e]
            return len(entries)
    except yt_dlp.utils.DownloadError:
        return 0


async def ingest_series_episodes(
    bot: Bot,
    db: Database,
    settings: Settings,
    url: str,
    series_caption: str,
    max_episodes: int = 12,
) -> list[IngestResult]:
    """Ingest all missing episodes (up to max_episodes) for a series playlist cleanly."""
    parsed = parse_movie_metadata(series_caption, None)
    s_name = parsed.series_name or parsed.title
    s_num = parsed.season or 1
    existing_eps = await db.list_series_episodes(s_name)
    have_nums = {(ep.season or 1, ep.episode or 1) for ep in existing_eps}

    avail_count = await asyncio.to_thread(_sync_playlist_count, url, max_episodes)
    total_to_try = max(1, min(max_episodes, avail_count or 1))
    results: list[IngestResult] = []
    for ep_num in range(1, total_to_try + 1):
        if (s_num, ep_num) in have_nums:
            continue
        ep_title = format_episode_title(s_name, s_num, ep_num)
        year_part = f" ({parsed.year})" if parsed.year else ""
        genre_part = parsed.genre or "Anime"
        ep_caption = f"{ep_title}{year_part} | {genre_part} | 720p"
        try:
            res = await ingest_url_to_channel(
                bot=bot,
                db=db,
                settings=settings,
                url=url,
                custom_title=ep_caption,
                preset=settings.default_quality_preset,
                translate_sub=settings.auto_translate_subtitles,
                playlist_item=ep_num,
            )
            results.append(res)
        except (
            RuntimeError,
            OSError,
            ValueError,
            yt_dlp.utils.DownloadError,
            TelegramAPIError,
        ) as exc:
            logger.warning("Episode %s skipped for '%s': %s", ep_num, s_name, exc)
            if "registered users" in str(exc).lower() or "403" in str(exc):
                break
    return results


async def run_trending_sync(
    bot: Bot,
    db: Database,
    settings: Settings,
    limit: int | None = None,
) -> list[IngestResult]:
    """Discover top-rated movies/anime/missing episodes across sites and ingest cleanly."""
    batch_limit = limit or settings.auto_trending_batch
    candidates = await discover_trending_items(settings, limit=batch_limit * 3)
    ingested: list[IngestResult] = []
    for cand in candidates:
        if len(ingested) >= batch_limit:
            break

        parsed = parse_movie_metadata(cand.formatted_caption, None)
        if parsed.content_type == "series" and parsed.series_name:
            if "bilibili.tv/id/play/" in cand.url:
                remaining = batch_limit - len(ingested)
                ep_results = await ingest_series_episodes(
                    bot=bot,
                    db=db,
                    settings=settings,
                    url=cand.url,
                    series_caption=cand.formatted_caption,
                    max_episodes=min(12, remaining + 6),
                )
                ingested.extend(ep_results[:remaining])
            else:
                existing_eps = await db.list_series_episodes(parsed.series_name)
                if not existing_eps:
                    try:
                        res = await ingest_url_to_channel(
                            bot=bot,
                            db=db,
                            settings=settings,
                            url=cand.url,
                            custom_title=cand.formatted_caption,
                            preset=settings.default_quality_preset,
                            translate_sub=settings.auto_translate_subtitles,
                        )
                        ingested.append(res)
                    except (
                        RuntimeError,
                        OSError,
                        ValueError,
                        yt_dlp.utils.DownloadError,
                        TelegramAPIError,
                    ) as exc:
                        logger.warning("Trending ingest skipped for '%s': %s", cand.title, exc)
        else:
            if await db.movie_exists_by_title(cand.title):
                continue
            try:
                res = await ingest_url_to_channel(
                    bot=bot,
                    db=db,
                    settings=settings,
                    url=cand.url,
                    custom_title=cand.formatted_caption,
                    preset=settings.default_quality_preset,
                    translate_sub=settings.auto_translate_subtitles,
                )
                ingested.append(res)
            except (
                RuntimeError,
                OSError,
                ValueError,
                yt_dlp.utils.DownloadError,
                TelegramAPIError,
            ) as exc:
                logger.warning("Trending ingest skipped for '%s': %s", cand.title, exc)
    return ingested
