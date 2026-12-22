"""실시간 전사, 번역, 읽기 전용 공유 서버를 실행한다."""

from __future__ import annotations

import atexit
import hmac
import http.server
import ipaddress
import json
import logging
import os
import queue
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO

from . import i18n

log = logging.getLogger(__name__)
_CLOSE = object()


class EventHub:
    """SSE 재접속용 이벤트와 현재 접속자를 관리한다."""

    def __init__(self, limit: int = 2000):
        self.events: deque[dict] = deque(maxlen=limit)
        self.latest_status: dict | None = None
        self._clients: dict[queue.Queue, bool] = {}
        self._lock = threading.Lock()

    def publish(self, event: dict) -> None:
        with self._lock:
            if event.get("type") == "status":
                self.latest_status = event
            else:
                self.events.append(event)
            clients = list(self._clients)
        for client in clients:
            client.put(event)

    def subscribe(self, lan: bool = False) -> queue.Queue:
        client: queue.Queue = queue.Queue()
        with self._lock:
            replay = list(self.events)
            status = self.latest_status
            self._clients[client] = lan
        for event in replay:
            client.put(event)
        if status:
            client.put(status)
        return client

    def unsubscribe(self, client: queue.Queue) -> None:
        with self._lock:
            self._clients.pop(client, None)

    def drop_lan(self) -> None:
        with self._lock:
            clients = [client for client, lan in self._clients.items() if lan]
            for client in clients:
                self._clients.pop(client, None)
        for client in clients:
            client.put(_CLOSE)

    def close(self) -> None:
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            client.put(_CLOSE)


