"""The agent as a detector: asking, waiting, answering, falling back, and the worker that does the labeling."""

import hashlib
import json
import time

import pytest

from pipeline import Pipeline
from skipcastify.ad_agent import session, worker
from skipcastify.ad_agent.detector import AgentDetector
from skipcastify.ad_agent.requests import MAX_TRIES, Requests
from skipcastify.services import detectors, labeling
from skipcastify.services.audio_processor import AudioProcessor, Segment
from skipcastify.services.detectors import StillWaiting
from skipcastify.services.episode_detail import _runs
from skipcastify.services.generate_feeds import FeedManager

EP = "show-ep_1"


def span(start, end, label="ad"):
    return {"label": label, "start": start, "end": end, "start_how": "join", "end_how": "word", "what": "", "note": ""}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    mp3 = tmp_path / "podcasts" / "raw" / "show" / f"{EP}.mp3"
    mp3.parent.mkdir(parents=True)
    mp3.write_bytes(b"audio")
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    (transcripts / f"{EP}_transcript.json").write_text(json.dumps([{"start": 0, "end": 9000, "text": "Hello."}]))
    (transcripts / f"{EP}_transcript.sha256").write_text(sha(mp3))
    return tmp_path


def sha(mp3):
    return hashlib.sha256(mp3.read_bytes()).hexdigest()


def raw(data):
    return data / "podcasts" / "raw" / "show" / f"{EP}.mp3"


def find(data):
    return AgentDetector(data).find(detectors.Episode(EP, [], str(raw(data)), str(data), "show"))


def age(data, minutes):
    path = data / "agent_requests" / f"{EP}.json"
    doc = json.loads(path.read_text())
    path.write_text(json.dumps({**doc, "asked": time.time() - minutes * 60}))


class Alerts(list):
    def send(self, *args, **kwargs):
        self.append(args)


def work(data, label, alerts=None):
    def fake(name, mp3, words, workspace, hidden, hearer=None):
        folder = workspace.reading(name)
        folder.mkdir(parents=True)
        (folder / "facts.json").write_text(json.dumps({"duration": 1000.0}))
        return label(workspace)

    worker.work_through(data, session.Workspace(data / "w"), alerts if alerts is not None else Alerts(),
                        make_ears=object, label=fake)


def test_it_asks_waits_and_then_uses_the_answer(data):
    with pytest.raises(StillWaiting):
        find(data)
    work(data, lambda w: [span(1.5, 20)])
    assert find(data) == [{"start_ms": 1500, "end_ms": 20000, "label": "ad"}]
    assert Requests(data).get(EP) is None


def test_past_the_deadline_the_next_detector_takes_over(data):
    with pytest.raises(StillWaiting):
        find(data)
    age(data, 119)
    with pytest.raises(StillWaiting):
        find(data)
    age(data, 121)
    with pytest.raises(RuntimeError, match="in time"):
        find(data)


def test_an_answer_about_other_audio_is_not_used(data):
    labeling.save_draft(data, EP, "run", [span(0, 5)], "other")
    with pytest.raises(StillWaiting):
        find(data)


def test_detect_does_not_mistake_waiting_for_a_failure(data):
    episode = detectors.Episode(EP, [], str(raw(data)), str(data), "show")
    with pytest.raises(StillWaiting):
        detectors.detect(episode, (AgentDetector(data), detectors.HeuristicDetector()))


@pytest.mark.parametrize("removed_ms, cuts", [(400_000, [(0, 400_000)]), (1_000_000, [])])
def test_an_episode_that_is_mostly_a_pitch_is_left_whole(data, monkeypatch, removed_ms, cuts):
    """Hermitix "Introducing the Hermitage" is a 19-minute pitch, and the agent rightly labels all of it."""
    found = [{"label": "self_promo", "start_ms": 0, "end_ms": removed_ms}]
    agent = AgentDetector(data)
    monkeypatch.setattr(agent, "find", lambda episode: found)
    episode = detectors.Episode(EP, [Segment(0, 1_000_000, "Join.")], str(raw(data)), str(data), "show")
    result = detectors.detect(episode, [agent])
    assert (result.found, result.cuts) == (found, cuts)


def test_the_order_comes_from_the_settings(data, monkeypatch):
    def names():
        return [d.name for d in detectors.configured(data)]

    assert names() == ["llm", "heuristic"]
    monkeypatch.setenv("AD_DETECTORS", "agent, llm")
    assert names() == ["agent", "llm"]
    monkeypatch.setenv("AD_DETECTORS", "agnet")
    with pytest.raises(ValueError, match="agnet"):
        names()


