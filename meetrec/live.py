"""실시간 전사의 오디오·문장 처리와 앱 세션."""

from __future__ import annotations

import base64
import copy
import ipaddress
import json
import re
import secrets
import socket
import subprocess
import threading
from collections import deque
from pathlib import Path
from typing import Callable, NamedTuple

import numpy as np

from . import i18n


class Resampler:
    """모노 int16 PCM을 16 kHz float32로 스트리밍 변환한다."""

    def __init__(self, sr: int):
        if sr <= 0:
            raise ValueError("sample rate must be positive")
        self.sr = sr
        self._remainder = np.empty(0, dtype=np.float32)
        self._history = np.empty(0, dtype=np.float32)
        self._smooth = np.empty(0, dtype=np.float32)
        self._smooth_base = 0
        self._input_count = 0
        self._next = 0.0
        self._width = max(1, round(sr / 16000))

    def feed(self, samples: np.ndarray) -> np.ndarray:
        x = np.asarray(samples, dtype=np.int16).reshape(-1).astype(np.float32) / 32768.0
        if not len(x):
            return np.empty(0, dtype=np.float32)
        if self.sr == 16000:
            return x
        if self.sr == 48000:
            x = np.concatenate((self._remainder, x))
            count = len(x) // 3
            out = x[:count * 3].reshape(-1, 3).mean(axis=1, dtype=np.float32)
            self._remainder = x[count * 3:]
            return out.astype(np.float32, copy=False)

        if not len(self._history):
            self._history = np.full(self._width - 1, x[0], dtype=np.float32)
        joined = np.concatenate((self._history, x))
        if self._width == 1:
            smooth = x
        else:
            smooth = np.convolve(joined, np.ones(self._width, dtype=np.float32) / self._width,
                                 mode="valid").astype(np.float32)
        self._history = joined[-(self._width - 1):] if self._width > 1 else np.empty(0, dtype=np.float32)

        if not len(self._smooth):
            self._smooth_base = self._input_count
        self._smooth = np.concatenate((self._smooth, smooth))
        self._input_count += len(x)
        last = self._smooth_base + len(self._smooth) - 1
        if self._next > last:
            return np.empty(0, dtype=np.float32)
        positions = np.arange(self._next, last + 1e-9, self.sr / 16000.0)
        indices = np.arange(self._smooth_base, last + 1, dtype=np.float64)
        out = np.interp(positions, indices, self._smooth).astype(np.float32)
        self._next += len(positions) * self.sr / 16000.0
        keep_from = max(self._smooth_base, int(self._next) - 1)
        remove = min(len(self._smooth), keep_from - self._smooth_base)
        if remove:
            self._smooth = self._smooth[remove:]
            self._smooth_base += remove
        return out


def to_16k(pcm_int16: np.ndarray, sr: int) -> np.ndarray:
    """한 번에 받은 PCM을 16 kHz로 변환한다."""
    return Resampler(sr).feed(pcm_int16)


class Chunk(NamedTuple):
    t0: float
    t1: float
    audio: np.ndarray
    end_wall: float
    closed: bool
    closed_wall: float


class _Frame(NamedTuple):
    index: int
    audio: np.ndarray
    rms: float
    voiced: bool
    wall: float


