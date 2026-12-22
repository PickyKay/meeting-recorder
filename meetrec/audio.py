"""녹음 압축(모노 AAC m4a), Whisper용 16kHz WAV 변환, 용량 기준 분할.

맥: ffmpeg 없이 macOS 기본 도구(afconvert, afinfo)와 numpy만 쓴다 — 별도 설치 없이 동작하도록.
윈도우: PyAV(audio_av.py)로 같은 결과를 만든다.
"""

from __future__ import annotations

import logging
import math
import os
import re
import subprocess
import wave
from pathlib import Path

import numpy as np

from . import proc
from .i18n import t
from .osutil import IS_MAC

log = logging.getLogger(__name__)

# afconvert(맥 기본 도구) 또는 av(PyAV). 테스트에서 MEETREC_AUDIO_BACKEND=av로 맥에서도 윈도우 방식을 확인할 수 있다.
BACKEND = "afconvert" if IS_MAC and os.environ.get("MEETREC_AUDIO_BACKEND") != "av" else "av"

AFCONVERT = "/usr/bin/afconvert"
AFINFO = "/usr/bin/afinfo"
_CHUNK = 1 << 20  # 1M 샘플씩 (메모리 적게)


class AudioError(Exception):
    pass


FFmpegError = AudioError  # 예전 이름 (호환)


def _run(args: list[str]) -> None:
    r = proc.run(args)  # 잠자기에 들어가면 멈출 수 있게
    if r.returncode != 0:
        detail = f"{' '.join(args[:4])}...\n{(r.stderr or r.stdout)[-1500:]}"
        raise AudioError(t(f"오디오 변환 실패: {detail}", f"Audio conversion failed: {detail}"))


def _bitrate_bps(bitrate: str) -> int:
    s = str(bitrate).strip().lower()
    return int(float(s[:-1]) * 1000) if s.endswith("k") else int(float(s))


def _normalize_gains(pcm: Path, samplerate: int, target_db: float = -20.0, max_gain_db: float = 15.0) -> np.ndarray:
    """1초 구간마다 음량을 맞추는 이득(배율). 작은 목소리는 키우고 큰 소리는 줄인다 (ffmpeg dynaudnorm과 비슷하게)."""
    data = np.memmap(pcm, dtype="<i2", mode="r")
    win = max(samplerate, 1)
    n = math.ceil(len(data) / win) if len(data) else 0
    rms = np.empty(n, dtype=np.float64)
    for i in range(n):
        blk = data[i * win:(i + 1) * win].astype(np.float32) / 32768.0
        rms[i] = math.sqrt(float(np.mean(blk * blk))) if len(blk) else 0.0
    db = 20 * np.log10(np.maximum(rms, 1e-6))
    speech = db > -55  # 무음 구간은 키우지 않는다
    gain_db = np.where(speech, np.clip(target_db - db, -max_gain_db, max_gain_db), 0.0)
    # 앞뒤 5초로 부드럽게
    k = np.ones(11) / 11
    gain_db = np.convolve(np.pad(gain_db, 5, mode="edge"), k, mode="valid") if n else gain_db
    return 10 ** (gain_db / 20)


