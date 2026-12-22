"""Carbon 없이 전역 단축키 ID 배정과 dispatch를 확인한다."""

from meetrec.hotkey import dispatch, next_hotkey_id


def test_hotkey_ids_are_distinct():
    used = set()
    first = next_hotkey_id(used)
    used.add(first)
    second = next_hotkey_id(used)
    assert (first, second) == (1, 2)


def test_dispatch_calls_only_matching_hotkey():
    calls = []
    callbacks = {1: lambda: calls.append("record"), 2: lambda: calls.append("pause")}
    assert dispatch(callbacks, 2) is True
    assert dispatch(callbacks, 9) is False
    assert calls == ["pause"]