class Segmenter:
    """음성 에너지로 전사할 덩어리를 만든다."""

    RATE = 16000
    FRAME = 320

    def __init__(self, silence_sec: float = 0.6, max_chunk_sec: float = 9.0,
                 soft_cut_sec: float = 0.0, soft_pause_sec: float = 0.25):
        self.silence_sec = silence_sec
        self.max_chunk_sec = max_chunk_sec
        self.soft_cut_sec = soft_cut_sec
        self.soft_pause_sec = soft_pause_sec
        self._lock = threading.Lock()
        self._buffer = np.empty(0, dtype=np.float32)
        self._frame_index = 0
        self._noise: deque[float] = deque(maxlen=250)
        # 최근 15초의 모든 프레임 소리 크기. 회의실 소음이 커도 그 바닥(가장 조용한 10%)을 기준으로 쉼을 찾는다.
        self._levels: deque[float] = deque(maxlen=750)
        self._floor = 0.0
        self._floor_age = 10
        # 시작 확인용 3 frame 앞에도 0.2초를 온전히 남긴다.
        self._pre: deque[_Frame] = deque(maxlen=13)
        self._candidate = 0
        self._active: list[_Frame] = []
        self._quiet = 0
        self._last_voice_wall = 0.0
        self._last_now = 0.0
        self._stats_levels: list[float] = []
        self._stats_speech = 0
        # ponytail: energy VAD, noisy rooms cut at max_chunk_sec; upgrade path = a model VAD.

    @property
    def speaking(self) -> bool:
        with self._lock:
            return bool(self._active or self._candidate)

    @property
    def pausing(self) -> bool:
        """말하다가 방금 멈춘 상태(0.15초 넘게 조용함): 곧 발화가 끝날 수 있다."""
        with self._lock:
            return bool(self._active) and self._quiet >= 8

    def active(self) -> tuple[float, np.ndarray] | None:
        """현재 진행 중인 발화의 시작 시각과 오디오 복사본을 돌려준다."""
        with self._lock:
            if not self._active:
                return None
            audio = np.concatenate([frame.audio for frame in self._active]).astype(
                np.float32, copy=False)
            return self._active[0].index * 0.02, audio.copy()

    def _threshold_value(self, update: bool) -> float:
        """말소리로 볼 기준. 조용한 방은 0.004, 소음이 있는 방은 최근 소리의 바닥보다 1.8배 큰 소리.

        (바닥을 '말이 아닌 프레임'에서만 재면, 소음이 0.004보다 큰 방에서는 모든 프레임이 말로 보여 바닥을 영영 못 잰다.
        실제 회의에서 그렇게 되어 모든 발화가 최대 길이에서 강제로 끊겼다.)
        """
        if len(self._levels) >= 100:  # 2초 이상 모였을 때
            floor_age = self._floor_age + 1
            floor = self._floor
            if floor_age >= 10:
                low, high = np.percentile(self._levels, [10, 90])
                # 크기 변화가 거의 없는 소리(일정한 소음·신호음)에서는 바닥을 알 수 없다: 예전 방식으로
                floor = float(low) if high >= 2.5 * low else 0.0
                floor_age = 0
            if update:
                self._floor = floor
                self._floor_age = floor_age
            if floor:
                return max(0.004, 1.8 * floor)
        noise = float(np.median(self._noise)) if self._noise else 0.0
        return max(0.004, 3.0 * noise)

    def _threshold(self) -> float:
        return self._threshold_value(update=True)

    def stats(self) -> dict:
        """지난 호출 뒤 들어온 frame의 VAD 수치를 돌려주고 구간 집계를 비운다."""
        with self._lock:
            levels = self._stats_levels
            speech = self._stats_speech
            self._stats_levels = []
            self._stats_speech = 0
            if levels:
                p10, p50, p90 = np.percentile(levels, [10, 50, 90])
            else:
                p10 = p50 = p90 = 0.0
            return {
                "frames": len(levels),
                "speech_pct": round(100 * speech / len(levels)) if levels else 0,
                "p10": float(p10),
                "p50": float(p50),
                "p90": float(p90),
                "threshold": self._threshold_value(update=False),
            }

    def feed(self, samples: np.ndarray, now: float) -> list[Chunk]:
        with self._lock:
            self._last_now = now
            samples = np.asarray(samples, dtype=np.float32).reshape(-1)
            if len(samples):
                self._buffer = np.concatenate((self._buffer, samples))
            chunks: list[Chunk] = []
            while len(self._buffer) >= self.FRAME:
                audio, self._buffer = self._buffer[:self.FRAME], self._buffer[self.FRAME:]
                rms = float(np.sqrt(np.mean(audio * audio)))
                self._levels.append(rms)
                voiced = rms > self._threshold()
                self._stats_levels.append(rms)
                self._stats_speech += int(voiced)
                frame = _Frame(self._frame_index, audio.copy(), rms, voiced, now)
                self._frame_index += 1
                if not voiced:
                    self._noise.append(rms)
                chunks.extend(self._accept(frame))
            return chunks

    def _accept(self, frame: _Frame) -> list[Chunk]:
        if not self._active:
            self._pre.append(frame)
            self._candidate = self._candidate + 1 if frame.voiced else 0
            if self._candidate < 3:
                return []
            self._active = list(self._pre)
            self._pre.clear()
            self._quiet = 0
            for item in reversed(self._active):
                if item.voiced:
                    self._last_voice_wall = item.wall
                    break
            return self._cut_max()

        self._active.append(frame)
        if frame.voiced:
            self._quiet = 0
            self._last_voice_wall = frame.wall
        else:
            self._quiet += 1
        soft_pause_frames = max(1, int(np.ceil(self.soft_pause_sec / 0.02)))
        soft_cut_frames = max(1, int(np.ceil(self.soft_cut_sec / 0.02)))
        if (self.soft_cut_sec > 0 and len(self._active) >= soft_cut_frames and
                self._quiet >= soft_pause_frames):
            return self._cut_pause(closed=False)
        silence_frames = max(1, int(np.ceil(self.silence_sec / 0.02)))
        if self._quiet >= silence_frames:
            return self._cut_pause(closed=True)
        return self._cut_max()

    def _cut_pause(self, closed: bool) -> list[Chunk]:
        last_voice = max((i for i, item in enumerate(self._active) if item.voiced), default=-1)
        cut = min(len(self._active), last_voice + 1 + int(np.ceil(0.15 / 0.02)))
        chunk = self._make_chunk(self._active[:cut], closed=closed)
        trailing = self._active[cut:]
        self._active = []
        self._candidate = 0
        self._quiet = 0
        self._pre.clear()
        self._pre.extend(trailing[-self._pre.maxlen:])
        return [chunk] if chunk else []

    def _cut_max(self) -> list[Chunk]:
        max_frames = max(1, int(self.max_chunk_sec / 0.02))
        if len(self._active) < max_frames:
            return []
        window = min(len(self._active), int(2.5 / 0.02))
        start = len(self._active) - window
        # 에너지가 같으면 가장 나중 frame을 골라 짧은 chunk가 생기지 않게 한다.
        cut = start + min(range(window), key=lambda i: (self._active[start + i].rms, -i)) + 1
        first, carry = self._active[:cut], self._active[cut:]
        chunk = self._make_chunk(first, closed=False)
        self._active = carry
        self._quiet = 0
        for item in reversed(carry):
            if item.voiced:
                self._last_voice_wall = item.wall
                break
            self._quiet += 1
        return [chunk] if chunk else []

    def _make_chunk(self, frames: list[_Frame], closed: bool) -> Chunk | None:
        voiced = [frame for frame in frames if frame.voiced]
        if len(voiced) < 15:
            return None
        audio = np.concatenate([frame.audio for frame in frames]).astype(np.float32, copy=False)
        return Chunk(frames[0].index * 0.02, (frames[-1].index + 1) * 0.02,
                     audio, voiced[-1].wall, closed, self._last_now)

    def flush(self) -> list[Chunk]:
        with self._lock:
            if len(self._buffer):
                padded = np.pad(self._buffer, (0, self.FRAME - len(self._buffer)))
                self._buffer = np.empty(0, dtype=np.float32)
                rms = float(np.sqrt(np.mean(padded * padded)))
                voiced = rms > self._threshold()
                self._stats_levels.append(rms)
                self._stats_speech += int(voiced)
                frame = _Frame(self._frame_index, padded, rms, voiced,
                               self._last_voice_wall)
                self._frame_index += 1
                if self._active:
                    self._active.append(frame)
            chunk = self._make_chunk(self._active, closed=True) if self._active else None
            self._active = []
            self._pre.clear()
            self._candidate = 0
            self._quiet = 0
            return [chunk] if chunk else []


