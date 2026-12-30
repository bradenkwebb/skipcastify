"""Backend for the /label GUI: list cached transcripts, load one with its
pipeline cuts, and save hand-labeled spans to data/labels/ground_truth/."""

import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from skipcastify.services import cut_policy, episode_files
from skipcastify.services.analytics import load_events

logger = logging.getLogger(__name__)

LABELS = ("ad", "self_promo", "intro_outro")
FORMAT_VERSION = 2
MIN_BLANK_MS = 5000
KEEP = object()
UNKNOWN = "unknown"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _transcripts_dir(data_dir) -> Path:
    return Path(data_dir) / "transcripts"


def label_path(data_dir, name: str) -> Path:
    return Path(data_dir) / "labels" / "ground_truth" / f"{name}_labels.json"


def _draft_paths(data_dir, name: str) -> dict[str, Path]:
    """Machine-written drafts of one episode, keyed by the run that wrote them."""
    drafts = Path(data_dir) / "labels" / "drafts"
    return {p.parent.name: p for p in drafts.glob(f"*/{name}_labels.json")}


def valid_name(name: str) -> bool:
    """Safe as a path component."""
    return bool(_NAME_RE.match(name))


def valid_episode(data_dir, name: str) -> bool:
    """Only names with a cached transcript; also rules out path traversal."""
    return bool(_NAME_RE.match(name)) and \
        (_transcripts_dir(data_dir) / f"{name}_transcript.json").is_file()


def _latest(events: list[dict], kind: str) -> dict:
    return {ev["episode_name"]: ev for ev in events
            if ev.get("event") == kind and ev.get("episode_name")}


def _latest_completes(data_dir) -> dict:
    return _latest(load_events(data_dir), "episode_complete")


_release_cache: dict = {}


def release_dates(data_dir) -> dict:
    """Episode name -> ISO pubDate, from the generated feeds; cached until they change."""
    return _feed_items(data_dir)["dates"]


def episode_titles(data_dir) -> dict:
    """Episode name -> title as published in the feed."""
    return _feed_items(data_dir)["titles"]


def _feed_items(data_dir) -> dict:
    files = sorted(Path(data_dir).glob("feeds/*.xml"))
    key = tuple((str(f), f.stat().st_mtime) for f in files)
    if _release_cache.get("key") != key:
        dates, titles = {}, {}
        ep_files = episode_files.load(data_dir)
        for f in files:
            try:
                channel = ET.parse(f).getroot().find("channel")
            except ET.ParseError:
                continue
            for item in channel.findall("item") if channel is not None else []:
                title, pub = item.findtext("title"), item.findtext("pubDate")
                if not title:
                    continue
                name = episode_files.name(ep_files, f.stem, episode_files.item_guid(item), title)
                titles[name] = title
                try:
                    dt = parsedate_to_datetime(pub)
                except (TypeError, ValueError):
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                dates[name] = dt.isoformat()
        _release_cache.update(key=key, dates=dates, titles=titles)
    return _release_cache


def feed_for(data_dir, name: str, completes: dict | None = None) -> str | None:
    """Which show an episode belongs to: the event log, then the directory the
    raw audio sits in, then a name-prefix guess. completes={} skips the log.
    """
    if completes is None:
        completes = _latest_completes(data_dir)
    ev = completes.get(name)
    if ev and ev.get("feed_slug"):
        return ev["feed_slug"]

    raw = Path(data_dir) / "podcasts" / "raw"
    feeds = sorted(d.name for d in raw.iterdir() if d.is_dir()) if raw.is_dir() else []
    for slug in feeds:
        if (raw / slug / f"{name}.mp3").is_file():
            return slug

    matches = [f for f in feeds if name.startswith(f + "-")]
    return max(matches, key=len) if matches else None


def raw_audio_path(data_dir, name: str, completes: dict | None = None) -> Path | None:
    """The untouched download; the processed file's timeline has ads cut out."""
    feed = feed_for(data_dir, name, completes)
    if not feed:
        return None
    path = Path(data_dir) / "podcasts" / "raw" / feed / f"{name}.mp3"
    return path if path.is_file() else None


