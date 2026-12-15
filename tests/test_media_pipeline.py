"""Unit tests for SRT/VTT parsing, subtitle translation, and ffmpeg quality presets."""

from pathlib import Path

import pytest

from app.config import Settings
from app.services import translator
from app.services.media_pipeline import _calc_fit_profile, build_ffmpeg_args, is_dub_indo


def test_parse_and_render_srt_and_vtt() -> None:
    vtt = "WEBVTT\n\n1\n00:00:01.000 --> 00:00:03.500\nHello world\n\n2\n00:00:04.000 --> 00:00:06.000\nLine two\n"
    cues = translator.parse_srt(vtt)
    assert len(cues) == 2
    assert cues[0].timing == "00:00:01,000 --> 00:00:03,500"
    assert cues[0].text == "Hello world"

    rendered = translator.render_srt(cues)
    assert "00:00:01,000 --> 00:00:03,500" in rendered
    assert "Line two" in rendered


@pytest.mark.asyncio
async def test_translate_subtitle_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "en.srt"
    dest = tmp_path / "id.srt"
    src.write_text("1\n00:00:01,000 --> 00:00:02,000\nGood morning\n", encoding="utf-8")

    async def fake_translate(texts: list[str], target_lang: str, settings: Settings) -> list[str]:
        return [f"[{target_lang}] {t}" for t in texts]

    monkeypatch.setattr(translator, "translate_texts", fake_translate)
    out = await translator.translate_subtitle_file(src, dest, "id", Settings())
    assert out == dest
    assert "[id] Good morning" in dest.read_text(encoding="utf-8")


def test_build_ffmpeg_args_presets(tmp_path: Path) -> None:
    inp = tmp_path / "in.mp4"
    out = tmp_path / "out.mp4"
    sub = tmp_path / "sub.srt"
    sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nHalo\n", encoding="utf-8")

    fast_cmd = build_ffmpeg_args(inp, out, preset="fast")
    assert "-c:v" in fast_cmd and "copy" in fast_cmd
    assert "-map_metadata" in fast_cmd and "-1" in fast_cmd
    assert "+faststart" in fast_cmd

    enhance_cmd = build_ffmpeg_args(inp, out, preset="enhance", subtitle_path=sub)
    assert "hqdn3d=1.5:1.5:6:6,unsharp=5:5:0.8:3:3:0.4" in enhance_cmd
    assert "loudnorm" in enhance_cmd
    assert "-c:s" in enhance_cmd and "mov_text" in enhance_cmd

    upscale_cmd = build_ffmpeg_args(inp, out, preset="upscale_1080p")
    assert "scale=1920:-2:flags=lanczos,unsharp=5:5:0.8:3:3:0.4" in upscale_cmd


def test_is_dub_indo_detection() -> None:
    assert is_dub_indo("One-Punch Man Season 3 (Dub Indo) | Anime | 1080p")
    assert is_dub_indo("Naruto Shippuden Dubbing Indo Eps 1")
    assert not is_dub_indo("Solo Leveling (2024) | Anime | 1080p")


def test_calc_fit_profile_prevents_macroblocking() -> None:
    # 5-minute clip gets plenty of bitrate -> 1280px HD
    v_short, _, w_short = _calc_fit_profile(300)
    assert v_short >= 450 and w_short == 1280
    # 24-minute episode (~200kbps) scales down to 854px instead of starving 1280px
    v_ep, _, w_ep = _calc_fit_profile(1440)
    assert 150 <= v_ep < 260 and w_ep == 854
