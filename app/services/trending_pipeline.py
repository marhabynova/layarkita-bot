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
_TVMAZE_SHOWS_URL = "https://api.tvmaze.com/shows?page=0"

_ID_SITE_SOURCES: dict[str, tuple[str, tuple[str, ...]]] = {
    "anime": (
        "Anime, Action",
        (
            "https://v21.kuramanime.how/",
            "https://oploverz.mov/",
            "https://nimegami.id/",
            "https://www.animebatch.id/",
            "https://samehadaku.email/",
            "https://otakudesu.cam/",
        ),
    ),
    "drakor": (
        "Drakor, Drama",
        (
            "https://nodrakor.id/",
            "https://dutamovie21.club/",
            "https://z4.idlixku.com/",
        ),
    ),
    "film": (
        "Action, Drama",
        (
            "https://z4.idlixku.com/",
            "https://layarlk21.xyz/",
            "https://lk21.pics/",
            "https://filmapik.tv/",
        ),
    ),
}

_EPISODE_SUFFIX_RE = re.compile(
    r"\s*(?:episode|eps?|ep)\s*\d+.*$|\s*sub\s*indo.*$|\s*subtitle\s*indonesia.*$|\s*batch.*$",
    re.IGNORECASE,
)
_SITE_NOISE_WORDS: tuple[str, ...] = (
    "kuramanime",
    "oploverz",
    "otakudesu",
    "samehadaku",
    "animebatch",
    "nimegami",
    "anoboy",
    "idlix",
    "layarkaca",
    "lk21",
    "rebahin",
    "nodrakor",
    "drakorindo",
    "dutamovie",
    "filmapik",
    "ganool",
    "pusatfilm",
    "dunia21",
    "cinema21",
    "bioskopkeren",
    "home",
    "daftar",
    "jadwal",
    "genre",
    "request",
    "dmca",
    "privacy",
    "login",
    "register",
    "slot",
    "gacor",
    "togel",
    "casino",
    "judi",
    "venusbet",
)

# High-demand blockbuster seeds combined with live scraped charts
_TOP_BOX_OFFICE_SEEDS: tuple[tuple[str, str], ...] = (
    ("The Roundup Punishment", "Action, Crime"),
    ("Ip Man", "Action, Martial Arts"),
    ("John Wick", "Action, Thriller"),
    ("The Raid", "Action, Crime"),
    ("Extraction", "Action, Thriller"),
    ("Exhuma", "Horror, Mystery"),
    ("Train to Busan", "Horror, Action"),
    ("Incantation", "Horror, Mystery"),
    ("Deadpool", "Comedy, Action"),
    ("Extreme Job", "Comedy, Crime"),
    ("Your Name", "Romance, Anime"),
    ("20th Century Girl", "Romance, Drama"),
    ("Interstellar", "Sci-Fi, Drama"),
    ("Dune", "Sci-Fi, Adventure"),
    ("Godzilla", "Sci-Fi, Action"),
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
    ("All of Us Are Dead", "Drakor, Horror"),
    ("Weak Hero Class 1", "Drakor, Action"),
)

