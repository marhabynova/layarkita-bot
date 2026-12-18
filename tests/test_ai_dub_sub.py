"""Unit tests for AI subtitle (faster-whisper) and AI dubbing (edge-tts + ffmpeg) helpers."""

from pathlib import Path

import pytest

from app.config import Settings
from app.services import translator
from app.services.ai_dub_sub import (
    build_dub_mix_cmd,
    format_srt_timestamp,
    parse_srt_timestamp_ms,
)
from app.services.media_pipeline import _build_hq_fit_cmd


def test_srt_timestamp_roundtrip() -> None:
    ts = format_srt_timestamp(3723.456)
    assert ts == "01:02:03,456"
    assert parse_srt_timestamp_ms(ts) == 3_723_456


def test_build_dub_mix_cmd_structure(tmp_path: Path) -> None:
    vid = tmp_path / "in.mp4"
    c1 = tmp_path / "c1.mp3"
    c2 = tmp_path / "c2.mp3"
    out = tmp_path / "out.mp4"
    cmd = build_dub_mix_cmd(vid, [(1500, c1), (4200, c2)], out, bg_volume=0.22)
    joined = " ".join(cmd)
    assert "volume=0.22[bg]" in joined
    assert "adelay=1500|1500" in joined
    assert "adelay=4200|4200" in joined
    assert "amix=inputs=3:duration=first:normalize=0[aout]" in joined
    assert cmd[-1] == str(out)


def test_build_hq_fit_cmd_uses_veryfast_for_long_video(tmp_path: Path) -> None:
    cmd = _build_hq_fit_cmd(tmp_path / "in.mp4", tmp_path / "out.mp4", dur_sec=3600)
    assert "-pass" not in cmd
    preset_idx = cmd.index("-preset")
    assert cmd[preset_idx + 1] == "veryfast"


async def test_translate_subtitle_file_bails_early_on_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def _fake_llm(_texts: list[str], _lang: str, _s: Settings) -> None:
        return None

    def _fake_free(texts: list[str], _lang: str) -> list[str]:
        nonlocal calls
        calls += 1
        return list(texts)

    monkeypatch.setattr(translator, "_translate_batch_llm", _fake_llm)
    monkeypatch.setattr(translator, "_translate_batch_gtx_tor", _fake_llm)
    monkeypatch.setattr(translator, "_translate_batch_free_sync", _fake_free)
    monkeypatch.setattr(translator, "_FREE_RATE_LIMITED", True, raising=False)
    monkeypatch.setattr(translator, "_GTX_FAILED", True, raising=False)

    srt_lines = "\n".join(
        f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},500\nLine {i}\n" for i in range(1, 11)
    )
    src = tmp_path / "in.srt"
    dst = tmp_path / "out.srt"
    src.write_text(srt_lines, encoding="utf-8")

    await translator.translate_subtitle_file(
        src, dst, "id", Settings(storage_channel_id=-100123, _env_file=None), batch_size=2
    )
    # Must bail out immediately when rate-limited instead of looping all 5 batches
    assert calls <= 1


def test_sync_transcribe_uses_ffmpeg_16k_and_handles_type_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import ai_dub_sub

    vid = tmp_path / "sample.mp4"
    vid.write_bytes(b"fake")
    out = tmp_path / "out.srt"

    def _boom(*_a: object, **_kw: object) -> object:
        raise TypeError("open() got an unexpected keyword argument 'metadata_errors'")

    monkeypatch.setattr(ai_dub_sub, "_extract_16k_mono_float32", _boom)
    assert ai_dub_sub._sync_transcribe_to_srt(vid, out, "small") is None


def test_calc_split_chunks_for_long_movie() -> None:
    from app.services.media_pipeline import _calc_split_chunks

    chunks = _calc_split_chunks(6000, max_chunk_sec=2100)
    assert len(chunks) == 3
    assert chunks[0] == (0, 2000)
    assert chunks[1] == (2000, 2000)
    assert chunks[2] == (4000, 2000)


def test_parse_gtx_response_extracts_translated_text() -> None:
    payload = [
        [["Halo dunia.\n", "Hello world.\n", None, None, 3], ["Apa kabar?", "How are you?", None, None, 3]],
        None,
        "en",
    ]
    assert translator._parse_gtx_response(payload) == "Halo dunia.\nApa kabar?"
