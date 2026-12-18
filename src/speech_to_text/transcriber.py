"""Local Whisper transcription. Free, offline, nothing leaves the Mac."""

from __future__ import annotations

import gc
import logging
import platform
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from typing import Callable, TypeVar

import numpy as np

from .config import TranscriptionConfig

log = logging.getLogger(__name__)

T = TypeVar("T")

SAMPLE_RATE = 16_000
_SINGLE_WINDOW_SAMPLES = 30 * SAMPLE_RATE  # Whisper's 30 s window
_MAX_COMPRESSION_RATIO = 2.4  # Whisper's own thresholds for deciding a decode looped or lost confidence
_MIN_AVG_LOGPROB = -1.0
_NO_SPEECH_THRESHOLD = 0.6
_FALLBACK_TEMPERATURES = (0.0, 0.2, 0.4)


class TranscriptionTimeout(TimeoutError):
    """Whisper didn't finish in time. The model thread was replaced; the next call reloads the model."""


def transcription_deadline(audio_seconds: float) -> float:
    """Generous: large-v3-turbo on Apple Silicon does ~10-30x real time, so this only trips on a real hang."""
    return 60 + 2 * audio_seconds

# mlx-community repo names aren't uniform, so map the common short names explicitly.
_MLX_REPOS = {
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    "turbo": "mlx-community/whisper-large-v3-turbo",
    "large-v3": "mlx-community/whisper-large-v3-mlx",
    "medium": "mlx-community/whisper-medium-mlx",
    "medium.en": "mlx-community/whisper-medium.en-mlx",
    "small": "mlx-community/whisper-small-mlx",
    "small.en": "mlx-community/whisper-small.en-mlx",
    "base": "mlx-community/whisper-base-mlx",
    "base.en": "mlx-community/whisper-base.en-mlx",
    "tiny": "mlx-community/whisper-tiny-mlx",
    "tiny.en": "mlx-community/whisper-tiny.en-mlx",
}


def resolve_backend(backend: str) -> str:
    if backend != "auto":
        return backend
    if sys.platform == "darwin" and platform.machine() == "arm64":
        return "mlx"
    return "faster-whisper"


def _prepare_audio(audio: np.ndarray) -> np.ndarray:
    """Ensure 1D contiguous float32 with no NaN/Inf samples before handing audio to Whisper."""
    samples = np.asarray(audio, dtype=np.float32).reshape(-1)
    if samples.size == 0:
        return samples
    if not np.all(np.isfinite(samples)):
        log.warning("Audio contained non-finite samples; sanitizing before transcription")
        samples = np.nan_to_num(samples, nan=0.0, posinf=1.0, neginf=-1.0)
    return np.ascontiguousarray(np.clip(samples, -1.0, 1.0), dtype=np.float32)


