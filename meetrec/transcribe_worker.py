"""별도 프로세스에서 mlx-whisper 전사를 실행한다.

메뉴바 앱 프로세스에 모델(약 1.6GB)이 계속 올라가 있지 않도록, 전사가 끝나면 프로세스째 메모리를 반환한다.
사용법: python -m meetrec.transcribe_worker <wav> <out.json> <options.json>

언어 자동 판별(language: auto): 녹음 전체에서 말소리가 큰 30초 구간 여러 개를 골라 각각 언어를 판별하고,
후보 언어(기본 ko, en) 확률을 합쳐 가장 높은 언어로 전체를 전사한다.
Whisper 기본 동작(맨 앞 30초만 보고 판별)보다 미팅 시작 잡담·무음에 덜 흔들린다.
"""

from __future__ import annotations

import json
import sys

WINDOW_SEC = 30
SAMPLE_RATE = 16000
SILENCE_RMS = 0.003  # 이보다 조용한 구간은 판별에 쓰지 않음


def pick_windows(rms_by_start: list[tuple[int, float]], count: int, silence: float = SILENCE_RMS) -> list[int]:
    """말소리가 큰 구간부터 count개 (무음 구간 제외). 시작 위치 순으로 돌려준다."""
    loud = [(r, s) for s, r in rms_by_start if r >= silence]
    loud.sort(reverse=True)
    return sorted(s for _, s in loud[:count])


def choose_language(window_probs: list[dict[str, float]], candidates: list[str], fallback: str = "ko") -> tuple[str, dict]:
    """구간별 언어 확률을 합쳐 후보 중 가장 높은 언어를 고른다.

    돌려주는 값: (언어, {"scores": 후보별 평균 점수, "votes": 구간별 1등 언어 수, "windows": 구간 수})
    """
    cands = [c for c in candidates if c] or None
    totals: dict[str, float] = {}
    votes: dict[str, int] = {}
    for probs in window_probs:
        pool = {k: v for k, v in probs.items() if cands is None or k in cands}
        s = sum(pool.values())
        if s <= 0:
            continue
        for k, v in pool.items():
            totals[k] = totals.get(k, 0.0) + v / s
        top = max(pool, key=pool.get)
        votes[top] = votes.get(top, 0) + 1
    n = len(window_probs)
    if not totals:
        return fallback, {"scores": {}, "votes": {}, "windows": n}
    lang = max(totals, key=totals.get)
    scores = {k: round(v / max(n, 1), 3) for k, v in sorted(totals.items(), key=lambda kv: -kv[1])[:5]}
    return lang, {"scores": scores, "votes": votes, "windows": n}


def load_wav(wav: str):
    """16kHz WAV → float32 배열 (ffmpeg 없이)."""
    from meetrec.audio import read_wav_mono_f32

    return read_wav_mono_f32(wav)


