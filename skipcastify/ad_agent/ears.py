"""Listening: transcribe short windows on their own, with one loaded model shared by every session."""

import json
import os
import socket
import socketserver
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16_000
MODEL = "small"
WORKERS = 2
THREADS = 3
ANSWER_WITHIN_S = 300

Word = tuple[float, float, str]


def decode(mp3, start_s: float = 0.0, length_s: float | None = None) -> np.ndarray:
    """Mono samples in [-1, 1]."""
    window = [] if length_s is None else ["-ss", f"{start_s:.3f}", "-t", f"{length_s:.3f}"]
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *window, "-i", str(mp3),
                          "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768


class Ears:
    def __init__(self) -> None:
        from faster_whisper import WhisperModel
        self.model = WhisperModel(MODEL, device="cpu", compute_type="int8", cpu_threads=THREADS, num_workers=WORKERS)
        self.slots = threading.Semaphore(WORKERS)

    def hear(self, mp3, start_s: float, end_s: float) -> list[Word]:
        """Voice detection is off: it is what hides ads read over music."""
        start_s = max(0, start_s)
        audio = decode(mp3, start_s, max(0.01, end_s - start_s))
        if len(audio) < SAMPLE_RATE // 10:
            return []
        with self.slots:
            segments, _ = self.model.transcribe(audio, language="en", beam_size=5, word_timestamps=True,
                                                vad_filter=False, condition_on_previous_text=False)
            return [(round(start_s + w.start, 2), round(start_s + w.end, 2), w.word.strip())
                    for s in segments for w in s.words]


@contextmanager
def serve(ears, path: Path):
    """Answer hear() requests on a local socket for as long as the block runs."""
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            mp3, start_s, end_s = json.loads(self.rfile.readline())
            self.wfile.write(json.dumps(ears.hear(mp3, start_s, end_s)).encode())

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    path.unlink(missing_ok=True)
    with Server(str(path), Handler) as server:
        os.chmod(path, 0o600)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield
        finally:
            server.shutdown()
            path.unlink(missing_ok=True)


def ask(path, mp3, start_s: float, end_s: float, within_s: float = ANSWER_WITHIN_S) -> list[Word]:
    """Raises TimeoutError when no answer comes: a stuck server still accepts connections."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(within_s)
        s.connect(str(path))
        s.sendall(json.dumps([str(mp3), start_s, end_s]).encode() + b"\n")
        return [tuple(w) for w in json.loads(s.makefile().read())]
