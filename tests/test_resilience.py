"""Nothing that can hang may freeze the app: deadlines, a watchdog, and saving what was recorded."""

import json
import sys
import threading
import time
import types

import numpy as np
import pytest

from speech_to_text import watchdog as wd
from speech_to_text.config import TranscriptionConfig
from speech_to_text.recorder import Recorder
from speech_to_text.transcriber import SAMPLE_RATE, Transcriber, TranscriptionTimeout


def test_run_with_timeout():
    assert wd.run_with_timeout(lambda: 42, 1, "quick") == 42
    with pytest.raises(ValueError):
        wd.run_with_timeout(lambda: (_ for _ in ()).throw(ValueError("boom")), 1, "failing")
    started = time.monotonic()
    with pytest.raises(wd.Timeout):
        wd.run_with_timeout(lambda: time.sleep(5), 0.2, "stuck")
    assert time.monotonic() - started < 1


def test_watchdog_fires_once_when_the_main_thread_stops_beating():
    frozen = []
    dog = wd.MainThreadWatchdog(frozen.append, limit=0.3, check_every=0.05).start()
    for _ in range(10):  # a healthy main thread
        dog.beat()
        time.sleep(0.05)
    assert frozen == []
    time.sleep(0.8)  # ... then it hangs
    assert len(frozen) == 1 and frozen[0] > 0.3
    dog.stop()


# --- the microphone ---


class FakeStream:
    """Hands out 0.1 s blocks of audio at 0.3 to whoever reads it, like PortAudio's blocking read."""

    read_available = 123  # what is still buffered when the recording stops

    def __init__(self, hang_on_close=False):
        self.hang_on_close, self.closed, self.read_sizes = hang_on_close, False, []

    def start(self):
        pass

    @property
    def reads(self):
        return len(self.read_sizes)

    def read(self, frames):
        self.read_sizes.append(frames)
        time.sleep(0.01)
        return np.full((frames, 1), 0.3, dtype=np.float32), False

    def abort(self, ignore_errors=True):
        if self.hang_on_close:
            time.sleep(60)

    def close(self, ignore_errors=True):
        self.closed = True


@pytest.fixture
def fake_sounddevice(monkeypatch):
    module = types.ModuleType("sounddevice")
    module.PortAudioError = type("PortAudioError", (Exception,), {})
    module.behaviour = {"open_delay": 0.0, "hang_on_close": False}
    module.streams = []

    def input_stream(samplerate, channels, dtype, latency, callback=None):
        assert callback is None, "audio must be read from our own thread, never through a callback"
        time.sleep(module.behaviour["open_delay"])
        stream = FakeStream(module.behaviour["hang_on_close"])
        module.streams.append(stream)
        return stream

    module.InputStream = input_stream
    monkeypatch.setitem(sys.modules, "sounddevice", module)
    return module


def wait_for_audio(recorder, seconds=0.5):
    deadline = time.monotonic() + seconds
    while len(recorder.snapshot()) == 0 and time.monotonic() < deadline:
        time.sleep(0.01)


def test_stopping_never_waits_for_a_stuck_audio_device(fake_sounddevice):
    fake_sounddevice.behaviour["hang_on_close"] = True
    recorder = Recorder()
    recorder.start()
    wait_for_audio(recorder)
    started = time.monotonic()
    audio = recorder.stop()
    assert time.monotonic() - started < 0.5  # the old code waited here forever
    assert len(audio) > 800 and not recorder.is_recording
    assert fake_sounddevice.streams[0].read_sizes[-1] == 123 and len(audio) % 800 == 123  # buffered at stop: kept
    fake_sounddevice.behaviour["hang_on_close"] = False
    recorder.start()  # and the next recording still works
    wait_for_audio(recorder)
    assert recorder.is_recording and len(recorder.stop()) > 0


def test_audio_read_after_stop_is_dropped(fake_sounddevice):
    recorder = Recorder()
    recorder.start()
    wait_for_audio(recorder)
    stream = fake_sounddevice.streams[0]
    recorder.stop()
    reads = stream.reads
    time.sleep(0.1)
    assert stream.reads <= reads + 1  # the reader thread noticed the stop
    recorder.start()
    time.sleep(0.05)
    assert fake_sounddevice.streams[1].reads > 0 and stream.reads <= reads + 1
    recorder.stop()


def test_a_microphone_that_never_opens_times_out(fake_sounddevice, monkeypatch):
    monkeypatch.setattr(Recorder, "OPEN_TIMEOUT", 0.2)
    fake_sounddevice.behaviour["open_delay"] = 0.6
    recorder = Recorder()
    with pytest.raises(wd.Timeout):
        recorder.start()
    assert not recorder.is_recording
    time.sleep(0.8)  # it opens late: it must be closed, not left recording in the background
    assert fake_sounddevice.streams and fake_sounddevice.streams[0].closed
    assert len(recorder.snapshot()) == 0


