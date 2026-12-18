import sys
import types

import numpy as np
import pytest

from speech_to_text.config import DEFAULT_CONFIG_TOML, TranscriptionConfig, load_config, parse_config
from speech_to_text.hotkey import TapDetector, validate_hotkey
from speech_to_text.prompts import CLEANUP_EXAMPLES, cleanup_messages, whisper_prompt
from speech_to_text.recorder import is_silent, resample, trim_silence
from speech_to_text.transcriber import SAMPLE_RATE, Transcriber, resolve_backend

RIGHT_OPTION, RIGHT_OPTION_FLAG, LEFT_SHIFT = 61, 0x40, 56


def test_default_config():
    config = parse_config()
    assert config.hotkey == "right_option"
    assert config.transcription.model == "large-v3-turbo"
    assert config.cleanup.enabled is True
    assert config.transcription.languages == ["en", "pt"]
    assert config.transcription.unload_after_minutes == 15
    assert config.history.enabled and config.history.learn
    assert config.replacements == {}


def test_user_config_overrides_only_what_it_sets():
    config = parse_config(
        'hotkey = "f18"\nbogus = 1\n[cleanup]\nmodel = "gemma3:4b"\nvocabulary = ["Acme"]\n'
        '[replacements]\n"get hub" = "GitHub"\n'
    )
    assert config.hotkey == "f18"
    assert config.cleanup.model == "gemma3:4b"
    assert config.cleanup.ollama_url == "http://localhost:11434"
    assert config.cleanup.vocabulary == ["Acme"]
    assert config.replacements == {"get hub": "GitHub"}


def test_load_config_writes_commented_default(tmp_path):
    path = tmp_path / "config.toml"
    assert load_config(path).hotkey == "right_option"
    assert path.read_text() == DEFAULT_CONFIG_TOML


def test_modifier_tap_alone_toggles():
    d = TapDetector("right_option")
    assert not d.flags_changed(RIGHT_OPTION, RIGHT_OPTION_FLAG)  # press
    assert d.flags_changed(RIGHT_OPTION, 0)  # release -> fire


def test_modifier_used_in_shortcut_does_not_toggle():
    d = TapDetector("right_option")
    d.flags_changed(RIGHT_OPTION, RIGHT_OPTION_FLAG)
    d.key_down(0, autorepeat=False)  # Option+A
    assert not d.flags_changed(RIGHT_OPTION, 0)

    d.flags_changed(RIGHT_OPTION, RIGHT_OPTION_FLAG)
    d.flags_changed(LEFT_SHIFT, RIGHT_OPTION_FLAG | 0x02)  # Option+Shift
    assert not d.flags_changed(RIGHT_OPTION, 0)


def test_left_option_does_not_trigger_right_option():
    d = TapDetector("right_option")
    assert not d.flags_changed(58, 0x20)
    assert not d.flags_changed(58, 0)


def test_function_key_hotkey():
    d = TapDetector("f18")
    assert d.key_down(79, autorepeat=False)
    assert not d.key_down(79, autorepeat=True)
    assert not d.key_down(80, autorepeat=False)


def test_unknown_hotkey():
    with pytest.raises(ValueError):
        validate_hotkey("caps_lock")


def test_whisper_prompt_puts_user_vocabulary_first():
    prompt = whisper_prompt("en", ["Zyxel", "API"])
    assert prompt.index("Zyxel") < prompt.index("JSON")
    assert prompt.count("API") == 1


@pytest.mark.parametrize("vocabulary", [None, [f"fetchUserById{i}" for i in range(60)]])
def test_whisper_prompt_glossary_stays_far_below_whisper_prompt_window(vocabulary):
    # Whisper keeps the last 223 prompt tokens; staying well under that avoids loops on short clips.
    assert len(whisper_prompt("en", vocabulary)) <= 300
    assert len(whisper_prompt("pt", vocabulary)) <= 300


def test_whisper_prompt_language_and_recent_style():
    recent = " ".join(f"palavra{i}" for i in range(100))
    prompt = whisper_prompt("pt", ["Supabase"], recent)
    assert prompt.startswith("Um engenheiro de software")
    assert prompt.endswith("palavra99")
    assert "palavra59" not in prompt  # only the last 40 words
    assert len(prompt.split()) < 200


def test_cleanup_messages_include_learned_profile():
    messages = cleanup_messages(
        "hello",
        language="pt",
        vocabulary=["Supabase"],
        corrections=[("get hub", "GitHub")],
        examples=[("raw words", "Fixed words.")],
    )
    assert len(messages) == 2 + 2 * (len(CLEANUP_EXAMPLES) + 1)
    assert [m["role"] for m in messages[1:3]] == ["user", "assistant"]
    assert "Supabase" in messages[0]["content"] and '"get hub" -> "GitHub"' in messages[0]["content"]
    assert messages[-2]["content"] == "Fixed words."
    assert 'language="Portuguese"' in messages[-1]["content"]


