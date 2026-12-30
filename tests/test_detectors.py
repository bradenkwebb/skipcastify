"""The seam between finding ads and cutting them: order, fallback, policy and edges."""

import pytest

from skipcastify.services import detectors
from skipcastify.services.audio_processor import Segment

SEGMENTS = [Segment(start=i * 10_000, end=(i + 1) * 10_000, text=f"line {i}") for i in range(6)]


class Fake:
    def __init__(self, name, answer, exact_edges=True):
        self.name, self.answer, self.exact_edges = name, answer, exact_edges
        self.asked = False

    def find(self, episode):
        self.asked = True
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def finish(self, spans, episode):
        return spans


def _span(start, end, label="ad"):
    return {"start_ms": start, "end_ms": end, "label": label}


def _detect(*chain, feed="show"):
    episode = detectors.Episode(name="ep", segments=SEGMENTS, audio_path="ep.mp3", transcripts_dir=".", feed_slug=feed)
    return detectors.detect(episode, chain)


def test_a_failure_moves_on_to_the_next_detector():
    result = _detect(Fake("first", RuntimeError("down")), Fake("second", [_span(0, 5_000)]))
    assert (result.detector, result.cuts) == ("second", [(0, 5_000)])


def test_an_empty_answer_is_final():
    second = Fake("second", [_span(0, 5_000)])
    result = _detect(Fake("first", []), second)
    assert (result.detector, result.cuts, second.asked) == ("first", [], False)


def test_no_answer_from_anyone_is_an_error():
    with pytest.raises(RuntimeError, match="no ad detector answered for ep"):
        _detect(Fake("only", RuntimeError("down")))


def test_exact_edges_are_cut_where_the_detector_put_them():
    assert _detect(Fake("exact", [_span(12_345, 23_456)])).cuts == [(12_345, 23_456)]


def test_approximate_edges_cut_whole_segments():
    assert _detect(Fake("rough", [_span(12_345, 23_456)], exact_edges=False)).cuts == [(10_000, 30_000)]


def test_the_feed_policy_applies_to_every_detector(tmp_path, monkeypatch):
    policy = tmp_path / "policy.yaml"
    policy.write_text("feeds:\n  show:\n    cut: [ad]\n")
    monkeypatch.setenv("CUT_POLICY", str(policy))
    result = _detect(Fake("exact", [_span(0, 5_000), _span(9_000, 12_000, "self_promo")]))
    assert result.cuts == [(0, 5_000)]
    assert result.kept == [_span(9_000, 12_000, "self_promo")]
