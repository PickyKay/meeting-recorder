from __future__ import annotations

import http.client
import io
import json
import logging
import os
import socket
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
import urllib.error
import urllib.request

import numpy as np

from meetrec.live_worker import EventHub, LiveHTTPServer, StatusWriter, WhisperEngine, run


def _get(host: str, port: int, path: str, method: str = "GET"):
    connection = http.client.HTTPConnection(host, port, timeout=2)
    connection.request(method, path)
    response = connection.getresponse()
    body = response.read()
    headers = dict(response.getheaders())
    connection.close()
    return response.status, headers, body


def _wait_until(predicate, timeout: float = 3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("조건을 기다리다 시간 초과")


def test_http_page_security_and_methods():
    hub = EventHub()
    server = LiveHTTPServer("secret", b"<h1>live</h1>", hub)
    try:
        status, headers, body = _get("127.0.0.1", server.port, "/wrong/")
        assert status == 404
        assert headers["Cache-Control"] == "no-store"
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Referrer-Policy"] == "no-referrer"
        assert headers["Connection"] == "close"

        status, headers, body = _get("127.0.0.1", server.port, "/secret/")
        assert status == 200
        assert headers["Content-Type"].startswith("text/html")
        assert body == b"<h1>live</h1>"

        status, _, _ = _get("127.0.0.1", server.port, "/secret/", "POST")
        assert status == 405
    finally:
        server.close()


def test_sse_replays_then_delivers_live_event():
    hub = EventHub()
    hub.publish({"type": "sentence", "id": 1, "text": "first"})
    server = LiveHTTPServer("token", b"page", hub)
    response = urllib.request.urlopen(f"http://127.0.0.1:{server.port}/token/events", timeout=3)
    try:
        assert response.headers["Connection"] == "close"
        first = None
        while first is None:
            line = response.readline().decode()
            if line.startswith("data: "):
                first = json.loads(line[6:])
        assert first["id"] == 1

        hub.publish({"type": "translation", "id": 1, "text": "두 번째"})
        second = None
        while second is None:
            line = response.readline().decode()
            if line.startswith("data: "):
                second = json.loads(line[6:])
        assert second["type"] == "translation"
        assert second["text"] == "두 번째"
    finally:
        response.close()
        server.close()


def test_lan_listener_only_exists_while_sharing():
    hub = EventHub()
    server = LiveHTTPServer("token", b"page", hub, private_check=lambda _address: True,
                            start_local=False)
    try:
        assert server.lan is None
        assert server.set_share(True, "127.0.0.1") == ""
        assert server.lan is not None
        assert _get("127.0.0.1", server.port, "/token/")[0] == 200

        assert server.set_share(False) == ""
        assert server.lan is None
        with socket.socket() as sock:
            sock.settimeout(0.3)
            assert sock.connect_ex(("127.0.0.1", server.port)) != 0
    finally:
        server.close()


def test_http_servers_do_not_resolve_hostnames(monkeypatch):
    def fail(_host):
        raise AssertionError("호스트 이름을 조회하면 안 됨")

    monkeypatch.setattr(socket, "getfqdn", fail)
    server = LiveHTTPServer("token", b"page", EventHub())
    server.close()
    server = LiveHTTPServer("token", b"page", EventHub(), start_local=False)
    try:
        assert server.set_share(True, "127.0.0.1") == ""
    finally:
        server.close()


def test_status_writer_stops_once_when_pipe_breaks():
    class BrokenStream:
        def write(self, _value):
            raise BrokenPipeError

    calls = []
    status = StatusWriter(BrokenStream(), on_broken=lambda: calls.append(True))
    status.send("ready")
    status.send("error")
    assert calls == [True]


def test_lan_listener_rejects_non_private_client():
    hub = EventHub()
    server = LiveHTTPServer("token", b"page", hub, private_check=lambda _address: False,
                            start_local=False)
    try:
        assert server.set_share(True, "127.0.0.1") == ""
        assert _get("127.0.0.1", server.port, "/token/")[0] == 403
    finally:
        server.close()


def _raw_status(sock: socket.socket) -> int:
    data = b""
    while b"\r\n" not in data:
        part = sock.recv(4096)
        if not part:
            break
        data += part
    return int(data.split(b" ", 2)[1])


def test_lan_closed_flag_rejects_already_connected_socket():
    server = LiveHTTPServer("token", b"page", EventHub(),
                            private_check=lambda _address: True, start_local=False)
    try:
        assert server.set_share(True, "127.0.0.1") == ""
        sock = socket.create_connection(("127.0.0.1", server.port), timeout=2)
        time.sleep(0.05)
        assert server.set_share(False) == ""
        sock.sendall(b"GET /token/events HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n")
        assert _raw_status(sock) == 403
        sock.close()
    finally:
        server.close()


def test_non_ascii_request_path_returns_404():
    server = LiveHTTPServer("token", b"page", EventHub())
    try:
        with socket.create_connection(("127.0.0.1", server.port), timeout=2) as sock:
            sock.sendall(b"GET /token/\xc3\xa9 HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert _raw_status(sock) == 404
    finally:
        server.close()


def test_whisper_prompt_order_and_identity_cache():
    engine = WhisperEngine({
        "model": "unused", "languages": ["ko", "en"],
        "prompts": {"ko": "기본 문장.", "en": "Base sentence."},
        "meeting_title": "주간", "boost": ["Sujin"],
    })
    engine._tokenizer = SimpleNamespace(encode=lambda text: text.split())
    calls = []

    def make_hint(rows, language, count_tokens, budget=0, boost=()):
        calls.append((language, budget, tuple(boost)))
        assert count_tokens("one two") == 2
        return "민수, GMV" if language == "ko" else "Minsu, GMV"

    module = SimpleNamespace(hint=make_hint)
    rows = [{"ko": "민수", "en": "Minsu"}]
    # 미팅명 → 용어 → 기본 문장 순서 (힌트가 '미팅: …'으로 끝나면 받아쓰기가 '미팅.'만 되뇐다)
    assert engine._prompt(rows, "ko", module) == "미팅: 주간. 참석자와 용어: 민수, GMV. 기본 문장."
    assert engine._prompt(rows, "ko", module) == "미팅: 주간. 참석자와 용어: 민수, GMV. 기본 문장."
    assert len(calls) == 1 and calls[0][2] == ("Sujin",)
    assert calls[0][1] == WhisperEngine.PROMPT_TOKENS - len(" 미팅: 주간. 참석자와 용어: . 기본 문장.".split())
    assert engine._hint_names == ("민수", "GMV")
    assert engine._prompt(list(rows), "en", module) == "Meeting: 주간. People and terms: Minsu, GMV. Base sentence."
    assert len(calls) == 2
    # 다시 받아쓸 때의 후보는 맨 앞, 방금 나온 용어는 그 뒤
    engine._recent = ["GMV"]
    engine._prompt(rows, "ko", module, first=("Taeho",))
    assert calls[-1][2] == ("Taeho", "Sujin", "GMV")

    no_terms = []
    assert engine._prompt(no_terms, "ko", module) == "미팅: 주간. 기본 문장."


def test_whisper_drops_prompt_echo_and_logs_timing(monkeypatch, caplog):
    seen = {}

    class FakeArray:
        def __init__(self, shape):
            self.shape = shape

        def astype(self, dtype):
            seen["dtype"] = dtype
            return self

        def __getitem__(self, key):
            assert key is None
            return FakeArray((1, *self.shape))

    float16 = object()
    features = FakeArray((1, 1500, 4))

    def encoder(mel):
        seen["encoder_shape"] = mel.shape
        seen["encoder_calls"] = seen.get("encoder_calls", 0) + 1
        return features

    model = SimpleNamespace(
        dims=SimpleNamespace(n_mels=80, n_audio_ctx=1500), encoder=encoder,
        is_multilingual=True, num_languages=99,
    )

    mlx = ModuleType("mlx")
    mlx_core = ModuleType("mlx.core")
    mlx_core.float16 = float16
    mlx_core.eval = lambda value: seen.setdefault("evaluated", value)
    mlx.core = mlx_core
    whisper = ModuleType("mlx_whisper")
    decoding = ModuleType("mlx_whisper.decoding")
    decoding.DecodingOptions = lambda **kwargs: SimpleNamespace(**kwargs)

    def decode(_model, value, options):
        seen["features"] = value
        seen["options"] = options
        return [SimpleNamespace(
            text="Base, sentence about the weekly meeting!", no_speech_prob=0.1, avg_logprob=-0.2,
            compression_ratio=1.0,
        )]

    decoding.decode = decode
    whisper.decoding = decoding
    whisper_audio = ModuleType("mlx_whisper.audio")
    whisper_audio.N_FRAMES = 3000
    whisper_audio.log_mel_spectrogram = lambda _audio, n_mels: FakeArray((n_mels, 100))
    whisper_audio.pad_or_trim = lambda _mel, length, axis: FakeArray((80, length))
    whisper_tokenizer = ModuleType("mlx_whisper.tokenizer")
    whisper_tokenizer.get_tokenizer = lambda *args, **kwargs: SimpleNamespace(
        encode=lambda value: seen.setdefault("prompt_text", value) and [7, 8])
    whisper_transcribe = ModuleType("mlx_whisper.transcribe")
    whisper_transcribe.ModelHolder = SimpleNamespace(
        get_model=lambda model_path, dtype: model)
    for name, module in {
        "mlx": mlx,
        "mlx.core": mlx_core,
        "mlx_whisper": whisper,
        "mlx_whisper.decoding": decoding,
        "mlx_whisper.audio": whisper_audio,
        "mlx_whisper.tokenizer": whisper_tokenizer,
        "mlx_whisper.transcribe": whisper_transcribe,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    caplog.set_level(logging.INFO, logger="meetrec.live_worker")
    engine = WhisperEngine({
        "model": "unused", "languages": ["en"], "prompts": {"en": "Base sentence about the weekly meeting."},
        "drop_phrases": [],
    })
    language, text = engine(np.zeros(16000, dtype=np.float32), {})

    assert language == "en"
    assert text == ""
    assert seen["encoder_calls"] == 1
    assert seen["encoder_shape"] == (1, 80, 3000)
    assert seen["features"] is features
    assert seen["prompt_text"] == " Base sentence about the weekly meeting."
    assert seen["options"].prompt == [7, 8]
    assert seen["options"].without_timestamps is True
    assert seen["options"].sample_len == 36
    assert any("audio_sec=1.00" in record.message and "sample_len=36" in record.message and "encode_ms=" in record.message
               and "decode_ms=" in record.message and "no_speech=0.100" in record.message
               and "avg_logprob=-0.200" in record.message and "lang=en" in record.message
               for record in caplog.records)


def test_worker_growing_pcm_to_sse_and_clean_stop(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="meetrec.live_worker")
    pcm = tmp_path / "live.pcm"
    pcm.write_bytes(b"")
    output = tmp_path / "live.jsonl"
    read_control, write_control = os.pipe()
    control_reader = os.fdopen(read_control, "r", encoding="utf-8", buffering=1)
    control_writer = os.fdopen(write_control, "w", encoding="utf-8", buffering=1)
    status = io.StringIO()
    options = {
        "pcm": str(pcm),
        "samplerate": 48000,
        "start_byte": 0,
        "token": "smoke",
        "port": 0,
        "languages": ["ko", "en"],
        "silence_sec": 0.6,
        "max_chunk_sec": 9.0,
        "interim_sec": 0.01,
        "out_jsonl": str(output),
        "translate": {},
    }

    transcribe_calls = []

    def fake_transcribe(audio, call_options):
        assert audio.dtype == np.float32
        interim = bool(call_options.get("interim"))
        transcribe_calls.append(interim)
        return "ko", "말하는 중" if interim else "안녕하세요"

    def fake_translate(text, target, refs):
        assert text == "안녕하세요"
        assert target == "en"
        assert refs == []
        return "Hello."

    result = []

    def worker():
        result.append(run(options, transcribe_chunk=fake_transcribe,
                          translate_text=fake_translate, stdin=control_reader,
                          stdout=status, page=b"worker page"))

    thread = threading.Thread(target=worker)
    thread.start()
    ready = _wait_until(lambda: next((json.loads(line) for line in status.getvalue().splitlines()
                                     if json.loads(line).get("event") == "ready"), None))
    response = urllib.request.urlopen(
        f"http://127.0.0.1:{ready['port']}/smoke/events", timeout=5)
    received = []

    def read_events():
        try:
            while True:
                line = response.readline()
                if not line:
                    return
                if line.startswith(b"data: "):
                    received.append(json.loads(line[6:]))
                    if received[-1].get("type") == "ended":
                        return
        except (OSError, ValueError):
            return

    reader = threading.Thread(target=read_events)
    reader.start()
    voice = (np.ones(72000, dtype=np.int16) * 5000).tobytes()
    silence = np.zeros(int(48000 * 0.8), dtype=np.int16).tobytes()
    with pcm.open("ab", buffering=0) as file:
        for offset in range(0, len(voice + silence), 24000):
            file.write((voice + silence)[offset:offset + 24000])
            time.sleep(0.12)

    _wait_until(lambda: any(event.get("type") == "translation" for event in received), timeout=5)
    control_writer.write(json.dumps({"cmd": "stop"}) + "\n")
    control_writer.flush()
    thread.join(5)
    reader.join(2)
    response.close()
    control_writer.close()
    control_reader.close()

    assert not thread.is_alive()
    assert result == [0]
    types = [event.get("type") for event in received]
    assert types.index("sentence") < types.index("translation") < types.index("ended")
    assert any(event.get("type") == "status" and event.get("interim") is True
               and event.get("pending") == "말하는 중" for event in received)
    assert any(event.get("type") == "status" and event.get("interim") is False
               and not event.get("pending") for event in received)
    assert transcribe_calls[0] is True
    assert transcribe_calls[-1] is False
    assert all(transcribe_calls[index] is True
               for index in range(transcribe_calls.index(False)))
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert [row["type"] for row in rows] == ["sentence", "translation"]
    assert rows[1]["text"] == "Hello."
    assert rows[0]["lat_ms"] >= 0
    assert set(rows[1]["stages"]) == {"close", "queue", "asr", "hold", "tr_queue", "tr"}
    assert all(value >= 0 for value in rows[1]["stages"].values())
    assert any("live translate" in record.message and "refs=0" in record.message
               for record in caplog.records)


def test_worker_pause_flushes_utterance_and_resume_updates_status(tmp_path):
    pcm = tmp_path / "live.pcm"
    pcm.write_bytes(b"")
    read_control, write_control = os.pipe()
    control_reader = os.fdopen(read_control, "r", encoding="utf-8", buffering=1)
    control_writer = os.fdopen(write_control, "w", encoding="utf-8", buffering=1)
    status = io.StringIO()
    calls = []

    def transcribe(audio, options):
        calls.append(bool(options.get("interim")))
        return "ko", "멈추기 전 문장"

    result = []
    options = {
        "pcm": str(pcm), "samplerate": 48000, "start_byte": 0,
        "token": "pause", "port": 0, "languages": ["ko"],
        "silence_sec": 0.6, "max_chunk_sec": 9.0, "interim_sec": 10.0,
        "out_jsonl": str(tmp_path / "live.jsonl"), "translate": {},
    }
    thread = threading.Thread(target=lambda: result.append(run(
        options, transcribe_chunk=transcribe, translate_text=lambda *_args: "Paused sentence",
        stdin=control_reader, stdout=status, page=b"page")))
    thread.start()
    ready = _wait_until(lambda: next((json.loads(line) for line in status.getvalue().splitlines()
                                     if json.loads(line).get("event") == "ready"), None))
    response = urllib.request.urlopen(f"http://127.0.0.1:{ready['port']}/pause/events", timeout=5)
    received = []

    def read_events():
        while True:
            try:
                line = response.readline()
            except OSError:
                return
            if not line:
                return
            if line.startswith(b"data: "):
                received.append(json.loads(line[6:]))
                if received[-1].get("type") == "ended":
                    return

    reader = threading.Thread(target=read_events)
    reader.start()
    pcm.write_bytes((np.ones(48000, dtype=np.int16) * 5000).tobytes())
    _wait_until(lambda: any(event.get("type") == "status" and event.get("speaking")
                            for event in received))
    control_writer.write('{"cmd":"pause"}\n')
    control_writer.flush()
    _wait_until(lambda: any(event.get("type") == "status" and event.get("paused") is True
                            for event in received))
    _wait_until(lambda: any(event.get("type") == "sentence" for event in received))
    calls_during_pause = len(calls)
    time.sleep(0.25)
    assert len(calls) == calls_during_pause

    control_writer.write('{"cmd":"resume"}\n')
    control_writer.flush()
    _wait_until(lambda: any(event.get("type") == "status" and event.get("paused") is False
                            for event in received))
    control_writer.write('{"cmd":"stop"}\n')
    control_writer.flush()
    thread.join(5)
    reader.join(2)
    response.close()
    control_writer.close()
    control_reader.close()

    assert result == [0]
    assert calls[-1] is False and calls.count(False) == 1