def _read_labels(data_dir, name: str) -> dict | None:
    path = label_path(data_dir, name)
    if not path.is_file():
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def list_episodes(data_dir) -> list[dict]:
    events = load_events(data_dir)
    completes, starts = _latest(events, "episode_complete"), _latest(events, "episode_start")
    released = release_dates(data_dir)
    out = []
    for path in _transcripts_dir(data_dir).glob("*_transcript.json"):
        name = path.name[: -len("_transcript.json")]
        ev = completes.get(name)
        labels = _read_labels(data_dir, name)
        transcribed = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        out.append({
            "name": name,
            "feed": feed_for(data_dir, name, completes),
            "transcribed": transcribed,
            "released": released.get(name),
            "date": released.get(name) or transcribed,
            "duration_s": (starts.get(name) or {}).get("raw_duration_s"),
            "has_predictions": ev is not None,
            "labeled_spans": len(labels.get("spans", [])) if labels else None,
            "reviewed": bool(labels and labels.get("reviewed")),
        })
    out.sort(key=lambda e: datetime.fromisoformat(e["date"]), reverse=True)
    return out


def _audio_sha256(data_dir, name: str) -> str | None:
    """Hash of the audio the transcript was built from, as saved at transcription."""
    try:
        return (_transcripts_dir(data_dir) / f"{name}_transcript.sha256").read_text().strip() or None
    except OSError:
        return None


def has_labels(data_dir, name: str) -> bool:
    """Whether anyone, person or agent, has labeled this episode."""
    return label_path(data_dir, name).exists() or bool(_draft_paths(data_dir, name))


def training_labels(data_dir, name: str) -> dict | None:
    """The labels to learn from, as {source, spans, audio_sha256}: yours once reviewed, else the newest draft.

    Never the pipeline's own cuts, or a draft two agents disagreed about. The hash is None for labels saved before hashes were recorded.
    """
    labels = _read_labels(data_dir, name) or {}
    if labels.get("reviewed"):
        return {"source": "reviewed", "spans": clean_spans(labels["spans"]), "audio_sha256": labels.get("audio_sha256")}
    draft = newest_draft(data_dir, name)
    if draft is None or draft["disputed"]:
        return None
    return {"source": draft["run"], "spans": draft["spans"], "audio_sha256": draft["audio_sha256"]}


def save_draft(data_dir, name: str, run: str, spans: list[dict], audio_sha256: str, **about) -> Path:
    """Write an agent's answer, in seconds, as a draft. `about` says how it was made."""
    if not valid_name(run) or not valid_name(name):
        raise ValueError(f"bad run or episode name: {run!r}, {name!r}")
    timed = [{**s, "start_ms": round(s["start"] * 1000), "end_ms": round(s["end"] * 1000)} for s in spans]
    clean_spans(timed)
    doc = {
        "episode_name": name,
        "version": FORMAT_VERSION,
        "method": "llm_agent",
        "created": datetime.now(UTC).isoformat(timespec="seconds"),
        **about,
        "audio_sha256": audio_sha256,
        "spans": [{"start_ms": s["start_ms"], "end_ms": s["end_ms"], "label": s["label"],
                   "edges": [s["start_how"], s["end_how"]], "what": s["what"], "note": s["note"]} for s in timed],
    }
    path = Path(data_dir) / "labels" / "drafts" / run / f"{name}_labels.json"
    _write_json(path, doc)
    return path


def latest_draft(data_dir, name: str) -> dict | None:
    """Newest draft timed to the current audio, as {run, spans}."""
    draft = newest_draft(data_dir, name)
    return draft and {"run": draft["run"], "spans": draft["spans"]}


def newest_draft(data_dir, name: str) -> dict | None:
    """Like latest_draft, with the audio's hash and whether two agents disagreed about it."""
    audio, found = _audio_sha256(data_dir, name), []
    for run, path in _draft_paths(data_dir, name).items():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if audio and doc.get("audio_sha256") != audio:
                continue
            found.append((doc["created"], run, clean_spans(doc["spans"]), doc.get("audio_sha256"),
                          bool(doc.get("disputed"))))
        except (OSError, ValueError, KeyError, AttributeError):
            logger.warning("Skipping unreadable draft %s", path)
    if not found:
        return None
    _, run, spans, sha256, disputed = max(found, key=lambda d: d[:2])
    return {"run": run, "spans": spans, "audio_sha256": sha256, "disputed": disputed}


def _fill_blanks(segments: list[dict], end_ms: int) -> list[dict]:
    """Add a placeholder line for each long stretch without a transcript, so it can be labeled."""
    out, at = [], 0
    for s in [*segments, None]:
        start = s["start"] if s else end_ms
        if start - at >= MIN_BLANK_MS:
            out.append({"start": at, "end": start, "blank": True,
                        "text": f"[no transcript for {round((start - at) / 1000)}s]"})
        if s:
            out.append(s)
            at = max(at, s["end"])
    return out