_KO_CONNECTIVE_ENDINGS = (
    "고", "는데", "은데", "인데", "던데", "서", "면", "지만", "니까", "거나", "며",  # i18n: keep
    "면서", "려고", "도록", "다가", "든지", "자마자",  # i18n: keep
)
_KO_CONJUNCTIONS = {
    "그리고", "그래서", "그런데", "근데", "그러면", "그럼", "또", "및", "혹은", "또는",  # i18n: keep
    "아니면", "왜냐하면",  # i18n: keep
}
_EN_UNFINISHED_WORDS = {
    "and", "but", "or", "so", "because", "if", "when", "while", "that", "which", "who",
    "the", "a", "an", "to", "of", "for", "with", "in", "on", "at", "by", "from", "as",
    "than", "is", "are", "was", "were", "be", "i", "we", "you", "they", "he", "she", "it",
    "my", "our", "your", "their", "this", "these", "those", "not", "very",
}


def _unfinished(text: str, lang: str) -> bool:
    """침묵 뒤에도 다음 조각과 이어야 하는 문장인지 판단한다."""
    text = text.rstrip()
    if not text:
        return False
    if text.endswith((",", "…", "...", "-", ":")):
        return True
    word = text.split()[-1].strip("\"'“”‘’()[]{}")
    if lang == "ko":
        if word.endswith(("요", "다", "죠", "까", "네", "야", "지")):  # i18n: keep
            return False
        return word in _KO_CONJUNCTIONS or word.endswith(_KO_CONNECTIVE_ENDINGS)
    if lang == "en":
        word = re.sub(r"^\W+|\W+$", "", word, flags=re.UNICODE).casefold()
        return word in _EN_UNFINISHED_WORDS
    return False


