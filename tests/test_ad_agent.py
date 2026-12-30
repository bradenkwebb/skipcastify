"""The labeling tool and session runner, without Claude, Whisper or ffmpeg."""

import json
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from skipcastify.ad_agent import ears, edges, mp3_joins, reading, session

FRAME_BYTES = 417  # 128 kbps, 44.1 kHz, MPEG-1 layer III, stereo
HEADER = bytes([0xFF, 0xFB, 0x90, 0x00])
SPARE_MAX = 511


def _frame(borrowed=0, used_bytes=400):
    """One frame that takes `borrowed` bytes from earlier ones and uses `used_bytes` of audio data."""
    bits = borrowed << (32 * 8 - 9)
    for k in range(4):
        bits |= (used_bytes * 8 // 4) << (32 * 8 - 12 - 20 - 59 * k)
    return (HEADER + bits.to_bytes(32, "big")).ljust(FRAME_BYTES, b"\0")


def _at(n):
    return round(n * 1152 / 44100, 2)


def test_an_unbroken_file_has_no_joins():
    assert mp3_joins.find_joins(_frame(0, 371) + _frame(10, 381) * 20) == []


def test_borrowing_more_than_was_left_is_a_join():
    assert mp3_joins.find_joins(_frame(0, 381) * 10 + _frame(200, 381) + _frame(0, 381) * 5) == [_at(10)]


def test_a_format_change_is_a_join():
    mono = bytes([0xFF, 0xFB, 0x90, 0xC0]) + bytes(FRAME_BYTES - 4)
    assert mp3_joins.find_joins(_frame(0, 381) * 10 + mono * 5) == [_at(10)]


WORDS = [(9.0, 9.4, "Right."), (12.0, 12.3, "This"), (12.3, 12.6, "show"), (12.6, 13.0, "is"), (13.0, 13.8, "sponsored")]


@pytest.mark.parametrize("joins, expected", [([], (11.85, "word")), ([11.2], (11.2, "join"))])
def test_a_start_snaps_to_a_join_or_the_pause_before_the_quote(joins, expected):
    assert edges.exact_edge(WORDS, joins, 100.0, 12.5, "This show is", end=False) == expected


def test_an_unheard_quote_is_flagged():
    t, how = edges.exact_edge(WORDS, [], 100.0, 12.5, "entirely different words", end=False)
    assert t == 12.5 and "NOT HEARD" in how


def test_an_edge_at_the_end_runs_to_the_end_of_the_file():
    assert edges.exact_edge([(97.0, 98.0, "apply.")], [], 100.0, 98.0, "apply.", end=True) == (100.0, "file")


def test_blank_stretches_are_listened_to_again():
    db = np.zeros(3000, dtype=np.float32)
    lines = reading.marked_lines([(0.0, 1.0, "Hello."), (20.0, 21.0, "Back.")], [10.0], db, 30.0,
                                 lambda a, b: [(5.0, 6.0, "Acme.")] if a < 5 else [])
    assert lines == [
        "[0.0] Hello.",
        '[1.0] <<NO TRANSCRIPT for 19.0s; second listen: (5.0-6.0) "Acme.">>',
        "[10.00] === JOIN", "[20.0] Back.",
        "[21.0] <<NO TRANSCRIPT for 9.0s; second listen: nothing>>"]


class FakeEars:
    def hear(self, mp3, a, b):
        return [w for w in WORDS if w[1] > a and w[0] < b]


@pytest.fixture
def work(tmp_path):
    w = session.Workspace(tmp_path / "w")
    folder = w.reading("ep")
    folder.mkdir(parents=True)
    (folder / "part1of1.txt").write_text("[9.0] Right.\n")
    np.save(folder / reading.LOUDNESS, np.zeros(10_000, dtype=np.float16))
    (folder / reading.FACTS).write_text(json.dumps({"mp3": "ep.mp3", "duration": 100.0, "joins": [11.2]}))
    return w


def _label(work, run, tmp_path, hearer=None, **options):
    return session.label("ep", tmp_path / "ep.mp3", [], work, hidden=[tmp_path / "labels"],
                         hearer=hearer or FakeEars(), run=run, **options)


def _spans(box, **changes):
    span = {"label": "ad", "start": 12, "end": 13.8, "first": "This show", "last": "sponsored"} | changes
    (box / "spans.json").write_text(json.dumps([span]))


def _adlab(box, *args):
    return subprocess.run(["./adlab", *args], cwd=box, capture_output=True, text=True, timeout=60)


def test_a_session_checks_then_saves(work, tmp_path):
    def run(box, log):
        _spans(box)
        assert "This show is sponsored" in _adlab(box, "listen", "8", "20").stdout
        assert "run ./adlab check first" in _adlab(box, "save").stderr
        assert _adlab(box, "check").returncode == 0
        assert _adlab(box, "save").stdout == "saved 1 spans\n"

    [span] = _label(work, run, tmp_path)
    assert (span["label"], span["start"], span["start_how"]) == ("ad", 11.2, "join")


def test_a_change_after_the_check_must_be_checked_again(work, tmp_path):
    def run(box, log):
        _spans(box)
        _adlab(box, "check")
        _spans(box, label="self_promo")
        assert "run ./adlab check first" in _adlab(box, "save").stderr

    with pytest.raises(session.SessionFailed):
        _label(work, run, tmp_path)


def test_a_session_that_saves_nothing_is_a_failure_not_an_empty_answer(work, tmp_path):
    with pytest.raises(session.SessionFailed, match="no answer for ep"):
        _label(work, lambda box, log: None, tmp_path)


def test_an_answer_saved_after_listening_got_stuck_is_not_used(work, tmp_path):
    release = threading.Event()

    class StuckEars:
        def hear(self, mp3, a, b):
            release.wait(10)
            return []

    try:
        with pytest.raises(session.SessionFailed, match="listening stopped working"):
            _label(work, lambda box, log: (box / "result.json").write_text("[]"), tmp_path,
                   hearer=StuckEars(), listen_within_s=0.2)
    finally:
        release.set()


def test_the_session_cannot_read_the_repo_or_labels(work, tmp_path):
    seen = {}

    def run(box, log):
        seen.update(json.loads((box / ".claude/settings.json").read_text())["permissions"])
        (box / "result.json").write_text("[]")

    assert _label(work, run, tmp_path) == []
    assert f"Read(/{session.REPO}/**)" in seen["deny"]
    assert f"Read(/{tmp_path / 'labels'}/**)" in seen["deny"]


def test_pipeline_secrets_do_not_reach_the_session(monkeypatch):
    monkeypatch.setenv("FEED_PASSWORD", "hunter2")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    assert not {"FEED_PASSWORD", "ANTHROPIC_API_KEY"} & session._environment().keys()


def test_the_work_folder_must_be_outside_the_repo():
    with pytest.raises(ValueError, match="outside"):
        session.Workspace(session.REPO / "data" / "agent")


def test_the_socket_goes_away_with_the_server(tmp_path):
    path = tmp_path / "s"
    with ears.serve(FakeEars(), path):
        assert ears.ask(path, "ep.mp3", 0, 10) == [(9.0, 9.4, "Right.")]
    assert not path.exists()


def test_a_session_over_its_time_limit_is_stopped_with_everything_it_started(work, tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nsleep 60 &\necho $!\nwait\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:/usr/bin:/bin")
    monkeypatch.setattr(session, "TIMEOUT_S", 1)
    with pytest.raises(session.SessionFailed, match="time limit"):
        _label(work, session._run_claude, tmp_path)
    child = Path("/proc") / work.log("ep").read_text().strip() / "stat"
    deadline = time.monotonic() + 5
    while child.exists() and child.read_text().split()[2] != "Z" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not child.exists() or child.read_text().split()[2] == "Z"