class _HTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, *, hub: EventHub, token: str, page: bytes,
                 is_lan: bool, private_check: Callable[[str], bool]):
        self.hub = hub
        self.token = token
        self.page = page
        self.is_lan = is_lan
        self.private_check = private_check
        self.closed = False
        super().__init__(address, handler)

    def server_bind(self) -> None:
        """이름 조회 없이 주소를 바인딩한다."""
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        log.debug("live http: " + fmt, *args)

    def send_response(self, code: int, message: str | None = None) -> None:
        super().send_response(code, message)
        self.send_header("Connection", "close")
        self.close_connection = True

    def _headers(self, status: int, content_type: str, length: int | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _allowed(self) -> bool:
        if self.server.closed:
            return False
        if not self.server.is_lan:
            return True
        try:
            return bool(self.server.private_check(self.client_address[0]))
        except (TypeError, ValueError):
            return False

    def do_GET(self) -> None:
        if not self._allowed():
            body = b"Forbidden\n"
            self._headers(403, "text/plain; charset=utf-8", len(body))
            self.wfile.write(body)
            return
        try:
            path = self.path.encode("ascii")
        except UnicodeEncodeError:
            path = b""
        base = f"/{self.server.token}/".encode("ascii")
        if not hmac.compare_digest(path, base) and not hmac.compare_digest(path, base + b"events"):
            body = b"Not found\n"
            self._headers(404, "text/plain; charset=utf-8", len(body))
            self.wfile.write(body)
            return
        if hmac.compare_digest(path, base):
            self._headers(200, "text/html; charset=utf-8", len(self.server.page))
            self.wfile.write(self.server.page)
            return
        self._events()

    def _events(self) -> None:
        self._headers(200, "text/event-stream; charset=utf-8")
        self.wfile.write(b": connected\n\n")
        self.wfile.flush()
        client = self.server.hub.subscribe(self.server.is_lan)
        try:
            while True:
                try:
                    event = client.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if event is _CLOSE:
                    break
                data = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.wfile.write(b"data: " + data + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.hub.unsubscribe(client)
            self.close_connection = True

    def do_POST(self) -> None:
        body = b"Method not allowed\n"
        self._headers(405, "text/plain; charset=utf-8", len(body))
        self.wfile.write(body)
        self.close_connection = True


def _private_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return ip.is_private or ip.is_link_local


class LiveHTTPServer:
    """루프백 서버를 유지하고 공유 중에만 LAN 서버를 연다."""

    def __init__(self, token: str, page: bytes, hub: EventHub, port: int = 0,
                 private_check: Callable[[str], bool] = _private_address,
                 start_local: bool = True):
        self.token = token
        self.page = page
        self.hub = hub
        self.private_check = private_check
        self._lock = threading.Lock()
        self.local = self._make("127.0.0.1", port, False) if start_local else None
        if self.local:
            self.port = int(self.local.server_address[1])
        elif port:
            self.port = int(port)
        else:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                self.port = int(probe.getsockname()[1])
        self.lan: _HTTPServer | None = None
        if self.local:
            self._serve(self.local, "live-http-local")

    def _make(self, host: str, port: int, is_lan: bool) -> _HTTPServer:
        return _HTTPServer((host, port), _Handler, hub=self.hub, token=self.token,
                           page=self.page, is_lan=is_lan, private_check=self.private_check)

    @staticmethod
    def _serve(server: _HTTPServer, name: str) -> None:
        threading.Thread(target=server.serve_forever, name=name, daemon=True).start()

    def set_share(self, on: bool, ip: str = "") -> str:
        with self._lock:
            if on and self.lan:
                return ""
            if not on and not self.lan:
                return ""
            if on:
                try:
                    server = self._make(ip, self.port, True)
                except OSError as exc:
                    return str(exc)
                self.lan = server
                self._serve(server, "live-http-lan")
                return ""
            server = self.lan
            self.lan = None
            server.closed = True
            self.hub.drop_lan()
        if server:
            server.shutdown()
            server.server_close()
        return ""

    def close(self) -> None:
        self.set_share(False)
        self.hub.close()
        if self.local:
            self.local.closed = True
            self.local.shutdown()
            self.local.server_close()


class StatusWriter:
    def __init__(self, stream: TextIO, on_broken: Callable[[], None] | None = None):
        self.stream = stream
        self.on_broken = on_broken
        self._lock = threading.Lock()
        self._broken = False

    def send(self, event: str, **values) -> None:
        broken = False
        with self._lock:
            if self._broken:
                return
            try:
                print(json.dumps({"event": event, **values}, ensure_ascii=False),
                      file=self.stream, flush=True)
            except (BrokenPipeError, OSError):
                self._broken = True
                broken = True
        if broken and self.on_broken:
            self.on_broken()


class JsonlWriter:
    def __init__(self, path: str | None):
        self.path = path
        self._lock = threading.Lock()

    def append(self, event: dict) -> None:
        if not self.path or event.get("type") not in ("sentence", "translation", "usage"):
            return
        with self._lock, open(self.path, "a", encoding="utf-8") as file:
            file.write(json.dumps(event, ensure_ascii=False) + "\n")


class WhisperEngine:
    """mlx-whisper 로딩을 작업 프로세스 안으로 제한한다."""

    def __init__(self, opts: dict):
        self.opts = opts
        self.languages = opts.get("languages") or ["ko", "en"]
        self.model = opts["model"]
        self._tokenizer = None
        self._prompt_cache: dict[tuple, tuple] = {}
        self._hint_names: tuple = ()
        # 힌트에 먼저 넣을 이름: 참석자·미팅명(앱이 알려 줌) + 이 미팅에서 방금 나온 용어(최근 12개)
        self._boost_fixed = [str(name) for name in (opts.get("boost") or []) if name]
        self._recent: list[str] = []

    def warm(self) -> None:
        import numpy as np

        self(np.zeros(16000, dtype=np.float32), {})

    PROMPT_TOKENS = 220  # Whisper는 힌트의 마지막 223토큰만 본다. 넘으면 앞쪽(먼저 넣은 이름)이 잘린다.

    def _prompt(self, term_rows: list[dict], language: str, terms_module, first: tuple = ()) -> str | None:
        """받아쓰기 힌트. first는 맨 앞에 넣을 이름(다시 받아쓸 때의 후보)."""
        boost = (*first, *self._boost_fixed, *self._recent)
        key = (id(term_rows), language, boost)
        cached = self._prompt_cache.get(key)
        if cached and cached[0] is term_rows:
            self._hint_names = cached[2]
            return cached[1]
        base = (self.opts.get("prompts") or {}).get(language, "").strip()
        prefix = "참석자와 용어" if language == "ko" else "People and terms"  # i18n: keep
        title = str(self.opts.get("meeting_title") or "").strip()
        if title:  # 미팅명은 맨 앞에. 힌트의 끝은 평범한 문장(base)이어야 받아쓰기가 흔들리지 않는다
            title = (f"미팅: {title}." if language == "ko" else f"Meeting: {title}.")  # i18n: keep
        hint = ""
        if term_rows:
            if self._tokenizer is None:
                from mlx_whisper.tokenizer import get_tokenizer
                self._tokenizer = get_tokenizer(multilingual=True)
            count = lambda text: len(self._tokenizer.encode(text))  # noqa: E731
            budget = self.PROMPT_TOKENS - count(f" {title} {prefix}: . {base}")
            hint = terms_module.hint(term_rows, language, count, budget=max(0, budget), boost=boost)
        hint_sentence = f"{prefix}: {hint}." if hint else ""
        prompt = " ".join(value for value in (title, hint_sentence, base) if value) or None
        if len(self._prompt_cache) > 64:
            self._prompt_cache.clear()
        self._hint_names = tuple(hint.split(", ")) if hint else ()
        self._prompt_cache[key] = (term_rows, prompt, self._hint_names)
        return prompt

    def _remember(self, text: str, term_rows: list[dict], terms_module) -> None:
        """방금 나온 용어를 다음 힌트 앞쪽에 둔다 (같은 미팅에서 다시 나올 가능성이 높다)."""
        for name in terms_module.mentioned(text, term_rows):
            if name in self._recent:
                self._recent.remove(name)
            self._recent.insert(0, name)
        del self._recent[12:]

    def _encode(self, model, mel, frames: int):
        """소리를 읽는 단계(인코더). frames가 모델 기본(30초 분량)보다 작으면 그만큼만 계산한다.

        Whisper 인코더는 늘 30초 분량을 계산한다(짧은 말도 0.6~0.9초). 말 길이 + 여유만 계산하면 그만큼 빨라진다.
        위치 정보(positional embedding)는 앞에서부터 같은 값이라 앞부분만 잘라 써도 된다.
        """
        import mlx.core as mx

        encoder = model.encoder
        if frames >= model.dims.n_audio_ctx:
            features = encoder(mel[None])
        else:
            import mlx.nn as nn

            x = mel[None, : 2 * frames, :]
            x = nn.gelu(encoder.conv1(x))
            x = nn.gelu(encoder.conv2(x))
            x = x + encoder._positional_embedding[:frames]
            for block in encoder.blocks:
                x, _, _ = block(x)
            features = encoder.ln_post(x)
        mx.eval(features)
        return features

    def __call__(self, audio, _opts: dict) -> tuple[str, str]:
        """한 조각을 받아쓴다. _opts["interim"]이면 말하는 중의 미리 보기: 한 번만 받아쓰고 기억에 남기지 않는다."""
        import math

        import mlx.core as mx
        from mlx_whisper import decoding
        from mlx_whisper.audio import N_FRAMES, log_mel_spectrogram, pad_or_trim
        from mlx_whisper.tokenizer import get_tokenizer
        from mlx_whisper.transcribe import ModelHolder

        from . import terms
        from .live import is_prompt_echo
        from .transcribe import clean_segments
        from .transcribe_worker import choose_language

        interim = bool((_opts or {}).get("interim"))
        model = ModelHolder.get_model(self.model, mx.float16)
        audio_seconds = len(audio) / 16000
        full_frames = model.dims.n_audio_ctx
        # 말 길이 + 여유(초)만큼만 읽기는 미리 보기에만 쓴다: 3~4배 빠르지만 글자가 조금 달라지고 문장을 되풀이하기도 해서
        # (시험: 41문장 중 17문장이 달라짐) 확정 문장은 늘 30초 분량으로 읽는다.
        margin = float(self.opts.get("context_margin_sec") or 0) if interim else 0.0
        frames = full_frames
        if margin > 0:  # 1초 단위로 올림, 최소 3초
            frames = min(full_frames, max(150, int(math.ceil(audio_seconds + margin)) * 50))
        encode_started = time.perf_counter()
        mel = log_mel_spectrogram(audio, n_mels=model.dims.n_mels)
        mel = pad_or_trim(mel, N_FRAMES, axis=-2).astype(mx.float16)
        features = self._encode(model, mel, frames)
        encode_ms = (time.perf_counter() - encode_started) * 1000
        term_rows = terms.load(self.opts.get("terms_file")) if self.opts.get("terms_file") else []
        sample_len = min(224, int(audio_seconds * 12) + 24)
        retried = False
        again = ""
        # mlx_whisper는 넘겨받은 값의 길이가 모델 기본과 같을 때만 '이미 읽은 소리'로 본다: 받아쓰는 동안만 길이를 맞춘다
        model.dims.n_audio_ctx = frames
        try:
            detect_started = time.perf_counter()
            if len(self.languages) == 1:
                language = self.languages[0]
            else:
                _, probs = decoding.detect_language(model, features)
                language, _ = choose_language([probs[0]], self.languages, fallback=self.languages[0])
            detect_ms = (time.perf_counter() - detect_started) * 1000
            if interim:
                # 미리 보기는 용어 힌트 없이(기본 문장만): 힌트 220토큰을 읽는 시간만큼 빨라진다. 이름은 확정 때 맞춘다.
                prompt = (self.opts.get("prompts") or {}).get(language, "").strip() or None
            else:
                prompt = self._prompt(term_rows, language, terms)
            tokenizer = get_tokenizer(
                model.is_multilingual, num_languages=model.num_languages,
                language=language, task="transcribe",
            )
            prompt_tokens = tokenizer.encode(" " + prompt.strip()) if prompt else None

            def decode(tokens):
                return decoding.decode(model, features, decoding.DecodingOptions(
                    language=language, prompt=tokens, temperature=0.0,
                    without_timestamps=True, fp16=True, sample_len=sample_len,
                ))[0]

            decode_started = time.perf_counter()
            result = decode(prompt_tokens)
            if not interim and prompt_tokens and result.compression_ratio > 2.4:
                # 같은 말을 되풀이하는 오류(힌트에 끌려감): 힌트 없이 한 번 더 받아쓴다. 버리는 것보다 낫다.
                retried = True
                result = decode(None)
            if not interim and term_rows and result.text.strip() and result.compression_ratio <= 2.4:
                # 표의 이름이 많아 힌트에 다 못 넣는다. 받아쓴 글에 표의 이름과 소리가 닮은 말이 있으면
                # 그 이름들을 힌트 맨 앞에 넣고 같은 소리를 한 번 더 받아쓴다 (글자가 아니라 소리로 다시 고르게).
                # (힌트에 이미 있던 이름도 후보로 둔다: 맨 앞으로 옮겨 다시 받아쓰면 맞히는 경우가 있었다)
                found = terms.candidates(result.text, term_rows, language)
                if found:
                    prompt2 = self._prompt(term_rows, language, terms, first=tuple(found))
                    second = decode(tokenizer.encode(" " + prompt2.strip()))
                    kept = set(terms.mentioned(result.text, term_rows)) <= set(terms.mentioned(second.text, term_rows))
                    if (second.text.strip() and second.compression_ratio <= 2.4 and kept  # 맞게 적힌 이름이 사라지면 버린다
                            and second.avg_logprob >= result.avg_logprob - 0.25):
                        again = f" again={','.join(found)}"
                        if second.text.strip() != result.text.strip():
                            log.info("live second pass: %r -> %r", result.text.strip(), second.text.strip())
                        result, prompt = second, prompt2
            decode_ms = (time.perf_counter() - decode_started) * 1000
        finally:
            model.dims.n_audio_ctx = full_frames
        segment = {
            "text": result.text,
            "no_speech_prob": result.no_speech_prob,
            "avg_logprob": result.avg_logprob,
            "start": 0.0,
            "end": audio_seconds,
        }
        cleaned = clean_segments([segment], self.opts.get("drop_phrases") or [])
        text = " ".join(segment["text"].strip() for segment in cleaned if segment.get("text")).strip()
        if interim:
            from .live import drop_repeats

            text = drop_repeats(text)  # 짧게 읽으면 같은 문장을 되풀이하곤 한다: 처음 것만
        elif result.compression_ratio > 2.4:
            text = ""
        if is_prompt_echo(text, prompt):
            text = ""
        heard = text
        text = terms.correct(terms.fix(text, term_rows, language), term_rows, language)
        if text != heard and not interim:
            log.info("live terms fixed: %r -> %r", heard, text)
        if text and not interim:
            self._remember(text, term_rows, terms)
        log.info("live whisper audio_sec=%.2f sample_len=%d encode_ms=%d detect_ms=%d decode_ms=%d "
                 "lang=%s chars=%d no_speech=%.3f avg_logprob=%.3f%s",
                 audio_seconds, sample_len, round(encode_ms), round(detect_ms), round(decode_ms),
                 language, len(text), result.no_speech_prob, result.avg_logprob,
                 (" retried=1" if retried else "") + again + (" interim=1" if interim else "")
                 + (f" frames={frames}" if frames < full_frames else ""))
        return language, text


class LlamaTranslator:
    def __init__(self, options: dict, status: StatusWriter, stop: threading.Event):
        self.options = options
        self.status = status
        self.stop_event = stop
        self.state = "off"
        self.detail = ""
        self.process: subprocess.Popen | None = None
        self.port = 0
        self._ready = threading.Event()
        self._done = threading.Event()
        atexit.register(self.close)

    def start(self) -> str:
        model = self.options.get("model")
        configured = self.options.get("server") or "llama-server"
        binary = shutil.which(configured)
        if not binary and Path("/opt/homebrew/bin/llama-server").is_file():
            binary = "/opt/homebrew/bin/llama-server"
        if not model or not binary:
            self.state = "off"
            self.detail = i18n.t("번역 모델 없음", "Translation model not found") if not model else i18n.t(
                "llama-server 없음", "llama-server not found")
            self._done.set()
            self.status.send("translator", state="off", detail=self.detail)
            return "off"
        self.state = "starting"
        threading.Thread(target=self._launch, args=(binary, model), name="live-llama", daemon=True).start()
        return "starting"

    def _launch(self, binary: str, model: str) -> None:
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                self.port = int(sock.getsockname()[1])
            self.process = subprocess.Popen(
                [binary, "-m", model, "--host", "127.0.0.1", "--port", str(self.port),
                 "-ngl", "99", "-c", "4096", "--jinja"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 60
            while not self.stop_event.is_set() and time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise RuntimeError(i18n.t(f"llama-server 종료 (code {self.process.returncode})",
                                               f"llama-server stopped (code {self.process.returncode})"))
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=1):
                        self.state = "ready"
                        self._ready.set()
                        self.status.send("translator", state="ready")
                        return
                except (urllib.error.URLError, TimeoutError, OSError):
                    time.sleep(0.2)
            if not self.stop_event.is_set():
                raise TimeoutError(i18n.t("llama-server 준비 시간 초과", "llama-server startup timed out"))
        except Exception as exc:
            self.state = "error"
            self.detail = str(exc)
            self.status.send("translator", state="error", detail=self.detail)
        finally:
            self._done.set()

    def wait_available(self) -> bool:
        while not self.stop_event.is_set() and not self._ready.wait(0.2):
            if self._done.is_set():
                return False
        return self._ready.is_set()

    def __call__(self, text: str, target: str, refs: list[tuple[str, str]]) -> str:
        from .live import hy_prompt

        body = json.dumps({
            "messages": [{"role": "user", "content": hy_prompt(text, target, refs)}],
            "temperature": 0.1,
            "max_tokens": 512,
        }).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/chat/completions", data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(request, timeout=8) as response:
            data = json.load(response)
        return str(data["choices"][0]["message"]["content"]).strip()

    def close(self) -> None:
        process = self.process
        self.process = None
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()


@dataclass
class _ClaudeProcess:
    process: subprocess.Popen
    messages: queue.Queue
    temp_dir: str
    cost_usd: float = 0.0


class ClaudeTranslator:
    """한 세션 동안 Claude CLI stream-json 프로세스를 유지한다."""

    def __init__(self, options: dict, status: StatusWriter, stop: threading.Event,
                 glossary_lines: list[str] | None = None):
        engine = str(options.get("engine") or "claude:fable")
        self.model = engine.split(":", 1)[1] if ":" in engine else "fable"
        self.label = f"claude:{self.model}"
        self.options = options
        self.status = status
        self.stop_event = stop
        self.glossary_lines = list(glossary_lines or [])[:400]
        self.timeout = float(options.get("claude_timeout_sec", 4.5))
        self.rotate_every = max(1, int(options.get("claude_rotate_every", 40)))
        self.state = "off"
        self.detail = ""
        self.cost_usd = 0.0
        self.calls = 0
        self._binary = ""
        self._active: _ClaudeProcess | None = None
        self._pending: _ClaudeProcess | None = None
        self._processes: list[_ClaudeProcess] = []
        self._context: deque[tuple[str, str]] = deque(maxlen=8)
        self._ready = threading.Event()
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._closed = False
        atexit.register(self.close)

    @staticmethod
    def _path() -> str:
        values = (os.environ.get("PATH") or "").split(os.pathsep)
        for value in ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin")):
            if value not in values:
                values.append(value)
        return os.pathsep.join(value for value in values if value)

    def start(self) -> str:
        override = str(self.options.get("claude_bin") or "")
        self._binary = override or (shutil.which("claude", path=self._path()) or "")
        if not self._binary:
            self.state = "off"
            self.detail = i18n.t("claude 명령을 찾지 못함", "claude command not found")
            self._done.set()
            self.status.send("translator", state="off", detail=self.detail)
            return "off"
        self.state = "starting"
        threading.Thread(target=self._launch_initial, name="live-claude", daemon=True).start()
        return "starting"

    def _context_lines(self) -> list[str]:
        return [line for source, translation in self._context
                for line in (source, f"TRANSLATION: {translation}")]

    def _spawn(self, context_lines: list[str]) -> _ClaudeProcess:
        from .live import claude_system_prompt

        temp_dir = tempfile.mkdtemp(prefix="meetrec-claude-")
        env = dict(os.environ)
        env["PATH"] = self._path()
        for key in ("PYTHONHOME", "PYTHONPATH"):  # 앱 안 파이썬용 값이 CLI 쪽으로 새지 않게
            env.pop(key, None)
        command = [
            self._binary, "-p", "--model", self.model,
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--tools", "", "--setting-sources", "", "--strict-mcp-config",
            "--disable-slash-commands", "--no-session-persistence",
            "--system-prompt", claude_system_prompt(self.glossary_lines, context_lines),
        ]
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=temp_dir, env=env,
            )
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        holder = _ClaudeProcess(process, queue.Queue(), temp_dir)
        with self._lock:
            if self._closed:
                process.terminate()
                shutil.rmtree(temp_dir, ignore_errors=True)
                raise RuntimeError("closed")
            self._processes.append(holder)
        threading.Thread(target=self._read, args=(holder,), name="live-claude-read",
                         daemon=True).start()
        if process.poll() is not None:
            self._retire(holder)
            raise RuntimeError(i18n.t("claude 명령이 종료됨", "claude command stopped"))
        return holder

    @staticmethod
    def _read(holder: _ClaudeProcess) -> None:
        stream = holder.process.stdout
        if stream:
            for line in stream:
                try:
                    value = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(value, dict):
                    holder.messages.put(value)
        holder.messages.put(_CLOSE)

    def _launch_initial(self) -> None:
        try:
            holder = self._spawn([])
            with self._lock:
                if self._closed:
                    return
                self._active = holder
                self.state = "ready"
                self._ready.set()
            self.status.send("translator", state="ready")
        except Exception as exc:
            with self._lock:
                if not self._closed:
                    self.state = "error"
                    self.detail = str(exc)
            if not self._closed:
                self.status.send("translator", state="error", detail=self.detail)
        finally:
            self._done.set()

    def wait_available(self) -> bool:
        while not self.stop_event.is_set() and not self._ready.wait(0.2):
            if self._done.is_set() and self.state in ("off", "error"):
                return False
        return self._ready.is_set()

    def _retire(self, holder: _ClaudeProcess | None) -> None:
        if not holder:
            return
        process = holder.process
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
        with self._lock:
            if holder in self._processes:
                self._processes.remove(holder)
        shutil.rmtree(holder.temp_dir, ignore_errors=True)

    def _activate_pending(self) -> None:
        with self._lock:
            pending = self._pending
            if not pending:
                return
            dead = pending.process.poll() is not None
            if dead:
                self._pending = None
                previous = None
            else:
                previous = self._active
                self._active = pending
                self._pending = None
        if dead:
            self._retire(pending)
            return
        self._retire(previous)

    def _restart(self) -> None:
        context_lines = self._context_lines()
        with self._lock:
            active = self._active
            pending = self._pending
            self._active = None
            self._pending = None
            self.state = "starting"
            self._ready.clear()
            self._done.clear()

        def launch() -> None:
            try:
                self._retire(active)
                self._retire(pending)
                holder = self._spawn(context_lines)
                with self._lock:
                    if self._closed:
                        return
                    self._active = holder
                    self.state = "ready"
                    self._ready.set()
            except Exception as exc:
                with self._lock:
                    if not self._closed:
                        self.state = "error"
                        self.detail = str(exc)
            finally:
                self._done.set()

        threading.Thread(target=launch, name="live-claude-restart", daemon=True).start()

    def _fail(self, message: str) -> None:
        self._restart()
        raise RuntimeError(message)

    def __call__(self, text: str, target: str, refs: list[tuple[str, str]]) -> str:
        if not self.wait_available():
            raise RuntimeError(self.detail or i18n.t("Claude 번역을 사용할 수 없음",
                                                    "Claude translation unavailable"))
        self._activate_pending()
        with self._lock:
            holder = self._active
        if not holder or holder.process.poll() is not None or not holder.process.stdin:
            self._fail(i18n.t("claude 명령이 종료됨", "claude command stopped"))
        source = ("KO>EN: " if target == "en" else "EN>KO: ") + text
        content = source
        if refs:  # 이 문장에 나온 용어는 용어 표가 정한 표기 그대로 (맥 안 번역과 같은 참고표)
            content += "\n[terms: " + "; ".join(f"{a} = {b}" for a, b in refs[:12]) + "]"
        message = {"type": "user", "message": {"role": "user", "content": content}}
        try:
            holder.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            holder.process.stdin.flush()
            self.calls += 1
        except (BrokenPipeError, OSError):
            self._fail(i18n.t("claude 명령에 쓰지 못함", "Could not write to claude command"))
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._fail(i18n.t("Claude 번역 시간 초과", "Claude translation timed out"))
            try:
                result = holder.messages.get(timeout=remaining)
            except queue.Empty:
                self._fail(i18n.t("Claude 번역 시간 초과", "Claude translation timed out"))
            if result is _CLOSE:
                self._fail(i18n.t("claude 명령이 종료됨", "claude command stopped"))
            if result.get("type") != "result":
                continue
            try:
                cumulative = float(result.get("total_cost_usd") or 0)
            except (TypeError, ValueError):
                cumulative = holder.cost_usd
            self.cost_usd += max(0.0, cumulative - holder.cost_usd)
            holder.cost_usd = max(holder.cost_usd, cumulative)
            if result.get("is_error"):
                self._fail(i18n.t("Claude 번역 오류", "Claude translation error"))
            answer = " ".join(part.strip() for part in str(result.get("result") or "").splitlines()).strip()
            if len(answer) >= 2 and answer[0] == answer[-1] and answer[0] in ("'", '"'):
                answer = answer[1:-1].strip()
            if not answer:
                self._fail(i18n.t("Claude 번역이 비어 있음", "Claude translation was empty"))
            from .live import valid_translation

            if valid_translation(text, answer):
                self._context.append((source, answer))
            if self.calls % self.rotate_every == 0:
                try:
                    replacement = self._spawn(self._context_lines())
                    with self._lock:
                        old_pending = self._pending
                        self._pending = replacement
                    self._retire(old_pending)
                except Exception:
                    log.exception("Claude 번역 프로세스 교체 실패")
            return answer

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            holders = list(self._processes)
            self._active = None
            self._pending = None
            self._ready.clear()
        for holder in holders:
            self._retire(holder)


@dataclass
class TranslationTask:
    sentence: dict
    end_wall: float
    stages: dict
    emitted_wall: float


def _read_page() -> bytes:
    return Path(__file__).with_name("live_view.html").read_bytes()


def localized_page(page: bytes, ui_lang: str | None) -> bytes:
    code = ui_lang if ui_lang in i18n.LANGS else "ko"
    return page.replace(b"__UI_LANG__", code.encode("ascii"))


def run(opts: dict, *, transcribe_chunk: Callable | None = None,
        translate_text: Callable | None = None, stdin: TextIO | None = None,
        stdout: TextIO | None = None, page: bytes | None = None) -> int:
    """작업기를 실행한다. 테스트에서는 전사·번역 함수를 주입할 수 있다."""
    import numpy as np

    from . import terms
    from .live import Resampler, Segmenter, SentenceAssembler, valid_translation

    i18n.use(opts.get("ui_lang"))
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    stop_event = threading.Event()
    status = StatusWriter(stdout, on_broken=stop_event.set)
    hub = EventHub()
    page_content = localized_page(page if page is not None else _read_page(), opts.get("ui_lang"))
    server = LiveHTTPServer(opts["token"], page_content, hub, int(opts.get("port") or 0))
    jsonl = JsonlWriter(opts.get("out_jsonl"))
    chunks: queue.Queue = queue.Queue()
    translations: queue.Queue = queue.Queue()
    control_commands: queue.Queue = queue.Queue()
    paused_event = threading.Event()
    latencies: list[int] = []
    counters = {"sentences": 0, "audio_end": 0.0, "transcribed_end": 0.0}
    counters_lock = threading.Lock()
    last_status: tuple | None = None
    status_lock = threading.Lock()
    engine = WhisperEngine(opts) if transcribe_chunk is None else None
    transcribe_chunk = transcribe_chunk or engine
    translate_options = opts.get("translate") or {}
    configured_engine = str(translate_options.get("engine") or "local")
    if configured_engine not in ("local", "claude:haiku", "claude:sonnet", "claude:fable"):
        configured_engine = "local"
    llama: LlamaTranslator | None = None
    claude: ClaudeTranslator | None = None
    local_calls = 0
    injected_translate = translate_text is not None
    translator_state = "ready" if injected_translate else "off"
    if translate_text is None:
        if configured_engine.startswith("claude:"):
            glossary_lines = []
            term_path = opts.get("terms_file")
            for row in terms.load(term_path)[:400] if term_path else []:
                en, ko = str(row.get("en") or ""), str(row.get("ko") or "")
                if en and (row.get("no_translate") or row.get("guess") or not ko):
                    # 용어 표가 '영어 그대로'라고 한 말: 한국어 번역에서도 로마자로 둔다
                    glossary_lines.append(f"{en} [keep]" + (f" (Korean speakers say: {ko})" if ko and ko != en else ""))
                else:
                    glossary_lines.append(f"{en} = {ko}" if en and ko and en != ko else en or ko)
            claude = ClaudeTranslator(translate_options, status, stop_event, glossary_lines)
            translator_state = claude.start()
            translate_text = claude
            if translator_state == "off":
                llama = LlamaTranslator(translate_options, status, stop_event)
                translator_state = llama.start()
                translate_text = llama if translator_state != "off" else None
        else:
            llama = LlamaTranslator(translate_options, status, stop_event)
            translator_state = llama.start()
            translate_text = llama if translator_state != "off" else None

    def publish(event: dict) -> None:
        hub.publish(event)
        jsonl.append(event)

    segmenter = Segmenter(
        silence_sec=float(opts.get("silence_sec", 0.6)),
        max_chunk_sec=float(opts.get("max_chunk_sec", 9.0)),
        soft_cut_sec=float(opts.get("soft_cut_sec", 0.0)),
        soft_pause_sec=float(opts.get("soft_pause_sec", 0.25)),
    )
    assembler = SentenceAssembler()
    last_language = "ko"
    interim_sec = float(opts.get("interim_sec", 1.0))
    interim_text = ""

    def send_live_status() -> None:
        nonlocal interim_text, last_status
        speaking = bool(segmenter.speaking)
        held = assembler.pending or ""
        with status_lock:
            if not speaking and not held:
                interim_text = ""
            pending = " ".join(part for part in (held, interim_text) if part).strip()
            paused = paused_event.is_set()
            value = (speaking and not paused, pending, bool(interim_text), last_language, paused)
            if value == last_status:
                return
            last_status = value
        publish({"type": "status", "speaking": value[0], "pending": value[1],
                 "interim": value[2], "lang": value[3], "paused": value[4]})

    chunk_timings: list[dict] = []

    def sentence_timing(sentence: dict) -> dict:
        eligible = [item for item in chunk_timings
                    if item["t1"] <= float(sentence["t1"]) + 0.001]
        return eligible[-1] if eligible else {
            "end_wall": time.time(), "close": 0, "queue": 0, "asr": 0,
            "transcribed_wall": time.time(),
        }

    def emit_sentences(sentences: list[dict]) -> None:
        for sentence in sentences:
            emitted_wall = time.time()
            timing = sentence_timing(sentence)
            stages = {name: timing[name] for name in ("close", "queue", "asr")}
            stages["hold"] = max(0, round(
                (emitted_wall - timing["transcribed_wall"]) * 1000))
            sentence_latency = max(0, round((emitted_wall - timing["end_wall"]) * 1000))
            event = {"type": "sentence", **sentence, "at": emitted_wall,
                     "lat_ms": sentence_latency}
            publish(event)
            with counters_lock:
                counters["sentences"] += 1
            if sentence["lang"] in ("ko", "en") and translate_text is not None:
                translations.put(TranslationTask(
                    sentence, timing["end_wall"], stages, emitted_wall))

    def transcriber() -> None:
        nonlocal interim_text, last_language
        last_interim_started = 0.0
        last_interim_samples = 0
        last_interim_t0: float | None = None
        while True:
            try:
                chunk = chunks.get(timeout=0.1)
            except queue.Empty:
                emit_sentences(assembler.poll(time.time(), segmenter.speaking))
                send_live_status()
                if paused_event.is_set():
                    last_interim_t0 = None
                    last_interim_samples = 0
                    continue
                # 말이 방금 멈췄으면 미리 보기를 시작하지 않는다: 곧 발화가 끝나 확정 받아쓰기가 올 텐데 그 앞을 막게 된다
                active = segmenter.active() if interim_sec > 0 and not segmenter.pausing else None
                if active is None:
                    last_interim_t0 = None
                    last_interim_samples = 0
                    continue
                active_t0, active_audio = active
                if active_t0 != last_interim_t0:
                    last_interim_t0 = active_t0
                    last_interim_samples = 0
                now = time.monotonic()
                if (len(active_audio) < 16000 or
                        now - last_interim_started < interim_sec or
                        len(active_audio) - last_interim_samples < 8000):
                    continue
                try:
                    chunk = chunks.get_nowait()
                except queue.Empty:
                    last_interim_started = now
                    last_interim_samples = len(active_audio)
                    try:
                        language, text = transcribe_chunk(
                            active_audio, {**opts, "interim": True})
                    except Exception:
                        log.exception("실시간 중간 전사 실패")
                        continue
                    last_language = language
                    with status_lock:
                        interim_text = text.strip()
                    send_live_status()
                    continue
            if chunk is _CLOSE:
                break
            t0, t1, audio, end_wall, closed, closed_wall = chunk
            transcribe_started = time.time()
            timing = {
                "t1": float(t1),
                "end_wall": float(end_wall),
                "close": max(0, round((float(closed_wall) - float(end_wall)) * 1000)),
                "queue": max(0, round((transcribe_started - float(closed_wall)) * 1000)),
            }
            chunk_timings.append(timing)
            try:
                language, text = transcribe_chunk(audio, opts)
            except Exception:
                log.exception("실시간 전사 실패")
                status.send("error", message=i18n.t("실시간 전사에 실패했어요", "Live transcription failed"))
                continue
            transcribed_wall = time.time()
            timing["asr"] = max(0, round((transcribed_wall - transcribe_started) * 1000))
            timing["transcribed_wall"] = transcribed_wall
            with status_lock:
                interim_text = ""
            last_language = language
            with counters_lock:
                counters["transcribed_end"] = float(t1)
            if text.strip():
                emit_sentences(assembler.add(
                    text.strip(), language, float(t0), float(t1), time.time(), closed=closed))
            send_live_status()
        emit_sentences(assembler.flush())
        send_live_status()
        translations.put(_CLOSE)

    def translator() -> None:
        nonlocal llama, local_calls
        last_translation_engine = ""
        term_path = opts.get("terms_file")

        def local_available() -> bool:
            nonlocal llama
            if llama is None:
                llama = LlamaTranslator(translate_options, status, stop_event)
                if llama.start() == "off":
                    return False
            return llama.wait_available()

        claude_available = bool(claude and claude.state != "off" and claude.wait_available())
        # Claude가 한 번 늦으면 그 문장만 맥 안 번역으로. 잇달아 실패하면(인터넷 끊김 등) 잠시 동안은
        # 문장마다 기다리지 않고 바로 맥 안 번역을 쓴다.
        claude_retry_at = 0.0
        claude_failures = 0
        local_ready = False
        if not claude:
            local_ready = injected_translate or bool(llama and llama.wait_available())
        while True:
            task = translations.get()
            if task is _CLOSE:
                return
            sentence = task.sentence
            target = "en" if sentence["lang"] == "ko" else "ko"
            rows = terms.load(term_path) if term_path else []
            refs = terms.glossary(sentence["text"], rows, sentence["lang"])
            output = ""
            failed = True
            used_engine = configured_engine
            translate_started_wall = time.time()
            translate_started = time.perf_counter()
            if claude and claude_available and time.monotonic() >= claude_retry_at:
                try:
                    output = claude(sentence["text"], target, refs).strip()
                    if valid_translation(sentence["text"], output):
                        failed = False
                        claude_failures = 0
                except Exception as exc:
                    log.warning("Claude 번역 실패: %s", exc)
                if failed:
                    claude_failures += 1
                    if claude_failures >= 2:
                        claude_retry_at = time.monotonic() + float(translate_options.get("claude_retry_sec", 30))
                    local_ready = local_available()
                    if local_ready:
                        used_engine = "local"
                        try:
                            local_calls += 1
                            output = llama(sentence["text"], target, refs).strip()
                            failed = not valid_translation(sentence["text"], output)
                        except Exception:
                            log.exception("실시간 번역 실패")
            else:
                used_engine = "local"
                if claude:
                    local_ready = local_available()
                for _ in range(2 if local_ready else 0):
                    try:
                        local_calls += 1
                        output = translate_text(sentence["text"], target, refs).strip() if not claude else (
                            llama(sentence["text"], target, refs).strip())
                        if valid_translation(sentence["text"], output):
                            failed = False
                            break
                    except Exception:
                        log.exception("실시간 번역 실패")
            translate_ms = (time.perf_counter() - translate_started) * 1000
            if used_engine != last_translation_engine:
                status.send("translator", state="ready", engine=used_engine)
                last_translation_engine = used_engine
            log.info("live translate translate_ms=%d refs=%d valid=%s failed=%s engine=%s",
                     round(translate_ms), len(refs), not failed, failed, used_engine)
            event_wall = time.time()
            latency = max(0, int((event_wall - task.end_wall) * 1000))
            latencies.append(latency)
            stages = dict(task.stages)
            stages["tr_queue"] = max(0, round(
                (translate_started_wall - task.emitted_wall) * 1000))
            stages["tr"] = max(0, round(translate_ms))
            publish({"type": "translation", "id": sentence["id"], "lang": target,
                     "text": output if not failed else "", "failed": failed,
                     "at": event_wall, "lat_ms": latency, "stages": stages,
                     "engine": used_engine})

    def controls() -> None:
        for line in stdin:
            try:
                command = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                status.send("error", message=i18n.t("제어 명령이 올바르지 않아요", "Invalid control command"))
                continue
            if command.get("cmd") == "stop":
                stop_event.set()
                return
            if command.get("cmd") in ("pause", "resume"):
                control_commands.put(command["cmd"])
                continue
            if command.get("cmd") == "share":
                on = bool(command.get("on"))
                error = server.set_share(on, str(command.get("ip") or ""))
                status.send("share", on=on and not error, error=error)
        stop_event.set()

    transcription_thread = threading.Thread(target=transcriber, name="live-transcribe", daemon=True)
    translation_thread = threading.Thread(target=translator, name="live-translate", daemon=True)
    control_thread = threading.Thread(target=controls, name="live-control", daemon=True)
    transcription_thread.start()
    translation_thread.start()
    control_thread.start()

    path = Path(opts["pcm"])
    samplerate = int(opts["samplerate"])
    resampler = Resampler(samplerate)
    file = None
    seen_file = False
    last_stats = time.monotonic()
    last_vad_stats = last_stats

    def read_available() -> bool:
        if file is None:
            return False
        data = file.read(192000)
        if not data:
            return False
        if len(data) % 2:
            data += file.read(1)
        pcm = np.frombuffer(data, dtype="<i2")
        samples = resampler.feed(pcm)
        with counters_lock:
            counters["audio_end"] += len(samples) / 16000
        for chunk in segmenter.feed(samples, time.time()):
            chunks.put(chunk)
        send_live_status()
        return True

    def apply_controls() -> None:
        nonlocal interim_text
        while True:
            try:
                command = control_commands.get_nowait()
            except queue.Empty:
                return
            if command == "pause" and not paused_event.is_set():
                while read_available():
                    pass
                for chunk in segmenter.flush():
                    chunks.put(chunk)
                with status_lock:
                    interim_text = ""
                paused_event.set()
                send_live_status()
            elif command == "resume" and paused_event.is_set():
                paused_event.clear()
                send_live_status()
    try:
        if engine:
            engine.warm()
        ready_translator = translator_state
        if claude:
            ready_translator = claude.state if claude.state in ("ready", "off") else (
                "off" if claude.state == "error" else "starting")
        if llama:
            ready_translator = llama.state if llama.state in ("ready", "off") else (
                "off" if llama.state == "error" else "starting")
        status.send("ready", port=server.port, translator=ready_translator)
        while not stop_event.is_set():
            if file is None:
                try:
                    file = open(path, "rb")
                    seen_file = True
                    start = opts.get("start_byte")
                    file.seek(os.path.getsize(path) if start is None else int(start))
                except FileNotFoundError:
                    if seen_file:
                        stop_event.set()
                    else:
                        time.sleep(0.1)
                    continue
            apply_controls()
            if paused_event.is_set():
                time.sleep(0.05)
            elif read_available():
                pass
            else:
                if not path.exists():
                    stop_event.set()
                    continue
                time.sleep(0.1)
            if time.monotonic() - last_stats >= 5:
                with counters_lock:
                    backlog = max(0.0, counters["audio_end"] - counters["transcribed_end"])
                    count = counters["sentences"]
                ordered = sorted(latencies)
                median = ordered[len(ordered) // 2] if ordered else 0
                status.send("stats", sentences=count, backlog_sec=round(backlog, 2), lat_ms_median=median)
                last_stats = time.monotonic()
            if time.monotonic() - last_vad_stats >= 60:
                vad = segmenter.stats()
                log.info("live vad frames=%d speech_pct=%d p10=%.4f p50=%.4f p90=%.4f threshold=%.4f",
                         vad["frames"], vad["speech_pct"], vad["p10"], vad["p50"], vad["p90"],
                         vad["threshold"])
                last_vad_stats = time.monotonic()

        if file is not None:
            while True:
                data = file.read(192000)
                if not data:
                    break
                if len(data) % 2:
                    data += file.read(1)
                samples = resampler.feed(np.frombuffer(data, dtype="<i2"))
                for chunk in segmenter.feed(samples, time.time()):
                    chunks.put(chunk)
        for chunk in segmenter.flush():
            chunks.put(chunk)
        chunks.put(_CLOSE)
        deadline = time.monotonic() + 20
        transcription_thread.join(max(0, deadline - time.monotonic()))
        translation_thread.join(max(0, deadline - time.monotonic()))
        publish({"type": "ended"})
        time.sleep(1)
        return 0
    except Exception as exc:
        log.exception("실시간 작업기 오류")
        status.send("error", message=str(exc))
        return 1
    finally:
        stop_event.set()
        if file is not None:
            file.close()
        if claude:
            claude.close()
        if llama:
            llama.close()
        jsonl.append({
            "type": "usage", "engine": configured_engine,
            "claude_calls": claude.calls if claude else 0,
            "local_calls": local_calls,
            "cost_usd": claude.cost_usd if claude else 0.0,
        })
        server.close()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in ("httpx", "httpx2", "huggingface_hub"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if len(sys.argv) != 2:
        print("usage: python -m meetrec.live_worker <opts.json>", file=sys.stderr)
        return 2
    with open(sys.argv[1], encoding="utf-8") as file:
        opts = json.load(file)
    return run(opts)


if __name__ == "__main__":
    sys.exit(main())
