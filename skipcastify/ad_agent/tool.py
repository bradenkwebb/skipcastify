"""The `./adlab` command inside a labeling session: listen T0 T1 | check | save."""

import json
import sys
from itertools import pairwise
from pathlib import Path

import numpy as np

from skipcastify.ad_agent import ears, edges, reading
from skipcastify.services.cut_policy import LABELS

SETUP = Path("box.json")
SPANS = Path("spans.json")
CHECKED = Path(".checked.json")
HEARD = Path(".heard.json")
RESULT = Path("result.json")
MAX_LISTEN_S = 120
NEAR_S = 14
SIDE_S = 7
SHORT_GAP_S = 15


class Episode:
    def __init__(self) -> None:
        setup = json.loads(SETUP.read_text())
        folder = Path(setup["reading"])
        facts = json.loads((folder / reading.FACTS).read_text())
        self.socket, self.mp3 = setup["socket"], facts["mp3"]
        self.duration, self.joins = facts["duration"], facts["joins"]
        self.db = np.load(folder / reading.LOUDNESS).astype(np.float32)
        self.heard = json.loads(HEARD.read_text()) if HEARD.exists() else {}

    def hear(self, a: float, b: float) -> list:
        key = f"{a:.2f}-{b:.2f}"
        if key not in self.heard:
            self.heard[key] = ears.ask(self.socket, self.mp3, a, b)
            HEARD.write_text(json.dumps(self.heard))
        return [tuple(w) for w in self.heard[key]]

    def text(self, a: float, b: float) -> str:
        return " ".join(w[2] for w in self.hear(a, b))


def read_spans(duration: float) -> list[dict]:
    spans = json.loads(SPANS.read_text())
    if not isinstance(spans, list):
        sys.exit("spans.json must be a list")
    for s in spans:
        times = [s.get("start"), s.get("end")]
        if s.get("label") not in LABELS or not all(isinstance(t, int | float) for t in times) \
                or not 0 <= times[0] < times[1] <= duration + 2:
            sys.exit(f"bad span: {s}")
        if not s.get("first") or not s.get("last"):
            sys.exit(f'span needs "first" and "last" quotes: {s}')
    return sorted(spans, key=lambda s: s["start"])


def problems(spans: list[dict]) -> list[str]:
    found = [f"ends before it starts: {s['start']:.2f}" for s in spans if s["end"] <= s["start"]]
    return found + [f"overlap at {b['start']:.2f}" for a, b in pairwise(spans) if b["start"] < a["end"] - 0.01]


def check() -> None:
    ep = Episode()
    asked, spans = read_spans(ep.duration), []
    for s in asked:
        span = {"label": s["label"], "what": s.get("what", ""), "note": s.get("note", "")}
        for side, quote, end in (("start", "first", False), ("end", "last", True)):
            if s.get(f"exact_{side}"):
                t, how = float(s[side]), "exact"
            else:
                near = ep.hear(s[side] - NEAR_S, min(ep.duration, s[side] + NEAR_S))
                t, how = edges.exact_edge(near, ep.joins, ep.duration, s[side], s[quote], end)
            before = ep.text(max(0, t - SIDE_S), t) if t > 0.5 else "(file start)"
            after = ep.text(t, min(ep.duration, t + SIDE_S)) if t < ep.duration - 0.5 else "(file end)"
            span[side], span[f"{side}_how"] = t, how
            print(f"{'  ' if end else ''}{side:5} {t:9.2f} ({how}) {s['label']}: …{before[-75:]} || {after[:75]}…")
        spans.append(span)
    spans.sort(key=lambda s: s["start"])
    for p in problems(spans):
        print("PROBLEM:", p)
    for a, b in pairwise(spans):
        if 0 <= (gap := b["start"] - a["end"]) < SHORT_GAP_S:
            print(f"NOTE: only {gap:.1f}s left as show between {a['end']:.2f} and {b['start']:.2f}. Really show content?")
    CHECKED.write_text(json.dumps({"asked": asked, "spans": spans}))
    cut = sum(s["end"] - s["start"] for s in spans if s["label"] != "intro_outro")
    print(f"{len(spans)} spans, {cut / ep.duration:.0%} of the episode would be cut")


def save() -> None:
    checked = json.loads(CHECKED.read_text()) if CHECKED.exists() else {}
    if checked.get("asked") != read_spans(Episode().duration):
        sys.exit("spans.json changed since the last check: run ./adlab check first")
    if problems(checked["spans"]):
        sys.exit("fix the PROBLEM lines first")
    RESULT.write_text(json.dumps(checked["spans"], indent=1))
    print("saved", len(checked["spans"]), "spans")


def listen(start: str, end: str) -> None:
    ep = Episode()
    a, b = max(0.0, float(start)), min(ep.duration, float(end))
    if not 0 < b - a <= MAX_LISTEN_S:
        sys.exit(f"give a window of up to {MAX_LISTEN_S} s inside the episode")
    words = ears.ask(ep.socket, ep.mp3, a, b)
    events = [(j, f"{j:9.2f} === JOIN") for j in ep.joins if a <= j <= b]
    events += [(x, f"{x:9.2f} ~ silence to {y:.2f}") for x, y in reading.silences(ep.db, 300) if y > a and x < b]
    line = []
    for w, following in zip(words, [*words[1:], None], strict=True):
        line.append(w)
        if following is None or following[0] - w[1] > 0.35 or w[2][-1:] in ".?!" or len(line) > 18:
            events.append((line[0][0], f"{line[0][0]:9.2f}-{w[1]:.2f} " + " ".join(x[2] for x in line)))
            line = []
    print("\n".join(text for _, text in sorted(events)) or "no words heard")


if __name__ == "__main__":
    {"listen": listen, "check": check, "save": save}[sys.argv[1]](*sys.argv[2:])
