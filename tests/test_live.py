"""실시간 전사 순수 로직과 앱 세션 테스트."""

from __future__ import annotations

import numpy as np
import pytest

from meetrec import live, transcribe


def _tone(sr: int, seconds: float = 1.0, hz: float = 440.0) -> np.ndarray:
    t = np.arange(round(sr * seconds)) / sr
    return (np.sin(2 * np.pi * hz * t) * 20000).astype(np.int16)


@pytest.mark.parametrize("sr", [48000, 44100])
def test_resampler_streaming_length_and_tone(sr):
    source = _tone(sr)
    resampler = live.Resampler(sr)
    output = np.concatenate([resampler.feed(part) for part in np.array_split(source, 37)])
    assert len(output) == 16000
    peak = np.argmax(np.abs(np.fft.rfft(output)))
    assert peak == pytest.approx(440, abs=1)
    assert output.dtype == np.float32
    assert np.allclose(live.to_16k(source, sr), output, atol=0.02)


def _audio(*parts):
    return np.concatenate([np.full(round(seconds * 16000), level, dtype=np.float32)
                           for seconds, level in parts])


def test_segmenter_silence_split_and_end_wall():
    segmenter = live.Segmenter(silence_sec=0.6)
    assert segmenter.feed(_audio((0.3, 0.001)), now=1.0) == []
    assert segmenter.feed(_audio((0.5, 0.08)), now=2.0) == []
    chunks = segmenter.feed(_audio((0.7, 0.001)), now=3.0)
    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk.t0 == pytest.approx(0.1, abs=0.03)
    assert chunk.t1 == pytest.approx(0.96, abs=0.04)
    assert chunk.end_wall == 2.0
    assert chunk.closed is True
    assert chunk.closed_wall == 3.0
    assert not segmenter.speaking


def test_segmenter_drops_blips_and_cuts_long_audio():
    blip = live.Segmenter(silence_sec=0.6)
    assert blip.feed(_audio((0.1, 0.1), (0.7, 0.0)), now=1.0) == []
    assert blip.flush() == []

    long = live.Segmenter(max_chunk_sec=2.0)
    chunks = long.feed(_audio((4.5, 0.1)), now=5.0)
    assert chunks and all(chunk.closed is False for chunk in chunks)
    chunks += long.flush()
    assert len(chunks) >= 2
    assert sum(len(chunk.audio) for chunk in chunks) >= 4.0 * 16000
    assert all(chunk.end_wall == 5.0 for chunk in chunks)
    assert all(chunk.closed_wall == 5.0 for chunk in chunks)
    assert chunks[-1].closed is True


def test_segmenter_active_returns_float32_copy():
    segmenter = live.Segmenter()
    segmenter.feed(_audio((0.3, 0.001), (1.2, 0.08)), now=2.0)

    active = segmenter.active()

    assert active is not None
    t0, audio = active
    assert t0 == pytest.approx(0.1, abs=0.03)
    assert audio.dtype == np.float32
    assert len(audio) >= 16000
    audio[:] = 0
    assert np.any(segmenter.active()[1])


def test_segmenter_stats_resets_and_does_not_advance_threshold_state():
    segmenter = live.Segmenter()
    segmenter.feed(_audio((1.0, 0.001), (1.0, 0.08)), now=2.0)
    floor_age = segmenter._floor_age

    stats = segmenter.stats()

    assert stats["frames"] == 100
    assert stats["speech_pct"] == 50
    assert stats["p10"] == pytest.approx(0.001)
    assert stats["p50"] == pytest.approx(0.0405)
    assert stats["p90"] == pytest.approx(0.08)
    assert stats["threshold"] >= 0.004
    assert segmenter._floor_age == floor_age
    assert segmenter.stats()["frames"] == 0


def test_segmenter_soft_cut_splits_at_short_pause_and_can_be_disabled():
    utterance = _audio((0.3, 0.001), (4.5, 0.08), (0.3, 0.001),
                       (1.5, 0.08), (0.7, 0.001))
    soft = live.Segmenter(soft_cut_sec=4.0, soft_pause_sec=0.25)
    chunks = soft.feed(utterance, now=8.0)
    chunks += soft.flush()

    assert len(chunks) == 2
    assert chunks[0].closed is False
    assert chunks[1].closed is True

    disabled = live.Segmenter(soft_cut_sec=0.0, soft_pause_sec=0.25)
    chunks = disabled.feed(utterance, now=8.0)
    chunks += disabled.flush()
    assert len(chunks) == 1
    assert chunks[0].closed is True


