"""Smart metadata parser for auto-indexing movies and series episodes."""

import os
import re
from dataclasses import dataclass

_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_QUALITY_RE = re.compile(
    r"\b(2160p|4k|1080p|720p|480p|360p|hdrip|web-dl|webrip|bluray)\b", re.IGNORECASE
)
_NOISE_TAGS_RE = re.compile(
    r"\b(x264|x265|hevc|aac|dts|10bit|sub\s*indo|subtitle\s*indonesia|bluray|web-dl|webrip|hdrip|mp4|mkv|avi)\b",
    re.IGNORECASE,
)

# Episode & Season patterns: S01E02, S1 • Eps 02, Season 2 Ep 3, Eps 04, Episode 12, E1 - Title
_SXXEXX_RE = re.compile(
    r"\bS(?:eason\s*)?0*(\d{1,2})\s*[•\-.\s]*E(?:p|ps|pisode)?\s*0*(\d{1,4})\b",
    re.IGNORECASE,
)
_SEASON_ONLY_RE = re.compile(r"\b(?:Season|Musim|S)\s*0*(\d{1,2})\b", re.IGNORECASE)
_EPISODE_WORD_RE = re.compile(
    r"\b(?:Ep|Eps|Episode)\s*[.\-:#]*\s*0*(\d{1,4})\b", re.IGNORECASE
)
_LEADING_E_RE = re.compile(r"^\s*E0*(\d{1,4})\b", re.IGNORECASE)

_SERIES_GENRE_TOKENS = ("series", "anime", "drakor", "dracin", "donghua", "kdrama", "cdrama")


@dataclass(slots=True)
class ParsedMovie:
    """Extracted movie or series episode metadata from caption or filename."""

    title: str
    year: int | None
    genre: str | None
    quality: str | None
    content_type: str = "movie"
    series_name: str | None = None
    season: int | None = None
    episode: int | None = None


def _extract_season_episode(
    title_text: str, file_name: str | None
) -> tuple[int | None, int | None, str]:
    """Return (season, episode, cleaned_series_name) from title_text and optional filename."""
    season: int | None = None
    episode: int | None = None
    cleaned = title_text

    m_se = _SXXEXX_RE.search(cleaned)
    if m_se:
        season = int(m_se.group(1))
        episode = int(m_se.group(2))
        cleaned = cleaned[: m_se.start()] + " " + cleaned[m_se.end() :]
    else:
        m_ep = _EPISODE_WORD_RE.search(cleaned)
        if m_ep:
            episode = int(m_ep.group(1))
            cleaned = cleaned[: m_ep.start()] + " " + cleaned[m_ep.end() :]

        m_s = _SEASON_ONLY_RE.search(cleaned)
        if m_s:
            season = int(m_s.group(1))
            cleaned = cleaned[: m_s.start()] + " " + cleaned[m_s.end() :]

    # Also check downloaded filename (e.g. "E1 - Cruelty [340313].mp4") if episode still missing
    if episode is None and file_name:
        stem = os.path.splitext(os.path.basename(file_name))[0]
        m_fse = _SXXEXX_RE.search(stem)
        if m_fse:
            season = season or int(m_fse.group(1))
            episode = int(m_fse.group(2))
        else:
            m_fep = _EPISODE_WORD_RE.search(stem) or _LEADING_E_RE.search(stem)
            if m_fep:
                episode = int(m_fep.group(1))

    cleaned = re.sub(r"\s*[—–\-•:|]+\s*$", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -—–•:|")
    return season, episode, cleaned


def format_episode_title(series_name: str, season: int, episode: int) -> str:
    """Standardize display title for series episodes: 'Series Name — S1 • Eps 01'."""
    return f"{series_name} — S{season} • Eps {episode:02d}"


def parse_movie_metadata(caption: str | None, file_name: str | None) -> ParsedMovie:
    """Parse title, year, genre, quality, and series/episode structure from caption or filename."""
    raw_caption = (caption or "").strip()
    if raw_caption and "|" in raw_caption:
        first_line = raw_caption.splitlines()[0]
        parts = [p.strip() for p in first_line.split("|")]
        title_part = parts[0]
        genre = parts[1] if len(parts) > 1 and parts[1] else None
        quality = parts[2] if len(parts) > 2 and parts[2] else None
        explicit_type = parts[3].lower() if len(parts) > 3 and parts[3] else ""

        year_match = _YEAR_RE.search(title_part)
        year = int(year_match.group(1)) if year_match else None
        base_title = re.sub(r"\(\s*(19\d{2}|20\d{2})\s*\)", "", title_part).strip()
        if not quality:
            q_match = _QUALITY_RE.search(first_line)
            quality = q_match.group(1).upper() if q_match else None

        season, episode, clean_series = _extract_season_episode(base_title, file_name)
        if season is None:
            m_s = _SEASON_ONLY_RE.search(base_title)
            if m_s:
                season = int(m_s.group(1))
                clean_series = re.sub(
                    r"\s+", " ", _SEASON_ONLY_RE.sub(" ", clean_series)
                ).strip(" -—–•:|")
        genre_lower = (genre or "").lower()
        is_series = (
            explicit_type == "series"
            or (
                explicit_type != "movie"
                and (
                    episode is not None
                    or any(tok in genre_lower for tok in _SERIES_GENRE_TOKENS)
                )
            )
        )

        if is_series:
            s_num = season or 1
            e_num = episode or 1
            s_name = clean_series or base_title or "Untitled Series"
            return ParsedMovie(
                title=format_episode_title(s_name, s_num, e_num),
                year=year,
                genre=genre,
                quality=quality,
                content_type="series",
                series_name=s_name,
                season=s_num,
                episode=e_num,
            )

        return ParsedMovie(
            title=base_title or "Untitled Movie",
            year=year,
            genre=genre,
            quality=quality,
            content_type="movie",
        )

    source = raw_caption or (file_name or "Untitled Movie")
    if not raw_caption and file_name:
        source = os.path.splitext(file_name)[0]

    year_match = _YEAR_RE.search(source)
    year = int(year_match.group(1)) if year_match else None

    q_match = _QUALITY_RE.search(source)
    quality = q_match.group(1).upper() if q_match else None

    cleaned = source.replace(".", " ").replace("_", " ")
    if year_match:
        cleaned = cleaned[: year_match.start()] + " " + cleaned[year_match.end() :]
    cleaned = _QUALITY_RE.sub(" ", cleaned)
    cleaned = _NOISE_TAGS_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[\[\]\(\)]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -")

    season, episode, clean_series = _extract_season_episode(cleaned, file_name)
    if episode is not None and clean_series:
        s_num = season or 1
        return ParsedMovie(
            title=format_episode_title(clean_series, s_num, episode),
            year=year,
            genre="Series",
            quality=quality,
            content_type="series",
            series_name=clean_series,
            season=s_num,
            episode=episode,
        )

    return ParsedMovie(
        title=cleaned or "Untitled Movie",
        year=year,
        genre=None,
        quality=quality,
        content_type="movie",
    )