def detect_language(audio, model_path: str, candidates: list[str], windows: int = 8) -> tuple[str, dict]:
    import mlx.core as mx
    import numpy as np
    from mlx_whisper.audio import N_FRAMES, log_mel_spectrogram, pad_or_trim
    from mlx_whisper.transcribe import ModelHolder

    model = ModelHolder.get_model(model_path, mx.float16)  # 전사에서 그대로 다시 쓴다 (한 번만 로드)
    audio = np.asarray(audio, dtype=np.float32)
    win = WINDOW_SEC * SAMPLE_RATE
    if len(audio) <= win:
        starts = [0]
    else:
        n = min(max(windows * 3, 1), len(audio) // win + 1)
        starts = sorted({int(x) for x in np.linspace(0, len(audio) - win, num=n)})
    rms = [(s, float(np.sqrt(np.mean(audio[s:s + win] ** 2)))) for s in starts]
    chosen = pick_windows(rms, windows)
    probs = []
    for s in chosen:
        mel = log_mel_spectrogram(mx.array(audio[s:s + win]), n_mels=model.dims.n_mels)
        mel = pad_or_trim(mel, N_FRAMES, axis=-2).astype(mx.float16)
        _, p = model.detect_language(mel)
        probs.append(p)
    return choose_language(probs, candidates, fallback=(candidates or ["ko"])[0])


def is_mixed(detection: dict | None, candidates: list[str]) -> bool:
    """한 미팅에 두 언어가 섞였는지: 들어 본 30초 구간(최대 8곳) 가운데 둘째 언어가 1곳 이상이고 10% 이상.

    (2곳 이상으로 잡았더니 영어가 한 대목에 몰린 미팅을 놓쳤다. 섞였다고 잘못 봐도 조각마다 언어를 판별하므로 손해가 작다.)
    """
    votes = (detection or {}).get("votes") or {}
    counts = sorted((int(votes.get(c, 0)) for c in candidates), reverse=True)
    windows = int((detection or {}).get("windows") or 0)
    return len(counts) >= 2 and counts[1] >= 1 and counts[1] >= 0.10 * max(windows, 1)


def transcribe_chunks(audio, opts: dict) -> tuple[list[dict], str]:
    """한·영이 섞인 미팅: 말이 끊기는 곳마다 잘라 조각마다 언어를 판별해 받아쓴다 (실시간 번역과 같은 방식).

    한 언어로 통째로 받아쓰면 다른 언어로 말한 부분이 엉뚱한 글자가 된다.
    돌려주는 값: (구간 목록, 'en+ko'처럼 많이 쓴 순서의 언어)
    """
    import numpy as np

    from meetrec.live import Segmenter
    from meetrec.live_worker import WhisperEngine

    engine = WhisperEngine({
        "model": opts["model"],
        "languages": opts.get("languages") or ["ko", "en"],
        "prompts": opts.get("prompts_base") or {},
        "meeting_title": opts.get("meeting_title") or "",
        "terms_file": opts.get("terms_file") or "",
        "drop_phrases": opts.get("drop_phrases") or [],
    })
    segmenter = Segmenter(silence_sec=0.6, max_chunk_sec=15.0)
    audio = np.asarray(audio, dtype=np.float32)
    chunks = []
    block = 60 * SAMPLE_RATE
    for start in range(0, len(audio), block):
        chunks.extend(segmenter.feed(audio[start:start + block], 0.0))
    chunks.extend(segmenter.flush())
    segments: list[dict] = []
    seconds: dict[str, float] = {}
    for chunk in chunks:
        language, text = engine(chunk.audio, {})
        if not text:
            continue
        seconds[language] = seconds.get(language, 0.0) + (chunk.t1 - chunk.t0)
        segments.append({"start": float(chunk.t0), "end": float(chunk.t1), "text": text, "language": language,
                         "no_speech_prob": 0.0, "avg_logprob": 0.0})
    total = sum(seconds.values()) or 1.0
    used = [lang for lang, sec in sorted(seconds.items(), key=lambda kv: -kv[1]) if sec >= 0.1 * total]
    return segments, "+".join(used)


def build_prompt(opts: dict, language: str) -> str | None:
    """한 언어로 받아쓸 때의 힌트: 미팅명 → 용어표 이름 → 기본 문장. (힌트가 '미팅: …'으로 끝나면 '미팅.'만 되뇐다)"""
    base = ((opts.get("prompts_base") or {}).get(language) or "").strip()
    if not opts.get("prompts_base"):
        return (opts.get("prompts") or {}).get(language) or None
    title = str(opts.get("meeting_title") or "").strip()
    if title:
        title = f"미팅: {title}." if language == "ko" else f"Meeting: {title}."  # i18n: keep
    hint = ""
    if opts.get("terms_file"):
        from mlx_whisper.tokenizer import get_tokenizer

        from meetrec import terms

        rows = terms.load(opts["terms_file"])
        if rows:
            tokenizer = get_tokenizer(multilingual=True)
            count = lambda text: len(tokenizer.encode(text))  # noqa: E731
            prefix = "참석자와 용어" if language == "ko" else "People and terms"  # i18n: keep
            names = terms.hint(rows, language, count, budget=max(0, 220 - count(f" {title} {prefix}: . {base}")))
            hint = f"{prefix}: {names}." if names else ""
    return " ".join(part for part in (title, hint, base) if part) or None


def main() -> int:
    wav, out_json, opts_json = sys.argv[1], sys.argv[2], sys.argv[3]
    with open(opts_json, encoding="utf-8") as f:
        opts = json.load(f)

    import mlx_whisper

    audio = load_wav(wav)
    language = (opts.get("language") or "auto").strip().lower()
    candidates = opts.get("languages") or ["ko", "en"]
    detection = None
    if language in ("", "auto"):
        language, detection = detect_language(audio, opts["model"], candidates)
        if is_mixed(detection, candidates):
            segments, languages = transcribe_chunks(audio, opts)
            with open(out_json, "w", encoding="utf-8") as f:
                json.dump({"language": languages or language, "mixed": True, "detection": detection,
                           "segments": segments}, f, ensure_ascii=False)
            return 0
    prompt = build_prompt(opts, language)  # 언어별 힌트 문장 (없는 언어면 힌트 없이)

    result = mlx_whisper.transcribe(
        audio,
        path_or_hf_repo=opts["model"],
        language=language,
        initial_prompt=prompt,
        condition_on_previous_text=False,  # 같은 문장이 반복되는 환각을 줄인다
        verbose=None,
    )
    segments = [
        {
            "start": float(s["start"]),
            "end": float(s["end"]),
            "text": s["text"].strip(),
            "no_speech_prob": float(s.get("no_speech_prob", 0.0)),
            "avg_logprob": float(s.get("avg_logprob", 0.0)),
        }
        for s in result.get("segments", [])
    ]
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump({"language": language, "detection": detection, "segments": segments}, f, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
