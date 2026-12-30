"""Episodes waiting for the labeling agent: one small file each, written by the pipeline and worked off by worker.py."""

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

MAX_TRIES = 2
WAIT_MINUTES = 120
DROP_AFTER_S = 24 * 3600


def wait_s() -> float:
    return float(os.environ.get("AGENT_WAIT_MIN") or WAIT_MINUTES) * 60


@dataclass
class Request:
    episode_name: str
    audio_path: str
    audio_sha256: str
    asked: float
    tries: int = 0
    gave_up: bool = False


class Requests:
    def __init__(self, data_dir) -> None:
        self.folder = Path(data_dir) / "agent_requests"

    def _path(self, name: str) -> Path:
        return self.folder / f"{name}.json"

    def _save(self, request: Request) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self._path(request.episode_name).with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(request), indent=1))
        os.replace(tmp, self._path(request.episode_name))

    def get(self, name: str) -> Request | None:
        try:
            return Request(**json.loads(self._path(name).read_text()))
        except (OSError, ValueError, TypeError):
            return None

    def ask(self, name: str, audio_path, audio_sha256: str) -> None:
        """Does nothing when this audio was already asked about, so the wait isn't restarted."""
        request = self.get(name)
        if request is None or request.audio_sha256 != audio_sha256:
            self._save(Request(name, str(Path(audio_path).resolve()), audio_sha256, time.time()))

    def waiting(self, name: str) -> bool:
        """Whether an answer may still come in time."""
        request = self.get(name)
        return request is not None and not request.gave_up and time.time() - request.asked < wait_s()

    def pending(self) -> list[Request]:
        """Oldest first. Only for the worker: it assumes nothing is being labeled right now."""
        found = []
        for path in self.folder.glob("*.json"):
            request = self.get(path.stem)
            if request is None or time.time() - request.asked > DROP_AFTER_S:
                path.unlink(missing_ok=True)
            elif request.tries >= MAX_TRIES:
                self.give_up(request)
            else:
                found.append(request)
        return sorted(found, key=lambda r: r.asked)

    def start(self, request: Request) -> None:
        """Counted before work starts, so a killed worker still counts."""
        request.tries += 1
        self._save(request)

    def give_up(self, request: Request) -> None:
        if not request.gave_up:
            request.gave_up = True
            self._save(request)

    def done(self, request: Request) -> None:
        self._path(request.episode_name).unlink(missing_ok=True)
