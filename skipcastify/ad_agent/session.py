"""Run one fresh, isolated Claude session that labels one episode."""

import contextlib
import hashlib
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from skipcastify.ad_agent import ears, reading

logger = logging.getLogger(__name__)

SKILL = Path(__file__).parent / "skill"
REPO = Path(__file__).resolve().parents[2]
MODEL = "claude-opus-5-6"
EFFORT = "high"
TIMEOUT_S = 3600
PROMPT = ("Label every ad in the podcast episode in this folder, using the ad-labeling skill. "
          "Work through all of its steps in order and finish with ./adlab save.")
ALLOWED = ["Bash(./adlab listen:*)", "Bash(./adlab check)", "Bash(./adlab save)", "Read(./**)",
           "Write(./spans.json)", "Edit(./spans.json)", "Skill(ad-labeling)"]


class SessionFailed(RuntimeError):
    """The session ended without saving an answer."""


@dataclass
class Workspace:
    """Folders for sessions. Must be outside the repo, whose CLAUDE.md a session would otherwise read."""
    root: Path

    def __post_init__(self) -> None:
        self.root = self.root.resolve()
        if self.root.is_relative_to(REPO):
            raise ValueError(f"the agent's work folder must be outside {REPO}")

    @property
    def socket(self) -> Path:
        return self.root / "ears.sock"

    def reading(self, name: str) -> Path:
        return self.root / "reading" / name

    def box(self, name: str) -> Path:
        return self.root / "box" / name

    def duration(self, name: str) -> float:
        return json.loads((self.reading(name) / reading.FACTS).read_text())["duration"]

    def clear(self, name: str) -> None:
        """Remove an episode's files, except its log."""
        shutil.rmtree(self.reading(name), ignore_errors=True)
        shutil.rmtree(self.box(name), ignore_errors=True)

    def log(self, name: str) -> Path:
        return self.root / "logs" / f"{name}.jsonl"


def skill_version() -> str:
    """Changes whenever the instructions do, so results can be traced to them."""
    return hashlib.sha256((SKILL / "ad-labeling" / "SKILL.md").read_bytes()).hexdigest()[:12]


def _fill_box(box: Path, folder: Path, socket: Path, hidden: list[Path]) -> None:
    shutil.rmtree(box, ignore_errors=True)
    (box / "transcript").mkdir(parents=True)
    for part in folder.glob("part*.txt"):
        shutil.copy(part, box / "transcript")
    shutil.copytree(SKILL, box / ".claude" / "skills")
    deny = ["WebFetch", "WebSearch", "Task", "Agent", *(f"Read(/{p}/**)" for p in hidden)]
    (box / ".claude" / "settings.json").write_text(json.dumps({"permissions": {"deny": deny}}))
    (box / "box.json").write_text(json.dumps({"reading": str(folder), "socket": str(socket)}))
    command = box / "adlab"
    command.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m skipcastify.ad_agent.tool "$@"\n')
    command.chmod(0o755)


def _environment() -> dict[str, str]:
    """Without this session's own Claude settings, or any of the pipeline's secrets."""
    keep = ("HOME", "PATH", "USER", "LANG", "LC_ALL", "TZ", "TMPDIR", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR")
    return {k: os.environ[k] for k in keep if k in os.environ} | {
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "BASH_DEFAULT_TIMEOUT_MS": "600000", "BASH_MAX_TIMEOUT_MS": "600000"}


def _run_claude(box: Path, log: Path) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "w") as out:
        process = subprocess.Popen(
            ["claude", "-p", PROMPT, "--model", MODEL, "--effort", EFFORT, "--setting-sources", "project",
             "--strict-mcp-config", "--permission-mode", "default", "--allowedTools", ",".join(ALLOWED),
             "--tools", "Bash,Read,Write,Edit,Skill", "--output-format", "stream-json", "--verbose"],
            cwd=box, env=_environment(), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True)
        try:
            process.wait(TIMEOUT_S)
        except subprocess.TimeoutExpired as e:
            raise SessionFailed(f"over the {TIMEOUT_S} s time limit; see {log}") from e
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def label(name: str, mp3: Path, words: list, work: Workspace, hidden: list[Path],
          hearer=None, run: Callable[[Path, Path], None] = _run_claude,
          listen_within_s: float = ears.ANSWER_WITHIN_S) -> list[dict]:
    """Spans with start and end in seconds. `words` are (start_s, end_s, text); `hidden` is off limits to the session."""
    folder, box = work.reading(name), work.box(name)
    folder.mkdir(parents=True, exist_ok=True)
    hearer = hearer or ears.Ears()
    with ears.serve(hearer, work.socket):
        if not (folder / reading.FACTS).exists():
            reading.prepare(mp3, words, folder, lambda a, b: hearer.hear(mp3, a, b))
        _fill_box(box, folder, work.socket, [REPO, *hidden])
        run(box, work.log(name))
        try:
            ears.ask(work.socket, mp3, 0, 1, listen_within_s)
        except (OSError, ValueError) as e:
            raise SessionFailed(f"listening stopped working during {name}, so its answer can't be trusted") from e
    result = box / "result.json"
    if not result.exists():
        raise SessionFailed(f"no answer for {name}; see {work.log(name)}")
    return json.loads(result.read_text())