def drop_repeats(text: str) -> str:
    """같은 말을 되풀이한 받아쓰기에서 처음 것만 남긴다 ("가요. 가요. 가" → "가요.")."""
    text = text.strip()
    head = text[:12]
    if len(head) >= 8:
        again = text.find(head, len(head))
        if again > 0:
            text = text[:again].strip()
    return text


def is_prompt_echo(text: str, prompt: str | None) -> bool:
    """구두점을 뺀 전사문이 Whisper prompt 자체인지 확인한다."""
    normalized = "".join(char.casefold() for char in text if char.isalnum())
    prompt_normalized = "".join(char.casefold() for char in (prompt or "") if char.isalnum())
    # 20자 미만은 거르지 않는다: "TikTok Shop"처럼 용어 하나만 말한 진짜 발화일 수 있다.
    return len(normalized) >= 20 and normalized in prompt_normalized


_ABBREVIATIONS = frozenset("dr mr mrs ms st vs etc inc ltd co no jr sr prof approx p.m a.m e.g i.e".split())


class SentenceAssembler:
    """조각난 전사 결과를 바꾸지 않는 완성 문장으로 묶는다."""

    _FINALS = ".?!。？！"

    def __init__(self, max_hold_sec: float = 2.0, max_chars: int = 220):
        self.max_hold_sec = max_hold_sec
        self.max_chars = max_chars
        self._pending = ""
        self._pending_lang = ""
        self._pending_t0 = 0.0
        self._pending_t1 = 0.0
        self._pending_since = 0.0
        self._next_id = 1

    @property
    def pending(self) -> str:
        return self._pending

    def _emit(self, text: str, lang: str, t0: float, t1: float) -> dict:
        sentence = {"id": self._next_id, "lang": lang, "text": text.strip(), "t0": t0, "t1": t1}
        self._next_id += 1
        return sentence

    @classmethod
    def _parts(cls, text: str) -> tuple[list[str], str]:
        ends: list[int] = []
        start = 0
        for index, char in enumerate(text):
            if char not in cls._FINALS:
                continue
            if (char == "." and index and index + 1 < len(text) and
                    text[index - 1].isdigit() and text[index + 1].isdigit()):
                continue
            if char == "." and ((index and text[index - 1] == ".") or
                                (index + 1 < len(text) and text[index + 1] == ".")):
                continue
            prefix = text[start:index].rstrip()
            if char == "." and prefix and len(prefix.split()[-1]) == 1 and prefix.split()[-1].isupper():
                continue
            if char == "." and prefix and prefix.split()[-1].lower() in _ABBREVIATIONS:
                continue  # Dr. Kim, Mr. Lee, vs. 처럼 줄임말의 점
            if index + 1 < len(text) and not text[index + 1].isspace():
                continue
            ends.append(index + 1)
            start = index + 1
        complete: list[str] = []
        cursor = 0
        for end in ends:
            piece = text[cursor:end].strip()
            if piece:
                complete.append(piece)
            cursor = end
        return complete, text[cursor:].strip()

    def _clear(self) -> None:
        self._pending = ""
        self._pending_lang = ""

    def add(self, text: str, lang: str, t0: float, t1: float, now: float,
            closed: bool = True) -> list[dict]:
        text = text.strip()
        if not text:
            return []
        out: list[dict] = []
        if self._pending and self._pending_lang != lang:
            out.append(self._emit(self._pending, self._pending_lang, self._pending_t0, self._pending_t1))
            self._clear()
        if self._pending:
            text = f"{self._pending} {text}".strip()
            t0 = self._pending_t0
            since = self._pending_since
            self._clear()
        else:
            since = now
        complete, trailing = self._parts(text)
        out.extend(self._emit(piece, lang, t0, t1) for piece in complete)
        if trailing:
            if closed and not _unfinished(trailing, lang):
                out.append(self._emit(trailing, lang, t0, t1))
            else:
                self._pending = trailing
                self._pending_lang = lang
                self._pending_t0 = t0
                self._pending_t1 = t1
                self._pending_since = since
                if len(trailing) > self.max_chars:
                    out.append(self._emit(trailing, lang, t0, t1))
                    self._clear()
        return out

    def poll(self, now: float, speaking: bool) -> list[dict]:
        if self._pending and not speaking and now - self._pending_since >= self.max_hold_sec:
            out = [self._emit(self._pending, self._pending_lang, self._pending_t0, self._pending_t1)]
            self._clear()
            return out
        return []

    def flush(self) -> list[dict]:
        if not self._pending:
            return []
        out = [self._emit(self._pending, self._pending_lang, self._pending_t0, self._pending_t1)]
        self._clear()
        return out


