"""Tests for cut_and_stitch_audio: it must remove ONLY ad ranges and keep the
rest of the audio (content, music, silence, pauses) intact."""

import pytest
from pydub import AudioSegment
from pydub.generators import Sine

from skipcastify.services.audio_processor import AudioProcessor


@pytest.fixture
def processor():
    return AudioProcessor("data")


def test_only_ad_range_removed_gaps_preserved(processor):
    """Non-ad audio outside the speech segments (the gaps) must be kept.

    10s of silence with a 440Hz tone at [3000-5000] marked as an ad. The old
    behavior rebuilt from content segments and would yield 4s; the new behavior
    removes only the 2s ad, keeping the 8s of everything-else (including the
    [2000-3000], [5000-6000], [8000-10000] gaps that no segment covers).
    """
    fr = 44100  # keep every piece at the same frame rate so ms boundaries align
    audio = (AudioSegment.silent(duration=3000, frame_rate=fr)
             + Sine(440, sample_rate=fr).to_audio_segment(duration=2000)   # the "ad" at 3-5s
             + AudioSegment.silent(duration=5000, frame_rate=fr))
    assert len(audio) == 10000

    ranges = [(3000, 5000)]
    result = processor.cut_and_stitch_audio(audio, ranges)

    assert len(result) == 8000, "should remove only the 2s ad, keeping gaps"
    assert result.max_dBFS == float("-inf"), "the tone (ad) should be gone; rest is silence"


def test_no_ads_returns_original_unchanged(processor):
    audio = AudioSegment.silent(duration=5000)
    ranges = []
    result = processor.cut_and_stitch_audio(audio, ranges)
    assert len(result) == 5000


def test_overlapping_ad_ranges_merged(processor):
    """Overlapping ad spans are merged so their union is removed exactly once."""
    audio = AudioSegment.silent(duration=10000)
    ranges = [(3000, 5000), (4000, 6000)]
    result = processor.cut_and_stitch_audio(audio, ranges)
    assert len(result) == 7000, "union [3000-6000] (3s) removed once"


def test_backwards_range_is_ignored(processor):
    audio = AudioSegment.silent(duration=4000)
    assert len(processor.cut_and_stitch_audio(audio, [(2000, 2000), (3000, 1000)])) == 4000


def test_ad_at_end_removed(processor):
    """An ad running to the end of the file is removed without index errors."""
    audio = AudioSegment.silent(duration=8000)
    ranges = [(6000, 8000)]
    result = processor.cut_and_stitch_audio(audio, ranges)
    assert len(result) == 6000