def load_episode(data_dir, name: str) -> dict:
    with open(_transcripts_dir(data_dir) / f"{name}_transcript.json", encoding="utf-8") as f:
        segments = [{"start": s["start"], "end": s["end"], "text": s["text"]} for s in json.load(f)]
    events = load_events(data_dir)
    completes = _latest(events, "episode_complete")
    ev = completes.get(name)
    labels, draft = _read_labels(data_dir, name) or {}, latest_draft(data_dir, name)
    duration_s = (_latest(events, "episode_start").get(name) or {}).get("raw_duration_s") or 0
    spans = labels.get("spans", []) + (draft["spans"] if draft else [])
    end_ms = max([round(duration_s * 1000), *(s["end_ms"] for s in spans)])
    return {
        "name": name,
        "feed": feed_for(data_dir, name, completes),
        "segments": _fill_blanks(segments, end_ms),
        "predictions": [{"start_ms": s["start_ms"], "end_ms": s["end_ms"], "label": s.get("label", "")}
                        for s in (ev or {}).get("spans", [])],
        "predicted_at": (ev or {}).get("ts"),
        "spans": labels.get("spans", []),
        "reviewed": bool(labels.get("reviewed")),
        "has_audio": raw_audio_path(data_dir, name, completes) is not None,
        "has_words": _words_path(data_dir, name).is_file(),
        "cut_labels": sorted(cut_policy.cut_labels(feed_for(data_dir, name, completes))),
        "draft": draft,
        # Null means started empty.
        "started_from": labels.get("started_from", UNKNOWN) if label_path(data_dir, name).exists() else None,
    }


def _words_path(data_dir, name: str) -> Path:
    return _transcripts_dir(data_dir) / f"{name}_words.json"


def load_words(data_dir, name: str) -> dict | None:
    """Whisper's word timings as parallel arrays {start, end, word}, or None if not saved."""
    try:
        per_segment = json.loads(_words_path(data_dir, name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    flat = [w for seg in per_segment for w in seg]
    return {"start": [w[0] for w in flat], "end": [w[1] for w in flat], "word": [w[2] for w in flat]}


def clean_spans(spans) -> list[dict]:
    """Validate client spans; sorted, integer ms. Raises ValueError."""
    if not isinstance(spans, list):
        raise ValueError("spans must be a list")
    out = []
    for s in spans:
        try:
            start, end, label = int(s["start_ms"]), int(s["end_ms"]), s["label"]
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"bad span: {s!r}") from None
        if label not in LABELS or start < 0 or end <= start:
            raise ValueError(f"bad span: {s!r}")
        out.append({"start_ms": start, "end_ms": end, "label": label})
    return sorted(out, key=lambda s: s["start_ms"])


def _check_started_from(data_dir, name: str, value, stored: dict) -> None:
    """Allow null, unknown, the stored value, one of the episode's drafts, or one of its pipeline runs."""
    if value in (None, UNKNOWN) or ("started_from" in stored and value == stored["started_from"]):
        return
    runs = {f"pipeline:{ev.get('ts')}" for ev in load_events(data_dir)
            if ev.get("event") == "episode_complete" and ev.get("episode_name") == name}
    if not isinstance(value, str) or value not in runs | _draft_paths(data_dir, name).keys():
        raise ValueError(f"unknown started_from: {value!r}")


def save_labels(data_dir, name: str, spans, reviewed: bool, started_from=KEEP) -> dict:
    """Write an episode's labels. KEEP leaves the stored `started_from` as it is."""
    stored = _read_labels(data_dir, name) or {}
    if started_from is KEEP:
        origin = {"started_from": stored["started_from"]} if "started_from" in stored else {}
    else:
        _check_started_from(data_dir, name, started_from, stored)
        origin = {"started_from": started_from}
    audio = stored.get("audio_sha256") or _audio_sha256(data_dir, name)
    doc = {
        "episode_name": name,
        "version": FORMAT_VERSION,
        "reviewed": bool(reviewed),
        "updated": datetime.now(UTC).isoformat(timespec="seconds"),
        **origin,
        **({"audio_sha256": audio} if audio else {}),
        "spans": clean_spans(spans),
    }
    _write_json(label_path(data_dir, name), doc)
    return doc


def _write_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