def pcm_to_wav(pcm: Path, samplerate: int, out: Path, normalize: bool = False) -> Path:
    """raw PCM(모노 16bit)에 WAV 머리를 붙여 쓴다. normalize면 구간별 음량 보정."""
    data = np.memmap(pcm, dtype="<i2", mode="r")
    gains = _normalize_gains(pcm, samplerate) if normalize and len(data) else None
    tmp = out.with_name(out.stem + ".tmp.wav")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(samplerate)
        for start in range(0, len(data), _CHUNK):
            blk = np.asarray(data[start:start + _CHUNK])
            if gains is not None:
                idx = np.minimum((np.arange(start, start + len(blk)) // samplerate), len(gains) - 1)
                blk = np.clip(blk.astype(np.float32) * gains[idx], -32768, 32767).astype("<i2")
            w.writeframes(blk.tobytes())
    tmp.replace(out)
    return out


def pcm_to_m4a(pcm: Path, samplerate: int, out: Path, bitrate: str = "32k", normalize: bool = True) -> Path:
    if BACKEND == "av":
        from . import audio_av

        gains = _normalize_gains(pcm, samplerate) if normalize and pcm.stat().st_size else None
        return audio_av.pcm_to_m4a(pcm, samplerate, out, _bitrate_bps(bitrate), gains)
    wav = out.with_name(out.stem + ".src.wav")
    tmp = out.with_name(out.stem + ".tmp.m4a")
    try:
        pcm_to_wav(pcm, samplerate, wav, normalize=normalize)
        _run([AFCONVERT, "-f", "m4af", "-d", "aac", "-b", str(_bitrate_bps(bitrate)), "-c", "1", str(wav), str(tmp)])
        tmp.replace(out)
    finally:
        wav.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
    return out


def pcm_to_wav16k(pcm: Path, samplerate: int, out: Path) -> Path:
    if BACKEND == "av":
        from . import audio_av

        return audio_av.pcm_to_wav16k(pcm, samplerate, out)
    wav = out.with_name(out.stem + ".src.wav")
    tmp = out.with_name(out.stem + ".tmp.wav")
    try:
        pcm_to_wav(pcm, samplerate, wav)
        _run([AFCONVERT, "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(wav), str(tmp)])
        tmp.replace(out)
    finally:
        wav.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
    return out


def to_wav16k(src: Path, out: Path) -> Path:
    """압축된 녹음(m4a) → 16kHz 모노 WAV (원본 PCM이 없을 때 전사용)."""
    if BACKEND == "av":
        from . import audio_av

        return audio_av.to_wav16k(src, out)
    _run([AFCONVERT, "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(src), str(out)])
    return out


def duration_sec(path: Path) -> float:
    if BACKEND == "av":
        from . import audio_av

        try:
            return audio_av.duration_sec(path)
        except Exception as e:
            raise AudioError(str(e)) from e
    r = subprocess.run([AFINFO, str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    m = re.search(r"estimated duration:\s*([\d.]+)", r.stdout)
    if r.returncode != 0 or not m:
        raise AudioError(t(f"길이를 알 수 없습니다: {path}", f"Could not determine duration: {path}"))
    return float(m.group(1))


def split_by_size(src: Path, max_bytes: int, out_dir: Path, stem: str) -> list[Path]:
    """src(m4a)가 max_bytes 이하면 그대로, 넘으면 같은 길이로 나눠 다시 압축한다."""
    if BACKEND == "av":
        from . import audio_av

        try:
            return audio_av.split_by_size(src, max_bytes, out_dir, stem)
        except ValueError as e:
            raise AudioError(str(e)) from e
    size = src.stat().st_size
    if size <= max_bytes:
        return [src]
    decoded = out_dir / f"{stem}.decoded.wav"
    try:
        _run([AFCONVERT, "-f", "WAVE", "-d", "LEI16", "-c", "1", str(src), str(decoded)])
        with wave.open(str(decoded), "rb") as w:
            sr, frames = w.getframerate(), w.getnframes()
        bps = max(int(size * 8 / max(frames / sr, 1)), 16000)  # 원본과 비슷한 비트레이트
        n = math.ceil(size / (max_bytes * 0.92))
        for _ in range(6):
            per = math.ceil(frames / n)
            parts: list[Path] = []
            with wave.open(str(decoded), "rb") as w:
                for i in range(n):
                    piece = out_dir / f"{stem}_{i + 1}of{n}.wav"
                    with wave.open(str(piece), "wb") as pw:
                        pw.setnchannels(1)
                        pw.setsampwidth(2)
                        pw.setframerate(sr)
                        pw.writeframes(w.readframes(per))
                    p = out_dir / f"{stem}_{i + 1}of{n}.m4a"
                    _run([AFCONVERT, "-f", "m4af", "-d", "aac", "-b", str(bps), "-c", "1", str(piece), str(p)])
                    piece.unlink(missing_ok=True)
                    parts.append(p)
            if all(p.stat().st_size <= max_bytes for p in parts):
                log.info("오디오 %d개로 분할 (%.1fMB)", n, size / 1e6)
                return parts
            for p in parts:
                p.unlink(missing_ok=True)
            n += 1
        raise AudioError(t("오디오를 첨부 한도 이하로 나누지 못했습니다",
                           "Could not split the recording below the attachment limit"))
    finally:
        decoded.unlink(missing_ok=True)


def read_wav_mono_f32(path: Path) -> np.ndarray:
    """16bit 모노 WAV → float32 배열 (Whisper 입력용, ffmpeg 없이)."""
    with wave.open(str(path), "rb") as w:
        raw = w.readframes(w.getnframes())
        ch = w.getnchannels()
    x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    return x.reshape(-1, ch).mean(axis=1) if ch > 1 else x
