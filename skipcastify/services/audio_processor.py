import json
import logging
import os
import time
from dataclasses import dataclass

import numpy as np
from faster_whisper import WhisperModel, decode_audio
from pydub import AudioSegment

from skipcastify.ad_agent.requests import Requests
from skipcastify.models.content import ContentType
from skipcastify.services import detectors, metrics
from skipcastify.services.segment_classifier import SegmentClassifier
from skipcastify.services.state_manager import StateManager, uncut_marker
from skipcastify.services.transcript_cache import TranscriptCache
from skipcastify.utils.thermal import wait_for_cool_cpu

logger = logging.getLogger(__name__)


def _source_bitrate(path: str, default: str = "128k") -> str:
    """Return the source MP3's bitrate as a pydub export string (e.g. '128k').

    Re-encoding the processed output at a higher bitrate than the source only
    inflates file size with no quality gain, so we match the original.
    """
    try:
        from mutagen.mp3 import MP3
        bps = MP3(path).info.bitrate
        if bps:
            return f"{round(bps / 1000)}k"
    except Exception as e:
        logger.debug("Could not read source bitrate from %s: %s", path, e)
    return default



SAMPLE_RATE = 16000
CHUNK_S = 30 * 60
SNAP_S = 10


def chunk_bounds(audio: "np.ndarray", chunk_s: int = CHUNK_S, snap_s: int = SNAP_S) -> list[tuple[int, int]]:
    """Sample ranges of about chunk_s each, split at the quietest 100 ms within
    snap_s of each nominal boundary so a split rarely lands mid-word."""
    n, size, win = len(audio), chunk_s * SAMPLE_RATE, SAMPLE_RATE // 10
    bounds, start = [], 0
    while n - start > size + snap_s * SAMPLE_RATE:
        lo = start + size - snap_s * SAMPLE_RATE
        frames = audio[lo:lo + 2 * snap_s * SAMPLE_RATE]
        frames = frames[: len(frames) // win * win].reshape(-1, win)
        cut = lo + int(np.argmin((frames ** 2).mean(axis=1))) * win + win // 2
        bounds.append((start, cut))
        start = cut
    bounds.append((start, n))
    return bounds

@dataclass
class Segment:
    """Represents a transcript segment with timing and text."""
    start: int  # milliseconds
    end: int    # milliseconds
    text: str
    words: list | None = None  # [[start_ms, end_ms, word], ...] when Whisper gave them

class AudioProcessor:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.detectors = detectors.configured(data_dir)

    def load_and_validate_audio_file(self, file_path: str) -> AudioSegment:
        """
        Validates that the file exists and is a readable audio file.
        Loads and returns the audio object, or raises an exception if invalid.
        """
        if not os.path.isfile(file_path):
            logger.error(f"File does not exist: {file_path}")
            raise FileNotFoundError(f"Audio file not found: {file_path}")
        try:
            audio = AudioSegment.from_file(file_path)
            logger.info(f"Validated audio file: {file_path} (duration: {audio.duration_seconds:.2f}s)")
            return audio
        except Exception as e:
            logger.error(f"Invalid audio file: {file_path} ({e})")
            raise ValueError(f"Invalid audio file: {file_path}") from e

    def _get_episode_working_dir(self, episode_file_path: str) -> str:
        """Get or create the working directory for an episode."""
        episode_dir = os.path.dirname(episode_file_path)
        working_dir = os.path.join(episode_dir, "working")
        os.makedirs(working_dir, exist_ok=True)
        logger.debug(f"Working directory: {working_dir}")
        return working_dir

    def _discard_transcription_wav(self, wav_path: str) -> None:
        try:
            os.remove(wav_path)
        except OSError as e:
            logger.warning(f"Could not remove {wav_path}: {e}")

    def _get_episode_transcripts_dir(self, episode_file_path: str) -> str:
        """Get or create the transcripts directory for an episode."""
        episode_dir = os.path.dirname(episode_file_path)
        transcripts_dir = os.path.join(episode_dir, "transcripts")
        os.makedirs(transcripts_dir, exist_ok=True)
        logger.debug(f"Transcripts directory: {transcripts_dir}")
        return transcripts_dir

    def _export_audio_to_wav(self, audio: AudioSegment, output_path: str) -> None:
        """Export audio to WAV format for transcription."""
        try:
            audio.export(output_path, format="wav")
            logger.info(f"Exported audio to WAV: {output_path}")
        except Exception as e:
            logger.error(f"Failed to export audio to WAV: {e}")
            raise


    def transcribe_with_whisper(
        self, 
        audio_path: str,
        model_size: str = "base"
    ) -> list[Segment]:
        """
        Transcribe audio locally with faster-whisper (CTranslate2).

        Same Whisper weights as openai-whisper, but int8-quantized and greedy-
        decoded: roughly 2x faster on this CPU and runs cooler, which matters on
        low-TDP hardware with no thermal governor. See docs/faster-whisper.md.

        Args:
            audio_path: Path to the audio file to transcribe
            model_size: Whisper model size - 'tiny', 'base', 'small', 'medium', 'large'
                       (default: 'base' - good balance of speed/accuracy for POC)

        Returns:
            List of Segment objects with transcription and timing
        """
        if not os.path.isfile(audio_path):
            logger.error(f"Audio file not found for transcription: {audio_path}")
            raise FileNotFoundError(f"Audio file not found: {audio_path}")

        logger.info(f"Starting Whisper transcription: {audio_path}")
        logger.info(f"Model size: {model_size}")

        # Limit CPU threads to avoid thermal runaway on low-TDP hardware.
        # WHISPER_THREADS defaults to 2; raise it for faster (hotter) transcription.
        whisper_threads = int(os.environ.get("WHISPER_THREADS", "2"))
        logger.info(f"Whisper threads: {whisper_threads}")

        # Wait for CPU to cool before starting if it is running hot.
        wait_for_cool_cpu()

        # Load Whisper model (downloads and converts on first use)
        logger.info(f"Loading Whisper model ({model_size})...")
        model = WhisperModel(
            model_size,
            device="cpu",
            compute_type="int8",
            cpu_threads=whisper_threads,
        )

        # Transcribe audio. beam_size=1 (greedy) rather than the library default
        # of 5: beam search costs ~50% more time here for no measured gain in ad
        # detection.
        #
        # No initial_prompt: with faster-whisper it can suppress timestamp tokens,
        # collapsing a 30s window into one segment and misaligning the text that
        # follows. word_timestamps=True ends each segment at its last spoken word
        # instead of the window edge, so intro music between an ad and the show
        # stays outside every segment (and so never gets cut with the ad).
        # See docs/faster-whisper.md.
        #
        # transcribe() returns a lazy generator, so the work happens as the
        # segments below are consumed.
        # Transcribed in chunks: faster-whisper builds the whole file's mel
        # spectrogram up front (~2.6 GB per hour), which OOM-killed 3h episodes.
        logger.info("Transcribing audio...")
        audio = decode_audio(audio_path, sampling_rate=SAMPLE_RATE)
        segments = []
        for start, end in chunk_bounds(audio):
            offset_ms = start * 1000 // SAMPLE_RATE
            segment_iter, _info = model.transcribe(
                audio[start:end],
                language="en",
                beam_size=1,
                word_timestamps=True,
            )
            for seg in segment_iter:
                segments.append(Segment(
                    start=offset_ms + int(seg.start * 1000),
                    end=offset_ms + int(seg.end * 1000),
                    text=seg.text.strip(),
                    words=[[offset_ms + int(w.start * 1000), offset_ms + int(w.end * 1000), w.word.strip()]
                           for w in (seg.words or [])],
                ))

        logger.info(f"Transcription complete: {len(segments)} segments")
        return segments
    
    def cut_and_stitch_audio(
        self, 
        audio: AudioSegment, 
        ranges: list[tuple[int, int]]
    ) -> AudioSegment:
        """
        Remove the given (start_ms, end_ms) ranges and keep everything else.

        Speech, music, silence and pauses outside the ranges survive untouched.
        """
        total_ms = len(audio)
        ad_ranges = [(max(0, start), min(total_ms, end)) for start, end in ranges if end > start]
        if not ad_ranges:
            logger.info("Nothing to cut, keeping original audio unchanged")
            return audio

        # Merge overlapping / adjacent ad ranges.
        ad_ranges.sort()
        merged = [ad_ranges[0]]
        for start, end in ad_ranges[1:]:
            if start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))

        # Keep the complement of the ad ranges: everything that isn't an ad.
        kept = AudioSegment.empty()
        cursor = 0
        for start, end in merged:
            if start > cursor:
                kept += audio[cursor:start]
            cursor = max(cursor, end)
        if cursor < total_ms:
            kept += audio[cursor:total_ms]

        removed_ms = sum(end - start for start, end in merged)
        logger.info(
            f"Removed {len(merged)} ad span(s): "
            f"{total_ms / 1000:.1f}s → {len(kept) / 1000:.1f}s "
            f"({removed_ms / 1000:.1f}s of ads removed)"
        )
        return kept
    
    def process(self, episode_file_path: str, state_manager: StateManager):
        """
        Main entry point: validate, transcribe, classify, and cut/stitch audio.
        
        Pipeline:
        1. Validate and load audio
        2. Export to WAV for transcription
        3. Transcribe with Whisper
        4. Classify segments (ads vs content vs intros/outros)
        5. Aggregate consecutive segments of same type
        6. Cut and stitch audio (remove non-CONTENT segments)
        7. Save processed audio to data/podcasts/processed/
        8. Update state_manager with processing status
        """
        logger.info(f"Processing episode: {episode_file_path}")
        episode_name = os.path.splitext(os.path.basename(episode_file_path))[0]
        feed_slug = os.path.basename(os.path.dirname(episode_file_path))

        try:
            audio = self.load_and_validate_audio_file(episode_file_path)
            metrics.log_event("episode_start", feed_slug=feed_slug, episode_name=episode_name,
                              raw_duration_s=round(audio.duration_seconds, 1))

            working_dir = self._get_episode_working_dir(episode_file_path)
            transcripts_dir = self._get_episode_transcripts_dir(episode_file_path)

            # Reuse a cached transcript when one exists (e.g. warmed by an ad-hoc
            # transcribe run, or a reprocess) to skip the expensive, CPU-hot
            # Whisper step. The cache lives in data/transcripts/, the same place
            # the golden tests read from.
            cache = TranscriptCache(os.path.join(self.data_dir, "transcripts"))
            cached = cache.load_cached_transcript(episode_name, source_path=episode_file_path)
            if cached is not None:
                segments = [Segment(start=c.start, end=c.end, text=c.text) for c in cached]
                logger.info(f"Using cached transcript for {episode_name}: {len(segments)} segments")
                metrics.log_event("transcription_cached", feed_slug=feed_slug,
                                  episode_name=episode_name, segment_count=len(segments))
            else:
                wav_path = os.path.join(working_dir, "audio_for_transcription.wav")
                self._export_audio_to_wav(audio, wav_path)

                logger.info("Starting transcription with Whisper...")
                metrics.log_event("transcription_start", feed_slug=feed_slug, episode_name=episode_name, model="base")
                transcription_start = time.time()
                try:
                    segments = self.transcribe_with_whisper(wav_path, model_size="base")
                finally:
                    self._discard_transcription_wav(wav_path)
                transcription_duration = time.time() - transcription_start
                metrics.log_event("transcription_end", feed_slug=feed_slug, episode_name=episode_name,
                                  model="base", duration_s=round(transcription_duration, 1),
                                  segment_count=len(segments))
                logger.info(f"Transcribed {len(segments)} segments")

                # Persist so we never have to re-transcribe this episode again,
                # tagged with the audio's hash so the cache self-invalidates if
                # the file is later replaced (e.g. a re-download with different
                # dynamically-inserted ads).
                cache.save_transcript(episode_name, segments, source_path=episode_file_path)

            detection = detectors.detect(detectors.Episode(
                name=episode_name, segments=segments, audio_path=episode_file_path,
                transcripts_dir=transcripts_dir, feed_slug=feed_slug), self.detectors)
            aggregated_segments = SegmentClassifier().aggregate_segments(
                detectors.classify_against_spans(segments, detection.spans))

            logger.info("Cutting and stitching audio...")
            processed_audio = self.cut_and_stitch_audio(audio, detection.cuts)
            
            episode_filename = os.path.basename(episode_file_path)
            podcast_slug = os.path.basename(os.path.dirname(episode_file_path))
            processed_audio_path = os.path.join(
                self.data_dir,
                "podcasts",
                "processed",
                podcast_slug,
                episode_filename,
            )
            os.makedirs(os.path.dirname(processed_audio_path), exist_ok=True)
            
            logger.info(f"Saving processed audio to: {processed_audio_path}")
            processed_audio.export(processed_audio_path, format="mp3", bitrate=_source_bitrate(episode_file_path))
            logger.info("Successfully saved processed audio")
            # Nothing cut: R2 feeds serve the original enclosure instead of uploading a copy.
            marker = uncut_marker(processed_audio_path)
            if processed_audio is audio:
                marker.touch()
            else:
                marker.unlink(missing_ok=True)

            original_s = audio.duration_seconds
            processed_s = processed_audio.duration_seconds
            ads_removed_s = original_s - processed_s
            metrics.log_event(
                "episode_complete",
                feed_slug=feed_slug,
                episode_name=episode_name,
                original_duration_s=round(original_s, 1),
                processed_duration_s=round(processed_s, 1),
                ads_removed_s=round(ads_removed_s, 1),
                ads_pct=round((ads_removed_s / original_s * 100) if original_s > 0 else 0, 2),
                detector=detection.detector,
                span_count=len(detection.spans),
                spans=[{"start_ms": s["start_ms"], "end_ms": s["end_ms"], "label": s["label"]}
                       for s in detection.spans],
                kept_spans=[{"start_ms": s["start_ms"], "end_ms": s["end_ms"], "label": s["label"]}
                            for s in detection.kept],
            )

            # Save classification results for debugging
            classification_log_path = os.path.join(
                transcripts_dir,
                f"{episode_name}_classification.txt"
            )
            self._save_classification_log(
                classification_log_path, 
                aggregated_segments
            )
            
            self._ask_agent_for_comparison(episode_name, episode_file_path)

            # TODO: Update state_manager with processing status
            logger.info(f"Episode processing complete: {episode_file_path}")
            
        except detectors.StillWaiting:
            metrics.log_event("agent_asked", feed_slug=feed_slug, episode_name=episode_name)
            raise
        except (FileNotFoundError, ValueError) as e:
            logger.error(f"Skipping invalid audio file: {episode_file_path} - {e}")
            return
        except Exception as e:
            logger.error(f"Error processing episode: {episode_file_path} - {e}", exc_info=True)
            raise
    
    def _ask_agent_for_comparison(self, episode_name: str, episode_file_path: str) -> None:
        """In a trial the agent labels what was just cut, and its answer changes nothing."""
        if os.environ.get("AGENT_TRIAL", "false").lower() != "true":
            return
        try:
            if audio := TranscriptCache.hash_file(episode_file_path):
                Requests(self.data_dir).ask(episode_name, episode_file_path, audio)
        except OSError as e:
            logger.warning(f"Could not ask the agent about {episode_name}: {e}")

    def _save_classification_log(self, log_path: str, aggregated_segments: list) -> None:
        """Save segment classification results to a text file for debugging."""
        try:
            with open(log_path, 'w', encoding='utf-8') as f:
                f.write("Aggregated Segment Classification Log\n")
                f.write("=" * 80 + "\n\n")
                
                for i, agg_seg in enumerate(aggregated_segments, 1):
                    duration_s = (agg_seg.end - agg_seg.start) / 1000
                    time_range = f"{agg_seg.start}ms-{agg_seg.end}ms"
                    
                    f.write(f"Segment {i}: [{time_range}] ({duration_s:.1f}s)\n")
                    f.write(f"  Type: {agg_seg.content_type.value}\n")
                    f.write(f"  Merged segments: {agg_seg.segment_count}\n")
                    
                    # Show first 100 chars of combined text
                    combined_text = " ".join(agg_seg.text)[:100]
                    f.write(f"  Text: {combined_text}...\n\n")
                
                logger.debug(f"Saved classification log to: {log_path}")
        except Exception as e:
            logger.warning(f"Failed to save classification log: {e}")

    def _save_preview_transcript(self, transcript_path: str, aggregated_segments: list, classified_segments: list) -> None:
        """Save a side-by-side transcript showing original text and what was removed."""
        try:
            with open(transcript_path, 'w', encoding='utf-8') as f:
                f.write("Preview Transcript: Original vs. Removed Content\n")
                f.write("=" * 100 + "\n\n")
                
                # Write full transcript with markers for removed content
                f.write("FULL ORIGINAL TRANSCRIPT:\n")
                f.write("-" * 100 + "\n")
                for seg in classified_segments:
                    time_display = f"[{seg.start}ms-{seg.end}ms]"
                    content_type_display = seg.content_type.value
                    if seg.content_type != ContentType.CONTENT:
                        f.write(f"❌ REMOVED ({content_type_display}) {time_display}: {seg.text}\n")
                    else:
                        f.write(f"✓  KEPT                {time_display}: {seg.text}\n")
                
                f.write("\n" + "=" * 100 + "\n\n")
                f.write("REMOVED CONTENT SUMMARY:\n")
                f.write("-" * 100 + "\n")
                
                removed_count = 0
                total_removed_ms = 0
                for agg_seg in aggregated_segments:
                    if agg_seg.content_type != ContentType.CONTENT:
                        duration_s = (agg_seg.end - agg_seg.start) / 1000
                        label = agg_seg.content_type.value
                        combined_text = " ".join(agg_seg.text)
                        f.write(f"\n[{agg_seg.start}ms-{agg_seg.end}ms] ({duration_s:.1f}s) - {label}\n")
                        f.write(f"  Text: {combined_text}\n")
                        removed_count += 1
                        total_removed_ms += (agg_seg.end - agg_seg.start)
                
                f.write(f"\n\nTOTAL: {removed_count} ad/promo segments removed ({total_removed_ms/1000:.1f}s)\n")
                
                logger.debug(f"Saved preview transcript to: {transcript_path}")
        except Exception as e:
            logger.warning(f"Failed to save preview transcript: {e}")


    def process_preview(self, episode_file_path: str, preview_output_path: str) -> dict:
        """Process a single episode and write a preview MP3 with suggested removals.

        This does not update state_manager or overwrite original processed outputs.
        
        Returns dict with keys:
            - audio_path: path to preview MP3
            - transcript_path: path to side-by-side transcript showing what was removed
        """
        logger.info(f"Preview processing episode: {episode_file_path}")

        audio = self.load_and_validate_audio_file(episode_file_path)
        working_dir = self._get_episode_working_dir(episode_file_path)

        wav_path = os.path.join(working_dir, "audio_for_transcription.wav")
        self._export_audio_to_wav(audio, wav_path)

        logger.info("Transcribing for preview...")
        try:
            segments = self.transcribe_with_whisper(wav_path, model_size="base")
        finally:
            self._discard_transcription_wav(wav_path)

        return self.process_preview_with_segments(episode_file_path, preview_output_path, segments)

    def process_preview_with_segments(self, episode_file_path: str, preview_output_path: str, segments: list[Segment]) -> dict:
        """Process a preview using pre-loaded (cached) segments.
        
        Skips transcription entirely, useful for fast iteration during development.
        
        Args:
            episode_file_path: Path to the original episode MP3
            preview_output_path: Path where preview MP3 will be saved
            segments: Pre-transcribed segments (from cache)
        
        Returns:
            Same dict as process_preview()
        """
        logger.info(f"Preview processing episode (using cached segments): {episode_file_path}")

        audio = self.load_and_validate_audio_file(episode_file_path)
        episode_name = os.path.splitext(os.path.basename(episode_file_path))[0]
        transcripts_dir = self._get_episode_transcripts_dir(episode_file_path)

        logger.info(f"Using {len(segments)} cached segments (skipping transcription)")

        detection = detectors.detect(detectors.Episode(
            name=episode_name, segments=segments, audio_path=episode_file_path,
            transcripts_dir=transcripts_dir), apply_policy=False)
        classified_segments = detectors.classify_against_spans(segments, detection.spans)
        aggregated_segments = SegmentClassifier().aggregate_segments(classified_segments)
        preview_audio = self.cut_and_stitch_audio(audio, detection.cuts)

        os.makedirs(os.path.dirname(preview_output_path), exist_ok=True)
        preview_audio.export(preview_output_path, format="mp3", bitrate=_source_bitrate(episode_file_path))
        logger.info(f"Saved preview audio to: {preview_output_path}")

        transcript_path = preview_output_path.replace('.mp3', '_transcript.txt')
        self._save_preview_transcript(transcript_path, aggregated_segments, classified_segments)
        logger.info(f"Saved preview transcript to: {transcript_path}")

        preview_dir = os.path.dirname(preview_output_path)
        predictions_path = os.path.join(preview_dir, f"{episode_name}_predictions.json")
        try:
            with open(predictions_path, 'w', encoding='utf-8') as f:
                json.dump({"predictions": detection.spans}, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"Failed to save predictions: {e}")
            predictions_path = None

        return {
            "audio_path": preview_output_path,
            "transcript_path": transcript_path,
            "predictions_path": predictions_path,
            "segments": segments,
            "ad_spans": detection.spans,
            "found_spans": detection.found,
        }