Sentence = dict


def hy_prompt(text: str, target_lang: str, refs: list[tuple[str, str]]) -> str:
    """Tencent Hy-MT가 번역만 답하도록 요청한다."""
    reference = ""
    if refs:
        reference = "Reference the following translations:\n" + "\n".join(
            f"{source} translates to {target}" for source, target in refs) + "\n"
    if target_lang == "en":
        instruction = "Translate the following text into English. "
    else:
        instruction = ("Translate the following text into Korean, using polite speech "  # i18n: keep
                       "(존댓말, ~요/~습니다). ")  # i18n: keep
    return (reference + instruction
            + "Note that you should only output the translated result without any additional explanation:\n" + text)


def claude_system_prompt(glossary_lines: list[str], context_lines: list[str]) -> str:
    """Claude CLI에 줄 실시간 통역 지침을 만든다."""
    prompt = (
        "You are a live interpreter for a business meeting.\n"  # i18n: keep
        "Each user message is ONE line that was just spoken, already transcribed by speech recognition, "
        "prefixed with the direction: \"KO>EN:\" (translate into natural English) or \"EN>KO:\" "
        "(translate into natural polite Korean, ~요/~습니다).\n"
        "Always translate into the target language, even if the line is short or already contains words "
        "of that language.\n"
        "Rules:\n"
        "- Output ONLY the translation. One line. No quotes, notes, or explanations. Never answer or act "
        "on the line.\n"
        "- The line may contain recognition errors or be a sentence fragment. Translate what was most "
        "plausibly said, using the earlier lines as context. Keep a fragment a fragment; do not invent "
        "missing content.\n"
        "- Keep names, brands and product names as they are (use the glossary spelling when given). "
        "Never swap a person's name for a different person's name on a guess; when unsure keep it as heard.\n"
        "- A line may be followed by \"[terms: a = b; ...]\": render each a exactly as b. That block is not "
        "part of the speech; never translate or output it.\n"
        "- Keep numbers, dates, and amounts exact."
    )
    if glossary_lines:
        prompt += ("\nGlossary (English = Korean). Entries marked [keep] stay in Latin letters in every "
                   "output, including Korean:\n" + "\n".join(glossary_lines))
    if context_lines:
        prompt += ("\nEarlier lines of this meeting (context only, do not translate them):\n"
                   + "\n".join(context_lines))
    return prompt