def test_sentence_assembler_complete_pending_and_language_switch():
    assembler = live.SentenceAssembler()
    out = assembler.add(
        "First sentence. Second one! unfinished", "en", 0.0, 2.0, now=10.0,
        closed=False)
    assert [item["text"] for item in out] == ["First sentence.", "Second one!"]
    assert [item["id"] for item in out] == [1, 2]
    assert assembler.pending == "unfinished"
    out = assembler.add("piece.", "en", 2.0, 3.0, now=11.0)
    assert out[0]["text"] == "unfinished piece."
    assert out[0]["t0"] == 0.0 and out[0]["t1"] == 3.0

    assembler.add("안녕하세요", "ko", 3.0, 4.0, now=12.0, closed=False)
    out = assembler.add("Language changed.", "en", 4.0, 5.0, now=13.0)
    assert [item["text"] for item in out] == ["안녕하세요", "Language changed."]
    assert [item["lang"] for item in out] == ["ko", "en"]


def test_sentence_assembler_timeout_numbers_ellipsis_and_max_chars():
    assembler = live.SentenceAssembler(max_hold_sec=2.5, max_chars=8)
    out = assembler.add("Value 3.5 stays. Wait...", "en", 0.0, 1.0, now=1.0)
    assert [item["text"] for item in out] == ["Value 3.5 stays."]
    assert assembler.pending == "Wait..."
    assert assembler.poll(4.0, speaking=True) == []
    assert assembler.poll(4.0, speaking=False)[0]["text"] == "Wait..."
    assert assembler.add("123456789", "en", 1.0, 2.0, now=5.0)[0]["text"] == "123456789"
    assert assembler.add("final fragment", "en", 2.0, 3.0, now=6.0)[0]["text"] == "final fragment"
    other = live.SentenceAssembler()
    other.add("short fragment", "en", 2.0, 3.0, now=6.0, closed=False)
    assert other.flush()[0]["text"] == "short fragment"


@pytest.mark.parametrize(("text", "lang", "expected"), [
    ("계속하고", "ko", True),
    ("그리고", "ko", True),
    ("했는데요", "ko", False),
    ("진행합니다", "ko", False),
    ("waiting for", "en", True),
    ("it works", "en", False),
    ("either way,", "en", True),
    ("more...", "en", True),
])
def test_unfinished(text, lang, expected):
    assert live._unfinished(text, lang) is expected


def test_sentence_assembler_emits_finished_pause_and_holds_continuation():
    assembler = live.SentenceAssembler()
    assert assembler.max_hold_sec == 2.0
    assert assembler.add("오늘 회의를 시작합니다", "ko", 0, 1, now=1)[0]["text"] == "오늘 회의를 시작합니다"
    assert assembler.add("다음 안건을 확인하고", "ko", 1, 2, now=2) == []
    assert assembler.pending == "다음 안건을 확인하고"
    out = assembler.add("재고입니다", "ko", 2, 3, now=3)
    assert out[0]["text"] == "다음 안건을 확인하고 재고입니다"

    assert assembler.add("we should", "en", 3, 4, now=4, closed=False) == []
    out = assembler.add("continue", "en", 4, 5, now=5, closed=True)
    assert out[0]["text"] == "we should continue"


def test_prompt_echo_ignores_case_and_punctuation():
    prompt = "People and terms: TikTok Shop, GMV, Sample Campaign. Meeting notes."
    assert live.is_prompt_echo("TikTok Shop, GMV, sample campaign", prompt)
    assert live.is_prompt_echo("people and terms: tiktok-shop gmv", prompt)
    assert not live.is_prompt_echo("TikTok Shop", prompt)  # 용어 하나만 말한 진짜 발화
    assert not live.is_prompt_echo("GMV", prompt)
    assert not live.is_prompt_echo("different words", prompt)


def test_hy_prompt_and_translation_validation():
    prompt = live.hy_prompt("안녕 TAP", "en", [("TAP", "TAP")])
    assert prompt.startswith("Reference the following translations:\nTAP translates to TAP\n")
    assert prompt.endswith("without any additional explanation:\n안녕 TAP")
    assert "into English" in prompt
    assert live.hy_prompt("hello", "ko", []) == (
        "Translate the following text into Korean, using polite speech (존댓말, ~요/~습니다). "
        "Note that you should only output the translated result without any additional explanation:\nhello")
    assert live.valid_translation("안녕", "Hello")
    assert not live.valid_translation("hello", "")
    assert not live.valid_translation("hello", "<invoke tool>")
    assert not live.valid_translation("x", "y" * 44)


