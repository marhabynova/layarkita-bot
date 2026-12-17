"""yt-dlp download, subtitle translation, ffmpeg quality enhancement, and channel upload."""

import asyncio
import ipaddress
import json
import logging
import re
import shutil
import socket
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from aiogram import Bot
from aiogram.types import FSInputFile
from curl_cffi import requests as creq
from curl_cffi.requests.exceptions import RequestException

from app.config import Settings
from app.db.base import Database
from app.services.ai_dub_sub import apply_ai_dub_to_video, generate_srt_from_video
from app.services.indexer import parse_movie_metadata
from app.services.translator import translate_subtitle_file

logger = logging.getLogger(__name__)

_DUB_INDO_RE = re.compile(r"\b(dub(?:bed|bing)?\s*indo|dub\s*id|audio\s*indo)\b", re.IGNORECASE)


def is_dub_indo(*texts: str | None) -> bool:
    """Return True if any title/caption indicates Indonesian dubbed audio (no subtitles needed)."""
    return any(bool(t and _DUB_INDO_RE.search(t)) for t in texts)


@dataclass(slots=True)
class DownloadedMedia:
    """Result of a yt-dlp download job."""

    video_path: Path
    subtitle_path: Path | None
    subtitle_lang: str | None
    title: str
    duration_sec: int


@dataclass(slots=True)
class IngestResult:
    """Result after processing and indexing a movie into the Storage Channel."""

    movie_id: int
    title: str
    channel_message_id: int
    preset_used: str
    subtitle_translated: bool