def test_resample_and_silence():
    tone = np.sin(np.linspace(0, 2000, 48_000)).astype(np.float32) * 0.1
    out = resample(tone, 48_000, SAMPLE_RATE)
    assert out.dtype == np.float32 and len(out) == SAMPLE_RATE
    assert not is_silent(out)
    assert is_silent(np.zeros(SAMPLE_RATE, dtype=np.float32))
    assert is_silent(out[:1000])


def test_is_silent_handles_nans_and_quiet_short_word_with_silence():
    assert is_silent(np.full(SAMPLE_RATE, np.nan, dtype=np.float32))
    # A short quiet word (0.4 s) surrounded by 2.5 s of silence shouldn't be dropped as silent.
    t = np.arange(int(0.4 * SAMPLE_RATE)) / SAMPLE_RATE
    quiet_word = (np.sin(2 * np.pi * 220 * t) * 0.005).astype(np.float32)
    padded = np.concatenate([np.zeros(int(1.5 * SAMPLE_RATE), dtype=np.float32), quiet_word,
                             np.zeros(int(1.0 * SAMPLE_RATE), dtype=np.float32)])
    assert not is_silent(padded)


def test_trim_silence_removes_leading_and_trailing_silence_but_keeps_steady_speech():
    t = np.arange(SAMPLE_RATE) / SAMPLE_RATE
    speech = (np.sin(2 * np.pi * 220 * t) * 0.1).astype(np.float32)
    padded = np.concatenate([np.zeros(2 * SAMPLE_RATE, dtype=np.float32), speech,
                             np.zeros(2 * SAMPLE_RATE, dtype=np.float32)])
    trimmed = trim_silence(padded)
    assert 1.4 * SAMPLE_RATE <= len(trimmed) <= 1.8 * SAMPLE_RATE
    # Steady speech with no silence is left untouched.
    assert len(trim_silence(speech)) == len(speech)


class _FakeTranscriber(Transcriber):
    def __init__(self, languages, probabilities, model="large-v3-turbo"):
        super().__init__(TranscriptionConfig(backend="faster-whisper", model=model, languages=languages))
        self._probabilities = probabilities

    def _language_probabilities(self, audio):
        return self._probabilities


def test_language_detection_is_restricted_to_configured_languages():
    audio = np.zeros(SAMPLE_RATE, dtype=np.float32)
    # Whisper thinks it's Galician/Spanish, but among en/pt it's clearly Portuguese.
    probs = {"gl": 0.5, "es": 0.3, "pt": 0.15, "en": 0.05}
    assert _FakeTranscriber(["en", "pt"], probs).detect_language(audio) == "pt"
    assert _FakeTranscriber(["en"], probs).detect_language(audio) == "en"
    assert _FakeTranscriber([], probs).detect_language(audio) == "gl"
    assert _FakeTranscriber(["en", "pt"], probs, model="small.en").detect_language(audio) == "en"


def test_backend_resolution():
    assert resolve_backend("faster-whisper") == "faster-whisper"
    assert resolve_backend("auto") in {"mlx", "faster-whisper"}


def test_set_top_level_value_keeps_the_rest_of_the_file(tmp_path):
    from speech_to_text.config import set_top_level_value

    path = tmp_path / "config.toml"
    path.write_text(DEFAULT_CONFIG_TOML)
    set_top_level_value("hotkey", "fn", path)
    config = load_config(path)
    assert config.hotkey == "fn"
    assert config.transcription.languages == ["en", "pt"]
    assert "Press Esc while recording" in path.read_text()

    path.write_text('[cleanup]\nmodel = "gemma3:4b"\n')
    set_top_level_value("hotkey", "f18", path)
    config = load_config(path)
    assert (config.hotkey, config.cleanup.model) == ("f18", "gemma3:4b")


def _fake_mlx_whisper(monkeypatch, outcomes):
    """outcomes(prompt, kwargs) -> (text, compression_ratio, avg_logprob); returns the calls it saw."""
    calls = []

    def transcribe(audio, *, initial_prompt=None, **kwargs):
        calls.append((initial_prompt, kwargs.get("temperature")))
        text, ratio, logprob = outcomes(initial_prompt, kwargs)
        return {"text": text, "segments": [{"compression_ratio": ratio, "avg_logprob": logprob}]}

    monkeypatch.setitem(sys.modules, "mlx_whisper", types.SimpleNamespace(transcribe=transcribe))
    return calls


def _mlx_transcriber(languages=None):
    return Transcriber(
        TranscriptionConfig(backend="mlx", model="large-v3-turbo", languages=languages or ["en"], unload_after_minutes=0)
    )


def test_a_looping_prompted_pass_is_redone_without_the_prompt(monkeypatch):
    calls = _fake_mlx_whisper(
        monkeypatch,
        lambda prompt, kwargs: ("Glossary, JSON, SQL, SQL, SQL", 17.5, -0.17) if prompt else ("I need a hand.", 1.0, -0.2),
    )
    audio = np.zeros(SAMPLE_RATE, dtype=np.float32)
    assert _mlx_transcriber()._run(audio, "en", "A glossary prompt") == "I need a hand."
    assert calls[0] == ("A glossary prompt", 0.0)
    assert calls[1][0] is None