_TOP_DRACIN_DONGHUA_SEEDS: tuple[tuple[str, str], ...] = (
    ("Battle Through the Heavens", "Donghua, Action"),
    ("Soul Land", "Donghua, Fantasy"),
    ("Perfect World", "Donghua, Action"),
    ("A Mortal's Journey", "Donghua, Adventure"),
    ("Renegade Immortal", "Donghua, Action"),
    ("Hidden Love", "Dracin, Romance"),
    ("Till the End of the Moon", "Dracin, Fantasy"),
    ("Love Between Fairy and Devil", "Dracin, Romance"),
    ("The Untamed", "Dracin, Fantasy"),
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


def _sync_verify_bstation_title(url: str, expected_title: str) -> bool:
    """Confirm the Bstation show/playlist real title actually matches expected_title."""
    opts: dict[str, object] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlistend": 1,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            real_title = str((info or {}).get("title") or "").strip()
            return bool(real_title and _title_matches_query(real_title, expected_title))
    except yt_dlp.utils.DownloadError:
        return False


async def _find_verified_bstation_url(session: AsyncSession, query: str) -> str | None:
    """Search Bstation and return /id/play/<id> only if real series title matches query."""
    try:
        resp = await session.get(f"{_BSTATION_SEARCH_URL}{quote_plus(query)}", timeout=8)
        if resp.status_code != 200:
            return None
        pids = list(dict.fromkeys(re.findall(r"/id/play/(\d+)", resp.text)))[:3]
        for pid in pids:
            candidate_url = f"https://www.bilibili.tv/id/play/{pid}"
            if await asyncio.to_thread(_sync_verify_bstation_title, candidate_url, query):
                return candidate_url
    except _NET_ERRS as exc:
        logger.debug("Bstation verified search failed for %s: %s", query, exc)
    return None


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

            # Resolve top anime titles to verified Bstation (/id/play/<id>) streams
            for name, year, genre_str in anime_targets:
                if len(candidates) >= limit:
                    break
                key = name.lower()
                if key in seen:
                    continue
                verified_url = await _find_verified_bstation_url(session, name)
                if not verified_url:
                    continue
                seen.add(key)
                year_part = f" ({year})" if year.isdigit() else ""
                candidates.append(
                    TrendingCandidate(
                        url=verified_url,
                        title=name,
                        formatted_caption=f"{name}{year_part} | {genre_str} | 1080p",
                    )
                )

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
    """Discover high-rated movies/OVA on Bstation only when title strictly matches."""
    candidates: list[TrendingCandidate] = []
    seen: set[str] = set()
    try:
        async with AsyncSession(impersonate="chrome") as session:
            for movie_name, genre_str in _TOP_BOX_OFFICE_SEEDS:
                if len(candidates) >= limit:
                    break
                if movie_name.lower() in seen:
                    continue
                verified_url = await _find_verified_bstation_url(session, movie_name)
                if not verified_url:
                    continue
                clean_t = _TRAILING_YEAR_RE.sub("", movie_name).strip() or movie_name
                seen.add(clean_t.lower())
                candidates.append(
                    TrendingCandidate(
                        url=verified_url,
                        title=clean_t,
                        formatted_caption=f"{clean_t} | {genre_str} | 720p",
                    )
                )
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

                # 1) Try verified official Bstation series play ID first
                resolved_url = await _find_verified_bstation_url(session, drama_name)

                # 2) Dailymotion fallback only if duration fits crisp 50MB Bot API (<38m)
                if not resolved_url:
                    q = quote_plus(f"{drama_name} ep 1 sub indo")
                    dm_url = (
                        "https://api.dailymotion.com/videos"
                        f"?search={q}&sort=relevance"
                        "&longer_than=20&shorter_than=38"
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
                resolved_url = await _find_verified_bstation_url(session, title_name)

                if not resolved_url:
                    q = quote_plus(f"{title_name} sub indo")
                    dm_url = (
                        "https://api.dailymotion.com/videos"
                        f"?search={q}&sort=relevance"
                        "&longer_than=18&shorter_than=38"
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


def extract_titles_from_id_html(raw_html: str, limit: int = 12) -> list[str]:
    """Extract clean Anime/Drama/Film titles from Indonesian streaming/index HTML."""
    candidates: list[str] = []
    seen: set[str] = set()
    patterns = (
        re.compile(r'<h[234][^>]*class="[^"]*(?:title|entry-title|judul)[^"]*"[^>]*>(?:<a[^>]*>)?([^<]{3,90})', re.IGNORECASE),
        re.compile(r'<a[^>]+title="([^"]{3,90})"[^>]*href="https?://[^"]+"', re.IGNORECASE),
        re.compile(r'<h[234][^>]*>\s*<a[^>]+>([^<]{3,90})</a>', re.IGNORECASE),
    )
    for pat in patterns:
        for raw_t in pat.findall(raw_html):
            clean = html.unescape(re.sub(r"<[^>]+>", "", raw_t)).strip()
            clean = _EPISODE_SUFFIX_RE.sub("", clean).strip(" -:|[]")
            clean = _TRAILING_YEAR_RE.sub("", clean).strip()
            lower = clean.lower()
            if (
                len(clean) < 3
                or len(clean) > 75
                or lower in seen
                or _is_trailer_or_junk(clean)
                or any(noise in lower for noise in _SITE_NOISE_WORDS)
            ):
                continue
            seen.add(lower)
            candidates.append(clean)
            if len(candidates) >= limit:
                return candidates
    return candidates


async def _find_dailymotion_url(session: AsyncSession, query: str) -> str | None:
    """Search Dailymotion for full episodes (<38m) matching query."""
    q = quote_plus(f"{query} sub indo")
    dm_url = (
        "https://api.dailymotion.com/videos"
        f"?search={q}&sort=relevance&longer_than=18&shorter_than=38"
        "&limit=5&fields=id,title,duration,url"
    )
    try:
        d_resp = await session.get(dm_url, timeout=8)
        if d_resp.status_code != 200:
            return None
        for item in d_resp.json().get("list") or []:
            vt = str(item.get("title") or "").strip()
            vu = str(item.get("url") or "").strip()
            dur = item.get("duration")
            if vt and vu and not _is_trailer_or_junk(vt, dur) and _title_matches_query(vt, query):
                return vu
    except _NET_ERRS:
        return None
    return None


async def _queue_prowlarr_torrent(
    session: AsyncSession, settings: Settings, title: str, category: str
) -> bool:
    """Search Prowlarr (nyaa.si/1337x) and queue small seeded release in qBittorrent."""
    if not settings.enable_prowlarr_sync or not settings.prowlarr_api_key or not settings.prowlarr_url:
        return False
    base = settings.prowlarr_url.rstrip("/")
    qbit = settings.qbittorrent_url.rstrip("/")
    try:
        # Dedup against existing qBittorrent torrents
        existing_resp = await session.get(f"{qbit}/api/v2/torrents/info", timeout=8)
        if existing_resp.status_code == 200:
            for existing in existing_resp.json():
                if _title_matches_query(str(existing.get("name") or ""), title):
                    return False

        resp = await session.get(
            f"{base}/api/v1/search?query={quote_plus(title)}&type=search",
            headers={"X-Api-Key": settings.prowlarr_api_key},
            timeout=15,
        )
        if resp.status_code != 200:
            return False
        items = resp.json()
        seeded = [
            it
            for it in items
            if int(it.get("seeders") or 0) > 0
            and 10_000_000 <= int(it.get("size") or 0) <= 1_500_000_000
            and _title_matches_query(str(it.get("title") or ""), title)
        ]
        if not seeded:
            return False
        seeded.sort(key=lambda x: int(x.get("seeders") or 0), reverse=True)
        dl_url = seeded[0].get("magnetUrl") or seeded[0].get("downloadUrl")
        if not dl_url:
            return False
        q_resp = await session.post(
            f"{qbit}/api/v2/torrents/add",
            data={
                "urls": str(dl_url),
                "savepath": f"/home/aby/Unduhan/Layarkita_Sync/{category}",
                "category": f"layarkita_{category}",
            },
            timeout=10,
        )
        return q_resp.status_code == 200
    except _NET_ERRS as exc:
        logger.debug("Prowlarr sync skipped for '%s': %s", title, exc)
        return False


async def _discover_from_id_sites(
    settings: Settings, limit: int = 6
) -> list[TrendingCandidate]:
    """Discover latest titles from live Anime/Drama/Film mirrors and resolve playable streams."""
    if not settings.enable_id_site_sync:
        return []
    candidates: list[TrendingCandidate] = []
    seen: set[str] = set()
    try:
        async with AsyncSession(impersonate="chrome") as session:
            for category, (genre_str, urls) in _ID_SITE_SOURCES.items():
                if len(candidates) >= limit:
                    break
                extracted_titles: list[str] = []
                for site_url in urls:
                    try:
                        resp = await session.get(site_url, timeout=8, allow_redirects=True)
                        if resp.status_code == 200 and len(resp.text) > 5000:
                            found = extract_titles_from_id_html(resp.text, limit=8)
                            extracted_titles.extend(found)
                            if len(extracted_titles) >= 8:
                                break
                    except _NET_ERRS:
                        continue

                for title in extracted_titles:
                    if len(candidates) >= limit:
                        break
                    key = title.lower()
                    if key in seen:
                        continue
                    resolved = await _find_verified_bstation_url(session, title)
                    if not resolved and category in ("drakor", "anime"):
                        resolved = await _find_dailymotion_url(session, title)
                    if resolved:
                        seen.add(key)
                        candidates.append(
                            TrendingCandidate(
                                url=resolved,
                                title=title,
                                formatted_caption=f"{title} | {genre_str} | 720p",
                            )
                        )
                    else:
                        await _queue_prowlarr_torrent(session, settings, title, category)
    except _NET_ERRS as exc:
        logger.warning("Indonesian site discovery failed: %s", exc)
    return candidates


async def discover_trending_items(
    settings: Settings, limit: int = 8
) -> list[TrendingCandidate]:
    """Discover top-rated popular Anime, Box Office Movies, Drakor, and Dracin across specialized sites."""
    per_cat = max(3, (limit // 3) + 2)
    anime_items, movie_items, drakor_items, dracin_items, id_site_items = await asyncio.gather(
        _discover_top_anime_bstation(limit=per_cat),
        _discover_box_office_movies(limit=per_cat),
        _discover_top_drakor(limit=per_cat),
        _discover_top_dracin_donghua(limit=per_cat),
        _discover_from_id_sites(settings, limit=per_cat),
    )
    return _interleave_sources(
        [id_site_items, anime_items, movie_items, drakor_items, dracin_items], limit=limit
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
                    max_episodes=min(3, remaining),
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
            if await db.movie_exists_by_title(cand.title) or await db.list_series_episodes(cand.title):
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