def validate_public_http_url(url: str) -> str:
    """Reject non-HTTP(S) schemes and private/loopback/metadata IPs (anti-SSRF)."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("URL harus memakai skema http:// atau https:// yang valid.")

    host = parsed.hostname.lower()
    if host in ("localhost", "localhost.localdomain"):
        raise ValueError("Host lokal tidak diizinkan.")

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"Domain tidak dapat di-resolve: {host}") from exc

    for info in infos:
        ip_str = info[4][0]
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError("Akses ke IP privat/internal/metadata diblokir.")

    return url.strip()


def _fetch_bstation_subtitle(
    ep_id: str, work_dir: Path, target_lang: str = "id"
) -> tuple[Path | None, str | None]:
    """Fetch official subtitle (.ass/.srt) from Bstation subtitle API when yt-dlp omits it."""
    if not ep_id:
        return None, None
    api_url = (
        "https://api.bilibili.tv/intl/gateway/web/v2/subtitle"
        f"?s_locale=id_ID&platform=web&episode_id={ep_id}"
    )
    try:
        resp = creq.get(api_url, impersonate="chrome", timeout=10)
        if resp.status_code != 200:
            return None, None
        subs = (resp.json().get("data") or {}).get("subtitles") or []
        if not subs:
            return None, None
        chosen = next(
            (s for s in subs if str(s.get("lang_key") or "").lower() == target_lang.lower()),
            None,
        ) or next(
            (s for s in subs if str(s.get("lang_key") or "").lower() == "en"),
            subs[0],
        )
        sub_url = str(chosen.get("url") or "").strip()
        lang_key = str(chosen.get("lang_key") or "en").lower()
        if not sub_url.startswith(("http://", "https://")):
            return None, None
        sub_resp = creq.get(sub_url, impersonate="chrome", timeout=10)
        if sub_resp.status_code != 200 or not sub_resp.content:
            return None, None
        ext = "ass" if ".ass" in sub_url.lower() else "srt"
        out_path = work_dir / f"bstation.{lang_key}.{ext}"
        out_path.write_bytes(sub_resp.content)
        return out_path, lang_key
    except (RequestException, OSError, ValueError) as exc:
        logger.warning("Bstation subtitle fetch failed for ep %s: %s", ep_id, exc)
        return None, None


def _sync_ytdlp_download(
    url: str,
    work_dir: Path,
    settings: Settings,
    playlist_item: int = 1,
    skip_subtitles: bool = False,
) -> DownloadedMedia:
    work_dir.mkdir(parents=True, exist_ok=True)
    outtmpl = str(work_dir / "%(title).80s [%(id)s].%(ext)s")
    proxy = settings.ytdlp_proxy or settings.telegram_proxy

    ydl_opts: dict[str, object] = {
        "format": (
            "bestvideo[height<=720][height>=720]+bestaudio"
            "/best[height<=720][height>=720]"
            "/bestvideo[height<=1080][height>=720]+bestaudio"
            "/bestvideo[height<=720]+bestaudio"
            "/best[height<=720]"
            "/bestvideo[height>=480]+bestaudio"
            "/best[height>=480]/bestvideo+bestaudio/best"
        ),
        "max_filesize": 450 * 1024 * 1024,
        "playlist_items": str(max(1, playlist_item)),
        "concurrent_fragment_downloads": 6,
        "merge_output_format": "mp4",
        "outtmpl": outtmpl,
        "writesubtitles": not skip_subtitles,
        "writeautomaticsub": not skip_subtitles,
        "subtitleslangs": [settings.target_subtitle_lang, "en"],
        "subtitlesformat": "srt/vtt/best",
        "quiet": True,
        "no_warnings": True,
    }
    host = (urlparse(url).hostname or "").lower()
    bypass_tor_hosts = ("bilibili.tv", "dailymotion.com", "vimeo.com")
    if proxy and not any(host.endswith(h) for h in bypass_tor_hosts):
        ydl_opts["proxy"] = proxy

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as err:
        err_l = str(err).lower()
        if proxy and any(
            tok in err_l
            for tok in ("403", "no video formats", "blocked", "timed out", "timeout")
        ):
            logger.warning("yt-dlp via proxy failed (%s), retrying direct.", err)
            ydl_opts.pop("proxy", None)
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
        elif "subtitle" in err_l or "429" in err_l:
            logger.warning("Subtitle download failed (%s), retrying video without subtitles.", err)
            ydl_opts["writesubtitles"] = False
            ydl_opts["writeautomaticsub"] = False
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
        else:
            raise
    if not info:
        raise ValueError("yt-dlp failed to extract media info.")
    if isinstance(info, dict) and "entries" in info:
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise ValueError("yt-dlp playlist returned no entries.")
        info = entries[0]
    filename = Path(ydl.prepare_filename(info))
    if not filename.exists():
        mp4_candidate = filename.with_suffix(".mp4")
        if mp4_candidate.exists():
            filename = mp4_candidate
        else:
            video_candidates = [
                p
                for ext in ("*.mp4", "*.m4v", "*.mkv", "*.webm", "*.mov", "*.ogv", "*.avi")
                for p in work_dir.glob(ext)
            ]
            if not video_candidates:
                raise FileNotFoundError("Downloaded video file not found (or exceeded max_filesize).")
            filename = video_candidates[0]

    # Locate downloaded subtitle (prefer target language, fallback to any .srt/.vtt)
    sub_path: Path | None = None
    sub_lang: str | None = None
    for ext in ("srt", "vtt"):
        target_sub = filename.with_suffix(f".{settings.target_subtitle_lang}.{ext}")
        if target_sub.exists():
            sub_path = target_sub
            sub_lang = settings.target_subtitle_lang
            break
    if sub_path is None:
        for candidate in sorted(work_dir.glob("*.srt")) + sorted(work_dir.glob("*.vtt")):
            sub_path = candidate
            sub_lang = "en"
            break

    if sub_path is None and not skip_subtitles and "bilibili.tv" in url.lower():
        ep_id = str(info.get("id") or "").strip()
        sub_path, sub_lang = _fetch_bstation_subtitle(
            ep_id, work_dir, target_lang=settings.target_subtitle_lang
        )

    return DownloadedMedia(
        video_path=filename,
        subtitle_path=sub_path,
        subtitle_lang=sub_lang,
        title=str(info.get("title") or filename.stem),
        duration_sec=int(info.get("duration") or 0),
    )


def build_ffmpeg_args(
    input_video: Path,
    output_video: Path,
    preset: str = "fast",
    subtitle_path: Path | None = None,
) -> list[str]:
    """Build ffmpeg CLI arguments for quality enhancement and optional soft-sub embedding."""
    cmd = ["ffmpeg", "-y", "-i", str(input_video)]
    if subtitle_path and subtitle_path.exists():
        cmd.extend(["-i", str(subtitle_path), "-map", "0:v:0", "-map", "0:a:0?", "-map", "1:0", "-dn"])
    else:
        cmd.extend(["-map", "0:v:0", "-map", "0:a:0?", "-dn"])

    if preset == "upscale_1080p":
        cmd.extend(
            [
                "-vf",
                "scale=1920:-2:flags=lanczos,unsharp=5:5:0.8:3:3:0.4",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-profile:v",
                "high",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "20",
                "-af",
                "loudnorm",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
            ]
        )
    elif preset == "enhance":
        cmd.extend(
            [
                "-vf",
                "hqdn3d=1.5:1.5:6:6,unsharp=5:5:0.8:3:3:0.4",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-profile:v",
                "high",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "20",
                "-af",
                "loudnorm",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
            ]
        )
    else:
        # "fast": zero re-encode, remux with faststart for instant Telegram streaming
        cmd.extend(["-c:v", "copy", "-c:a", "copy"])

    if subtitle_path and subtitle_path.exists():
        cmd.extend(["-c:s", "mov_text", "-metadata:s:s:0", "language=ind"])

    cmd.extend(["-map_metadata", "-1", "-movflags", "+faststart", str(output_video)])
    return cmd


async def probe_video_dimensions(video_path: Path) -> tuple[int | None, int | None, int | None]:
    """Read (width, height, duration_sec) via ffprobe for proper Telegram landscape playback."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,duration",
        "-of",
        "json",
        str(video_path),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode != 0:
            return None, None, None
        data = json.loads(stdout.decode(errors="replace"))
        streams = data.get("streams") or []
        if not streams:
            return None, None, None
        st = streams[0]
        w = int(st["width"]) if st.get("width") else None
        h = int(st["height"]) if st.get("height") else None
        dur = int(float(st["duration"])) if st.get("duration") else None
        return w, h, dur
    except (OSError, ValueError, KeyError):
        return None, None, None


