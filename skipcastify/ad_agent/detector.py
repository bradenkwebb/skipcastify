"""The agent as an ad detector: answers from its saved draft, or asks for one and says to come back later."""

import logging

from skipcastify.ad_agent.requests import Requests
from skipcastify.services import labeling
from skipcastify.services.detectors import Episode, StillWaiting
from skipcastify.services.transcript_cache import TranscriptCache

logger = logging.getLogger(__name__)

# An episode that is mostly a pitch is left whole; cutting it would leave next to nothing.
MAX_CUT_SHARE = 0.5


class AgentDetector:
    name = "agent"
    exact_edges = True

    def __init__(self, data_dir) -> None:
        self.data_dir = data_dir
        self.requests = Requests(data_dir)

    def find(self, episode: Episode) -> list[dict]:
        audio = TranscriptCache.hash_file(episode.audio_path)
        if audio is None:
            raise RuntimeError(f"cannot read {episode.audio_path}")
        draft = labeling.newest_draft(self.data_dir, episode.name)
        if draft and draft["audio_sha256"] == audio:
            return draft["spans"]
        self.requests.ask(episode.name, episode.audio_path, audio)
        if self.requests.waiting(episode.name):
            raise StillWaiting(episode.name)
        raise RuntimeError("no answer from the agent in time")

    def finish(self, spans: list[dict], episode: Episode) -> list[dict]:
        length = max((segment.end for segment in episode.segments), default=0)
        removed = sum(s["end_ms"] - s["start_ms"] for s in spans)
        if length and removed > MAX_CUT_SHARE * length:
            logger.warning(f"Leaving {episode.name} uncut: the agent would remove {removed / length:.0%} of it")
            return []
        return spans