def _sample_len_for_audio(audio_seconds: float, n_text_ctx: int = 448) -> int:
    """Cap decoded tokens for short clips so a runaway loop stops early while real speech has generous room."""
    return min(n_text_ctx // 2, max(64, int(audio_seconds * 15) + 40))


def _decode_is_silent(result) -> bool:
    return (
        getattr(result, "no_speech_prob", 0.0) > _NO_SPEECH_THRESHOLD
        and getattr(result, "avg_logprob", 0.0) < _MIN_AVG_LOGPROB
    )


def _decode_gave_up(result) -> bool:
    if _decode_is_silent(result):
        return False
    return (
        getattr(result, "compression_ratio", 0.0) > _MAX_COMPRESSION_RATIO
        or getattr(result, "avg_logprob", 0.0) < _MIN_AVG_LOGPROB
    )


def _gave_up(result: dict) -> bool:
    """Whisper's own retry criteria: a window that repeats itself or that it has little confidence in."""
    return any(
        not (
            segment.get("no_speech_prob", 0.0) > _NO_SPEECH_THRESHOLD
            and segment.get("avg_logprob", 0.0) < _MIN_AVG_LOGPROB
        )
        and (
            segment.get("compression_ratio", 0.0) > _MAX_COMPRESSION_RATIO
            or segment.get("avg_logprob", 0.0) < _MIN_AVG_LOGPROB
        )
        for segment in result.get("segments", [])
    )


class Transcriber:
    def __init__(self, config: TranscriptionConfig):
        self.config = config
        self.backend = resolve_backend(config.backend)
        self.languages = [lang.strip().lower() for lang in config.languages if lang.strip()]
        if self.config.model.endswith(".en"):
            self.languages = ["en"]
        self._model = None  # faster-whisper model; mlx caches its own
        # Every model call runs on this one thread: MLX isn't safe to use from several threads, and
        # a dictation queued behind a long meeting still gets its turn between meeting chunks.
        self._model_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="whisper")
        self._reload_needed = False
        self.timeouts = 0  # in a row; reset by any call that finishes
        self.unload_after = config.unload_after_minutes * 60
        self._last_used = time.monotonic()
        self._idle_timer: threading.Timer | None = None

    def _on_model_thread(self, fn, *args, timeout: float | None = None, **kwargs):
        """Run fn on the model thread. If it takes longer than timeout seconds, the stuck thread is
        abandoned for a fresh one (which reloads the model first) and TranscriptionTimeout is raised."""
        executor = self._model_thread
        self._last_used = time.monotonic()
        future = executor.submit(self._call, fn, args, kwargs)
        try:
            result = future.result(timeout=timeout)
        except FutureTimeout:
            self.timeouts += 1
            log.error("%s didn't finish within %.0fs: restarting the model thread", fn.__name__, timeout)
            self._replace_model_thread(executor)
            raise TranscriptionTimeout(f"Transcription didn't finish within {timeout:.0f} seconds") from None
        self.timeouts = 0
        return result

    def _call(self, fn, args, kwargs):
        try:
            if self._reload_needed:
                self._load()
                self._reload_needed = False
            return fn(*args, **kwargs)
        finally:
            if self.backend == "mlx":
                # MLX keeps every buffer it freed for reuse, one pool per size, so the pool grows
                # with each new recording length and never shrinks on its own (2+ GB after a day).
                try:
                    import mlx.core as mx

                    mx.clear_cache()
                except Exception:
                    pass
            self._last_used = time.monotonic()
            self._schedule_unload()

    def warm(self) -> None:
        """Start loading the model if it isn't in memory, without waiting."""
        if self._reload_needed:
            try:
                self._model_thread.submit(self._call, lambda: None, (), {})
            except RuntimeError:
                pass

    def _schedule_unload(self) -> None:
        if not self.unload_after:
            return
        if self._idle_timer:
            self._idle_timer.cancel()
        self._idle_timer = threading.Timer(self.unload_after, self._unload_when_idle)
        self._idle_timer.daemon = True
        self._idle_timer.start()

    def _unload_when_idle(self) -> None:
        def unload() -> None:
            if self._idle():
                log.info("No dictation for %.0f minutes: unloading the model to free memory", self.unload_after / 60)
                self._drop_model()

        try:
            self._model_thread.submit(unload)
        except RuntimeError:
            pass

    def _idle(self) -> bool:
        return time.monotonic() - self._last_used >= self.unload_after

    def _replace_model_thread(self, stuck: ThreadPoolExecutor) -> None:
        if self._model_thread is not stuck:
            return  # another caller already replaced it
        stuck.shutdown(wait=False, cancel_futures=True)
        self._model_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="whisper")
        # MLX ties arrays to the thread that made them: the new thread must load its own copy.
        self._drop_model()

    def _drop_model(self) -> None:
        self._model = None
        if self.backend == "mlx":
            try:
                import mlx.core as mx
                import mlx_whisper.audio
                from mlx_whisper.transcribe import ModelHolder

                ModelHolder.model = ModelHolder.model_path = None
                for name in dir(mlx_whisper.audio):
                    cache_clear = getattr(getattr(mlx_whisper.audio, name), "cache_clear", None)
                    if cache_clear:
                        cache_clear()
                gc.collect()
                mx.clear_cache()
            except Exception:
                log.exception("Couldn't reset the MLX caches")
        self._reload_needed = True

    def _run_with_recovery(self, operation: Callable[[], T], retry_operation: Callable[[], T] | None = None) -> T:
        """Recover once from transient Whisper/MLX errors (e.g. Metal reset after sleep or OOM)
        by dropping caches, reloading the model, and retrying before failing the dictation."""
        try:
            return operation()
        except Exception as exc:
            log.warning(
                "Transcription pass failed (%s: %s); reloading model and retrying once",
                type(exc).__name__, exc,
            )
            self._drop_model()
            self._load()
            self._reload_needed = False
            return (retry_operation or operation)()

    def model_repo(self) -> str | None:
        """The Hugging Face repo the MLX backend downloads (None for faster-whisper, which manages its own)."""
        if self.backend != "mlx":
            return None
        return _MLX_REPOS.get(self.config.model, self.config.model)

    def download(self, on_progress: Callable[[int, int], None]) -> None:
        """Make sure the model files are on disk, reporting (bytes downloaded, total bytes) about once a second.

        Downloads resume where they stopped, so quitting halfway through isn't a problem.
        """
        repo = self.model_repo()
        if repo is None or Path(repo).exists():  # a local folder: nothing to download
            return
        from huggingface_hub import HfApi, snapshot_download
        from huggingface_hub.constants import HF_HUB_CACHE

        try:
            total = sum(f.size or 0 for f in HfApi().model_info(repo, files_metadata=True).siblings or [])
        except Exception:
            log.warning("Couldn't get the model size; downloading without a percentage", exc_info=True)
            total = 0
        blobs = Path(HF_HUB_CACHE) / f"models--{repo.replace('/', '--')}" / "blobs"
        finished = threading.Event()

        def report() -> None:
            while not finished.wait(1):
                on_progress(_folder_size(blobs), total)

        threading.Thread(target=report, daemon=True).start()
        try:
            snapshot_download(repo)
        finally:
            finished.set()

    def load(self) -> None:
        """Load the model, then run a throwaway pass to warm it up."""
        try:
            self._on_model_thread(self._load, timeout=600)
        except Exception:
            self._reload_needed = True
            raise

    def _load(self) -> None:
        started = time.monotonic()
        log.info("Loading Whisper model %r with %s backend...", self.config.model, self.backend)
        if self.backend == "faster-whisper":
            from faster_whisper import WhisperModel

            self._model = WhisperModel(self.config.model, device="auto", compute_type="int8")
        warm_up_language = self.languages[0] if self.languages else "en"
        self._run(np.zeros(SAMPLE_RATE, dtype=np.float32), language=warm_up_language, prompt=None)
        log.info("Model ready in %.1fs", time.monotonic() - started)

    def detect_language(self, audio: np.ndarray) -> str | None:
        """Pick the spoken language, but only among the configured ones.

        Whisper's open-ended detection often mislabels short Portuguese clips as Spanish or
        Galician; restricting the choice to the languages you actually speak fixes that.
        """
        if len(self.languages) == 1:
            return self.languages[0]
        audio = _prepare_audio(audio)
        try:
            probabilities = self._on_model_thread(self._language_probabilities, audio, timeout=60)
        except TranscriptionTimeout:
            raise
        except Exception:
            log.exception("Language detection failed")
            return self.languages[0] if self.languages else None
        return self._choose_language(probabilities)

    def _choose_language(self, probabilities: dict[str, float]) -> str | None:
        if not probabilities:
            return self.languages[0] if self.languages else None
        if not self.languages:
            return max(probabilities, key=probabilities.get)
        best = max(self.languages, key=lambda lang: probabilities.get(lang, 0.0))
        log.info("Language: %s (%s)", best, ", ".join(f"{l}={probabilities.get(l, 0.0):.2f}" for l in self.languages))
        return best

    def detect_and_transcribe(
        self,
        audio: np.ndarray,
        prompt_for_language: Callable[[str | None], str | None] = lambda _lang: None,
    ) -> tuple[str | None, str]:
        """Detect language (if needed) and transcribe in one atomic model-thread call.

        For clips up to 30 s on MLX this runs Whisper's 32-layer encoder once instead of twice
        (or up to 7x during temperature fallbacks), cutting short-phrase latency sharply.
        """
        audio = _prepare_audio(audio)
        if audio.size == 0:
            return (self.languages[0] if len(self.languages) == 1 else None), ""
        started = time.monotonic()
        language, text = self._on_model_thread(
            self._detect_and_transcribe_with_recovery,
            audio,
            prompt_for_language,
            timeout=transcription_deadline(len(audio) / SAMPLE_RATE),
        )
        log.info("Transcribed %.1fs of audio [%s] in %.2fs", len(audio) / SAMPLE_RATE, language, time.monotonic() - started)
        return language, text

    def _detect_and_transcribe_with_recovery(
        self, audio: np.ndarray, prompt_for_language: Callable[[str | None], str | None]
    ) -> tuple[str | None, str]:
        return self._run_with_recovery(
            lambda: self._detect_and_transcribe(audio, prompt_for_language),
            retry_operation=lambda: self._detect_and_transcribe(audio, lambda _lang: None),
        )

    def _detect_and_transcribe(
        self, audio: np.ndarray, prompt_for_language: Callable[[str | None], str | None]
    ) -> tuple[str | None, str]:
        if self.backend == "mlx" and len(audio) <= _SINGLE_WINDOW_SAMPLES:
            return self._mlx_single_window(audio, prompt_for_language)
        if len(self.languages) == 1:
            language = self.languages[0]
        else:
            try:
                language = self._choose_language(self._language_probabilities(audio))
            except Exception:
                log.exception("Language detection failed")
                language = self.languages[0] if self.languages else None
        prompt = prompt_for_language(language)
        return language, self._run(audio, language=language, prompt=prompt)

    def _mlx_single_window(
        self, audio: np.ndarray, prompt_for_language: Callable[[str | None], str | None]
    ) -> tuple[str | None, str]:
        import mlx.core as mx
        from mlx_whisper.audio import N_FRAMES, N_SAMPLES, log_mel_spectrogram, pad_or_trim
        from mlx_whisper.decoding import DecodingOptions
        from mlx_whisper.transcribe import ModelHolder

        model = ModelHolder.get_model(_MLX_REPOS.get(self.config.model, self.config.model), mx.float16)
        mel = log_mel_spectrogram(audio, n_mels=model.dims.n_mels, padding=N_SAMPLES)
        segment = pad_or_trim(mel, N_FRAMES, axis=-2).astype(mx.float16)
        # Encode once and reuse the audio features across language detection, prompted decoding,
        # and any unprompted or temperature fallback.
        audio_features = model.encoder(segment[None])[0]
        mx.eval(audio_features)

        if len(self.languages) == 1:
            language = self.languages[0]
        elif not getattr(model, "is_multilingual", True):
            language = "en"
        else:
            _tokens, probabilities = model.detect_language(audio_features)
            language = self._choose_language({lang: float(p) for lang, p in probabilities.items()})

        prompt = prompt_for_language(language) or None
        sample_len = _sample_len_for_audio(len(audio) / SAMPLE_RATE, model.dims.n_text_ctx)

        def decode_once(prompt_text: str | None, temperature: float):
            # without_timestamps skips ApplyTimestampRules (which otherwise forces a GPU->CPU sync
            # on every decoded token and forces speech to start within the first 1.0 s).
            options = DecodingOptions(
                language=language,
                prompt=prompt_text,
                temperature=temperature,
                sample_len=sample_len,
                without_timestamps=True,
                fp16=True,
            )
            return model.decode(audio_features, options)

        if prompt:
            result = decode_once(prompt, 0.0)
            if _decode_is_silent(result):
                return language, ""
            if not _decode_gave_up(result):
                return language, result.text.strip()
            log.info("Prompted pass looped or lost confidence; redoing without the prompt")

        result = None
        for temperature in _FALLBACK_TEMPERATURES:
            result = decode_once(None, temperature)
            if _decode_is_silent(result):
                return language, ""
            if not _decode_gave_up(result):
                break
        return language, (result.text.strip() if result is not None else "")

    def transcribe(self, audio: np.ndarray, language: str | None, prompt: str | None) -> str:
        audio = _prepare_audio(audio)
        if audio.size == 0:
            return ""
        started = time.monotonic()
        text = self._on_model_thread(
            self._transcribe_with_recovery,
            audio,
            language,
            prompt,
            timeout=transcription_deadline(len(audio) / SAMPLE_RATE),
        )
        log.info("Transcribed %.1fs of audio in %.2fs", len(audio) / SAMPLE_RATE, time.monotonic() - started)
        return text

    def _transcribe_with_recovery(self, audio: np.ndarray, language: str | None, prompt: str | None) -> str:
        return self._run_with_recovery(
            lambda: self._run(audio, language=language, prompt=prompt),
            retry_operation=lambda: self._run(audio, language=language, prompt=None),
        )

    def transcribe_segments(
        self, audio: np.ndarray, language: str | None, prompt: str | None = None
    ) -> list[tuple[float, float, str]]:
        """Like transcribe(), but keeps Whisper's timing: [(start seconds, end seconds, text), ...]."""
        audio = _prepare_audio(audio)
        if audio.size == 0:
            return []
        return self._on_model_thread(
            self._segments_with_recovery,
            audio,
            language,
            prompt,
            timeout=transcription_deadline(len(audio) / SAMPLE_RATE),
        )

    def _segments_with_recovery(
        self, audio: np.ndarray, language: str | None, prompt: str | None
    ) -> list[tuple[float, float, str]]:
        return self._run_with_recovery(lambda: self._run_segments(audio, language, prompt))

    def _run_segments(self, audio: np.ndarray, language: str | None, prompt: str | None):
        if self.backend == "mlx":
            import mlx_whisper

            result = mlx_whisper.transcribe(
                audio,
                path_or_hf_repo=_MLX_REPOS.get(self.config.model, self.config.model),
                language=language,
                initial_prompt=prompt,
                condition_on_previous_text=False,
            )
            segments = [(s["start"], s["end"], s["text"]) for s in result.get("segments", [])]
        else:
            if self._model is None:
                raise RuntimeError("Transcriber.load() must be called first")
            found, _info = self._model.transcribe(
                audio, language=language, initial_prompt=prompt, condition_on_previous_text=False, beam_size=5
            )
            segments = [(s.start, s.end, s.text) for s in found]
        return [(float(start), float(end), text.strip()) for start, end, text in segments if text.strip()]

    def _language_probabilities(self, audio: np.ndarray) -> dict[str, float]:
        if self.backend == "mlx":
            import mlx.core as mx
            from mlx_whisper.audio import N_FRAMES, N_SAMPLES, log_mel_spectrogram, pad_or_trim
            from mlx_whisper.transcribe import ModelHolder

            model = ModelHolder.get_model(_MLX_REPOS.get(self.config.model, self.config.model), mx.float16)
            if not getattr(model, "is_multilingual", True):
                return {"en": 1.0}
            mel = log_mel_spectrogram(audio, n_mels=model.dims.n_mels, padding=N_SAMPLES)
            segment = pad_or_trim(mel, N_FRAMES, axis=-2).astype(mx.float16)
            _tokens, probabilities = model.detect_language(segment)
            return {lang: float(p) for lang, p in probabilities.items()}

        if self._model is None:
            raise RuntimeError("Transcriber.load() must be called first")
        _language, _probability, all_probabilities = self._model.detect_language(audio)
        return {lang: float(p) for lang, p in all_probabilities}

    def _run(self, audio: np.ndarray, language: str | None, prompt: str | None) -> str:
        if self.backend == "mlx":
            import mlx_whisper

            def run_mlx(prompt_text: str | None, **options):
                return mlx_whisper.transcribe(
                    audio,
                    path_or_hf_repo=_MLX_REPOS.get(self.config.model, self.config.model),
                    language=language,
                    initial_prompt=prompt_text,
                    # Each dictation is independent; conditioning on previous windows
                    # makes long recordings prone to repetition loops.
                    condition_on_previous_text=False,
                    **options,
                )

            if not prompt:
                return str(run_mlx(None, temperature=_FALLBACK_TEMPERATURES).get("text", "")).strip()
            # A prompted pass that loops or echoes the glossary would otherwise burn up to five more
            # 224-token retries (10-28s) and then hand back the last bad attempt. Fail fast, then redo
            # without the prompt, which is what keeps the decoder grounded in the audio.
            result = run_mlx(prompt, temperature=0.0)
            if _gave_up(result):
                log.info("Prompted pass looped or lost confidence; redoing without the prompt")
                result = run_mlx(None, temperature=_FALLBACK_TEMPERATURES)
            return str(result.get("text", "")).strip()

        if self._model is None:
            raise RuntimeError("Transcriber.load() must be called first")
        segments, _info = self._model.transcribe(
            audio,
            language=language,
            initial_prompt=prompt,
            condition_on_previous_text=False,
            vad_filter=True,
            beam_size=5,
        )
        text = " ".join(segment.text.strip() for segment in segments).strip()
        if not text and prompt:
            log.info("Prompted pass returned empty text; redoing without the prompt")
            segments, _info = self._model.transcribe(
                audio,
                language=language,
                initial_prompt=None,
                condition_on_previous_text=False,
                vad_filter=True,
                beam_size=5,
            )
            text = " ".join(segment.text.strip() for segment in segments).strip()
        return text


def _folder_size(folder: Path) -> int:
    size = 0
    for path in folder.glob("*") if folder.exists() else []:
        try:
            size += path.stat().st_size
        except OSError:  # a partial file renamed while we looked
            pass
    return size
