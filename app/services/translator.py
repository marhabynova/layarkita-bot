"""Advanced subtitle (.srt/.vtt) and metadata translation service."""

import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import httpx
from deep_translator import GoogleTranslator
from deep_translator.exceptions import BaseError as TranslatorError
from deep_translator.exceptions import TooManyRequests

from app.config import Settings

logger = logging.getLogger(__name__)

_SRT_BLOCK_RE = re.compile(
    r"(?:^|\n)(\d+)\s*\n(\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}[^\n]*)\n([\s\S]*?)(?=\n\n|\Z)"
)
_VTT_TIME_RE = re.compile(r"(\d{2}:\d{2}:\d{2})\.(\d{3})")


@dataclass(slots=True)
class SubtitleCue:
    """Single parsed SRT subtitle block."""

    index: str
    timing: str
    text: str


def parse_srt(content: str) -> list[SubtitleCue]:
    """Parse SRT or VTT-converted text into SubtitleCue items."""
    normalized = content.replace("\r\n", "\n").strip()
    if normalized.startswith("WEBVTT"):
        # Strip WEBVTT header and convert VTT dot-milliseconds to SRT comma-milliseconds
        lines = normalized.split("\n", 1)
        normalized = _VTT_TIME_RE.sub(r"\1,\2", lines[1] if len(lines) > 1 else "")

    cues: list[SubtitleCue] = []
    for match in _SRT_BLOCK_RE.finditer(normalized):
        cues.append(
            SubtitleCue(
                index=match.group(1).strip(),
                timing=match.group(2).strip(),
                text=match.group(3).strip(),
            )
        )
    return cues


def render_srt(cues: list[SubtitleCue]) -> str:
    """Render SubtitleCue list back into standard SRT format."""
    blocks = [f"{c.index}\n{c.timing}\n{c.text}" for c in cues if c.text]
    return "\n\n".join(blocks) + "\n"


async def _translate_batch_llm(
    texts: list[str],
    target_lang: str,
    settings: Settings,
) -> list[str] | None:
    """Translate a batch of dialogue lines using an OpenAI-compatible LLM endpoint."""
    if not settings.translate_api_url or not settings.translate_api_key:
        return None

    numbered = "\n".join(f"[{i}] {t.replace(chr(10), ' ')}" for i, t in enumerate(texts))
    prompt = (
        f"Translate the following movie subtitle lines into natural, conversational {target_lang}. "
        "Preserve slang, tone, and keep the exact `[index]` prefix on each line:\n\n"
        f"{numbered}"
    )
    endpoint = f"{settings.translate_api_url.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {settings.translate_api_key}"}
    payload = {
        "model": settings.translate_model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
    }
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403):
            globals()["_LLM_DISABLED"] = True
        logger.warning("LLM translation failed (%s), falling back to free translator.", exc)
        return None

    translated = list(texts)
    for line in content.splitlines():
        m = re.match(r"^\[(\d+)\]\s*(.+)$", line.strip())
        if m:
            idx = int(m.group(1))
            if 0 <= idx < len(translated):
                translated[idx] = m.group(2).strip()
    return translated


_LLM_DISABLED: bool = False
_FREE_RATE_LIMITED: bool = False
_GTX_FAILED: bool = False


def _parse_gtx_response(payload: object) -> str:
    """Extract concatenated translated text from Google GTX JSON response."""
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], list):
        return ""
    parts: list[str] = []
    for seg in payload[0]:
        if isinstance(seg, list) and seg and seg[0]:
            parts.append(str(seg[0]))
    return "".join(parts)


async def _translate_batch_gtx_tor(texts: list[str], target_lang: str) -> list[str] | None:
    """Translate a batch via Google GTX over Tor SOCKS5 (avoids direct-IP 429 rate limits)."""
    from urllib.parse import quote

    from curl_cffi.requests import AsyncSession
    from curl_cffi.requests.errors import RequestsError

    joined = "\n|||\n".join(t.replace("\n", " ") for t in texts)
    url = (
        "https://translate.googleapis.com/translate_a/single"
        f"?client=gtx&sl=auto&tl={target_lang}&dt=t&q={quote(joined)}"
    )
    for proxy in ("socks5h://127.0.0.1:9050", None):
        try:
            async with AsyncSession(impersonate="chrome", proxy=proxy) as session:
                resp = await session.get(url, timeout=12)
                if resp.status_code == 200:
                    translated_text = _parse_gtx_response(resp.json())
                    parts = [p.strip() for p in translated_text.split("|||")]
                    if len(parts) == len(texts):
                        return parts
        except (RequestsError, OSError, ValueError, TimeoutError):
            continue
    return None


def _translate_batch_free_sync(texts: list[str], target_lang: str) -> list[str]:
    """Translate a batch of lines synchronously using free GoogleTranslator."""
    global _FREE_RATE_LIMITED
    if _FREE_RATE_LIMITED:
        return list(texts)
    translator = GoogleTranslator(source="auto", target=target_lang)
    joined = "\n|||\n".join(t.replace("\n", " ") for t in texts)
    try:
        result = translator.translate(joined) or joined
        parts = [p.strip() for p in result.split("|||")]
        if len(parts) == len(texts):
            return parts
    except (TranslatorError, TooManyRequests, OSError, ValueError) as exc:
        logger.warning("Batch free translation failed: %s", exc)
        if isinstance(exc, TooManyRequests):
            _FREE_RATE_LIMITED = True
            return list(texts)

    # Line-by-line fallback only if delimiter was altered (capped to avoid rate-limit stalls)
    out: list[str] = []
    for t in texts:
        try:
            out.append(translator.translate(t) or t)
        except TooManyRequests:
            _FREE_RATE_LIMITED = True
            out.extend(texts[len(out) :])
            break
        except (TranslatorError, OSError, ValueError):
            out.append(t)
    return out


async def translate_texts(
    texts: list[str], target_lang: str, settings: Settings
) -> list[str]:
    """Translate a list of strings using LLM -> GTX-over-Tor -> free GoogleTranslator."""
    if not texts:
        return []
    if not _LLM_DISABLED:
        llm_result = await _translate_batch_llm(texts, target_lang, settings)
        if llm_result is not None:
            return llm_result
    gtx_result = await _translate_batch_gtx_tor(texts, target_lang)
    if gtx_result is not None:
        return gtx_result
    return await asyncio.to_thread(_translate_batch_free_sync, texts, target_lang)


async def translate_subtitle_file(
    src_path: Path,
    dest_path: Path,
    target_lang: str,
    settings: Settings,
    batch_size: int = 25,
) -> Path:
    """Translate an SRT/VTT subtitle file to target_lang and save as SRT."""
    raw = src_path.read_text(encoding="utf-8", errors="replace")
    cues = parse_srt(raw)
    if not cues:
        dest_path.write_text(raw, encoding="utf-8")
        return dest_path

    for start in range(0, len(cues), batch_size):
        if _FREE_RATE_LIMITED and _GTX_FAILED and (_LLM_DISABLED or not settings.translate_api_url):
            break
        chunk = cues[start : start + batch_size]
        translated = await translate_texts([c.text for c in chunk], target_lang, settings)
        for cue, new_text in zip(chunk, translated, strict=True):
            cue.text = new_text

    dest_path.write_text(render_srt(cues), encoding="utf-8")
    return dest_path