async def run_ffmpeg(args: list[str]) -> None:
    """Execute ffmpeg asynchronously and raise RuntimeError on non-zero exit."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        err_tail = stderr.decode(errors="replace")[-400:]
        raise RuntimeError(f"ffmpeg exited with {proc.returncode}: {err_tail}")


def _calc_fit_profile(dur_sec: int) -> tuple[int, int, int]:
    """Compute (video_kbps, audio_kbps, target_width) for 2-pass VBR <47MB without macroblocking."""
    dur = max(1, dur_sec)
    total_kbps = max(110, int((44.5 * 8 * 1024) / dur))
    audio_kbps = 48 if total_kbps < 200 else (64 if total_kbps < 350 else 96)
    video_kbps = max(80, total_kbps - audio_kbps)
    if video_kbps >= 320:
        target_w = 1280
    elif video_kbps >= 180:
        target_w = 960
    elif video_kbps >= 120:
        target_w = 854
    else:
        target_w = 640
    return video_kbps, audio_kbps, target_w


def _subtitle_vf_filter(subtitle_path: Path | None) -> str | None:
    """Build libass hard-burn filter expression so subtitles always show on Telegram."""
    if not subtitle_path or not subtitle_path.exists():
        return None
    escaped = str(subtitle_path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    if subtitle_path.suffix.lower() == ".ass":
        return f"ass='{escaped}'"
    return f"subtitles='{escaped}'"


def _detect_x264_tune(hint: str | None) -> str:
    """Select animation or film x264 tune based on title/genre metadata."""
    lower = (hint or "").lower()
    if any(k in lower for k in ("anime", "donghua", "animation")):
        return "animation"
    return "film"


def _build_hq_fit_2pass_cmds(
    src_path: Path,
    out_path: Path,
    dur_sec: int,
    passlog_prefix: Path,
    subtitle_path: Path | None = None,
    upscale: bool = False,
    src_height: int | None = None,
    tune_hint: str | None = None,
) -> tuple[list[str], list[str]]:
    """Build 2-pass VBR libx264 medium-preset commands with CAS sharpening & hard-subs."""
    video_kbps, audio_kbps, target_w = _calc_fit_profile(dur_sec)
    scale_expr = (
        f"scale={target_w}:-2:flags=lanczos"
        if upscale
        else f"scale='min({target_w},iw)':-2:flags=lanczos"
    )
    vf_parts: list[str] = []
    if src_height is not None and src_height < 720:
        vf_parts.append("hqdn3d=0.6:0.6:3:3")
    vf_parts.extend([scale_expr, "cas=strength=0.35"])
    sub_vf = _subtitle_vf_filter(subtitle_path)
    if sub_vf:
        vf_parts.append(sub_vf)
    vf = ",".join(vf_parts)
    tune = _detect_x264_tune(tune_hint)

    common_v = [
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-pix_fmt",
        "yuv420p",
        "-tune",
        tune,
        "-bf",
        "3",
        "-refs",
        "3",
        "-rc-lookahead",
        "30",
        "-aq-mode",
        "2",
        "-b:v",
        f"{video_kbps}k",
        "-maxrate",
        f"{int(video_kbps * 1.5)}k",
        "-bufsize",
        f"{video_kbps * 2}k",
        "-passlogfile",
        str(passlog_prefix),
    ]
    pass1_cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src_path),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
        "-preset",
        "veryfast",
        *common_v,
        "-pass",
        "1",
        "-f",
        "mp4",
        "/dev/null",
    ]
    pass2_cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src_path),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-dn",
        "-preset",
        "fast",
        *common_v,
        "-pass",
        "2",
        "-c:a",
        "aac",
        "-b:a",
        f"{audio_kbps}k",
        "-map_metadata",
        "-1",
        "-movflags",
        "+faststart",
        str(out_path),
    ]
    return pass1_cmd, pass2_cmd


def _build_hq_fit_cmd(
    src_path: Path,
    out_path: Path,
    dur_sec: int,
    subtitle_path: Path | None = None,
    upscale: bool = False,
) -> list[str]:
    """Single-pass fallback helper kept for compatibility."""
    _, pass2_cmd = _build_hq_fit_2pass_cmds(
        src_path=src_path,
        out_path=out_path,
        dur_sec=dur_sec,
        passlog_prefix=out_path.parent / "ffmpeg2pass",
        subtitle_path=subtitle_path,
        upscale=upscale,
    )
    return [tok for i, tok in enumerate(pass2_cmd) if tok != "-pass" and (i == 0 or pass2_cmd[i - 1] != "-pass")]


async def ingest_url_to_channel(
    bot: Bot,
    db: Database,
    settings: Settings,
    url: str,
    custom_title: str | None = None,
    preset: str | None = None,
    translate_sub: bool | None = None,
    playlist_item: int = 1,
) -> IngestResult:
    """Download URL via yt-dlp, translate subtitle, enhance via ffmpeg, and upload to Vault."""
    if not settings.storage_channel_id:
        raise RuntimeError("STORAGE_CHANNEL_ID is not configured.")

    safe_url = validate_public_http_url(url)
    active_preset = preset or settings.default_quality_preset
    if active_preset not in ("fast", "enhance", "upscale_1080p"):
        raise ValueError("Preset kualitas tidak valid.")
    dub_indo_hint = is_dub_indo(custom_title)
    should_translate = (
        False
        if dub_indo_hint
        else (settings.auto_translate_subtitles if translate_sub is None else translate_sub)
    )
    temp_root = Path(settings.temp_download_dir)
    temp_root.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()
    for child in temp_root.iterdir():
        if child.is_dir() and (now_ts - child.stat().st_mtime) > 3600:
            shutil.rmtree(child, ignore_errors=True)
    if shutil.disk_usage(temp_root).free < 1_500_000_000:
        raise RuntimeError("Ruang disk sementara rendah (<1.5 GB); lewati unduhan.")

    work_dir = temp_root / uuid.uuid4().hex

    try:
        media = await asyncio.to_thread(
            _sync_ytdlp_download,
            safe_url,
            work_dir,
            settings,
            playlist_item,
            dub_indo_hint,
        )

        is_dub = dub_indo_hint or is_dub_indo(media.title)
        native_dub = is_dub_indo(custom_title, media.title)
        final_sub = None if native_dub else media.subtitle_path
        sub_lang = media.subtitle_lang

        if not native_dub and final_sub is None and settings.enable_ai_whisper_sub:
            whisper_srt = await generate_srt_from_video(
                media.video_path,
                work_dir / "whisper_raw.srt",
                model_size=settings.whisper_model_size,
            )
            if whisper_srt is not None:
                final_sub = whisper_srt
                sub_lang = "auto"

        if not is_dub and final_sub is None:
            raise ValueError(
                "Subtitle Indonesia/EN tidak ditemukan (ditolak agar tidak upload video tanpa sub)."
            )
        translated_flag = False
        if (
            final_sub is not None
            and should_translate
            and sub_lang != settings.target_subtitle_lang
            and final_sub.suffix.lower() in (".srt", ".vtt")
        ):
            translated_srt = work_dir / f"translated.{settings.target_subtitle_lang}.srt"
            final_sub = await translate_subtitle_file(
                final_sub,
                translated_srt,
                settings.target_subtitle_lang,
                settings,
            )
            translated_flag = True

        if is_dub and not native_dub and settings.enable_ai_dubbing and final_sub is not None:
            dubbed_path = work_dir / "ai_dubbed.mp4"
            dub_result = await apply_ai_dub_to_video(
                media.video_path,
                final_sub,
                dubbed_path,
                work_dir=work_dir,
                voice=settings.ai_dub_voice,
            )
            if dub_result is not None:
                media.video_path.unlink(missing_ok=True)
                media.video_path = dub_result
                final_sub = None

        max_tg_bytes = 46 * 1024 * 1024
        _, src_h, src_dur = await probe_video_dimensions(media.video_path)
        dur_est = max(1, src_dur or media.duration_sec or 120)
        needs_hd_upscale = active_preset == "fast" and src_h is not None and src_h < 720
        est_video_kbps, _, _ = _calc_fit_profile(dur_est)
        if est_video_kbps < 130 and (
            media.video_path.stat().st_size > max_tg_bytes
            or needs_hd_upscale
            or final_sub is not None
        ):
            raise ValueError(
                f"Durasi {dur_est}s terlalu panjang untuk batas 50MB Bot API "
                f"(bitrate {est_video_kbps}kbps akan pecah); lewati."
            )

        # For longer videos (>15m) needing sub-HD upscale or >46 MiB fit, run 2-pass VBR (<46 MiB)
        if needs_hd_upscale and dur_est > 900:
            logger.info(
                "Source %sp (%ss); running 2-pass VBR HQ lanczos+CAS encode within Telegram limit.",
                src_h,
                dur_est,
            )
            output_video = work_dir / "hd_fit.mp4"
            p1, p2 = _build_hq_fit_2pass_cmds(
                media.video_path,
                output_video,
                dur_est,
                passlog_prefix=work_dir / "ffmpeg2pass",
                subtitle_path=final_sub,
                upscale=True,
                src_height=src_h,
                tune_hint=custom_title or media.title,
            )
            await run_ffmpeg(p1)
            await run_ffmpeg(p2)
            media.video_path.unlink(missing_ok=True)
            active_preset = "upscale_1080p"
        else:
            if needs_hd_upscale:
                logger.info(
                    "Source height %sp < 720p; auto-upgrading preset to upscale_1080p.",
                    src_h,
                )
                active_preset = "upscale_1080p"

            output_video = work_dir / "processed.mp4"
            if active_preset != "fast" or final_sub is not None:
                if (
                    final_sub is not None
                    or media.video_path.stat().st_size > max_tg_bytes
                    or dur_est > 900
                ):
                    p1, p2 = _build_hq_fit_2pass_cmds(
                        media.video_path,
                        output_video,
                        dur_est,
                        passlog_prefix=work_dir / "ffmpeg2pass",
                        subtitle_path=final_sub,
                        upscale=False,
                        src_height=src_h,
                        tune_hint=custom_title or media.title,
                    )
                    await run_ffmpeg(p1)
                    await run_ffmpeg(p2)
                else:
                    args = build_ffmpeg_args(media.video_path, output_video, active_preset, final_sub)
                    await run_ffmpeg(args)
                media.video_path.unlink(missing_ok=True)
            else:
                output_video = media.video_path

        # Telegram Bot API upload limit is 50,000,000 bytes; 2-pass VBR fit if still > 46 MiB
        if output_video.stat().st_size > max_tg_bytes:
            compressed_video = work_dir / "tg_fit.mp4"
            _, _, real_dur = await probe_video_dimensions(output_video)
            dur = max(1, real_dur or dur_est)
            p1, p2 = _build_hq_fit_2pass_cmds(
                output_video,
                compressed_video,
                dur,
                passlog_prefix=work_dir / "ffmpeg2pass_fit",
                upscale=False,
                src_height=src_h,
                tune_hint=custom_title or media.title,
            )
            await run_ffmpeg(p1)
            await run_ffmpeg(p2)
            output_video.unlink(missing_ok=True)
            output_video = compressed_video

        display_title = custom_title or media.title
        parsed = parse_movie_metadata(display_title, media.video_path.name)
        if parsed.content_type == "series" and parsed.series_name:
            existing_eps = await db.list_series_episodes(parsed.series_name)
            if any(
                (ep.season or 1) == (parsed.season or 1)
                and (ep.episode or 1) == (parsed.episode or 1)
                for ep in existing_eps
            ):
                raise ValueError(f"Episode sudah ada di katalog (duplikat dilewati): {parsed.title}")
        elif await db.movie_exists_by_title(parsed.title):
            raise ValueError(f"Judul sudah ada di katalog (duplikat dilewati): {parsed.title}")
        width, height, probed_dur = await probe_video_dimensions(output_video)
        duration_final = probed_dur or media.duration_sec or None
        if height and height >= 1000:
            quality_tag = "1080P"
        elif height and height >= 700:
            quality_tag = "720P"
        elif height and height >= 520:
            quality_tag = "540P"
        elif height:
            quality_tag = f"{height}P"
        else:
            quality_tag = parsed.quality or "HD"

        tags: list[str] = ["#Series" if parsed.content_type == "series" else "#Film"]
        if parsed.genre:
            for g in parsed.genre.split(","):
                clean_g = "".join(ch for ch in g.strip() if ch.isalnum())
                if clean_g:
                    tags.append(f"#{clean_g}")
        if parsed.year:
            tags.append(f"#{parsed.year}")
        if quality_tag:
            tags.append(f"#{quality_tag}")
        year_str = f" ({parsed.year})" if parsed.year else ""
        genre_str = f" | {parsed.genre}" if parsed.genre else ""
        type_str = f" | {parsed.content_type.upper()}"
        header_line = f"{parsed.title}{year_str}{genre_str} | {quality_tag}{type_str}"
        channel_caption = f"{header_line}\n{' '.join(tags)}".strip()

        target_chat_id = settings.get_target_channel_id(parsed.genre, parsed.title)
        sent = await bot.send_video(
            chat_id=target_chat_id,
            video=FSInputFile(output_video),
            caption=channel_caption,
            width=width,
            height=height,
            duration=duration_final,
            supports_streaming=True,
            protect_content=settings.protect_content,
            request_timeout=300,
        )
        file_id = sent.video.file_id if sent.video else (
            sent.document.file_id if sent.document else ""
        )
        movie_id = await db.add_movie(
            title=parsed.title,
            year=parsed.year,
            genre=parsed.genre,
            quality=quality_tag,
            file_id=file_id,
            channel_message_id=sent.message_id,
            duration_sec=media.duration_sec,
            content_type=parsed.content_type,
            series_name=parsed.series_name,
            season=parsed.season,
            episode=parsed.episode,
            channel_id=target_chat_id,
        )
        if settings.cf_sync_url and settings.cf_sync_secret and file_id:
            try:
                sync_endpoint = f"{settings.cf_sync_url.rstrip('/')}/sync"
                creq.post(
                    sync_endpoint,
                    headers={"X-Sync-Secret": settings.cf_sync_secret},
                    json={
                        "title": parsed.title,
                        "year": parsed.year,
                        "genre": parsed.genre,
                        "quality": quality_tag,
                        "file_id": file_id,
                        "channel_message_id": sent.message_id,
                        "channel_id": target_chat_id,
                        "duration_sec": media.duration_sec,
                        "content_type": parsed.content_type,
                        "series_name": parsed.series_name,
                        "season": parsed.season,
                        "episode": parsed.episode,
                    },
                    timeout=10,
                )
            except (RequestException, OSError, ValueError) as exc:
                logger.warning("CF Worker D1 sync failed (non-fatal): %s", exc)
        return IngestResult(
            movie_id=movie_id,
            title=parsed.title,
            channel_message_id=sent.message_id,
            preset_used=active_preset,
            subtitle_translated=translated_flag,
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
