"""Automated multi-site high-rated movie, anime, drakor, and dracin discovery pipeline."""

import asyncio
import html
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

import yt_dlp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from app.config import Settings
from app.db.base import Database
from app.services.indexer import format_episode_title, parse_movie_metadata
from app.services.media_pipeline import (
    IngestResult,
    ingest_local_file_to_channel,
    ingest_url_to_channel,
)

logger = logging.getLogger(__name__)

_ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"
_BSTATION_ANIME_URL = "https://www.bilibili.tv/id/anime"
_BSTATION_SEARCH_URL = "https://www.bilibili.tv/id/search-result?q="
_TVMAZE_SHOWS_URL = "https://api.tvmaze.com/shows?page=0"

_ID_SITE_SOURCES: dict[str, tuple[str, tuple[str, ...]]] = {
    "anime": (
        "Anime, Action",
        (
            "https://oploverz.in/",
            "https://kuramanime.dad/",
            "https://nimegami.id/",
            "https://www.animebatch.id/",
            "https://samehadaku.care/",
        ),
    ),
    "drakor": (
        "Drakor, Drama",
        (
            "https://dutamovie21.club/",
            "https://nodrakor.id/",
        ),
    ),
    "film": (
        "Action, Drama",
        (
            "https://idlix.com/",
            "https://lk21.pics/",
            "https://ddlbase.com/",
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


_ARCHIVE_GENRES: tuple[tuple[str, str], ...] = (
    ("action", "Action, Adventure"),
    ("horror", "Horror, Thriller"),
    ("sci-fi", "Sci-Fi, Action"),
    ("thriller", "Thriller, Mystery"),
    ("comedy", "Comedy, Drama"),
    ("documentary", "Documentary"),
    ("animation", "Animation, Family"),
)


async def _discover_archive_movies_by_genre(limit: int = 8) -> list[TrendingCandidate]:
    """Discover full-length public-domain/open movies across 7 genres from Archive.org."""
    candidates: list[TrendingCandidate] = []
    seen: set[str] = set()
    try:
        async with AsyncSession(impersonate="chrome") as session:
            async def _fetch_genre(q_subject: str) -> list[dict[str, object]]:
                url = (
                    "https://archive.org/advancedsearch.php"
                    f"?q=mediatype%3Amovies+AND+subject%3A{q_subject}"
                    "+AND+NOT+collection%3Atrailers"
                    "&fl[]=identifier,title,year&sort[]=downloads+desc&rows=5&output=json"
                )
                try:
                    resp = await session.get(url, timeout=8)
                    if resp.status_code == 200:
                        return list((resp.json().get("response") or {}).get("docs") or [])
                except _NET_ERRS:
                    return []
                return []

            genre_docs = await asyncio.gather(*(_fetch_genre(g) for g, _ in _ARCHIVE_GENRES))
            per_genre_iters = [
                (genre_label, docs) for (_, genre_label), docs in zip(_ARCHIVE_GENRES, genre_docs)
            ]
            max_len = max((len(docs) for _, docs in per_genre_iters), default=0)
            for idx in range(max_len):
                for genre_label, docs in per_genre_iters:
                    if len(candidates) >= limit:
                        return candidates
                    if idx >= len(docs):
                        continue
                    doc = docs[idx]
                    ident = str(doc.get("identifier") or "").strip()
                    raw_title = str(doc.get("title") or "").strip()
                    year = str(doc.get("year") or "").strip()
                    if not ident or not raw_title or _is_trailer_or_junk(raw_title):
                        continue
                    clean_t = _TRAILING_YEAR_RE.sub("", raw_title).strip() or raw_title
                    key = clean_t.lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    year_part = f" ({year})" if year.isdigit() else ""
                    candidates.append(
                        TrendingCandidate(
                            url=f"https://archive.org/details/{ident}",
                            title=clean_t,
                            formatted_caption=f"{clean_t}{year_part} | {genre_label} | 720p",
                        )
                    )
    except _NET_ERRS as exc:
        logger.warning("Archive.org multi-genre discovery failed: %s", exc)
    return candidates


def score_candidate(cand: TrendingCandidate) -> int:
    """Rank candidate quality/completeness so the best source wins when sites overlap."""
    score = 0
    cap = cand.formatted_caption.lower()
    url = cand.url.lower()
    if "sub indo" in cap or "dub indo" in cap:
        score += 40
    if "oploverz" in url or ".mp4" in url or "r2.cloudflarestorage.com" in url:
        score += 30
    elif "archive.org/details/" in url:
        score += 20
    elif "bilibili.tv/id/play/" in url:
        score += 10
    elif "dailymotion.com" in url:
        score += 5
    if "1080p" in cap:
        score += 20
    elif "720p" in cap:
        score += 10
    return score


def _interleave_sources(
    source_lists: list[list[TrendingCandidate]], limit: int
) -> list[TrendingCandidate]:
    """Compare duplicate titles across sites (keep highest-scoring) and interleave categories."""
    best_by_key: dict[str, TrendingCandidate] = {}
    for lst in source_lists:
        for cand in lst:
            key = _TRAILING_YEAR_RE.sub("", cand.title).strip().lower()
            if not key or _is_trailer_or_junk(cand.title):
                continue
            prev = best_by_key.get(key)
            if prev is None or score_candidate(cand) > score_candidate(prev):
                best_by_key[key] = cand

    merged: list[TrendingCandidate] = []
    used: set[str] = set()
    max_len = max((len(lst) for lst in source_lists), default=0)
    for idx in range(max_len):
        for lst in source_lists:
            if idx >= len(lst):
                continue
            key = _TRAILING_YEAR_RE.sub("", lst[idx].title).strip().lower()
            if not key or key in used or key not in best_by_key:
                continue
            used.add(key)
            merged.append(best_by_key[key])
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


_PROWLARR_SEED_QUERIES: tuple[tuple[str, str, str], ...] = (
    ("film", "2000", "Dune Part Two"),
    ("film", "2000", "Deadpool Wolverine"),
    ("film", "2000", "Exhuma"),
    ("film", "2000", "John Wick Chapter 4"),
    ("film", "2000", "Train to Busan"),
    ("film", "2000", "Oppenheimer"),
    ("anime", "5070", "Solo Leveling"),
    ("drakor", "5000", "Korean 1080p"),
)
_JUNK_RELEASE_RE = re.compile(
    r"\b(?:cam|camrip|hdcam|telesync|hdts|sample|not the|real story)\b|\.exe\b",
    re.IGNORECASE,
)


async def _fetch_live_viral_titles(session: AsyncSession) -> list[tuple[str, str, str]]:
    """Fetch real-time viral Movies (Apple iTunes Top), Drakor (TVMaze KR), and Anime (AniList)."""
    viral: list[tuple[str, str, str]] = []
    # 1. Apple iTunes Top Movies (live global chart)
    try:
        r_it = await session.get(
            "https://itunes.apple.com/us/rss/topmovies/limit=10/json", timeout=7
        )
        if r_it.status_code == 200:
            payload = r_it.json()
            entries = (
                (payload.get("feed") or {}).get("entry") or []
                if isinstance(payload, dict)
                else []
            )
            for entry in entries[:6]:
                name = str(((entry.get("im:name") or {}).get("label")) or "").strip()
                clean = _TRAILING_YEAR_RE.sub("", name).strip()
                if clean:
                    viral.append(("film", "2000", clean))
    except _NET_ERRS:
        pass

    # 2. TVMaze Live KR Schedule (trending airing K-Drama)
    try:
        r_tv = await session.get("https://api.tvmaze.com/schedule?country=KR", timeout=7)
        if r_tv.status_code == 200 and isinstance(r_tv.json(), list):
            seen_tv: set[str] = set()
            for ep in r_tv.json():
                if not isinstance(ep, dict):
                    continue
                name = str(((ep.get("show") or {}).get("name")) or "").strip()
                if name and name.lower() not in seen_tv:
                    seen_tv.add(name.lower())
                    viral.append(("drakor", "5000", name))
                    if len(seen_tv) >= 4:
                        break
    except _NET_ERRS:
        pass

    # 3. AniList Live Trending Anime
    try:
        r_al = await session.post(
            _ANILIST_GRAPHQL_URL,
            json={
                "query": "{ Page(perPage: 6) { media(type: ANIME, sort: TRENDING_DESC) { title { english romaji } } } }"
            },
            timeout=7,
        )
        if r_al.status_code == 200 and isinstance(r_al.json(), dict):
            media = ((r_al.json().get("data") or {}).get("Page") or {}).get("media") or []
            for m in media[:4]:
                t_obj = m.get("title") or {}
                name = str(t_obj.get("english") or t_obj.get("romaji") or "").strip()
                if name:
                    viral.append(("anime", "5070", name))
    except _NET_ERRS:
        pass
    return viral


async def _seed_prowlarr_popular_catalog(
    db: Database, settings: Settings, max_queue: int = 6
) -> int:
    """Proactively queue live-viral + well-seeded modern Movies/Anime/Drakor via Prowlarr."""
    if not settings.enable_prowlarr_sync or not settings.prowlarr_api_key or not settings.prowlarr_url:
        return 0
    base = settings.prowlarr_url.rstrip("/")
    qbit = settings.qbittorrent_url.rstrip("/")
    queued = 0
    try:
        async with AsyncSession(impersonate="chrome") as session:
            existing_names: list[str] = []
            layarkita_count = 0
            ex_resp = await session.get(f"{qbit}/api/v2/torrents/info", timeout=8)
            if ex_resp.status_code == 200:
                for t in ex_resp.json():
                    t_name = str(t.get("name") or "")
                    existing_names.append(t_name.lower())
                    if str(t.get("category") or "").startswith("layarkita_"):
                        layarkita_count += 1
            if layarkita_count >= 12:
                return 0

            viral_queries = await _fetch_live_viral_titles(session)
            all_queries = viral_queries + list(_PROWLARR_SEED_QUERIES)
            if not settings.telegram_api_base:
                # Without 2GB Local Bot API, prioritize 20-45m Anime/Drakor episodes that fit 48MB cleanly.
                all_queries = [q for q in all_queries if q[0] in ("anime", "drakor")] + [
                    q for q in all_queries if q[0] == "film"
                ]
            for cat_label, cat_id, query in all_queries:
                if queued >= max_queue:
                    break
                resp = await session.get(
                    f"{base}/api/v1/search?query={quote_plus(query)}&categories={cat_id}&type=search",
                    headers={"X-Api-Key": settings.prowlarr_api_key},
                    timeout=15,
                )
                if resp.status_code != 200:
                    continue
                is_generic_query = query.lower().endswith(("1080p", "720p"))
                items = [
                    it
                    for it in resp.json()
                    if int(it.get("seeders") or 0) >= 15
                    and 60_000_000 <= int(it.get("size") or 0) <= 1_500_000_000
                    and not _JUNK_RELEASE_RE.search(str(it.get("title") or ""))
                    and (is_generic_query or _title_matches_query(str(it.get("title") or ""), query))
                ]
                items.sort(key=lambda x: int(x.get("seeders") or 0), reverse=True)
                for it in items:
                    if queued >= max_queue:
                        break
                    raw_t = str(it.get("title") or "").strip()
                    dl_url = it.get("magnetUrl") or it.get("downloadUrl")
                    if not raw_t or not dl_url:
                        continue
                    clean_t = parse_movie_metadata(raw_t, None).title
                    if any(clean_t.lower() in ex for ex in existing_names):
                        continue
                    if await db.movie_exists_by_title(clean_t):
                        continue
                    add_resp = await session.post(
                        f"{qbit}/api/v2/torrents/add",
                        data={
                            "urls": str(dl_url),
                            "savepath": f"/home/aby/Unduhan/Layarkita_Sync/{cat_label}",
                            "category": f"layarkita_{cat_label}",
                        },
                        timeout=10,
                    )
                    if add_resp.status_code == 200:
                        existing_names.append(raw_t.lower())
                        queued += 1
                        break  # 1 per category query per pass for balanced genres
    except _NET_ERRS as exc:
        logger.debug("Prowlarr popular catalog seed skipped: %s", exc)
    return queued


async def _fetch_site_titles(session: AsyncSession, site_url: str, per_site: int = 5) -> list[str]:
    """Fetch a single mirror homepage and extract candidate titles."""
    try:
        resp = await session.get(site_url, timeout=8, allow_redirects=True)
        if resp.status_code == 200 and len(resp.text) > 3000:
            return extract_titles_from_id_html(resp.text, limit=per_site)
    except _NET_ERRS:
        return []
    return []


async def _discover_from_id_sites(
    settings: Settings, limit: int = 6
) -> list[TrendingCandidate]:
    """Discover latest titles from all live Anime/Drama/Film mirrors concurrently."""
    if not settings.enable_id_site_sync:
        return []
    candidates: list[TrendingCandidate] = []
    seen: set[str] = set()
    try:
        async with AsyncSession(impersonate="chrome") as session:
            for category, (genre_str, urls) in _ID_SITE_SOURCES.items():
                if len(candidates) >= limit:
                    break
                per_site_lists = await asyncio.gather(
                    *(_fetch_site_titles(session, site_url, per_site=5) for site_url in urls)
                )
                # Round-robin across all live sites in this category so no single site dominates.
                extracted_titles: list[str] = []
                max_len = max((len(lst) for lst in per_site_lists), default=0)
                for idx in range(max_len):
                    for lst in per_site_lists:
                        if idx < len(lst):
                            extracted_titles.append(lst[idx])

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


async def _discover_oploverz_direct(limit: int = 6) -> list[TrendingCandidate]:
    """Discover ongoing Sub Indo anime series from Oploverz (ordered 1..N ingestion)."""
    candidates: list[TrendingCandidate] = []
    seen: set[str] = set()
    try:
        async with AsyncSession(impersonate="chrome") as session:
            home = await session.get("https://oploverz.mov/", timeout=10, allow_redirects=True)
            if home.status_code != 200:
                return []
            base_url = f"{home.url.split('/series/')[0].rstrip('/')}"
            if "://" not in base_url:
                base_url = "https://oploverz.xin"
            matches = re.findall(
                r'(https?://[^"\'\s<>]+)?(/series/([^/"\'\s<>]+)/episode/\d+)',
                home.text,
                re.IGNORECASE,
            )
            for host_part, _ep_path, raw_slug in matches:
                if len(candidates) >= limit:
                    break
                series_title = raw_slug.replace("-", " ").title()
                key = series_title.lower()
                if key in seen:
                    continue
                seen.add(key)
                origin = host_part.rstrip("/") if host_part else base_url
                series_url = f"{origin}/series/{raw_slug}"
                candidates.append(
                    TrendingCandidate(
                        url=series_url,
                        title=series_title,
                        formatted_caption=f"{series_title} | Anime, Sub Indo | 720p",
                    )
                )
    except _NET_ERRS as exc:
        logger.debug("Oploverz direct discovery skipped: %s", exc)
    return candidates


async def ingest_oploverz_series(
    bot: Bot,
    db: Database,
    settings: Settings,
    series_url: str,
    series_caption: str,
    max_episodes: int = 12,
) -> list[IngestResult]:
    """Fetch all episodes 1..N from an Oploverz series page and ingest strictly in order."""
    parsed = parse_movie_metadata(series_caption, None)
    s_name = parsed.series_name or parsed.title
    s_num = parsed.season or 1
    existing_eps = await db.list_series_episodes(s_name)
    if s_num > 1 and not any((ep.season or 1) == 1 for ep in existing_eps):
        logger.info("Skipping '%s' S%s because S1 is not in DB yet.", s_name, s_num)
        return []
    have_nums = {(ep.season or 1, ep.episode or 1) for ep in existing_eps}
    results: list[IngestResult] = []
    slug = series_url.rstrip("/").rsplit("/", 1)[-1]

    try:
        async with AsyncSession(impersonate="chrome") as session:
            sr = await session.get(series_url, timeout=10, allow_redirects=True)
            if sr.status_code != 200:
                return []
            ep_nums = sorted(
                {int(n) for n in re.findall(rf"/series/{re.escape(slug)}/episode/(\d+)", sr.text)}
            )
            origin = "/".join(sr.url.split("/")[:3])
            for ep_num in ep_nums:
                if len(results) >= max_episodes:
                    break
                if (s_num, ep_num) in have_nums:
                    continue
                if ep_num > 1 and (s_num, ep_num - 1) not in have_nums:
                    logger.info(
                        "Stopping '%s' at ep %s because ep %s is missing (no gaps).",
                        s_name,
                        ep_num,
                        ep_num - 1,
                    )
                    break
                ep_url = f"{origin}/series/{slug}/episode/{ep_num}"
                ep_resp = await session.get(ep_url, timeout=10)
                if ep_resp.status_code != 200:
                    break
                embeds = re.findall(
                    r"https?://filedon\.co/embed/[A-Za-z0-9_-]+", ep_resp.text, re.IGNORECASE
                )
                if not embeds:
                    break
                f_resp = await session.get(embeds[0], timeout=10, headers={"Referer": ep_url})
                if f_resp.status_code != 200:
                    break
                unescaped = html.unescape(f_resp.text).replace("\\/", "/")
                mp4s = re.findall(
                    r'https?://[^"\'\s<>\\]+\.mp4[^"\'\s<>\\]*', unescaped, re.IGNORECASE
                )
                if not mp4s:
                    break
                ep_title = format_episode_title(s_name, s_num, ep_num)
                ep_caption = f"{ep_title} | Anime, Sub Indo | 720p"
                try:
                    res = await ingest_url_to_channel(
                        bot=bot,
                        db=db,
                        settings=settings,
                        url=mp4s[0],
                        custom_title=ep_caption,
                        preset=settings.default_quality_preset,
                        translate_sub=False,
                    )
                    results.append(res)
                    have_nums.add((s_num, ep_num))
                except (
                    RuntimeError,
                    OSError,
                    ValueError,
                    yt_dlp.utils.DownloadError,
                    TelegramAPIError,
                ) as exc:
                    logger.warning("Oploverz ep %s stopped for '%s': %s", ep_num, s_name, exc)
                    break
    except _NET_ERRS as exc:
        logger.warning("Oploverz series fetch failed (%s): %s", s_name, exc)
    return results


async def discover_trending_items(
    settings: Settings, limit: int = 8
) -> list[TrendingCandidate]:
    """Discover top-rated popular Anime, Multi-Genre Movies, Drakor, and Dracin across specialized sites."""
    per_cat = max(4, (limit // 3) + 2)
    (
        oploverz_items,
        archive_items,
        id_site_items,
        drakor_items,
        dracin_items,
        anime_items,
        movie_items,
    ) = await asyncio.gather(
        _discover_oploverz_direct(limit=per_cat),
        _discover_archive_movies_by_genre(limit=per_cat),
        _discover_from_id_sites(settings, limit=per_cat),
        _discover_top_drakor(limit=per_cat),
        _discover_top_dracin_donghua(limit=per_cat),
        _discover_top_anime_bstation(limit=per_cat),
        _discover_box_office_movies(limit=per_cat),
    )
    return _interleave_sources(
        [
            oploverz_items,
            archive_items,
            id_site_items,
            drakor_items,
            dracin_items,
            anime_items,
            movie_items,
        ],
        limit=limit,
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
            # Stop sequentially so series never leaves missing-episode gaps
            break
    return results


_RELEASE_JUNK_RE = re.compile(
    r"\[[^\]]*\]|\((?:1080p|720p|480p|2160p|4k)\)"
    r"|\b(?:1080p|720p|480p|2160p|4k|webrip|web-dl|brrip|bluray|bdrip|hdrip|hdcam|camrip|"
    r"x264|x265|h264|h265|hevc|av1|aac|dd5\.1|ddp5\.1|10bit|ds4k|yify|yts|esub|hindi|eng)\b.*",
    re.IGNORECASE,
)


def _clean_release_title(raw_stem: str) -> str:
    """Turn a torrent filename stem into a clean 'Movie Title (Year)' display string."""
    s = re.sub(r"\[[^\]]*\]", " ", raw_stem)
    s = s.replace(".", " ").replace("_", " ")
    s = _RELEASE_JUNK_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip(" -")
    year_m = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    if year_m:
        yr = year_m.group(1)
        base = re.sub(rf"\b{yr}\b", "", s).strip(" -()")
        return f"{base} ({yr})" if base else s
    return s or raw_stem


async def ingest_completed_qbit_downloads(
    bot: Bot,
    db: Database,
    settings: Settings,
    limit: int = 4,
) -> list[IngestResult]:
    """Ingest completed Layarkita_Sync torrents from qBittorrent into Telegram channels."""
    if not settings.enable_prowlarr_sync or not settings.qbittorrent_url:
        return []
    qbit = settings.qbittorrent_url.rstrip("/")
    ingested: list[IngestResult] = []
    video_exts = {".mp4", ".mkv", ".avi", ".mov", ".webm"}
    try:
        async with AsyncSession(impersonate="chrome") as session:
            resp = await session.get(f"{qbit}/api/v2/torrents/info", timeout=10)
            if resp.status_code != 200:
                return []
            torrents = [
                t
                for t in resp.json()
                if str(t.get("category") or "").startswith("layarkita_")
                and float(t.get("progress") or 0) >= 1.0
            ]
            for tor in torrents[:limit]:
                t_name_l = str(tor.get("name") or "").lower()
                thash = str(tor.get("hash") or "")
                if any(b in t_name_l for b in ("camrip", "hdcam", "telesync", "360p")):
                    if thash:
                        await session.post(
                            f"{qbit}/api/v2/torrents/delete",
                            data={"hashes": thash, "deleteFiles": "true"},
                            timeout=10,
                        )
                    continue
                cpath = Path(str(tor.get("content_path") or ""))
                cat = str(tor.get("category") or "").replace("layarkita_", "").title() or "Action"
                vid_files = (
                    [cpath]
                    if cpath.is_file() and cpath.suffix.lower() in video_exts
                    else sorted(
                        p for p in cpath.rglob("*") if p.is_file() and p.suffix.lower() in video_exts
                    )
                    if cpath.is_dir()
                    else []
                )
                uploaded_for_tor = 0
                too_long_for_tor = False
                for vf in vid_files[:2]:
                    try:
                        clean_t = _clean_release_title(vf.stem)
                        res = await ingest_local_file_to_channel(
                            bot=bot,
                            db=db,
                            settings=settings,
                            file_path=vf,
                            custom_title=f"{clean_t} | {cat} | 720p",
                            preset=settings.default_quality_preset,
                            translate_sub=settings.auto_translate_subtitles,
                        )
                        ingested.append(res)
                        uploaded_for_tor += 1
                    except (RuntimeError, OSError, ValueError, TelegramAPIError) as exc:
                        logger.warning("qBittorrent file ingest skipped (%s): %s", vf.name, exc)
                        if "terlalu panjang" in str(exc).lower():
                            too_long_for_tor = True
                if thash and uploaded_for_tor > 0:
                    await session.post(
                        f"{qbit}/api/v2/torrents/delete",
                        data={"hashes": thash, "deleteFiles": "true"},
                        timeout=10,
                    )
                elif thash and too_long_for_tor:
                    await session.post(
                        f"{qbit}/api/v2/torrents/createCategory",
                        data={"category": "deferred_2gb", "savePath": ""},
                        timeout=5,
                    )
                    await session.post(
                        f"{qbit}/api/v2/torrents/setCategory",
                        data={"hashes": thash, "category": "deferred_2gb"},
                        timeout=10,
                    )
    except _NET_ERRS as exc:
        logger.debug("qBittorrent sync check skipped: %s", exc)
    return ingested


async def run_trending_sync(
    bot: Bot,
    db: Database,
    settings: Settings,
    limit: int | None = None,
) -> list[IngestResult]:
    """Discover top-rated movies/anime/missing episodes across sites and ingest cleanly."""
    batch_limit = limit or settings.auto_trending_batch
    ingested: list[IngestResult] = []
    # Ingest completed Prowlarr/qBittorrent movies first so queued downloads enter Telegram right away.
    qbit_res = await ingest_completed_qbit_downloads(
        bot, db, settings, limit=min(batch_limit, 4)
    )
    ingested.extend(qbit_res)
    # Keep qBittorrent stocked with well-seeded 2025/2026 Movies, Anime, and Drakor via Prowlarr.
    await _seed_prowlarr_popular_catalog(db, settings, max_queue=4)
    if len(ingested) >= batch_limit:
        return ingested
    candidates = await discover_trending_items(settings, limit=(batch_limit - len(ingested)) * 3)
    for cand in candidates:
        if len(ingested) >= batch_limit:
            break

        parsed = parse_movie_metadata(cand.formatted_caption, None)
        if "/series/" in cand.url and ("oploverz" in cand.url or "sub indo" in cand.formatted_caption.lower()):
            remaining = batch_limit - len(ingested)
            ep_results = await ingest_oploverz_series(
                bot=bot,
                db=db,
                settings=settings,
                series_url=cand.url,
                series_caption=cand.formatted_caption,
                max_episodes=remaining,
            )
            ingested.extend(ep_results[:remaining])
        elif parsed.content_type == "series" and parsed.series_name:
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


async def fulfill_user_request(
    bot: Bot,
    db: Database,
    settings: Settings,
    chat_id: int,
    query: str,
) -> bool:
    """Attempt on-demand discovery & upload for /request <title>, notifying user when ready."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    clean_q = query.strip()
    if len(clean_q) < 2:
        return False
    try:
        async with AsyncSession(impersonate="chrome") as session:
            b_url = await _find_verified_bstation_url(session, clean_q)
            if b_url:
                try:
                    res = await ingest_url_to_channel(
                        bot=bot,
                        db=db,
                        settings=settings,
                        url=b_url,
                        custom_title=f"{clean_q} | Series, Sub Indo | 720p",
                        preset=settings.default_quality_preset,
                        translate_sub=settings.auto_translate_subtitles,
                        playlist_item=1,
                    )
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text=f"▶️ Tonton {res.title[:32]}",
                                    callback_data=f"w:{res.movie_id}",
                                )
                            ]
                        ]
                    )
                    await bot.send_message(
                        chat_id=chat_id,
                        text=f"✅ Permintaan <b>{html.escape(clean_q)}</b> sudah siap untuk di-stream!",
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
                    return True
                except (
                    RuntimeError,
                    OSError,
                    ValueError,
                    yt_dlp.utils.DownloadError,
                    TelegramAPIError,
                ) as exc:
                    logger.warning("On-demand Bstation fulfill failed for '%s': %s", clean_q, exc)

            if settings.enable_prowlarr_sync and settings.prowlarr_api_key:
                queued = await _queue_prowlarr_torrent(session, settings, clean_q, "film")
                if queued:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"⏳ <b>{html.escape(clean_q)}</b> masuk antrean unduhan otomatis. "
                            "Silakan cek menu /cari beberapa menit lagi."
                        ),
                        parse_mode="HTML",
                    )
                    return True
    except _NET_ERRS as exc:
        logger.debug("On-demand fulfill lookup failed for '%s': %s", clean_q, exc)
    return False
