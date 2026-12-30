"""Ad detectors: each takes an episode and returns labeled spans.

`detect()` tries them in order and applies the feed's cut policy, so the code
that cuts audio never needs to know which one answered.
"""

import json
import logging
import os
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from skipcastify.models.ad_span import AdSpan
from skipcastify.models.content import ContentType
from skipcastify.services import (
    cut_policy,
    llm_utils,
    metrics,
    section_processor,
    span_postprocess,
)
from skipcastify.services.llm_monitor import get_monitor
from skipcastify.services.segment_classifier import ClassifiedSegment, SegmentClassifier

logger = logging.getLogger(__name__)

AD_TYPES = (ContentType.ADVERTISEMENT, ContentType.SPONSOR)
DEFAULT_PROMPT_PATH = os.path.join(os.path.dirname(__file__), '..', 'llm_prompts', 'identify_ads_prompt.txt')


class StillWaiting(Exception):
    """A detector is working on it: process the episode again later."""


@dataclass
class Episode:
    """What a detector gets to work from."""
    name: str
    segments: list
    audio_path: str
    transcripts_dir: str  # where raw model replies are kept for debugging
    feed_slug: str = ""


@dataclass
class Detection:
    detector: str
    found: list[dict]             # everything it reported
    spans: list[dict]             # to cut, as the detector placed them
    kept: list[dict]              # found, but the feed's policy keeps them
    cuts: list[tuple[int, int]]   # the (start_ms, end_ms) ranges to remove


class Detector(Protocol):
    name: str
    exact_edges: bool  # False: a span's edges are approximate, so cut whole transcript segments

    def find(self, episode: Episode) -> list[dict]:
        """Every labeled span; [] means no ads. Raises StillWaiting if one is coming, anything else if not."""
        ...

    def finish(self, spans: list[dict], episode: Episode) -> list[dict]:
        """Clean up the spans the policy will cut."""
        ...


def classify_against_spans(segments: list, spans: list[dict]) -> list[ClassifiedSegment]:
    ad_spans = [AdSpan.from_dict(span) for span in spans]
    classified = []
    for seg in segments:
        hit = next((s for s in ad_spans if s.overlaps(seg.start, seg.end)), None)
        classified.append(ClassifiedSegment(
            start=seg.start, end=seg.end, text=seg.text,
            content_type=hit.content_type() if hit else ContentType.CONTENT,
            confidence=0.9))
    return classified


def _segment_cuts(segments: list, spans: list[dict]) -> list[tuple[int, int]]:
    groups = SegmentClassifier().aggregate_segments(classify_against_spans(segments, spans))
    return [(g.start, g.end) for g in groups if g.content_type in AD_TYPES]