def test_a_confident_prompted_pass_is_kept(monkeypatch):
    calls = _fake_mlx_whisper(monkeypatch, lambda prompt, kwargs: ("Open the Supabase dashboard.", 1.2, -0.25))
    audio = np.zeros(SAMPLE_RATE, dtype=np.float32)
    assert _mlx_transcriber()._run(audio, "en", "A glossary prompt") == "Open the Supabase dashboard."
    assert len(calls) == 1


def _install_fake_mlx_single_window(monkeypatch, decode_outcomes, lang_probs=None):
    """Install lightweight fakes for mlx + mlx_whisper single-window path."""
    state = {"encoder_calls": 0, "detect_calls": 0, "decode_calls": []}

    class FakeModel:
        is_multilingual = True
        dims = types.SimpleNamespace(n_mels=128, n_text_ctx=448, n_audio_ctx=1500, n_audio_state=1280)

        def encoder(self, mel):
            state["encoder_calls"] += 1
            return np.zeros((1, 1500, 1280), dtype=np.float16)

        def detect_language(self, features):
            state["detect_calls"] += 1
            assert features.shape == (1500, 1280)
            return 0, (lang_probs or {"pt": 0.9, "en": 0.1})

        def decode(self, features, options):
            assert features.shape == (1500, 1280)
            state["decode_calls"].append(options)
            text, ratio, logprob, no_speech = decode_outcomes(options)
            return types.SimpleNamespace(
                text=text, compression_ratio=ratio, avg_logprob=logprob, no_speech_prob=no_speech
            )

    model = FakeModel()
    mlx = types.ModuleType("mlx")
    mlx_core = types.ModuleType("mlx.core")
    mlx_core.float16 = np.float16
    mlx_core.eval = lambda *a, **k: None
    mlx_core.clear_cache = lambda: None
    mlx.core = mlx_core

    mw = types.ModuleType("mlx_whisper")
    mw_audio = types.ModuleType("mlx_whisper.audio")
    mw_audio.N_FRAMES = 3000
    mw_audio.N_SAMPLES = 30 * SAMPLE_RATE
    mw_audio.log_mel_spectrogram = lambda audio, n_mels, padding: np.zeros((3000, n_mels), dtype=np.float32)
    mw_audio.pad_or_trim = lambda mel, length, axis=-2: mel

    mw_decoding = types.ModuleType("mlx_whisper.decoding")

    class DecodingOptions:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    mw_decoding.DecodingOptions = DecodingOptions

    mw_transcribe = types.ModuleType("mlx_whisper.transcribe")
    mw_transcribe.ModelHolder = types.SimpleNamespace(get_model=lambda repo, dtype: model, model=model, model_path=None)

    monkeypatch.setitem(sys.modules, "mlx", mlx)
    monkeypatch.setitem(sys.modules, "mlx.core", mlx_core)
    monkeypatch.setitem(sys.modules, "mlx_whisper", mw)
    monkeypatch.setitem(sys.modules, "mlx_whisper.audio", mw_audio)
    monkeypatch.setitem(sys.modules, "mlx_whisper.decoding", mw_decoding)
    monkeypatch.setitem(sys.modules, "mlx_whisper.transcribe", mw_transcribe)
    return state


def test_mlx_single_window_encodes_once_even_with_language_detection_and_redo(monkeypatch):
    def outcomes(opts):
        if opts.prompt:
            return ("Glossary, API, API, API", 5.0, -0.4, 0.05)  # looped prompted pass
        return ("Beleza, vamos lá.", 1.1, -0.2, 0.05)

    state = _install_fake_mlx_single_window(monkeypatch, outcomes, lang_probs={"pt": 0.85, "en": 0.15})
    transcriber = _mlx_transcriber(languages=["en", "pt"])
    audio = np.ones(2 * SAMPLE_RATE, dtype=np.float32) * 0.1  # 2 s short phrase

    lang, text = transcriber.detect_and_transcribe(audio, lambda l: f"prompt-{l}")
    assert (lang, text) == ("pt", "Beleza, vamos lá.")
    assert state["encoder_calls"] == 1  # encoder ran ONCE for detect_language + prompted + unprompted redo
    assert state["detect_calls"] == 1
    assert len(state["decode_calls"]) == 2
    assert state["decode_calls"][0].without_timestamps is True
    assert state["decode_calls"][0].sample_len == 70  # bounded for a 2 s clip (vs 224)
    assert state["decode_calls"][0].prompt == "prompt-pt"
    assert state["decode_calls"][1].prompt is None


def test_mlx_single_window_returns_empty_immediately_on_no_speech(monkeypatch):
    state = _install_fake_mlx_single_window(
        monkeypatch, lambda opts: ("Thank you.", 1.0, -1.4, 0.85)
    )
    transcriber = _mlx_transcriber(languages=["en"])
    lang, text = transcriber.detect_and_transcribe(np.ones(SAMPLE_RATE, dtype=np.float32) * 0.1, lambda l: "prompt")
    assert (lang, text) == ("en", "")
    assert state["encoder_calls"] == 1
    assert state["detect_calls"] == 0  # single configured language skips detect_language
    assert len(state["decode_calls"]) == 1  # no wasted retries on silence