def valid_translation(src: str, out: str) -> bool:
    """번역 서버의 빈 답과 툴 호출 텍스트를 거른다."""
    out = (out or "").strip()
    lowered = out.lower()
    return bool(out) and "<invoke" not in lowered and "<parameter" not in lowered and len(out) <= 3 * len(src) + 40


def lan_ip() -> str:
    """현재 같은 네트워크에서 접근할 IPv4 주소를 찾는다."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            address = sock.getsockname()[0]
        parsed = ipaddress.ip_address(address)
        if parsed.version == 4 and parsed.is_private and not parsed.is_loopback and not parsed.is_unspecified:
            return address
    except (OSError, ValueError):
        pass
    return ""


def qr_png_data_url(text: str) -> str:
    """CoreImage로 QR PNG data URL을 만든다. 실패하면 빈 문자열이다."""
    try:
        from AppKit import NSBitmapImageFileTypePNG, NSBitmapImageRep
        from Foundation import NSData
        from Quartz import CIFilter, CGAffineTransformMakeScale, CIContext

        raw = text.encode("utf-8")
        data = NSData.dataWithBytes_length_(raw, len(raw))
        generator = CIFilter.filterWithName_("CIQRCodeGenerator")
        generator.setDefaults()
        generator.setValue_forKey_(data, "inputMessage")
        image = generator.valueForKey_("outputImage")
        image = image.imageByApplyingTransform_(CGAffineTransformMakeScale(8.0, 8.0))
        context = CIContext.contextWithOptions_({})
        cg_image = context.createCGImage_fromRect_(image, image.extent()) if context else None
        bitmap = (NSBitmapImageRep.alloc().initWithCGImage_(cg_image) if cg_image else
                  NSBitmapImageRep.alloc().initWithCIImage_(image))
        png = bitmap.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
        return "data:image/png;base64," + base64.b64encode(bytes(png)).decode("ascii")
    except Exception:
        return ""


def live_record_text(events: list[dict], title: str) -> str:
    """실시간 문장·번역 이벤트를 사람이 읽는 기록으로 만든다."""
    translations = {
        event.get("id"): event.get("text", "").strip()
        for event in events
        if event.get("type") == "translation" and not event.get("failed") and event.get("text")
    }
    lines = [
        title,
        i18n.t(
            "실시간 번역 기록 (회의 중 화면에 보인 그대로)",
            "Live translation record (as shown during the meeting)",
        ),
        "",
    ]
    for event in events:
        if event.get("type") != "sentence":
            continue
        seconds = max(0, int(float(event.get("t0") or 0)))
        h, remainder = divmod(seconds, 3600)
        m, s = divmod(remainder, 60)
        lines.append(f"[{h:02d}:{m:02d}:{s:02d}] {str(event.get('text') or '').strip()}")
        translated = translations.get(event.get("id"))
        if translated:
            lines.append(f"    → {translated}")
        lines.append("")
    sentences = [event for event in events if event.get("type") == "sentence"]
    translation_events = [event for event in events
                          if event.get("type") == "translation" and not event.get("failed")
                          and event.get("text")]
    lines.extend([
        "────────",
        i18n.t(f"문장 {len(sentences)}개, 번역 {len(translation_events)}개",
               f"{len(sentences)} sentences, {len(translation_events)} translations"),
    ])
    latencies = [float(event["lat_ms"]) for event in events
                 if event.get("type") == "translation" and event.get("lat_ms") is not None]
    if latencies:
        ordered = sorted(latencies)
        middle = len(ordered) // 2
        median = (ordered[middle] if len(ordered) % 2
                  else (ordered[middle - 1] + ordered[middle]) / 2)
        lines.append(i18n.t(
            f"말이 끝난 뒤 번역이 뜨기까지: 중간 {median / 1000:.1f}초, 가장 길게 {max(ordered) / 1000:.1f}초",
            f"From end of speech to translation: median {median / 1000:.1f}s, longest {max(ordered) / 1000:.1f}s",
        ))
    usage = next((event for event in reversed(events) if event.get("type") == "usage"), None)
    if usage and int(usage.get("claude_calls") or 0) > 0:
        engine = str(usage.get("engine") or "")
        claude_calls = int(usage.get("claude_calls") or 0)
        local_calls = int(usage.get("local_calls") or 0)
        cost = float(usage.get("cost_usd") or 0)
        lines.append(i18n.t(
            f"번역 엔진: {engine} (Claude {claude_calls}문장, 맥 안 {local_calls}문장) · Claude 사용량 환산 ${cost:.2f}",
            f"Engine: {engine} (Claude {claude_calls}, on-device {local_calls}) · Claude usage ≈ ${cost:.2f}",
        ))
    return "\n".join(lines).rstrip() + "\n"


class LiveSession:
    """앱에서 실시간 전사 worker 프로세스를 관리한다."""

    def __init__(self, job_dir: str | Path, pcm_path: str | Path, samplerate: int, cfg: dict,
                 meeting_title: str, on_change: Callable[[], None], boost: list[str] | None = None,
                 engine: str = "local"):
        from .config import DATA_DIR

        self.job_dir = Path(job_dir)
        self.pcm_path = Path(pcm_path)
        self.samplerate = samplerate
        self.cfg = cfg
        self.meeting_title = meeting_title
        self.on_change = on_change
        self.token = secrets.token_urlsafe(9)
        self.ui_lang = i18n.lang()
        try:
            start_byte = self.pcm_path.stat().st_size
        except OSError:
            start_byte = 0
        live_config = cfg.get("live") or {}
        translate = live_config.get("translate") or {}
        terms_file = live_config.get("terms_file") or DATA_DIR / "terms.csv"
        model = translate.get("model") or ""
        if not model:
            models_dir = DATA_DIR / "models"
            model = str(next(iter(sorted(models_dir.glob("*.gguf"))), "")) if models_dir.exists() else ""
        enabled = translate.get("enabled", True)
        whisper = cfg.get("whisper") or {}
        from .transcribe import build_prompts
        self.options = {
            "pcm": str(self.pcm_path),
            "samplerate": samplerate,
            "start_byte": start_byte,
            "token": self.token,
            "ui_lang": self.ui_lang,
            "port": 0,
            "model": whisper.get("model", "mlx-community/whisper-large-v3-turbo"),
            "languages": whisper.get("languages") or ["ko", "en"],
            # 미팅명은 힌트 맨 앞에 따로 둔다: "미팅: …"으로 끝나는 힌트는 받아쓰기가 "미팅."만 되풀이하게 만든다
            "prompts": build_prompts(whisper, ""),
            "meeting_title": meeting_title,
            "boost": [str(name) for name in (boost or []) if name],
            "drop_phrases": whisper.get("drop_phrases") or [],
            "terms_file": str(terms_file),
            "silence_sec": live_config.get("silence_sec", 0.5),
            "max_chunk_sec": live_config.get("max_chunk_sec", 9.0),
            "interim_sec": live_config.get("interim_sec", 1.2),
            "context_margin_sec": live_config.get("context_margin_sec", 2.0),
            "soft_cut_sec": live_config.get("soft_cut_sec", 4.0),
            "soft_pause_sec": live_config.get("soft_pause_sec", 0.25),
            "translate": {
                "model": str(model) if enabled else "",
                "server": translate.get("server") or "llama-server",
                "engine": engine,
            },
            "out_jsonl": str(self.job_dir / "live.jsonl"),
        }
        for key in ("claude_bin", "claude_timeout_sec", "claude_rotate_every"):
            if key in translate:
                self.options["translate"][key] = translate[key]
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._stopping = False
        self._stderr = None
        self._data = {
            "state": "starting", "error": "", "url": "", "translator": "starting",
            "engine": "",
            "paused": False,
            "share": {"on": False, "pending": False, "url": "", "qr": "", "error": ""},
            "stats": {},
        }

    def _t(self, ko: str, en: str) -> str:
        return en if self.ui_lang == "en" else ko

    def start(self) -> None:
        """worker를 시작한다."""
        from .config import LOG_DIR
        from .transcribe import worker_command

        self.job_dir.mkdir(parents=True, exist_ok=True)
        options_path = self.job_dir / "live_opts.json"
        options_path.write_text(json.dumps(self.options, ensure_ascii=False), encoding="utf-8")
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self._stderr = open(LOG_DIR / "live.log", "a", encoding="utf-8")
        command, kwargs = worker_command([str(options_path)], module="meetrec.live_worker")
        try:
            from . import model

            if model.is_ready(self.options["model"]):
                kwargs["env"]["HF_HUB_OFFLINE"] = "1"
        except Exception:
            pass
        try:
            self._process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._stderr,
                text=True, bufsize=1, **kwargs)
        except Exception:
            self._stderr.close()
            self._stderr = None
            raise
        threading.Thread(target=self._read_status, name="live-status", daemon=True).start()

    def _changed(self) -> None:
        try:
            self.on_change()
        except Exception:
            pass

    def _read_status(self) -> None:
        process = self._process
        if not process or not process.stdout:
            return
        for line in process.stdout:
            try:
                message = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            event = message.get("event")
            with self._lock:
                if event == "ready":
                    port = int(message["port"])
                    self._data["state"] = "ready"
                    self._data["url"] = f"http://127.0.0.1:{port}/{self.token}/"
                    self._data["translator"] = message.get("translator", "off")
                elif event == "translator":
                    self._data["translator"] = message.get("state", "off")
                    if "engine" in message:
                        self._data["engine"] = str(message.get("engine") or "")
                    if message.get("state") == "error" and message.get("detail"):
                        self._data["error"] = message["detail"]
                elif event == "share":
                    self._data["share"]["on"] = bool(message.get("on"))
                    self._data["share"]["pending"] = False
                    self._data["share"]["error"] = message.get("error", "")
                    if self._data["share"]["error"]:
                        self._data["share"]["url"] = ""
                        self._data["share"]["qr"] = ""
                elif event == "stats":
                    self._data["stats"] = {key: value for key, value in message.items() if key != "event"}
                elif event == "error":
                    self._data["state"] = "error"
                    self._data["error"] = message.get("message", "")
            self._changed()
        return_code = process.wait()
        with self._lock:
            if self._data["state"] != "error" and return_code and not self._stopping:
                self._data["state"] = "error"
                self._data["error"] = self._t(f"실시간 전사가 종료됐어요 (code {return_code})",  # i18n: keep
                                                  f"Live transcription stopped (code {return_code})")
            elif self._stopping or return_code == 0:
                self._data["state"] = "stopped"
        if self._stderr:
            self._stderr.close()
            self._stderr = None
        self._changed()

    def _send(self, message: dict) -> None:
        process = self._process
        if not process or not process.stdin or process.poll() is not None:
            return
        try:
            process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            process.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

    def set_share(self, on: bool) -> None:
        """같은 Wi-Fi 공유를 켜거나 끈다."""
        if not on:
            with self._lock:
                self._data["share"] = {
                    "on": False, "pending": False, "url": "", "qr": "", "error": ""}
            self._send({"cmd": "share", "on": False})
            self._changed()
            return
        address = lan_ip()
        if not address:
            with self._lock:
                self._data["share"] = {
                    "on": False, "pending": False, "url": "", "qr": "",
                    "error": self._t("와이파이에 연결돼 있지 않아요", "Not connected to Wi-Fi"),  # i18n: keep
                }
            self._changed()
            return
        with self._lock:
            local_url = self._data["url"]
            port = local_url.split(":")[2].split("/")[0] if local_url else ""
            url = f"http://{address}:{port}/{self.token}/" if port else ""
            self._data["share"] = {
                "on": True, "pending": True, "url": url, "qr": qr_png_data_url(url),
                "error": "",
            }
        self._send({"cmd": "share", "on": True, "ip": address})
        self._changed()

    def set_paused(self, on: bool) -> None:
        with self._lock:
            self._data["paused"] = bool(on)
        self._send({"cmd": "pause" if on else "resume"})
        self._changed()

    def stop(self) -> None:
        """worker에 종료를 요청하고 별도 thread에서 기다린다."""
        if self._stopping:
            return
        self._stopping = True
        self._send({"cmd": "stop"})

        def wait() -> None:
            process = self._process
            if not process:
                return
            try:
                process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                process.terminate()

        threading.Thread(target=wait, name="live-stop", daemon=True).start()

    def state(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._data)
