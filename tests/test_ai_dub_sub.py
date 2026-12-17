"""Unit tests for AI subtitle (faster-whisper) and AI dubbing (edge-tts + ffmpeg) helpers."""

from pathlib import Path

from app.services.ai_dub_sub import (
    build_dub_mix_cmd,
    format_srt_timestamp,
    parse_srt_timestamp_ms,
)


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
