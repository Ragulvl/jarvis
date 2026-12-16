"""'Hey JARVIS' detection with openWakeWord's models, run directly on onnxruntime.

Every 80 ms of 16 kHz audio: a mel spectrogram of the last 0.78 s (76 frames) feeds the shared speech
embedding model, giving one 96-value embedding; the wake model scores the last 16 embeddings (about
1.3 s). That is the openWakeWord pipeline with one new embedding per chunk, so it stays light on CPU.
Models: melspectrogram.onnx, embedding_model.onnx and hey_jarvis_v0.1.onnx from openWakeWord v0.5.1."""
from __future__ import annotations

import logging
import os
from collections import deque
from pathlib import Path
from typing import Any

log = logging.getLogger("jarvis.wakeword")

CHUNK = 1280  # 80 ms at 16 kHz: one embedding step (8 mel frames of 10 ms)
_MEL_WINDOW = 12800  # 0.8 s: enough for 76+ mel frames (10 ms hop); the last 76 are used
_EMBEDDINGS = 16
_EMB_DIM = 96
_TEMPLATE_DIM = _EMBEDDINGS * _EMB_DIM
THRESHOLD = 0.35
MIN_THRESHOLD = 0.20
MAX_THRESHOLD = 0.90
VERIFIER_PASS_SCORE = 0.58
STRONG_BASE_MIN = 0.65
VERIFIER_FILENAME = "wake_verifier.npz"

MODELS = ("melspectrogram.onnx", "embedding_model.onnx", "hey_jarvis_v0.1.onnx")
MODEL_SPECS: dict[str, tuple[str, int]] = {
    "melspectrogram.onnx": (
        "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/melspectrogram.onnx",
        1_000_000,
    ),
    "embedding_model.onnx": (
        "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/embedding_model.onnx",
        1_000_000,
    ),
    "hey_jarvis_v0.1.onnx": (
        "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/hey_jarvis_v0.1.onnx",
        1_000_000,
    ),
}


def clamp_threshold(value: float | int | None) -> float:
    """Clamp wake-word detection threshold to 0.20..0.90 (default 0.35)."""
    if isinstance(value, bool) or value is None:
        return THRESHOLD
    try:
        v = round(float(value), 2)
    except (TypeError, ValueError):
        return THRESHOLD
    if v != v:  # NaN
        return THRESHOLD
    return max(MIN_THRESHOLD, min(MAX_THRESHOLD, v))


def verifier_path() -> Path:
    from jarvis_common.paths import data_dir

    return data_dir() / "voice" / VERIFIER_FILENAME


def _normalize_template(window: Any) -> Any:
    import numpy as np

    vec = np.asarray(window, dtype=np.float32).reshape(-1)
    if vec.size != _TEMPLATE_DIM:
        raise ValueError(f"Expected {_TEMPLATE_DIM} embedding features, got {vec.size}")
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-8 or not np.isfinite(norm):
        raise ValueError("Cannot normalize zero or non-finite wake embedding template")
    return (vec / norm).astype(np.float32)


class PersonalWakeVerifier:
    """Fast pure-NumPy cosine-similarity verifier over (16, 96) openWakeWord embeddings."""

    def __init__(self, positives: Any, negatives: Any | None = None) -> None:
        import numpy as np

        pos_rows = [_normalize_template(row) for row in positives]
        if not pos_rows:
            raise ValueError("PersonalWakeVerifier requires at least one positive template")
        self.positives = np.stack(pos_rows).astype(np.float32)

        neg_rows = [_normalize_template(row) for row in (negatives if negatives is not None else [])]
        self.negatives = np.stack(neg_rows).astype(np.float32) if neg_rows else np.zeros((0, _TEMPLATE_DIM), dtype=np.float32)

    @property
    def sample_count(self) -> int:
        return int(self.positives.shape[0])

    def score(self, window_16x96: Any) -> float:
        import numpy as np

        try:
            q = _normalize_template(window_16x96)
        except ValueError:
            return 0.0
        pos_sims = self.positives @ q
        max_pos = float(np.max(pos_sims))
        mean_pos = float(np.mean(pos_sims))
        raw = 0.65 * max_pos + 0.35 * mean_pos
        if self.negatives.shape[0] > 0:
            max_neg = float(np.max(self.negatives @ q))
            if max_neg > raw - 0.05:
                raw -= (max_neg - raw + 0.05) * 0.5
        return float(np.clip(raw, 0.0, 1.0))

    def save(self, path: Path) -> None:
        import numpy as np

        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.stem}.tmp.npz")
        try:
            with tmp.open("wb") as f:
                np.savez(f, positives=self.positives, negatives=self.negatives)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    @classmethod
    def load(cls, path: Path) -> PersonalWakeVerifier | None:
        import numpy as np

        if not path.is_file():
            return None
        try:
            with np.load(path, allow_pickle=False) as data:
                positives = data["positives"]
                negatives = data["negatives"] if "negatives" in data else None
            if positives.ndim != 2 or positives.shape[0] < 1 or positives.shape[1] != _TEMPLATE_DIM:
                raise ValueError(f"Invalid positives shape {getattr(positives, 'shape', None)}")
            if negatives is not None and (negatives.ndim != 2 or negatives.shape[1] != _TEMPLATE_DIM):
                negatives = None
            return cls(positives, negatives)
        except Exception as e:  # noqa: BLE001 - corrupt/partial archive must degrade cleanly
            log.warning("could not load %s (%s); falling back to base detector", path.name, e)
            return None


