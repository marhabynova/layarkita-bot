"""AI speech-to-subtitle (faster-whisper) and Indonesian AI dubbing (edge-tts + ffmpeg ducking)."""

import asyncio
import logging
import re
import subprocess
import wave
from pathlib import Path

import edge_tts

from app.services.translator import SubtitleCue, parse_srt, render_srt

logger = logging.getLogger(__name__)

_SRT_TIME_RE = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)")


def format_srt_timestamp(seconds: float) -> str:
    """Convert seconds into standard SRT timestamp HH:MM:SS,mmm."""
    total_ms = max(0, round(seconds * 1000))
    ms = total_ms % 1000
    total_sec = total_ms // 1000
    sec = total_sec % 60
    total_min = total_sec // 60
    minute = total_min % 60
    hour = total_min // 60
    return f"{hour:02d}:{minute:02d}:{sec:02d},{ms:03d}"


def parse_srt_timestamp_ms(ts: str) -> int:
    """Convert SRT timestamp HH:MM:SS,mmm into milliseconds."""
    m = _SRT_TIME_RE.search(ts)
    if not m:
        return 0
    h, m_, s, ms = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
    return ((h * 3600) + (m_ * 60) + s) * 1000 + ms


def _detect_whisper_device() -> tuple[str, str]:
    """Return (device, compute_type) preferring CUDA float16 only when cuBLAS is loadable."""
    import ctypes

    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            ctypes.CDLL("libcublas.so.12")
            ctypes.CDLL("libcudnn.so.9")
            return "cuda", "float16"
    except (ImportError, RuntimeError, OSError) as exc:
        logger.debug("CUDA whisper check skipped (%s); using CPU.", exc)
    return "cpu", "int8"


def _extract_16k_mono_float32(video_path: Path, wav_path: Path) -> object:
    """Decode audio via ffmpeg to 16kHz mono float32 numpy array (bypasses PyAV metadata_errors)."""
    import numpy as np

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "wav",
            str(wav_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    with wave.open(str(wav_path), "rb") as wf:
        pcm = wf.readframes(wf.getnframes())
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0


def _sync_transcribe_to_srt(
    video_path: Path,
    output_srt: Path,
    model_size: str = "small",
) -> Path | None:
    """Synchronously transcribe speech from video_path to an SRT file using faster-whisper."""
    try:
        from faster_whisper import WhisperModel
        from huggingface_hub import snapshot_download
    except ImportError:
        logger.warning("faster-whisper not installed; skipping AI subtitle generation.")
        return None

    device, compute_type = _detect_whisper_device()
    tmp_wav = output_srt.with_suffix(".16k.wav")
    try:
        audio_arr = _extract_16k_mono_float32(video_path, tmp_wav)
        model_dir = snapshot_download(f"Systran/faster-whisper-{model_size}", token=False)
        try:
            model = WhisperModel(model_dir, device=device, compute_type=compute_type)
            segments, _ = model.transcribe(audio_arr, vad_filter=True, beam_size=5)
        except (RuntimeError, OSError) as cuda_exc:
            if device != "cuda":
                raise
            logger.warning("CUDA Whisper failed (%s); falling back to CPU int8.", cuda_exc)
            model = WhisperModel(model_dir, device="cpu", compute_type="int8")
            segments, _ = model.transcribe(audio_arr, vad_filter=True, beam_size=5)
        cues: list[SubtitleCue] = []
        for idx, seg in enumerate(segments, start=1):
            text = str(seg.text or "").strip()
            if not text:
                continue
            timing = f"{format_srt_timestamp(seg.start)} --> {format_srt_timestamp(seg.end)}"
            cues.append(SubtitleCue(index=str(idx), timing=timing, text=text))
        if not cues:
            return None
        output_srt.write_text(render_srt(cues), encoding="utf-8")
        return output_srt
    except (RuntimeError, OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        logger.warning("faster-whisper transcription failed for %s: %s", video_path.name, exc)
        return None
    finally:
        tmp_wav.unlink(missing_ok=True)


async def generate_srt_from_video(
    video_path: Path,
    output_srt: Path,
    model_size: str = "small",
) -> Path | None:
    """Generate an SRT subtitle file from video audio using faster-whisper."""
    return await asyncio.to_thread(_sync_transcribe_to_srt, video_path, output_srt, model_size)


async def _synth_cue_mp3(text: str, out_mp3: Path, voice: str) -> bool:
    """Synthesize a single subtitle line to MP3 via edge-tts."""
    clean = re.sub(r"<[^>]+>", "", text).replace("\n", " ").strip()
    if not clean:
        return False
    try:
        comm = edge_tts.Communicate(clean, voice=voice, rate="+8%")
        await comm.save(str(out_mp3))
        return out_mp3.exists() and out_mp3.stat().st_size > 0
    except (OSError, RuntimeError, ValueError) as exc:
        logger.debug("edge-tts failed for cue '%s': %s", clean[:30], exc)
        return False


def build_dub_mix_cmd(
    video_path: Path,
    cue_audio_files: list[tuple[int, Path]],
    output_video: Path,
    bg_volume: float = 0.22,
) -> list[str]:
    """Build ffmpeg command that ducks original audio and mixes timed Indonesian TTS cues."""
    cmd: list[str] = ["ffmpeg", "-y", "-i", str(video_path)]
    for _, mp3 in cue_audio_files:
        cmd.extend(["-i", str(mp3)])

    filters: list[str] = [f"[0:a]volume={bg_volume:.2f}[bg]"]
    mix_labels: list[str] = ["[bg]"]
    for idx, (start_ms, _) in enumerate(cue_audio_files, start=1):
        delay = max(0, start_ms)
        filters.append(f"[{idx}:a]adelay={delay}|{delay},volume=1.35[d{idx}]")
        mix_labels.append(f"[d{idx}]")

    n_inputs = len(mix_labels)
    filters.append(
        f"{''.join(mix_labels)}amix=inputs={n_inputs}:duration=first:normalize=0[aout]"
    )

    cmd.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "0:v:0",
            "-map",
            "[aout]",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(output_video),
        ]
    )
    return cmd


async def apply_ai_dub_to_video(
    video_path: Path,
    srt_path: Path,
    output_video: Path,
    work_dir: Path,
    voice: str = "id-ID-ArdiNeural",
    max_cues: int = 120,
) -> Path | None:
    """Create Indonesian AI-dubbed video from SRT cues with background audio ducking."""
    cues = parse_srt(srt_path.read_text(encoding="utf-8", errors="ignore"))[:max_cues]
    if not cues:
        return None

    dub_dir = work_dir / "dub_clips"
    dub_dir.mkdir(parents=True, exist_ok=True)
    timed_clips: list[tuple[int, Path]] = []

    for idx, cue in enumerate(cues):
        start_str = cue.timing.split("-->")[0].strip()
        start_ms = parse_srt_timestamp_ms(start_str)
        clip_path = dub_dir / f"cue_{idx:04d}.mp3"
        if await _synth_cue_mp3(cue.text, clip_path, voice):
            timed_clips.append((start_ms, clip_path))

    if not timed_clips:
        return None

    # Limit per-pass mix inputs to keep ffmpeg filtergraph fast & stable
    cmd = build_dub_mix_cmd(video_path, timed_clips[:60], output_video)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0 or not output_video.exists():
        logger.warning("AI dub ffmpeg mix failed: %s", stderr.decode(errors="replace")[-300:])
        return None
    return output_video