def test_it_gives_up_after_failing_twice_and_says_so_once(data):
    def fail(workspace):
        raise session.SessionFailed("no answer")

    with pytest.raises(StillWaiting):
        find(data)
    alerts = Alerts()
    for _ in range(MAX_TRIES + 1):
        work(data, fail, alerts)
    assert len(alerts) == 1
    with pytest.raises(RuntimeError, match="in time"):
        find(data)


def test_a_worker_that_keeps_dying_does_not_retry_forever(data):
    requests = Requests(data)
    requests.ask(EP, raw(data), sha(raw(data)))
    for _ in range(MAX_TRIES):
        requests.start(requests.pending()[0])
    assert requests.pending() == [] and not requests.waiting(EP)


def test_audio_replaced_since_the_request_is_not_labeled(data):
    Requests(data).ask(EP, raw(data), "another file")
    work(data, lambda w: [span(0, 5)])
    assert labeling.newest_draft(data, EP) is None


@pytest.mark.parametrize("spans, expected", [
    ([span(0, 200)], False),
    ([span(0, 301)], True),
    ([span(0, 130), span(400, 530)], True),
    ([span(0, 400, "intro_outro")], False),
    ([], False)])
def test_large_cuts_get_a_second_opinion(spans, expected):
    assert worker.needs_second_opinion(spans, 1000) is expected


def test_only_what_both_agents_would_cut_is_kept():
    first = [span(0, 60), span(100, 500), span(900, 950, "intro_outro")]
    spans, disputed = worker.agreed(first, [span(1, 60), span(100, 200)])
    assert [(s["start"], s["end"], s["label"]) for s in spans] == [
        (1, 60, "ad"), (100, 200, "ad"), (900, 950, "intro_outro")]
    assert disputed
    assert worker.agreed([span(0, 400)], [span(1, 399)])[1] is False


def test_a_disputed_answer_is_cut_but_not_learned_from(data):
    Requests(data).ask(EP, raw(data), sha(raw(data)))
    work(data, lambda w: [span(0, 100)] if w.root.name == "second" else [span(0, 600)])
    assert find(data) == [{"start_ms": 0, "end_ms": 100_000, "label": "ad"}]
    assert labeling.training_labels(data, EP) is None


def test_word_timings_are_used_when_saved(data):
    assert worker.load_words(data, EP) == [(0.0, 9.0, "Hello.")]
    (data / "transcripts" / f"{EP}_words.json").write_text(json.dumps([[[0, 300, "Hello."]], []]))
    assert worker.load_words(data, EP) == [(0.0, 0.3, "Hello.")]


@pytest.fixture
def pipeline(data, monkeypatch):
    opml = data / "subs.opml"
    opml.write_text('<opml version="1.0"><body></body></opml>')
    monkeypatch.setenv("ENABLE_PROCESSING", "true")
    monkeypatch.setenv("EPISODE_COOLDOWN_S", "0")
    p = Pipeline(str(opml), str(data))
    p.downloader.download_latest = lambda: []
    return p


def test_a_waiting_episode_does_not_hold_up_others_or_count_as_a_failure(data, pipeline):
    other = raw(data).with_name("show-ep_2.mp3")
    other.write_bytes(b"other")
    seen = []

    def process(path, state):
        seen.append(path.stem)
        if path.stem == EP:
            Requests(data).ask(EP, path, sha(path))
            raise StillWaiting(EP)

    pipeline.processor.process = process
    pipeline.run()
    pipeline.run()
    pipeline.run()
    assert seen.count(EP) == 1 and seen.count("show-ep_2") == 3
    assert json.loads((data / "process_attempts.json").read_text()) == {}


def test_the_home_feed_holds_back_an_episode_the_agent_is_labeling(data):
    manager = FeedManager("http://host", str(data))
    assert manager._entry_audio(None, "show", f"{EP}.mp3") is not None
    Requests(data).ask(EP, raw(data), sha(raw(data)))
    assert manager._entry_audio(None, "show", f"{EP}.mp3") is None
    age(data, 121)
    assert manager._entry_audio(None, "show", f"{EP}.mp3") is not None


@pytest.mark.parametrize("trial, asked", [("false", False), ("true", True)])
def test_a_trial_asks_only_after_the_cut_is_made(data, monkeypatch, trial, asked):
    monkeypatch.setenv("AGENT_TRIAL", trial)
    AudioProcessor(str(data))._ask_agent_for_comparison(EP, str(raw(data)))
    assert Requests(data).waiting(EP) is asked


def test_waiting_shows_as_one_attempt():
    kinds = ["episode_start", "agent_asked", "agent_failed", "episode_start", "episode_complete", "episode_start"]
    runs = _runs([{"event": k, "ts": str(i)} for i, k in enumerate(kinds)])
    assert [(r["started"], r["completed"]) for r in runs] == [("5", None), ("0", "4")]
