"""녹음에 쓸 마이크·듣는 기기(스피커·이어폰) 고르기.

- 콘솔에서 마지막으로 고른 기기를 기억한다 (console.json의 audio).
- 그 기기가 지금 연결돼 있지 않으면(예: 에어팟을 안 낀 날) 맥북 내장 마이크·스피커를 쓴다.
  기억해 둔 선택은 지우지 않으므로, 다음에 에어팟을 다시 연결하면 그대로 에어팟을 쓴다.
"""

from __future__ import annotations

from .i18n import lang, t

KIND_LABEL = {"input": "마이크", "output": "듣는 기기"}  # i18n: keep
KIND_LABEL_EN = {"input": "microphone", "output": "listening device"}


def kind_label(kind: str) -> str:
    return t(KIND_LABEL.get(kind, kind), KIND_LABEL_EN.get(kind, kind))


def display_name(name: str) -> str:
    if lang() != "en":
        return name
    if name.startswith("외장 "):  # i18n: keep
        name = f"External {name.removeprefix('외장 ')}"  # i18n: keep
    for suffix, replacement in ((" 마이크", " Microphone"), (" 스피커", " Speakers"), (" 헤드폰", " Headphones")):  # i18n: keep
        if name.endswith(suffix):
            return f"{name[:-len(suffix)]}{replacement}"
    return name


def _is_hidden(d: dict) -> bool:
    """사람이 고를 기기가 아닌 것: 통합·다중 기기, BlackHole, 앱이 만든 가상 기기(Zoom 등)."""
    name = (d.get("name") or "").lower()
    return bool(d.get("aggregate")) or d.get("transport") == "virt" or "blackhole" in name


def usable_inputs(devices: list[dict]) -> list[dict]:
    return [d for d in devices if d.get("inputs", 0) > 0 and not _is_hidden(d)]


def usable_outputs(devices: list[dict]) -> list[dict]:
    return [d for d in devices if d.get("outputs", 0) > 0 and not _is_hidden(d)]


def is_builtin(d: dict) -> bool:
    return d.get("transport") == "bltn"


def builtin_input(inputs: list[dict]) -> dict | None:
    return next((d for d in inputs if is_builtin(d)), None)


def builtin_output(outputs: list[dict]) -> dict | None:
    """맥북 스피커. 이어폰 잭에 유선 이어폰이 꽂혀 있으면 그쪽."""
    builtin = [d for d in outputs if is_builtin(d)]
    return next((d for d in builtin if "headphone" in d.get("uid", "").lower()), None) or (builtin[0] if builtin else None)


def resolve(devices: list[dict], saved: dict | None, legacy_mic: str = "") -> dict:
    """이번 녹음에 쓸 기기를 정한다.

    saved: {"input": {"uid", "name"}, "output": {"uid", "name"}} (콘솔에서 마지막으로 고른 것)
    돌려주는 값: inputs, outputs(고를 수 있는 목록), input, output(이번에 쓸 기기), notes(대신 쓴 이유)
    """
    saved = saved or {}
    ins, outs = usable_inputs(devices), usable_outputs(devices)
    notes: list[str] = []

    def pick(kind: str, pool: list[dict], fallback: dict | None) -> dict | None:
        choice = saved.get(kind) or {}
        if choice.get("uid"):
            found = next((d for d in pool if d["uid"] == choice["uid"]), None)
            if found:
                return found
            alt = fallback or (pool[0] if pool else None)
            if alt:
                old = choice.get("name") or choice["uid"]
                notes.append(
                    t(f"지난번 {KIND_LABEL[kind]}({old})가 연결돼 있지 않아 {alt['name']}를 써요",
                      f"The previous {KIND_LABEL_EN[kind]} ({display_name(old)}) isn't connected, "
                      f"so {display_name(alt['name'])} will be used")
                )
            return alt
        if kind == "input" and legacy_mic:  # 설정 파일의 mic_device (예전 방식)
            key = legacy_mic.casefold()
            found = next((d for d in pool if key in d["name"].casefold()), None)
            if found:
                return found
        return fallback or (pool[0] if pool else None)

    chosen_in = pick("input", ins, builtin_input(ins))
    chosen_out = pick("output", outs, builtin_output(outs))
    # 같은 기기(예: 에어팟)를 마이크·듣는 기기로 골랐는데 없으면 안내를 한 줄로
    si, so = saved.get("input") or {}, saved.get("output") or {}
    if len(notes) == 2 and si.get("uid") and si.get("name") == so.get("name") and chosen_in and chosen_out:
        notes = [t(f"지난번 기기({si['name']})가 연결돼 있지 않아 {chosen_in['name']}·{chosen_out['name']}를 써요",
                   f"The previous device ({display_name(si['name'])}) isn't connected, so "
                   f"{display_name(chosen_in['name'])} and {display_name(chosen_out['name'])} will be used")]
    return {"inputs": ins, "outputs": outs, "input": chosen_in, "output": chosen_out, "notes": notes}