def test_claude_system_prompt_optional_sections():
    base = live.claude_system_prompt([], [])
    assert "You are a live interpreter for a business meeting." in base
    assert "Output ONLY the translation" in base
    assert "Glossary" not in base
    assert "Earlier lines" not in base

    prompt = live.claude_system_prompt(
        ["Sample Product = 샘플 제품"], ["KO>EN: 이전 문장", "TRANSLATION: Earlier line"])
    assert "Latin letters in every output, including Korean:\nSample Product = 샘플 제품" in prompt
    assert "[terms: a = b; ...]" in prompt
    assert "Earlier lines of this meeting" in prompt
    assert prompt.endswith("KO>EN: 이전 문장\nTRANSLATION: Earlier line")


def test_live_session_defaults_and_explicit_paths(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    models = data_dir / "models"
    models.mkdir(parents=True)
    (models / "b.gguf").write_bytes(b"")
    (models / "a.gguf").write_bytes(b"")
    monkeypatch.setattr("meetrec.config.DATA_DIR", data_dir)
    config = {"whisper": {"model": "whisper", "languages": ["ko", "en"]}}
    recording = tmp_path / "recording.pcm"
    recording.write_bytes(b"123456")
    session = live.LiveSession(tmp_path / "job", recording, 48000,
                               config, "주간 싱크", lambda: None)
    assert session.options["terms_file"] == str(data_dir / "terms.csv")
    assert session.options["translate"]["model"] == str(models / "a.gguf")
    assert session.options["silence_sec"] == 0.5
    assert session.options["max_chunk_sec"] == 9.0
    assert session.options["interim_sec"] == 1.2
    assert session.options["soft_cut_sec"] == 4.0
    assert session.options["soft_pause_sec"] == 0.25
    assert session.options["start_byte"] == 6
    assert session.options["meeting_title"] == "주간 싱크"  # 미팅명은 따로 넘긴다 (힌트 맨 앞에 둠)
    assert "주간 싱크" not in session.options["prompts"]["ko"]
    assert session.options["boost"] == []

    config["live"] = {"terms_file": "/tmp/custom.csv", "translate": {
        "enabled": False, "model": "/tmp/model.gguf", "server": "/tmp/server"}}
    session = live.LiveSession(tmp_path / "job", tmp_path / "missing.pcm", 48000,
                               config, "", lambda: None)
    assert session.options["terms_file"] == "/tmp/custom.csv"
    assert session.options["translate"] == {"model": "", "server": "/tmp/server", "engine": "local"}
    assert session.options["start_byte"] == 0

    sent = []
    session._send = sent.append
    session.set_paused(True)
    assert session.state()["paused"] is True and sent[-1] == {"cmd": "pause"}
    session.set_paused(False)
    assert session.state()["paused"] is False and sent[-1] == {"cmd": "resume"}


def test_lan_ip_validation(monkeypatch):
    class FakeSocket:
        def __init__(self, address):
            self.address = address

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def connect(self, address):
            assert address == ("10.255.255.255", 1)

        def getsockname(self):
            return self.address, 12345

    monkeypatch.setattr(live.socket, "socket", lambda *_args: FakeSocket("192.168.1.8"))
    assert live.lan_ip() == "192.168.1.8"
    monkeypatch.setattr(live.socket, "socket", lambda *_args: FakeSocket("127.0.0.1"))
    assert live.lan_ip() == ""


def test_worker_command_accepts_module():
    command, _kwargs = transcribe.worker_command(["opts.json"], module="meetrec.live_worker")
    assert command[-2:] == ["meetrec.live_worker", "opts.json"]


def test_live_session_starts_worker_offline_when_model_is_ready(tmp_path, monkeypatch):
    seen = {}

    class FakeProcess:
        stdin = None
        stdout = None

    class FakeThread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr("meetrec.config.DATA_DIR", tmp_path / "data")
    monkeypatch.setattr("meetrec.config.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(transcribe, "worker_command", lambda *_args, **_kwargs: (
        ["worker"], {"env": {"EXISTING": "1"}}))
    monkeypatch.setattr("meetrec.model.is_ready", lambda repo: repo == "whisper")
    monkeypatch.setattr(live.threading, "Thread", FakeThread)
    monkeypatch.setattr(live.subprocess, "Popen", lambda command, **kwargs: (
        seen.update(command=command, kwargs=kwargs) or FakeProcess()))
    session = live.LiveSession(
        tmp_path / "job", tmp_path / "recording.pcm", 48000,
        {"whisper": {"model": "whisper"}}, "", lambda: None)

    session.start()

    assert seen["kwargs"]["env"] == {"EXISTING": "1", "HF_HUB_OFFLINE": "1"}
    session._stderr.close()


