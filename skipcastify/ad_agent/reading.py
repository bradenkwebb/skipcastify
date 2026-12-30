"""Build the text an agent reads: the transcript with joins, silences and second listens marked in it."""

import json
from pathlib import Path

import numpy as np

from skipcastify.ad_agent import ears, mp3_joins

PART_CHARS = 40_000
BLANK_S = 4
SILENCE_DB = -48
STEP_S = 0.01
FACTS = "facts.json"
LOUDNESS = "loudness.npy"


def loudness(samples: np.ndarray) -> np.ndarray:
    """dB for every 10 ms."""
    step = int(ears.SAMPLE_RATE * STEP_S)
    blocks = samples[:len(samples) // step * step].reshape(-1, step)
    return (10 * np.log10((blocks ** 2).mean(1) + 1e-10)).astype(np.float16)


def silences(db: np.ndarray, min_ms: int) -> list[tuple[float, float]]:
    change = np.diff(np.r_[0, (db < SILENCE_DB).astype(int), 0])
    starts, ends = np.where(change == 1)[0], np.where(change == -1)[0]
    long_enough = (ends - starts) * 10 >= min_ms
    return [(a / 100, b / 100) for a, b in zip(starts[long_enough].tolist(), ends[long_enough].tolist(), strict=True)]


def _second_listen(hear, a: float, b: float) -> str:
    heard = [w for w in hear(a - 1.5, b + 1.5) if w[1] > a and w[0] < b]
    said = f'({heard[0][0]:.1f}-{heard[-1][1]:.1f}) "{" ".join(w[2] for w in heard)}"' if heard else "nothing"
    return f"[{a:.1f}] <<NO TRANSCRIPT for {b - a:.1f}s; second listen: {said}>>"


def marked_lines(words: list, joins: list[float], db: np.ndarray, duration_s: float, hear) -> list[str]:
    events = [] if len(joins) > 150 else [(j, 0, f"[{j:.2f}] === JOIN") for j in joins]
    breaks = [t for t, _, _ in events]
    events += [(a, 1, f"[{a:.1f}] ~ silence {b - a:.1f}s") for a, b in silences(db, 900)]
    line, start, heard_to, blanks = [], 0, 0, []

    def flush():
        if line:
            events.append((start, 2, f"[{start:.1f}] " + " ".join(line)))
            line.clear()

    for a, b, word in words:
        if a - heard_to > BLANK_S:
            flush()
            blanks.append((heard_to, a))
        elif line and (a - heard_to > 0.9 or any(start < j <= a + 0.05 for j in breaks)):
            flush()
        if not line:
            start = a
        line.append(word)
        heard_to = max(heard_to, b)
        if (word[-1:] in ".?!" and b - start > 6) or b - start > 20:
            flush()
    flush()
    if duration_s - heard_to > BLANK_S:
        blanks.append((heard_to, duration_s))
    events += [(a, 3, _second_listen(hear, a, b)) for a, b in blanks]
    return [text for _, _, text in sorted(events)]


def split_parts(lines: list[str]) -> list[str]:
    parts, part, size = [], [], 0
    for line in lines:
        if size > PART_CHARS:
            parts.append(part)
            part, size = [], 0
        part.append(line)
        size += len(line) + 1
    return ["\n".join(p) + "\n" for p in [*parts, part]]


def prepare(mp3: Path, words: list, out: Path, hear) -> None:
    """Write part*.txt, the loudness curve and the facts the tool needs. `hear(a, b)` listens to this file."""
    out.mkdir(parents=True, exist_ok=True)
    db = loudness(ears.decode(mp3))
    duration_s, joins = len(db) / 100, mp3_joins.find_joins(mp3.read_bytes())
    parts = split_parts(marked_lines(words, joins, db.astype(np.float32), duration_s, hear))
    for i, text in enumerate(parts, 1):
        (out / f"part{i}of{len(parts)}.txt").write_text(text)
    np.save(out / LOUDNESS, db)
    (out / FACTS).write_text(json.dumps({"mp3": str(mp3), "duration": duration_s, "joins": joins}))