# --- Whisper ---


class HangingTranscriber(Transcriber):
    def __init__(self):
        super().__init__(TranscriptionConfig(backend="faster-whisper", model="tiny", languages=["en"]))
        self.hang = True
        self.loads = []

    def _load(self):
        self.loads.append(threading.get_ident())

    def _run(self, audio, language, prompt):
        if self.hang:
            time.sleep(30)
        return threading.get_ident()


def test_a_hung_transcription_times_out_and_the_next_one_works(monkeypatch):
    monkeypatch.setattr("speech_to_text.transcriber.transcription_deadline", lambda seconds: 0.3)
    transcriber = HangingTranscriber()
    audio = np.zeros(SAMPLE_RATE, dtype=np.float32)
    first_thread = transcriber._on_model_thread(threading.get_ident)

    started = time.monotonic()
    with pytest.raises(TranscriptionTimeout):
        transcriber.transcribe(audio, "en", None)
    assert time.monotonic() - started < 2 and transcriber.timeouts == 1

    transcriber.hang = False
    thread = transcriber.transcribe(audio, "en", None)
    assert thread != first_thread  # a fresh model thread...
    assert transcriber.loads == [thread]  # ...that reloaded the model before transcribing
    assert transcriber.timeouts == 0


def test_transient_transcription_error_reloads_model_and_succeeds():
    class FlakyTranscriber(Transcriber):
        def __init__(self):
            super().__init__(TranscriptionConfig(backend="faster-whisper", model="tiny", languages=["en"], unload_after_minutes=0))
            self.loads = 0
            self.calls = []

        def _load(self):
            self.loads += 1
            self._model = object()

        def _run(self, audio, language, prompt):
            self.calls.append(prompt)
            if len(self.calls) == 1:
                raise RuntimeError("Metal command buffer failed")
            return "recovered cleanly"

    transcriber = FlakyTranscriber()
    audio = np.ones(SAMPLE_RATE, dtype=np.float32) * 0.1
    assert transcriber.transcribe(audio, "en", "prompt") == "recovered cleanly"
    assert transcriber.loads == 1
    assert transcriber.calls == ["prompt", None]  # retried once without the prompt


def test_failed_initial_load_reloads_on_next_transcription():
    class RecoveringLoadTranscriber(Transcriber):
        def __init__(self):
            super().__init__(TranscriptionConfig(backend="faster-whisper", model="tiny", languages=["en"], unload_after_minutes=0))
            self.attempts = 0

        def _load(self):
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("transient startup error")
            self._model = object()

        def _run(self, audio, language, prompt):
            assert self._model is not None
            return "works now"

    transcriber = RecoveringLoadTranscriber()
    with pytest.raises(RuntimeError, match="transient startup error"):
        transcriber.load()
    assert transcriber._reload_needed is True
    assert transcriber.transcribe(np.ones(SAMPLE_RATE, dtype=np.float32) * 0.1, "en", None) == "works now"
    assert transcriber.attempts == 2


# --- memory: the model leaves when nobody dictates ---


class CountingTranscriber(Transcriber):
    def __init__(self, unload_after_minutes):
        super().__init__(
            TranscriptionConfig(backend="faster-whisper", model="tiny", languages=["en"], unload_after_minutes=unload_after_minutes)
        )
        self.loads = 0

    def _load(self):
        self.loads += 1
        self._model = object()

    def _run(self, audio, language, prompt):
        return "hi"


def wait_for_model_thread(transcriber):
    transcriber._model_thread.submit(lambda: None).result()


def test_the_model_is_unloaded_after_idling_and_reloaded_by_the_next_dictation():
    transcriber = CountingTranscriber(unload_after_minutes=0.3 / 60)
    audio = np.zeros(SAMPLE_RATE, dtype=np.float32)
    transcriber.load()
    assert transcriber.transcribe(audio, "en", None) == "hi" and transcriber.loads == 1

    time.sleep(0.6)
    assert transcriber._model is None
    assert transcriber.transcribe(audio, "en", None) == "hi" and transcriber.loads == 2
    time.sleep(0.6)
    assert transcriber._model is None


def test_warm_reloads_in_the_background_so_the_dictation_does_not_wait():
    transcriber = CountingTranscriber(unload_after_minutes=0.3 / 60)
    transcriber.load()
    time.sleep(0.6)
    assert transcriber._model is None
    transcriber.warm()
    wait_for_model_thread(transcriber)
    assert transcriber.loads == 2
    assert transcriber.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), "en", None) == "hi"
    assert transcriber.loads == 2


def test_zero_keeps_the_model_loaded():
    transcriber = CountingTranscriber(unload_after_minutes=0)
    transcriber.load()
    time.sleep(0.4)
    assert transcriber._model is not None and transcriber._idle_timer is None


