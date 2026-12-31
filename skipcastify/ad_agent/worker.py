"""Label the episodes the pipeline asked about, one at a time. Run by skipcastify-agent.timer."""

import fcntl
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from skipcastify.ad_agent import ears, session
from skipcastify.ad_agent.requests import MAX_TRIES, Request, Requests
from skipcastify.services import labeling, metrics
from skipcastify.services.cut_policy import DEFAULT_CUT
from skipcastify.services.transcript_cache import TranscriptCache
from skipcastify.utils.alerts import Alerter
from skipcastify.utils.logger import setup_logging

logger = logging.getLogger(__name__)

WORK_DIR = "~/.local/share/skipcastify-agent"
EVIDENCE = ["transcript", "mp3_joins", "loudness", "gap_retranscription", "edge_side_transcription"]
# In 150 labeled episodes the most was 20% of the episode and 260 s in one break.
MAX_SHARE = 0.25
MAX_BREAK_S = 300
SAME_EDGE_S = 3


def load_words(data_dir, name: str) -> list[tuple[float, float, str]]:
    """(start_s, end_s, text) per word, or per transcript segment when word timings weren't saved."""
    cache = TranscriptCache(str(Path(data_dir) / "transcripts"))
    if (words := cache.load_words(name)) is not None:
        return [(a / 1000, b / 1000, w) for segment in words for a, b, w in segment]
    segments = cache.load_cached_transcript(name)
    if segments is None:
        raise RuntimeError(f"no transcript for {name}")
    return [(s.start / 1000, s.end / 1000, s.text) for s in segments]


def _removable(spans: list[dict]) -> list[dict]:
    return [s for s in spans if s["label"] in DEFAULT_CUT]


def needs_second_opinion(spans: list[dict], duration_s: float) -> bool:
    lengths = [s["end"] - s["start"] for s in _removable(spans)]
    return bool(lengths) and (max(lengths) > MAX_BREAK_S or sum(lengths) > MAX_SHARE * duration_s)


def agreed(first: list[dict], second: list[dict]) -> tuple[list[dict], bool]:
    """Only what both would remove, and whether they differed."""
    both = []
    for a in _removable(first):
        for b in _removable(second):
            start, end = max(a["start"], b["start"]), min(a["end"], b["end"])
            if end - start > 1:
                both.append({**a, "start": start, "end": end,
                             "start_how": (a if start == a["start"] else b)["start_how"],
                             "end_how": (a if end == a["end"] else b)["end_how"]})

    def differs(spans):
        return len(spans) != len(both) or any(
            abs(s["start"] - x["start"]) > SAME_EDGE_S or abs(s["end"] - x["end"]) > SAME_EDGE_S
            for s, x in zip(sorted(spans, key=lambda s: s["start"]), both, strict=True))

    both.sort(key=lambda s: s["start"])
    others = [s for s in first if s["label"] not in DEFAULT_CUT]
    return sorted(both + others, key=lambda s: s["start"]), differs(_removable(first)) or differs(_removable(second))


def label_one(request: Request, data_dir: Path, work: session.Workspace, hearer, label=session.label) -> Path:
    mp3, name = Path(request.audio_path), request.episode_name
    if TranscriptCache.hash_file(mp3) != request.audio_sha256:
        raise RuntimeError("the audio changed or is gone")
    words = load_words(data_dir, name)

    def ask(workspace):
        return label(name, mp3, words, workspace, [data_dir], hearer=hearer)

    second = session.Workspace(work.root / "second")
    work.clear(name)
    second.clear(name)
    spans, about = ask(work), {}
    if needs_second_opinion(spans, work.duration(name)):
        spans, disputed = agreed(spans, ask(second))
        about = {"second_opinion": True, "disputed": disputed}
        logger.info("Large cuts in %s: second session %s", name, "disagreed" if disputed else "agreed")
    version = session.skill_version()
    draft = labeling.save_draft(data_dir, name, f"{session.MODEL}-{version}", spans, request.audio_sha256,
                                actor=session.MODEL, guidelines=version, evidence=EVIDENCE, **about)
    work.clear(name)
    second.clear(name)
    return draft


def work_through(data_dir: Path, work: session.Workspace, alerter, make_ears=ears.Ears, label=session.label) -> None:
    """Try each waiting episode once; the next run retries what failed."""
    requests, tried, hearer = Requests(data_dir), set(), None
    while todo := [r for r in requests.pending() if r.episode_name not in tried]:
        request = todo[0]
        tried.add(request.episode_name)
        requests.start(request)
        try:
            hearer = hearer or make_ears()
            label_one(request, data_dir, work, hearer, label)
        except Exception as e:
            logger.exception("Labeling %s failed (try %d of %d)", request.episode_name, request.tries, MAX_TRIES)
            metrics.log_event("agent_failed", episode_name=request.episode_name, error=type(e).__name__)
            if request.tries >= MAX_TRIES:
                requests.give_up(request)
                alerter.send("agent-labeling", "The ad agent isn't answering",
                             f"{request.episode_name}: {type(e).__name__}. The usual detector takes over.")
            continue
        requests.done(request)
        logger.info("Labeled %s", request.episode_name)


def main() -> int:
    load_dotenv()
    data_dir = Path(os.environ["DATA_DIR"]).resolve()
    setup_logging(str(data_dir))
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)  # one line per listen
    with open(data_dir / "agent.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("Another agent worker is running")
            return 0
        root = Path(os.environ.get("AGENT_WORK_DIR") or WORK_DIR).expanduser()
        work_through(data_dir, session.Workspace(root), Alerter(str(data_dir)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