class WakeWord:
    def __init__(
        self,
        folder: Path,
        threshold: float = THRESHOLD,
        verifier: PersonalWakeVerifier | None = None,
    ) -> None:
        import numpy as np
        import onnxruntime as ort

        self.np = np
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1  # always-on: keep it to one core
        opts.inter_op_num_threads = 1

        def load(name: str):
            return ort.InferenceSession(str(folder / name), sess_options=opts, providers=["CPUExecutionProvider"])

        self.mel, self.emb, self.wake = (load(n) for n in MODELS)
        self.mel_in = self.mel.get_inputs()[0].name
        self.emb_in = self.emb.get_inputs()[0].name
        self.wake_in = self.wake.get_inputs()[0].name
        self.threshold = clamp_threshold(threshold)
        self.verifier: PersonalWakeVerifier | None = verifier
        self.last_window: Any = None
        self.last_score: float = 0.0
        self.last_stage1_score: float = 0.0
        self.last_verifier_score: float = 0.0
        self.last_extract_score: float = 0.0
        self.reset()

    def set_verifier(self, verifier: PersonalWakeVerifier | None) -> None:
        self.verifier = verifier

    def reset(self) -> None:
        self.audio = self.np.zeros(_MEL_WINDOW, dtype=self.np.float32)
        self.embeddings: deque = deque(maxlen=_EMBEDDINGS)
        self.cooldown = 0
        self.last_window = None
        self.last_score = 0.0
        self.last_stage1_score = 0.0
        self.last_verifier_score = 0.0

    def _step_models(self, audio_buf: Any, emb_buf: deque, samples: Any) -> tuple[Any, float | None, Any]:
        np = self.np
        audio_buf = np.concatenate([audio_buf, samples])[-_MEL_WINDOW:]
        spec = np.squeeze(self.mel.run(None, {self.mel_in: audio_buf[None, :]})[0]) / 10.0 + 2.0
        spec = spec[-76:]
        if spec.shape[0] < 76:
            return audio_buf, None, None
        emb = self.emb.run(None, {self.emb_in: spec[None, :, :, None].astype(np.float32)})[0]
        emb_buf.append(np.squeeze(emb))
        if len(emb_buf) < _EMBEDDINGS:
            return audio_buf, None, None
        window = np.stack(emb_buf).astype(np.float32)
        score = float(np.squeeze(self.wake.run(None, {self.wake_in: window[None, :, :]})[0]))
        return audio_buf, score, window

    def extract_embeddings(self, pcm_16k: bytes) -> Any:
        """Run an offline 16 kHz PCM16 clip and return the peak (16, 96) embedding window."""
        np = self.np
        raw_samples = np.frombuffer(pcm_16k, dtype=np.int16).astype(np.float32)
        usable = (raw_samples.size // CHUNK) * CHUNK
        if usable <= 0:
            raise ValueError("Clip contains no full 80 ms frames")
        # Pad two trailing silent frames so utterances ending near clip end complete their window.
        padded = np.concatenate([raw_samples[:usable], np.zeros(CHUNK * 2, dtype=np.float32)])
        audio_buf = np.zeros(_MEL_WINDOW, dtype=np.float32)
        emb_buf: deque = deque(maxlen=_EMBEDDINGS)

        best_key = (-1.0, -1.0)
        best_window: Any = None
        best_score = 0.0
        for pos in range(0, padded.size - CHUNK + 1, CHUNK):
            frame = padded[pos : pos + CHUNK]
            audio_buf, score, window = self._step_models(audio_buf, emb_buf, frame)
            if score is None or window is None:
                continue
            energy = float(np.sqrt(np.mean(frame * frame)))
            key = (score if score >= 0.02 else 0.0, energy)
            if key > best_key:
                best_key = key
                best_window = window
                best_score = score

        if best_window is None:
            raise ValueError("Clip too short to extract wake embeddings")
        self.last_extract_score = best_score
        return best_window

    def process(self, chunk: bytes) -> float:
        """Feed 80 ms of 16-bit mono PCM; returns the wake score (0..1) for the latest 1.3 s."""
        np = self.np
        samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
        self.audio, score, window = self._step_models(self.audio, self.embeddings, samples)
        if window is not None:
            self.last_window = window
        if score is None:
            return 0.0
        if self.cooldown:
            self.cooldown -= 1
            return 0.0
        return score

    def feed(self, chunk: bytes) -> float | None:
        """Two-stage cascade: run Stage 1, then gate Stage 2 PersonalWakeVerifier when enrolled."""
        stage1_score = self.process(chunk)
        self.last_stage1_score = stage1_score
        self.last_score = stage1_score
        self.last_verifier_score = 0.0

        verifier = self.verifier
        if verifier is None:
            if stage1_score >= self.threshold:
                self.cooldown = 18
                return stage1_score
            return None

        stage1_gate = max(0.14, min(self.threshold * 0.55, 0.22))
        if stage1_score >= max(self.threshold, STRONG_BASE_MIN):
            self.cooldown = 18
            return stage1_score

        if stage1_score >= stage1_gate and self.last_window is not None:
            verifier_score = verifier.score(self.last_window)
            self.last_verifier_score = verifier_score
            if verifier_score >= VERIFIER_PASS_SCORE:
                self.cooldown = 18
                return stage1_score
        return None

    def heard(self, chunk: bytes) -> float | None:
        """Backward-compatible alias for two-stage wake detection."""
        return self.feed(chunk)