def test_mlx_scratch_buffers_are_released_after_every_call(monkeypatch):
    cleared = []
    mlx = types.ModuleType("mlx")
    mlx.core = types.ModuleType("mlx.core")
    mlx.core.clear_cache = lambda: cleared.append(True)
    monkeypatch.setitem(sys.modules, "mlx", mlx)
    monkeypatch.setitem(sys.modules, "mlx.core", mlx.core)

    transcriber = CountingTranscriber(unload_after_minutes=0)
    transcriber.backend = "mlx"
    transcriber.load()
    assert len(cleared) == 1
    transcriber.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), "en", None)
    assert len(cleared) == 2


def test_portaudio_reinitializes_on_stale_device_error(monkeypatch):
    events = []
    module = types.ModuleType("sounddevice")
    module.PortAudioError = type("PortAudioError", (Exception,), {})
    reinitialized = {"done": False}

    def input_stream(samplerate, channels, dtype, latency, callback=None):
        if not reinitialized["done"]:
            raise module.PortAudioError("stale device")
        return FakeStream()

    module.InputStream = input_stream
    module.query_devices = lambda kind="input": {"default_samplerate": 48_000}
    module._terminate = lambda: events.append("terminate")
    module._initialize = lambda: (events.append("init"), reinitialized.__setitem__("done", True))
    monkeypatch.setitem(sys.modules, "sounddevice", module)

    recorder = Recorder()
    recorder.start()
    wait_for_audio(recorder)
    assert events == ["terminate", "init"]
    assert len(recorder.stop()) > 0


# --- saving what was recorded, and telling the user after a restart ---


def test_pipeline_rescue_keeps_the_audio_for_a_retry(tmp_path):
    from speech_to_text.config import parse_config
    from speech_to_text.history import HistoryStore
    from speech_to_text.pipeline import Pipeline

    store = HistoryStore(tmp_path / "h.db")
    pipeline = Pipeline(parse_config(), None, None, store)
    speech = (np.sin(np.linspace(0, 4000, 32_000)) * 0.1).astype(np.float32)
    rescued = pipeline.rescue(speech, "The app froze")
    item = store.get(rescued)
    assert item.status == "failed" and "froze" in item.error and item.audio_path
    assert pipeline.rescue(np.zeros(16_000, dtype=np.float32), "silence") is None


@pytest.fixture
def app_module(monkeypatch):
    fake_rumps = types.ModuleType("rumps")
    fake_rumps.App = object
    monkeypatch.setitem(sys.modules, "rumps", fake_rumps)
    sys.modules.pop("speech_to_text.app", None)
    import speech_to_text.app as app_module

    yield app_module
    sys.modules.pop("speech_to_text.app", None)


def test_freeze_recovery_saves_the_recording_and_restarts(app_module, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DATA_DIR", tmp_path)
    app = app_module.SpeechToTextApp.__new__(app_module.SpeechToTextApp)
    app.recorder = types.SimpleNamespace(is_recording=True, snapshot=lambda: np.ones(10, dtype=np.float32))
    rescued = []
    app.pipeline = types.SimpleNamespace(rescue=lambda audio, reason: rescued.append(len(audio)) or 7)
    app.meetings = types.SimpleNamespace(current_id=3)
    launched, exits = [], []
    monkeypatch.setattr(app_module.subprocess, "Popen", lambda *a, **k: launched.append(a))
    monkeypatch.setattr(app_module.os, "_exit", exits.append)

    app._recover_from_freeze(31.0)

    assert rescued == [10] and exits == [3] and launched
    note = json.loads((tmp_path / app_module.FREEZE_MARKER).read_text())
    assert note["rescued_dictation"] == 7 and note["meeting"] == 3

    # Next launch: one alert explaining what happened, then the note is gone.
    app._alerts = []
    app._announce_previous_freeze()
    assert len(app._alerts) == 1 and "Recent" in app._alerts[0][1] and "meeting" in app._alerts[0][1]
    assert not (tmp_path / app_module.FREEZE_MARKER).exists()


def test_one_broken_refresh_section_doesnt_stop_the_others(app_module):
    app = app_module.SpeechToTextApp.__new__(app_module.SpeechToTextApp)
    app._ticks, app._refresh_errors, calls = 0, set(), []

    def broken_permissions():
        raise RuntimeError("nope")

    def broken_meetings():
        raise RuntimeError("nope")

    app._check_permissions = broken_permissions
    app._refresh_meeting_ui = broken_meetings
    app._show_pending_alerts = lambda: calls.append("alerts")
    app._refresh_menu_items = lambda: calls.append("menu")
    app._refresh_status = lambda: calls.append("status")
    app._refresh(None)
    app._refresh(None)
    assert calls == ["alerts", "menu", "status"] * 2
    assert len(app._refresh_errors) == 2  # logged once each, not every tick


def test_level_bar_handles_non_finite_rms(app_module):
    assert app_module.level_bar(float("nan")) == app_module.LEVEL_BARS[0]
    assert app_module.level_bar(float("inf")) == app_module.LEVEL_BARS[0]