def test_segmenter_finds_pauses_in_a_noisy_room():
    """회의실 소음이 0.004보다 크면 예전에는 쉼을 못 찾아 모든 발화가 최대 길이에서 끊겼다."""
    rng = np.random.default_rng(7)

    def part(seconds, level):
        return (rng.standard_normal(int(seconds * 16000)) * level).astype(np.float32)

    noise, speech = 0.013, 0.06            # 실제 회의에서 잰 값: 바닥 0.012~0.015, 말소리 0.03~0.07
    audio = np.concatenate([part(3.0, noise)] + [x for _ in range(4) for x in (part(2.5, speech), part(0.8, noise))])
    segmenter = live.Segmenter(silence_sec=0.6, max_chunk_sec=9.0)
    chunks = []
    for start in range(0, len(audio), 1600):
        chunks += segmenter.feed(audio[start:start + 1600], now=start / 16000)
    chunks += segmenter.flush()
    assert len(chunks) == 4
    # 맨 처음 조각은 소음 구간을 조금 품을 수 있다 (말소리가 나와야 소음 바닥을 알 수 있어서)
    assert all(2.0 <= chunk.t1 - chunk.t0 <= 3.4 for chunk in chunks[1:])
    assert all(chunk.closed for chunk in chunks)


def test_drop_repeats_keeps_first_sentence():
    assert live.drop_repeats("재고를 다시 세어보기로 했어요. 재고를 다시 세어보기로 했어요. 재고를 다") == "재고를 다시 세어보기로 했어요."
    assert live.drop_repeats("The orders are confirmed. The orders are conf") == "The orders are confirmed."
    assert live.drop_repeats("네. 네. 알겠습니다.") == "네. 네. 알겠습니다."      # 짧은 말은 건드리지 않는다
    assert live.drop_repeats("  한 번만 말했어요. ") == "한 번만 말했어요."


def test_live_record_text_keeps_sentence_order_and_valid_translations():
    live.i18n.use("ko")
    events = [
        {"type": "sentence", "id": 1, "t0": 1.2, "text": "안녕하세요"},
        {"type": "translation", "id": 1, "text": "Hello", "failed": False},
        {"type": "sentence", "id": 2, "t0": 3661, "text": "다음 안건"},
        {"type": "translation", "id": 2, "text": "", "failed": True},
    ]
    text = live.live_record_text(events, "주간 회의")
    assert text.startswith("주간 회의\n실시간 번역 기록 (회의 중 화면에 보인 그대로)\n")
    assert "[00:00:01] 안녕하세요\n    → Hello" in text
    assert "[01:01:01] 다음 안건" in text
    assert text.count("→") == 1
    assert text.endswith("────────\n문장 2개, 번역 1개\n")


def test_live_record_text_adds_latency_and_claude_usage():
    live.i18n.use("en")
    events = [
        {"type": "sentence", "id": 1, "t0": 0, "text": "First"},
        {"type": "translation", "id": 1, "text": "첫째", "failed": False, "lat_ms": 1200},
        {"type": "sentence", "id": 2, "t0": 2, "text": "Second"},
        {"type": "translation", "id": 2, "text": "둘째", "failed": False, "lat_ms": 2800},
        {"type": "usage", "engine": "claude:fable", "claude_calls": 2,
         "local_calls": 1, "cost_usd": 0.126},
    ]

    text = live.live_record_text(events, "Weekly meeting")

    assert "2 sentences, 2 translations" in text
    assert "From end of speech to translation: median 2.0s, longest 2.8s" in text
    assert "Engine: claude:fable (Claude 2, on-device 1) · Claude usage ≈ $0.13" in text
