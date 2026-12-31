"""Regression test: judging a session must not cost memory proportional to its transcript.

The scan loop re-judges every blocked/failed session every POLL_INTERVAL_SEC. It used to
read the whole transcript and keep every parsed record just to look at the last assistant
message. Parsed JSON costs roughly 11x the file size, so long sessions pushed a production
daemon to a 12.8 GB peak and kept it spiking to 6-10 GB for days.

Two things are pinned: the peak stays far below the file size, and reading backwards from
the end reaches the same verdict wherever the lines happen to fall on block boundaries.
"""
import json
import os
import sys
import tracemalloc
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parent.parent / "src" / "wake_watcher"
_SCRIPT = Path(os.environ.get("WAKE_WATCHER_SCRIPT", str(_SRC / "wake_watcher.py")))
sys.path.insert(0, str(_SCRIPT.parent))
import wake_watcher as ww  # noqa: E402

ERROR = "API Error: Connection closed mid-response. The response above may be incomplete."


def _asst(text, error=False, **extra):
    rec = {"type": "assistant", "timestamp": "2026-12-31T05:00:00Z",
           "message": {"content": [{"type": "text", "text": text}]}, **extra}
    if error:
        rec["isApiErrorMessage"] = True
    return rec


def _user(text):
    return {"type": "user", "timestamp": "2026-12-31T05:01:00Z", "message": {"content": text}}


def _write(path, recs, end="\n"):
    lines = [r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in recs]
    path.write_text("\n".join(lines) + end, encoding="utf-8")


def _peak_bytes(fn):
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.fixture
def long_transcript(tmp_path):
    path = tmp_path / "long.jsonl"
    tool_output = {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "x" * 20_000}]}}
    _write(path, [_user("go"), _asst("working"), tool_output] * 500 + [_asst(ERROR, error=True)])
    assert path.stat().st_size > 10_000_000
    return path


def test_routine_judgement_does_not_scale_with_transcript_size(long_transcript):
    result = {}
    peak = _peak_bytes(lambda: result.update(
        ww.transcript_wake_decision({"linkScanPath": str(long_transcript)})))
    assert result["action"] == "send"
    assert peak < 1_000_000


def test_rescue_verification_does_not_scale_with_transcript_size(long_transcript):
    # This path needs the record count, so it does read every line -- but one at a time.
    result = {}
    peak = _peak_bytes(lambda: result.update(
        ww.evaluate_dual_signal(str(long_transcript), 1499, 600, 0)))
    assert result["state"] == "delivered"
    assert peak < 2_000_000


# 65536 is the read block size; the paddings move line breaks across block boundaries.
@pytest.mark.parametrize("pad", [0, 1, 65_300, 65_400, 65_500, 65_536, 65_600, 200_000])
@pytest.mark.parametrize("end", ["\n", ""])
@pytest.mark.parametrize("tail, action, escaped", [
    ([_asst(ERROR, error=True)], "send", False),
    ([_asst(ERROR, error=True), _user("继续")], "skip", False),
    ([_asst(ERROR, error=True), _asst("side", isSidechain=True)], "send", False),
    ([_asst(ERROR, error=True), "{broken", "[1]", ""], "send", False),
    ([_asst(ERROR, error=True), _asst("好了")], "skip", True),
])
def test_verdict_is_independent_of_where_lines_fall(tmp_path, pad, end, tail, action, escaped):
    path = tmp_path / "t.jsonl"
    padding = {"type": "system", "text": "中" * (pad // 3) + "y" * (pad % 3)}
    _write(path, [_user("开始"), _asst("旧"), padding, *tail, padding], end)
    decision = ww.transcript_wake_decision({"linkScanPath": str(path)})
    assert (decision["action"], decision["escaped"]) == (action, escaped)
