"""The agent as an ad detector: answers from its saved draft, or asks for one and says to come back later."""

from skipcastify.ad_agent.requests import Requests
from skipcastify.services import labeling
from skipcastify.services.detectors import Episode, StillWaiting
from skipcastify.services.transcript_cache import TranscriptCache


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
        return spans