class LLMDetector:
    name = "llm"
    exact_edges = False

    def find(self, episode: Episode) -> list[dict]:
        return self.find_spans(episode.segments, episode.transcripts_dir,
                               episode_name=episode.name, feed_slug=episode.feed_slug)

    def finish(self, spans: list[dict], episode: Episode) -> list[dict]:
        if not spans:
            return spans
        spans = span_postprocess.postprocess_spans(spans, episode.segments)
        if os.environ.get("TWO_STAGE_LLM", "false").lower() != "true":
            return spans
        logger.info("Running stage-2 LLM boundary refinement...")
        sections = section_processor.make_sections_from_segments(episode.segments)
        try:
            return self.refine_spans(spans, sections, episode.transcripts_dir, episode.name, episode.feed_slug)
        except Exception as e:
            logger.warning(f"Stage-2 refinement failed: {e}")
            return spans

    def find_spans(self, segments: list, transcripts_dir: str, episode_name: str, feed_slug: str = "",
                         prompt_path: str | None = None) -> list[dict]:
        """Run the section-level LLM on suspicious sections and return ad spans.

        Returns a list of dicts with keys: start_ms, end_ms, label, rationale.
        prompt_path overrides the production prompt (used by scripts/eval_ads.py).
        """
        prompt_path = os.path.normpath(prompt_path or DEFAULT_PROMPT_PATH)

        try:
            with open(prompt_path, encoding='utf-8') as f:
                prompt_template = f.read()
        except Exception as e:
            logger.error(f"Failed to read prompt template: {e}")
            raise

        sections = section_processor.make_sections_from_segments(segments)
        all_spans = []
        sections_answered = 0
        last_error = None
        
        # Start monitoring for this episode
        monitor = get_monitor()
        monitor.start_episode(episode_name)

        for section_idx, sec in enumerate(sections):
            section_text = section_processor.section_to_prompt_text(sec)
            full_prompt = prompt_template + "\n\nTRANSCRIPT:\n" + section_text

            # Time the LLM call
            call_start = time.time()
            parsed = []
            success = False
            error_msg = None
            llm_resp = None

            try:
                llm_resp = llm_utils.call_llm(full_prompt)
                call_duration = time.time() - call_start

                # Save raw response for debugging
                try:
                    debug_response_path = os.path.join(transcripts_dir, f"{episode_name}_section_{section_idx}_response.txt")
                    with open(debug_response_path, 'w', encoding='utf-8') as f:
                        f.write(f"Raw LLM Response for section {section_idx} [{sec.start_ms}ms-{sec.end_ms}ms]:\n")
                        f.write("="*100 + "\n")
                        f.write(llm_resp.text)
                        f.write("\n" + "="*100 + "\n")
                    logger.debug(f"Saved raw LLM response to: {debug_response_path}")
                except Exception as debug_e:
                    logger.debug(f"Failed to save debug response: {debug_e}")

                try:
                    parsed = llm_utils.parse_json_array_from_text(llm_resp.text)
                    success = True
                except Exception as e:
                    error_msg = str(e)
                    logger.warning(f"Failed to parse LLM response for section {sec.start_ms}-{sec.end_ms}: {e}")
                    logger.debug(f"Raw response was: {llm_resp.text[:500]}...")
            except Exception as e:
                call_duration = time.time() - call_start
                error_msg = str(e)
                logger.warning(f"LLM call failed for section {sec.start_ms}-{sec.end_ms}: {e}")

            if success:
                sections_answered += 1
            elif error_msg:
                last_error = error_msg

            # Record metrics
            monitor.record_call(
                section_index=section_idx,
                section_start_ms=sec.start_ms,
                section_end_ms=sec.end_ms,
                duration_sec=call_duration,
                success=success,
                spans_returned=len(parsed) if success else 0,
                error_msg=error_msg
            )
            metrics.log_event(
                "llm_section",
                feed_slug=feed_slug,
                episode_name=episode_name,
                section_idx=section_idx,
                duration_s=round(call_duration, 2),
                prompt_tokens=llm_resp.prompt_tokens if llm_resp else 0,
                completion_tokens=llm_resp.completion_tokens if llm_resp else 0,
                cached_tokens=llm_resp.cached_tokens if llm_resp else 0,
                cost_usd=round(llm_resp.cost_usd, 6) if llm_resp else 0.0,
                model=llm_resp.model if llm_resp else "",
                system_fingerprint=llm_resp.system_fingerprint if llm_resp else "",
                spans_found=len(parsed) if success else 0,
            )

            all_spans.extend(span.to_dict() for span in AdSpan.parse_many(
                parsed, bounds=(sec.start_ms, sec.end_ms),
                context=f"section {sec.start_ms}-{sec.end_ms}"))

        logger.info(f"LLM identified {len(all_spans)} ad spans across sections")

        # Save and print monitoring summary
        monitor.save_episode_profile()
        monitor.print_episode_summary()

        if sections and sections_answered == 0:
            # Returning [] when nothing answered is indistinguishable from
            # "this episode has no ads", so fail loudly instead.
            raise RuntimeError(
                f"all {len(sections)} LLM section calls failed for {episode_name}"
                + (f" (last error: {last_error})" if last_error else "")
            )

        return all_spans

    def _annotate(self, section, spans: list[dict]) -> str:
        """Build a section transcript annotated with <<SPAN_START>>/<<SPAN_END>> markers."""

        sorted_spans = sorted(spans, key=lambda s: s["start_ms"])
        open_ids: set[int] = set()
        lines = []

        for line in section.text_lines:
            m = re.match(r'\[(\d+)\s*-\s*(\d+)\]', line)
            if not m:
                lines.append(line)
                continue
            seg_start = int(m.group(1))

            # Close spans that have ended before this segment starts
            for i, span in enumerate(sorted_spans):
                if i in open_ids and seg_start >= span["end_ms"]:
                    lines.append(f"<<SPAN_END {i}>>")
                    open_ids.discard(i)

            # Open spans that start at or before this segment
            for i, span in enumerate(sorted_spans):
                if i not in open_ids and span["start_ms"] <= seg_start < span["end_ms"]:
                    lines.append(f"<<SPAN_START id={i} start_ms={span['start_ms']} end_ms={span['end_ms']}>>")
                    open_ids.add(i)

            lines.append(line)

        for i in sorted(open_ids):
            lines.append(f"<<SPAN_END {i}>>")

        return "\n".join(lines)

    def refine_spans(
        self,
        spans: list[dict],
        sections,
        transcripts_dir: str,
        episode_name: str,
        feed_slug: str = "",
    ) -> list[dict]:
        """Stage-2: refine span boundaries with a focused LLM call per section.

        For each section that has identified spans, builds an annotated transcript
        and asks the LLM to expand boundaries or merge adjacent spans.
        Returns the full (possibly adjusted) span list.
        """
        prompt_path = os.path.normpath(os.path.join(
            os.path.dirname(__file__), "..", "llm_prompts", "refine_spans_prompt.txt"
        ))
        try:
            with open(prompt_path, encoding="utf-8") as f:
                prompt_template = f.read()
        except Exception as e:
            logger.error("Failed to read refinement prompt: %s", e)
            return spans

        refined = list(spans)

        for sec in sections:
            sec_spans = [s for s in refined if s["start_ms"] < sec.end_ms and s["end_ms"] > sec.start_ms]
            if not sec_spans:
                continue

            annotated = self._annotate(sec, sec_spans)
            full_prompt = (
                prompt_template
                + f"Annotated transcript (section {sec.start_ms}ms–{sec.end_ms}ms):\n{annotated}"
                + f"\n\nCurrent spans:\n{json.dumps(sec_spans, indent=2)}"
            )

            try:
                resp = llm_utils.call_llm(full_prompt)
                metrics.log_event(
                    "llm_refinement",
                    feed_slug=feed_slug,
                    episode_name=episode_name,
                    section_start_ms=sec.start_ms,
                    prompt_tokens=resp.prompt_tokens,
                    completion_tokens=resp.completion_tokens,
                    cost_usd=round(resp.cost_usd, 6),
                    model=resp.model,
                    system_fingerprint=resp.system_fingerprint,
                )

                debug_path = os.path.join(transcripts_dir, f"{episode_name}_refine_{sec.start_ms}.txt")
                try:
                    with open(debug_path, "w", encoding="utf-8") as f:
                        f.write(resp.text)
                except Exception:
                    pass

                new_spans = llm_utils.parse_json_array_from_text(resp.text)
                valid = [span.to_dict() for span in AdSpan.parse_many(
                    new_spans, bounds=(sec.start_ms, sec.end_ms),
                    context=f"refinement of section {sec.start_ms}-{sec.end_ms}")]

                if valid:
                    # Replace spans in this section with the refined set
                    refined = [s for s in refined if not (s["start_ms"] < sec.end_ms and s["end_ms"] > sec.start_ms)]
                    refined.extend(valid)
                    refined.sort(key=lambda s: s["start_ms"])
                    logger.info(
                        "Refinement [%d-%d]: %d → %d spans",
                        sec.start_ms, sec.end_ms, len(sec_spans), len(valid),
                    )
            except Exception as e:
                logger.warning("Refinement call failed for section [%d-%d]: %s", sec.start_ms, sec.end_ms, e)

        return refined


