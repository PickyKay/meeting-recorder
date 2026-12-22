#!/usr/bin/env python3
"""실제 음성·모델로 실시간 전사와 번역 품질을 재현 가능하게 평가한다."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import queue
import random
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
import wave
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RATE = 48000

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from meetrec import i18n
from meetrec.config import DEFAULTS
from meetrec.transcribe import build_prompts


def parse_script(path: Path) -> list[dict]:
    rows = []
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|", 3)]
        if len(parts) != 4 or not all(parts[:3]):
            raise ValueError(f"{path}:{number}: lang|voice|text|expected 형식이 아니에요")
        expected = {"src": [], "tr": []}
        for item in parts[3].split(";"):
            item = item.strip()
            if not item:
                continue
            kind, separator, value = item.partition(":")
            if not separator or kind not in expected or not value.strip():
                raise ValueError(f"{path}:{number}: 예상 용어는 src:... 또는 tr:... 형식이어야 해요")
            expected[kind].append(value.strip())
        rows.append({"line": number, "lang": parts[0].lower(), "voice": parts[1],
                     "text": parts[2], "expected": expected})
    if not rows:
        raise ValueError("평가할 문장이 없어요")
    return rows


def synthesize(row: dict, cache: Path) -> np.ndarray:
    digest = hashlib.sha256(f"v1\0{row['voice']}\0{row['text']}".encode()).hexdigest()[:20]
    wav_path = cache / f"{digest}.wav"
    if not wav_path.exists():
        aiff_path = cache / f"{digest}.aiff"
        subprocess.run(["/usr/bin/say", "-v", row["voice"], "-o", str(aiff_path), row["text"]],
                       check=True)
        try:
            subprocess.run(["/usr/bin/afconvert", str(aiff_path), str(wav_path),
                            "-f", "WAVE", "-d", "LEI16@48000", "-c", "1"], check=True)
        finally:
            aiff_path.unlink(missing_ok=True)
    with wave.open(str(wav_path), "rb") as audio:
        if audio.getframerate() != RATE or audio.getnchannels() != 1 or audio.getsampwidth() != 2:
            raise ValueError(f"예상하지 못한 오디오 형식: {wav_path}")
        return np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").copy()


def make_timeline(rows: list[dict], cache: Path, gap_min: float = 0.7,
                  gap_max: float = 1.6) -> np.ndarray:
    random_source = random.Random(20261221)
    noise_source = np.random.default_rng(20261221)
    pieces = []
    cursor = 0
    for row in rows:
        audio = synthesize(row, cache)
        row["t0"] = cursor / RATE
        pieces.append(audio)
        cursor += len(audio)
        row["t1"] = cursor / RATE
        gap_seconds = random_source.uniform(gap_min, gap_max)
        gap = noise_source.integers(-2, 3, size=round(gap_seconds * RATE), dtype=np.int16)
        pieces.append(gap)
        cursor += len(gap)
    return np.concatenate(pieces)


def status_reader(stream, messages: queue.Queue) -> None:
    for line in stream:
        try:
            messages.put(json.loads(line))
        except json.JSONDecodeError:
            continue


def wait_status(messages: queue.Queue, predicate, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            message = messages.get(timeout=min(0.2, deadline - time.monotonic()))
        except queue.Empty:
            continue
        if message.get("event") == "error":
            raise RuntimeError(message.get("message") or "worker 오류")
        if predicate(message):
            return message
    raise TimeoutError("worker 상태 대기 시간 초과")


def sse_reader(url: str, events: list[dict], condition: threading.Condition) -> None:
    try:
        with urllib.request.urlopen(url, timeout=90) as response:
            while True:
                line = response.readline()
                if not line:
                    return
                if not line.startswith(b"data: "):
                    continue
                event = json.loads(line[6:])
                event["received_at"] = time.time()
                with condition:
                    events.append(event)
                    condition.notify_all()
                if event.get("type") == "ended":
                    return
    except Exception as exc:
        with condition:
            events.append({"type": "reader_error", "message": str(exc), "received_at": time.time()})
            condition.notify_all()


def stream_pcm(path: Path, audio: np.ndarray, rows: list[dict], speed: float) -> None:
    block = RATE // 4
    start_wall = time.monotonic()
    starts = [(round(row["t0"] * RATE), row) for row in rows]
    ends = [(round(row["t1"] * RATE), row) for row in rows]
    next_start = 0
    next_end = 0
    with path.open("ab", buffering=0) as file:
        for offset in range(0, len(audio), block):
            end = min(len(audio), offset + block)
            file.write(audio[offset:end].astype("<i2", copy=False).tobytes())
            now = time.time()
            while next_start < len(starts) and starts[next_start][0] < end:
                starts[next_start][1]["first_wall"] = now
                next_start += 1
            while next_end < len(ends) and ends[next_end][0] <= end:
                ends[next_end][1]["end_wall"] = now
                next_end += 1
            target = start_wall + (end / RATE) / speed
            delay = target - time.monotonic()
            if delay > 0:
                time.sleep(delay)


def overlap(event: dict, row: dict) -> float:
    return max(0.0, min(float(event["t1"]), row["t1"]) - max(float(event["t0"]), row["t0"]))


def normalized(text: str) -> str:
    return "".join(text.casefold().split())


def percentile(values: list[int], percentile_value: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(percentile_value * len(ordered)) - 1)
    return ordered[index]


def build_results(rows: list[dict], events: list[dict]) -> tuple[list[dict], dict]:
    sentences = [event for event in events if event.get("type") == "sentence"]
    translations = [event for event in events if event.get("type") == "translation"]
    statuses = [event for event in events
                if event.get("type") == "status" and event.get("pending")]
    translations_by_id = {event["id"]: event for event in translations}
    results = []
    row_sentence_ids: list[set[int]] = []
    latencies = []
    first_text_latencies = []
    source_latencies = []
    src_hits = src_total = tr_hits = tr_total = 0
    for row in rows:
        matched = [event for event in sentences if overlap(event, row) > 0]
        matched.sort(key=lambda event: (event["t0"], event["id"]))
        row_sentence_ids.append({event["id"] for event in matched})
        transcript = " ".join(event.get("text", "") for event in matched).strip()
        translated_events = [translations_by_id[event["id"]] for event in matched
                             if event["id"] in translations_by_id]
        translation = " ".join(event.get("text", "") for event in translated_events).strip()
        detected = max(matched, key=lambda event: overlap(event, row))["lang"] if matched else ""
        first_text = None
        source_latency = None
        if row.get("first_wall"):
            next_rows = [item["first_wall"] for item in rows
                         if item.get("first_wall", float("inf")) > row["first_wall"]]
            next_first = min(next_rows) if next_rows else float("inf")
            shown = [event.get("received_at", event.get("at")) for event in matched]
            shown.extend(event.get("received_at", event.get("at")) for event in statuses
                         if row["first_wall"] <= event.get("received_at", event.get("at", 0)) < next_first)
            shown = [wall for wall in shown if wall is not None and wall >= row["first_wall"]]
            if shown:
                first_text = max(0, round((min(shown) - row["first_wall"]) * 1000))
                first_text_latencies.append(first_text)
        if matched and row.get("end_wall"):
            shown = [event.get("received_at", event.get("at")) for event in matched]
            shown = [wall for wall in shown if wall is not None]
            if shown:
                source_latency = max(0, round((max(shown) - row["end_wall"]) * 1000))
                source_latencies.append(source_latency)
        latency = None
        if translated_events and row.get("end_wall"):
            latency = round((max(event["received_at"] for event in translated_events) - row["end_wall"]) * 1000)
            latency = max(0, latency)
            latencies.append(latency)
        term_results = {"src": [], "tr": []}
        for kind, actual in (("src", transcript), ("tr", translation)):
            for term in row["expected"][kind]:
                hit = any(normalized(alt) in normalized(actual) for alt in term.split("/"))  # a/b = 둘 중 하나
                term_results[kind].append({"term": term, "hit": hit})
                if kind == "src":
                    src_total += 1
                    src_hits += int(hit)
                else:
                    tr_total += 1
                    tr_hits += int(hit)
        results.append({
            "line": row["line"], "expected_lang": row["lang"], "detected_lang": detected,
            "transcript": transcript, "translation": translation, "latency_ms": latency,
            "first_text_ms": first_text, "source_ms": source_latency,
            "terms": term_results,
        })
    merged_lines: set[int] = set()
    for index in range(len(row_sentence_ids) - 1):
        if row_sentence_ids[index] & row_sentence_ids[index + 1]:
            merged_lines.update((index, index + 1))
    stage_values = {name: [] for name in ("close", "queue", "asr", "hold", "tr_queue", "tr")}
    stage_values["sse"] = []
    for event in translations:
        for name, value in (event.get("stages") or {}).items():
            if name in stage_values and isinstance(value, (int, float)):
                stage_values[name].append(value)
        if isinstance(event.get("at"), (int, float)) and isinstance(event.get("received_at"), (int, float)):
            stage_values["sse"].append(max(0, round((event["received_at"] - event["at"]) * 1000)))
    totals = {
        "lines": len(results),
        "sentence_events": len(sentences),
        "merged_lines": len(merged_lines),
        "latency_ms": {
            "median": percentile(latencies, 0.5),
            "p90": percentile(latencies, 0.9),
            "max": max(latencies) if latencies else None,
        },
        "first_text_ms": {
            "median": percentile(first_text_latencies, 0.5),
            "max": max(first_text_latencies) if first_text_latencies else None,
        },
        "source_ms": {
            "median": percentile(source_latencies, 0.5),
            "max": max(source_latencies) if source_latencies else None,
        },
        "stages": {
            name: {"median": percentile(values, 0.5),
                   "max": max(values) if values else None}
            for name, values in stage_values.items()
        },
        "language_accuracy": sum(item["expected_lang"] == item["detected_lang"] for item in results) / len(results),
        "src_hit_rate": src_hits / src_total if src_total else None,
        "tr_hit_rate": tr_hits / tr_total if tr_total else None,
        "untranslated_count": sum(not item["translation"] for item in results),
        "src_hits": src_hits,
        "src_total": src_total,
        "tr_hits": tr_hits,
        "tr_total": tr_total,
    }
    return results, totals


def percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def report_markdown(results: list[dict], totals: dict) -> str:
    latency = totals["latency_ms"]
    first_text = totals["first_text_ms"]
    source = totals["source_ms"]
    lines = [
        "# Live evaluation",
        "",
        f"- Latency median / p90 / max: {latency['median']} / {latency['p90']} / {latency['max']} ms",
        f"- First text median / max: {first_text['median']} / {first_text['max']} ms",
        f"- Source median / max: {source['median']} / {source['max']} ms",
        f"- Language accuracy: {percent(totals['language_accuracy'])}",
        f"- Source term hit rate: {totals['src_hits']}/{totals['src_total']} ({percent(totals['src_hit_rate'])})",
        f"- Translation term hit rate: {totals['tr_hits']}/{totals['tr_total']} ({percent(totals['tr_hit_rate'])})",
        f"- Untranslated: {totals['untranslated_count']}",
        f"- Sentence events: {totals['sentence_events']}",
        f"- Script lines merged with a neighbour: {totals['merged_lines']}",
        "",
        "## Stages",
        "",
        "| Stage | Median (ms) | Max (ms) |",
        "| --- | ---: | ---: |",
        *[f"| {name} | {values['median']} | {values['max']} |"
          for name, values in totals["stages"].items()],
        "",
    ]
    for item in results:
        lines.extend([
            f"## Script line {item['line']}",
            "",
            f"- Language: expected `{item['expected_lang']}`, detected `{item['detected_lang'] or 'none'}`",
            f"- Transcript: {item['transcript'] or '(none)' }",
            f"- Translation: {item['translation'] or '(none)' }",
            f"- Latency: {item['latency_ms'] if item['latency_ms'] is not None else 'n/a'} ms",
            f"- First text: {item['first_text_ms'] if item['first_text_ms'] is not None else 'n/a'} ms",
            f"- Source: {item['source_ms'] if item['source_ms'] is not None else 'n/a'} ms",
        ])
        for kind, label in (("src", "Source terms"), ("tr", "Translation terms")):
            terms = item["terms"][kind]
            if terms:
                rendered = ", ".join(f"{'hit' if term['hit'] else 'MISS'} `{term['term']}`" for term in terms)
                lines.append(f"- {label}: {rendered}")
        lines.append("")
    return "\n".join(lines)


def evaluate(args) -> int:
    output_dir = args.out.resolve()
    cache = output_dir / "audio"
    cache.mkdir(parents=True, exist_ok=True)
    rows = parse_script(args.script)
    audio = make_timeline(rows, cache, args.gap_min, args.gap_max)
    pcm = output_dir / "stream.pcm"
    pcm.write_bytes(b"")
    token = secrets.token_urlsafe(9)
    options = {
        "pcm": str(pcm), "samplerate": RATE, "start_byte": 0,
        "token": token, "port": 0, "model": args.whisper,
        "languages": ["ko", "en"],
        "prompts": build_prompts(DEFAULTS["whisper"], ""), "meeting_title": "주간 미팅",
        "drop_phrases": DEFAULTS["whisper"]["drop_phrases"],
        "terms_file": str(args.terms) if args.terms else "",
        "silence_sec": args.silence_sec, "max_chunk_sec": args.max_chunk_sec,
        "soft_cut_sec": args.soft_cut_sec, "soft_pause_sec": args.soft_pause_sec,
        "interim_sec": args.interim_sec, "context_margin_sec": args.context_margin_sec,
        "translate": {"model": str(args.model_gguf) if args.model_gguf else "",
                      "server": "llama-server", "engine": args.engine},
        "out_jsonl": str(output_dir / "events.jsonl"),
    }
    options_path = output_dir / "worker-options.json"
    options_path.write_text(json.dumps(options, ensure_ascii=False), encoding="utf-8")
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join([str(ROOT), environment.get("PYTHONPATH", "")])
    error_file = (output_dir / "worker.log").open("w", encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, "-m", "meetrec.live_worker", str(options_path)],
        cwd=ROOT, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=error_file, text=True, bufsize=1,
    )
    statuses: queue.Queue = queue.Queue()
    events: list[dict] = []
    condition = threading.Condition()
    threading.Thread(target=status_reader, args=(process.stdout, statuses), daemon=True).start()
    stopped = False
    try:
        ready = wait_status(statuses, lambda item: item.get("event") == "ready", 120)
        translator = ready.get("translator")
        if args.model_gguf and translator == "off":
            raise RuntimeError("번역 모델을 지정했지만 llama-server를 시작하지 못했어요")
        if translator == "starting":
            state = wait_status(statuses, lambda item: item.get("event") == "translator", 65)
            if state.get("state") != "ready":
                raise RuntimeError(f"번역기 준비 실패: {state.get('detail', state.get('state'))}")
        sse = threading.Thread(
            target=sse_reader,
            args=(f"http://127.0.0.1:{ready['port']}/{token}/events", events, condition),
            daemon=True,
        )
        sse.start()
        stream_pcm(pcm, audio, rows, args.speed)
        expected_translations = bool(args.model_gguf)
        deadline = time.monotonic() + 30
        with condition:
            while time.monotonic() < deadline:
                sentence_ids = {event["id"] for event in events if event.get("type") == "sentence"}
                translated_ids = {event["id"] for event in events if event.get("type") == "translation"}
                if sentence_ids and (not expected_translations or sentence_ids <= translated_ids):
                    break
                condition.wait(timeout=0.2)
        process.stdin.write(json.dumps({"cmd": "stop"}) + "\n")
        process.stdin.flush()
        stopped = True
        with condition:
            condition.wait_for(lambda: any(event.get("type") == "ended" for event in events), timeout=25)
        return_code = process.wait(timeout=5)
        if return_code != 0:
            raise RuntimeError(f"worker 종료 코드 {return_code}; {output_dir / 'worker.log'} 확인")
        if not any(event.get("type") == "ended" for event in events):
            raise RuntimeError("ended 이벤트를 받지 못했어요")
        (output_dir / "sse_events.json").write_text(
            json.dumps(events, ensure_ascii=False, indent=2), encoding="utf-8")
        results, totals = build_results(rows, events)
        payload = {"script": str(args.script), "results": results, "totals": totals}
        (output_dir / "result.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        (output_dir / "report.md").write_text(report_markdown(results, totals), encoding="utf-8")
        return 0
    finally:
        if process.poll() is None:
            if not stopped:
                try:
                    process.stdin.write(json.dumps({"cmd": "stop"}) + "\n")
                    process.stdin.flush()
                except (BrokenPipeError, OSError):
                    pass
            try:
                process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
        error_file.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="실시간 전사·번역 실제 모델 평가")
    parser.add_argument("--script", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--terms", type=Path)
    parser.add_argument("--model-gguf", type=Path)
    parser.add_argument("--engine", default="local",
                        help="local | claude:haiku | claude:sonnet | claude:fable (text only is sent)")
    parser.add_argument("--whisper", default="mlx-community/whisper-large-v3-turbo")
    parser.add_argument("--speed", type=float, default=1.0)
    parser.add_argument("--silence-sec", type=float, default=0.6)
    parser.add_argument("--gap-min", type=float, default=0.7)
    parser.add_argument("--gap-max", type=float, default=1.6)
    parser.add_argument("--max-chunk-sec", type=float, default=9.0)
    parser.add_argument("--soft-cut-sec", type=float, default=0.0)
    parser.add_argument("--soft-pause-sec", type=float, default=0.25)
    parser.add_argument("--interim-sec", type=float, default=1.0)
    parser.add_argument("--context-margin-sec", type=float, default=2.0)
    args = parser.parse_args()
    if args.speed <= 0:
        parser.error("--speed는 0보다 커야 해요")
    if args.silence_sec <= 0:
        parser.error("--silence-sec는 0보다 커야 해요")
    if args.gap_min < 0 or args.gap_max < args.gap_min:
        parser.error(i18n.t("--gap-min은 0 이상이고 --gap-max 이하여야 해요",
                            "--gap-min must be non-negative and no greater than --gap-max"))
    if args.max_chunk_sec <= 0:
        parser.error(i18n.t("--max-chunk-sec는 0보다 커야 해요",
                            "--max-chunk-sec must be positive"))
    if args.soft_cut_sec < 0 or args.interim_sec < 0:
        parser.error(i18n.t("--soft-cut-sec와 --interim-sec는 0 이상이어야 해요",
                            "--soft-cut-sec and --interim-sec must be non-negative"))
    if args.soft_pause_sec <= 0:
        parser.error(i18n.t("--soft-pause-sec는 0보다 커야 해요",
                            "--soft-pause-sec must be positive"))
    try:
        return evaluate(args)
    except (OSError, ValueError, RuntimeError, TimeoutError, subprocess.CalledProcessError) as exc:
        print(f"평가 실패: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
