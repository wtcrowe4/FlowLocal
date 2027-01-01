"""Choosing a speech engine, and never losing a dictation when one fails.

No model is loaded: fakes stand in for Cohere and Whisper.
"""
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
import pytest

import app
import cohere_stt

SECOND = np.zeros(app.SAMPLE_RATE, dtype=np.float32)


class FakeCohere:
    closed = False

    def __init__(self, text="from cohere", error=None):
        self.text, self.error = text, error

    def transcribe(self, audio):
        if self.error:
            raise self.error
        return self.text

    def close(self):
        self.closed = True


class FakeWhisper:
    """device mimics WhisperModel.model.device; fails on GPU when asked to."""
    made = []
    gpu_load_fails = gpu_run_fails = cpu_run_fails = False

    def __init__(self, name, device, compute_type):
        if device == "cuda" and self.gpu_load_fails:
            raise RuntimeError("no gpu")
        self.model = types.SimpleNamespace(device=device)
        FakeWhisper.made.append(device)

    def transcribe(self, audio, **kw):
        if self.gpu_run_fails and self.model.device == "cuda":
            raise RuntimeError("CUDA out of memory")
        if self.cpu_run_fails and self.model.device == "cpu":
            raise RuntimeError("cpu failed too")
        return iter([types.SimpleNamespace(text=" from whisper ")]), None


@pytest.fixture(autouse=True)
def clean_engine(monkeypatch):
    for name, value in {"model": None, "_cohere": None, "_cohere_name": "",
                        "_engine_problem": "", "WhisperModel": FakeWhisper,
                        "log": lambda m: None, "_log_file": lambda m: None}.items():
        monkeypatch.setattr(app, name, value)
    monkeypatch.setattr(FakeWhisper, "made", [])
    monkeypatch.setitem(app.CFG, "device", "auto")
    events = []
    monkeypatch.setitem(app._listeners, "engine", [events.append])
    return events


def use(monkeypatch, engine, build):
    monkeypatch.setitem(app.CFG, "stt_engine", engine)
    monkeypatch.setattr(cohere_stt, "CohereEngine", build)


def test_shipped_default_is_whisper():
    import json
    example = json.loads((app.CONFIG_PATH.parent / "config.example.json").read_text("utf-8"))
    assert app.DEFAULTS["stt_engine"] == example["stt_engine"] == "whisper"


def test_whisper_never_touches_cohere(monkeypatch):
    use(monkeypatch, "whisper", lambda *a, **k: pytest.fail("cohere was loaded"))
    app.load_model(log=lambda m: None)
    assert app.transcribe(SECOND) == "from whisper"
    assert app.engine_status() == {"engine": "whisper", "problem": ""}


@pytest.mark.parametrize("name", ["cohere-2.0", "cohere-nano"])
def test_cohere_is_used_and_whisper_is_not_loaded(monkeypatch, name, clean_engine):
    asked = []
    use(monkeypatch, name, lambda n, lang, log: asked.append(n) or FakeCohere())
    app.load_model(log=lambda m: None)
    app.warmup(log=lambda m: None)
    want = name
    assert app.transcribe(SECOND) == "from cohere"
    assert asked == [want] and FakeWhisper.made == []
    assert clean_engine == [{"engine": want, "problem": ""}]


def boom(*a, **k):
    raise RuntimeError("weights missing")


@pytest.mark.parametrize("engine,device,why", [
    ("cohere-2.0", "auto", "weights missing"),
    ("cohere-9", "auto", "unknown stt_engine"),
    ("cohere-2.0", "cpu", "needs a GPU"),
])
def test_load_failure_falls_back_and_is_reported(monkeypatch, clean_engine, engine, device, why):
    use(monkeypatch, engine, boom)
    monkeypatch.setitem(app.CFG, "device", device)
    app.load_model(log=lambda m: None)
    assert app.transcribe(SECOND) == "from whisper"
    assert clean_engine[-1]["engine"] == "whisper" and why in clean_engine[-1]["problem"]


def test_missing_packages_fall_back(monkeypatch):
    monkeypatch.setitem(app.CFG, "stt_engine", "cohere-2.0")
    monkeypatch.setitem(sys.modules, "torch", None)  # makes `import torch` raise
    app.load_model(log=lambda m: None)
    assert app.transcribe(SECOND) == "from whisper"
    assert "ModuleNotFoundError" in app.engine_status()["problem"]