class HeuristicDetector:
    """Keyword matching; it only finds ads, and only runs when nothing better answered."""
    name = "heuristic"
    exact_edges = True

    def find(self, episode: Episode) -> list[dict]:
        classifier = SegmentClassifier()
        groups = classifier.aggregate_segments(classifier.classify_segments(episode.segments))
        return [{"start_ms": g.start, "end_ms": g.end,
                 "label": "ADVERTISEMENT" if g.content_type == ContentType.ADVERTISEMENT else "SPONSOR",
                 "rationale": "(heuristic classifier)"}
                for g in groups if g.content_type in AD_TYPES]

    def finish(self, spans: list[dict], episode: Episode) -> list[dict]:
        return spans


DETECTORS: tuple[Detector, ...] = (LLMDetector(), HeuristicDetector())


def configured(data_dir) -> tuple[Detector, ...]:
    """The detectors named in AD_DETECTORS, in order."""
    from skipcastify.ad_agent.detector import AgentDetector

    known = {d.name: d for d in (*DETECTORS, AgentDetector(data_dir))}
    names = [n.strip() for n in (os.environ.get("AD_DETECTORS") or "llm,heuristic").split(",") if n.strip()]
    if unknown := [n for n in names if n not in known]:
        raise ValueError(f"AD_DETECTORS: unknown {unknown}, expected some of {sorted(known)}")
    return tuple(known[n] for n in names)


def detect(episode: Episode, detectors: Sequence[Detector] = DETECTORS, apply_policy: bool = True) -> Detection:
    """The first answer in order; an empty answer counts, only an exception moves on."""
    for detector in detectors:
        try:
            found = detector.find(episode)
        except StillWaiting:
            raise
        except Exception as e:
            logger.warning(f"Detector {detector.name} failed: {e}")
            continue
        # Policy goes before clean-up so merging can't swallow a kept span.
        spans, kept = cut_policy.split(found, episode.feed_slug) if apply_policy else (found, [])
        spans = detector.finish(spans, episode)
        cuts = ([(s["start_ms"], s["end_ms"]) for s in spans] if detector.exact_edges
                else _segment_cuts(episode.segments, spans))
        logger.info(f"Detector {detector.name}: {len(spans)} spans to cut, {len(kept)} kept")
        return Detection(detector.name, found, spans, kept, cuts)
    raise RuntimeError(f"no ad detector answered for {episode.name}")