def test_failure_mid_dictation_returns_whisper_text_for_the_same_audio(monkeypatch, clean_engine):
    broken = FakeCohere(error=RuntimeError("CUDA out of memory"))
    use(monkeypatch, "cohere-2.0", lambda *a, **k: broken)
    app.load_model(log=lambda m: None)
    assert app.transcribe(SECOND) == "from whisper"
    assert broken.closed, "Cohere must free its VRAM for Whisper"
    assert app.transcribe(SECOND) == "from whisper"
    assert FakeWhisper.made == ["cuda"], "stays on Whisper, loaded once"
    assert "out of memory" in clean_engine[-1]["problem"]


def test_whisper_gpu_failure_retries_on_cpu(monkeypatch):
    monkeypatch.setattr(FakeWhisper, "gpu_run_fails", True)
    app.load_model(log=lambda m: None)
    assert app.transcribe(SECOND) == "from whisper"
    assert FakeWhisper.made == ["cuda", "cpu"]


def test_total_failure_raises_so_the_recording_is_kept(monkeypatch, tmp_path):
    monkeypatch.setattr(FakeWhisper, "gpu_run_fails", True)
    monkeypatch.setattr(FakeWhisper, "cpu_run_fails", True)
    with pytest.raises(RuntimeError):
        app.transcribe(SECOND)
    monkeypatch.setattr(app, "__file__", str(tmp_path / "app.py"))
    app.save_failed_audio(SECOND)
    assert len(list((tmp_path / "recovered").glob("*.wav"))) == 1


def test_recording_during_startup_waits_for_the_engine(monkeypatch):
    import threading
    loading, finish = threading.Event(), threading.Event()

    def slow(*a, **k):
        loading.set()
        finish.wait(5)
        return FakeCohere()
    use(monkeypatch, "cohere-2.0", slow)
    boot = threading.Thread(target=app.load_model, kwargs={"log": lambda m: None})
    boot.start()
    loading.wait(5)
    got = []
    early = threading.Thread(target=lambda: got.append(app.transcribe(SECOND)))
    early.start()
    early.join(0.2)
    assert got == []
    finish.set()
    boot.join(5)
    early.join(5)
    assert got == ["from cohere"] and FakeWhisper.made == []


def test_failed_load_returns_vram(monkeypatch):
    freed = []
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(cuda=types.SimpleNamespace(
        is_available=lambda: True, empty_cache=lambda: freed.append(1))))
    use(monkeypatch, "cohere-2.0", boom)
    app.load_model(log=lambda m: None)
    assert freed


def test_recording_survives_a_mic_that_fails_to_close():
    class DeadStream:
        def stop(self):
            raise OSError("device unplugged")
    rec = app.Recorder()
    rec._stream, rec._chunks = DeadStream(), [SECOND.reshape(-1, 1)]
    assert rec.stop()[0].size == SECOND.size


def test_split_audio_keeps_every_sample_and_cuts_in_silence():
    rate = cohere_stt.SAMPLE_RATE
    audio = np.random.default_rng(0).normal(0, 0.1, 95 * rate).astype(np.float32)
    quiet = (25 * rate, 26 * rate)
    audio[slice(*quiet)] = 0
    parts = cohere_stt.split_audio(audio)
    assert np.array_equal(np.concatenate(parts), audio)
    assert max(map(len, parts)) <= 30 * rate and min(map(len, parts)) > 0
    assert quiet[0] < len(parts[0]) < quiet[1]


def test_split_audio_leaves_short_audio_alone():
    assert [len(p) for p in cohere_stt.split_audio(SECOND)] == [len(SECOND)]


def test_cohere_ignores_a_recording_that_has_barely_started():
    engine = object.__new__(cohere_stt.CohereEngine)
    assert engine.transcribe(np.zeros(0, dtype=np.float32)) == ""


def test_very_short_audio_is_padded_before_the_model_sees_it():
    engine = object.__new__(cohere_stt.CohereEngine)
    seen = []
    engine._piece = lambda audio: seen.append(len(audio)) or "yes"
    assert engine.transcribe(SECOND[:3200]) == "yes"
    assert seen == [cohere_stt.SAMPLE_RATE]


def test_tiny_last_piece_is_padded_too():
    engine = object.__new__(cohere_stt.CohereEngine)
    seen = []
    engine._piece = lambda audio: seen.append(len(audio)) or "x"
    rate = cohere_stt.SAMPLE_RATE
    audio = np.random.default_rng(0).normal(0, 0.1, int(30.1 * rate)).astype(np.float32)
    audio[int(29.2 * rate):] = 0
    engine.transcribe(audio)
    assert len(seen) == 2 and min(seen) >= rate
