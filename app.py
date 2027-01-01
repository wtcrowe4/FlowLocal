"""
FlowLocal - local Wispr Flow clone.
Hold hotkey (or toggle) -> speak -> release -> text typed into active window.
100% local: faster-whisper for STT, optional Ollama for cleanup.
"""

import ctypes
import gc
import json
import os
import queue
import re
import sys
import threading
import time
from difflib import SequenceMatcher
from pathlib import Path

# Workarounds for flaky HuggingFace downloads on Windows (WinError 10054)
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "30")

# ---------------------------------------------------------------- DLL fix
# faster-whisper (ctranslate2) needs cuBLAS/cuDNN DLLs. If installed via
# pip (nvidia-cublas-cu12 / nvidia-cudnn-cu12), register their bin dirs.
def _register_nvidia_dlls():
    if sys.platform != "win32":
        return
    try:
        import site
        found = []
        for sp in site.getsitepackages():
            nvidia = Path(sp) / "nvidia"
            if nvidia.is_dir():
                for bin_dir in nvidia.glob("*/bin"):
                    found.append(str(bin_dir))
                    # add_dll_directory alone is NOT enough: ctranslate2 loads
                    # cublas/cudnn with plain LoadLibrary, which only searches PATH.
                    os.add_dll_directory(str(bin_dir))
        if found:
            os.environ["PATH"] = os.pathsep.join(found) + os.pathsep + os.environ.get("PATH", "")
    except Exception:
        pass

_register_nvidia_dlls()

import numpy as np
import sounddevice as sd
import keyboard
import pyperclip
import requests
import winsound
import pystray
from PIL import Image, ImageDraw
from faster_whisper import WhisperModel

CONFIG_PATH = Path(__file__).parent / "config.json"

# Every setting FlowLocal reads, with the value it falls back to, so a
# config.json only has to carry overrides. Without this merge a config written
# before a feature existed either raised KeyError on a CFG["..."] read or - far
# worse, because it fails silently - let CFG.get(...) hand back a False/empty
# default. That is exactly how the "hey flow" and "send it flow" triggers sat
# inert on a config that predated them, with nothing logged.
# Anything that opens the mic on its own or writes files defaults OFF here;
# config.example.json is where those get switched on deliberately.
DEFAULTS = {
    # input
    "hold_hotkey": "right ctrl",
    "toggle_hotkey": "ctrl+shift+space",
    "ask_hotkey": "ctrl+alt+space",
    "recording_mode": "dictate",
    # voice triggers
    "wake_trigger_enabled": False,
    "wake_trigger_phrase": "hey flow",
    "wake_check_interval_sec": 1.0,
    "wake_audio_window_sec": 3,
    "wake_debug": False,
    "wake_rms_threshold": 0.004,
    "submit_trigger_enabled": False,
    "submit_trigger_phrase": "send it flow",
    "voice_submit_trigger_enabled": True,
    "voice_submit_check_interval_sec": 1.5,
    "voice_submit_audio_window_sec": 8,
    # transcription
    # whisper | cohere-2.0 | cohere-nano. The Cohere engines need a GPU and
    # requirements-cohere.txt, and ignore vocab.txt (see README).
    "stt_engine": "whisper",
    "whisper_model": "distil-large-v3",
    "device": "auto",
    "language": "en",
    "beam_size": 3,
    "sample_rate": 16000,
    "min_recording_sec": 0.3,
    "max_recording_sec": 300,
    # cleanup
    "cleanup_enabled": True,
    "ollama_url": "http://localhost:11434",
    # flowlocal-cleanup (llama3.2 3B) and -8b were pruned 2026-08-04 after
    # benchmarking worst; defaulting to a model that no longer exists would
    # fail every cleanup call on a config that omits this key.
    "ollama_model": "flowlocal-cleanup-1b",
    "ollama_timeout_sec": 15,
    "cleanup_skip_when_clean": True,
    # Keep the cleanup model resident so the first dictation after an idle
    # stretch doesn't pay Ollama's load cost. The heartbeat interval must stay
    # comfortably under the TTL or the model unloads between beats.
    # Audio capture mic, matched by name substring. Distinct from "device"
    # above, which is Whisper's compute device (auto/cuda/cpu).
    "input_device": "auto",
    # Below this RMS the capture is treated as a dead mic, not as silence.
    # Measured on this hardware: a gated-off wireless headset reads 0.000015,
    # ordinary room tone sits near 0.001, speech at 0.008-0.015. 0.0001 is an
    # order of magnitude clear of both floors.
    "mic_silence_rms": 0.0001,
    # Beep length. The tone no longer has to outlast device wake-up on its
    # own - beep_wake_lead_ms below covers that - so this is purely how long
    # the tone sounds.
    "beep_ms": 250,
    # Hold the output sink awake with an endless silent stream so beeps
    # play instantly. Without it an idle sink (monitor HDMI audio, wireless
    # headset RF link) powers down and swallows the first second or so of
    # anything played. Costs one silent 48kHz mono stream of CPU (~nothing)
    # and keeps a wireless headset's link up if one is the output - turn
    # off there if battery matters more than the first beep.
    "output_keepalive": True,
    # Fallback when the keep-alive is disabled or failed: silence baked
    # ahead of each sound so the audible part lands on an awake sink. Even
    # 1000ms was not always enough for the Odyssey G95SC over NVIDIA HDMI,
    # and it makes every beep feel laggy - hence the keep-alive above.
    # Ignored (0 lead) while the keep-alive stream is running.
    "beep_wake_lead_ms": 1000,
    # Which file from sounds/ plays for each event. Any *.wav dropped into
    # that folder shows up in the HUD dropdowns automatically.
    "beep_sound_start": "maximize_008.wav",
    "beep_sound_stop": "minimize_008.wav",
    "beep_sound_error": "error_008.wav",
    # ask-mode recording start - distinct from dictate so the mode is
    # audible without looking at the pill
    "beep_sound_ask": "question_001.wav",
    # the mic gated off mid-capture (the wireless headset failure mode) -
    # deliberately harsh: it means "power-cycle the headset"
    "beep_sound_micdead": "glitch_001.wav",
    # the voice submit phrase was heard - replaces the stop sound for that
    # stop so the two never overlap
    "beep_sound_submit": "confirmation_001.wav",
    # Beep output, matched by name substring like input_device. "auto" means
    # the system default output - here the monitor over NVIDIA HDMI, which is
    # where the user normally listens (headset is worn only sometimes; its
    # mic is used regardless). Pin to e.g. "AWPRO H Wireless Game" to route
    # feedback to the headset instead.
    "output_device": "auto",
    # Seconds the mic stays open after the key is released. The last word is
    # still being finished as the user lets go, so stopping immediately clips
    # it. Raise if dictation is losing its tail.
    "tail_capture_sec": 0.5,
    "cleanup_pin_enabled": True,
    "cleanup_pin_interval_sec": 30,
    "cleanup_pin_ttl_sec": 60,
    # ask mode
    "rag_urls": [],
    "rag_k": 5,
    "ask_model": "llama3.1:8b",
    "ask_timeout_sec": 30,
    # feedback
    "beep_feedback": True,
    "restore_clipboard": True,
    "tts_enabled": False,
    "tts_url": "http://127.0.0.1:8123/speak",
    "tts_max_chars": 1500,
    "tts_timeout_sec": 60,
    # opt-in side effects
    "vault_append_enabled": False,
    "vault_append_path": "",
    "save_training_data": False,
    # window chrome. pill_x/pill_y are deliberately absent - gui_web derives a
    # screen-aware position when they are unset, which a fixed default would
    # override and park the pill off a differently-sized monitor.
    "window_alpha": 1.0,
    "pill_alpha": 1.0,
    "acrylic": False,
}

_user_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
CFG = {**DEFAULTS, **_user_cfg}
CFG["stt_engine"] = str(CFG["stt_engine"] or "whisper").strip().lower()
# Surfaced by setup_hotkeys() once log() exists, so config drift is visible
# instead of silently degrading a feature.
_CFG_DEFAULTED = sorted(k for k in DEFAULTS if k not in _user_cfg)

SAMPLE_RATE = CFG["sample_rate"]

# ---------------------------------------------------------------- logging
# print() CRASHES under pythonw (no stdout) - always use log() instead.
LOG_PATH = Path(__file__).parent / "flowlocal.log"


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

# ---------------------------------------------------------------- state
class State:
    IDLE = "idle"
    RECORDING = "recording"
    PROCESSING = "processing"

_state = State.IDLE
_state_lock = threading.Lock()
_tray_icon = None

# Event hooks so a GUI can subscribe: on_event("state", fn) / on_event("transcript", fn)
_listeners = {"state": [], "transcript": [], "engine": []}


def on_event(kind, fn):
    _listeners[kind].append(fn)


def _emit(kind, *args):
    for fn in _listeners[kind]:
        try:
            fn(*args)
        except Exception:
            pass


def set_state(new):
    global _state
    with _state_lock:
        _state = new
    if _tray_icon:
        _tray_icon.icon = _make_icon(new)
        _tray_icon.title = f"FlowLocal - {new}"
    _emit("state", new)


def get_state():
    with _state_lock:
        return _state


# ---------------------------------------------------------------- audio
def _resolve_input_device():
    """Index of the configured input mic, or None to accept PortAudio's default.

    Pinned by NAME, never by index. Indices renumber whenever Windows gains or
    loses an audio endpoint - switching output to the monitor speakers is
    enough - and PortAudio caches its device table at import (see the retry in
    Recorder.start). A stale index is the dangerous case: it opens without
    error and records digital silence, so nothing raises and no handler fires.
    Whisper then returns '' from a full-length buffer and the dictation is
    simply lost. Matching on the device name survives all of that.
    """
    # NOTE: "input_device", NOT "device". CFG["device"] is faster-whisper's
    # compute device (auto/cuda/cpu) - overloading it silently drops Whisper to
    # CPU int8 and turns a 0.1s transcription into 10s.
    want = str(CFG.get("input_device", "auto") or "auto").strip()
    if want.lower() in ("auto", "default", ""):
        return None
    for attempt in (0, 1):
        for i, dev in enumerate(sd.query_devices()):
            if dev["max_input_channels"] > 0 and want.lower() in dev["name"].lower():
                return i
        if attempt == 0:
            # Not in the cached table - the mic may have been asleep or absent
            # when PortAudio enumerated at import. Re-enumerate once, then look
            # again before giving up.
            _reset_portaudio()
    log(f"input device {want!r} not found - falling back to system default")
    return None


class Recorder:
    def __init__(self):
        self._chunks = []
        self._stream = None
        self._lock = threading.Lock()
        self._started_at = 0.0
        import collections
        self.levels = collections.deque(maxlen=64)  # live RMS for GUI waveform

    def _callback(self, indata, frames, t, status):
        with self._lock:
            self._chunks.append(indata.copy())
        self.levels.append(float(np.sqrt((indata ** 2).mean())))

    def _open(self):
        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            device=_resolve_input_device(),
            callback=self._callback,
        )
        self._stream.start()

    def start(self):
        with self._lock:
            self._chunks = []
        self._started_at = time.time()
        try:
            self._open()
        except Exception as e:
            # PortAudio enumerates devices once at import. A default mic that was
            # off at launch (e.g. wireless headset asleep) leaves a stale table and
            # fails with "Error querying device -1" forever. Re-enumerate and retry
            # so the mic recovers on the next keypress instead of needing a restart.
            log(f"Mic open failed ({e}); re-enumerating PortAudio and retrying")
            _reset_portaudio()
            self._open()

    def stop(self):
        if self._stream:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception as e:
                # e.g. the headset dropped out - what it recorded still counts
                log(f"mic close failed: {e}")
            self._stream = None
        with self._lock:
            if not self._chunks:
                return np.zeros(0, dtype=np.float32), 0.0
            audio = np.concatenate(self._chunks).flatten()
            self._chunks = []
        return audio, time.time() - self._started_at

    def snapshot(self, max_seconds: float) -> np.ndarray:
        """Return a recent audio copy without interrupting active recording."""
        with self._lock:
            if not self._chunks:
                return np.zeros(0, dtype=np.float32)
            audio = np.concatenate(self._chunks).flatten()
        max_samples = int(max_seconds * SAMPLE_RATE)
        return audio[-max_samples:] if max_samples > 0 else audio


recorder = Recorder()


class WakeListener:
    """Keep a short idle audio buffer for local voice-trigger recognition."""
    def __init__(self):
        self._chunks = []
        self._stream = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def _callback(self, indata, frames, t, status):
        with self._lock:
            self._chunks.append(indata.copy())
            max_chunks = int(CFG.get("wake_audio_window_sec", 3) * SAMPLE_RATE / frames) + 1
            if len(self._chunks) > max_chunks:
                del self._chunks[:-max_chunks]

    def snapshot(self) -> np.ndarray:
        with self._lock:
            if not self._chunks:
                return np.zeros(0, dtype=np.float32)
            return np.concatenate(self._chunks).flatten()

    def start(self):
        if (not CFG.get("wake_trigger_enabled", False) or self._stream
                or get_state() != State.IDLE):
            return
        with self._lock:
            self._chunks = []
        self._stop.clear()
        try:
            self._stream = sd.InputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                device=_resolve_input_device(),
                callback=self._callback,
            )
            self._stream.start()
            self._thread = threading.Thread(target=self._monitor, daemon=True)
            self._thread.start()
            log(f"Wake trigger listening for {CFG.get('wake_trigger_phrase', 'hey flow')!r}")
        except Exception as e:
            self.stop()
            log(f"Wake trigger unavailable: {e}")

    def stop(self):
        self._stop.set()
        stream, self._stream = self._stream, None
        if stream:
            try:
                stream.stop()
                stream.close()
            except Exception as e:
                log(f"Wake trigger stream close failed: {e}")

    def _monitor(self):
        interval = CFG.get("wake_check_interval_sec", 1.0)
        # wake_debug logs every cycle: how much audio the idle stream holds, its
        # level, and what Whisper made of it. Without it a wake miss is totally
        # silent - there is no way to tell a dead mic stream from a mis-heard
        # phrase from a listener that never ran.
        debug = CFG.get("wake_debug", False)
        while not self._stop.wait(interval):
            if get_state() != State.IDLE:
                return
            if tts_is_speaking():
                if debug:
                    log("wake: skipped (tts speaking)")
                continue
            try:
                audio = self.snapshot()
                rms = float(np.sqrt(np.mean(np.square(audio)))) if audio.size else 0.0
                # Gate on loudness before spending a Whisper pass. Running the
                # model every idle second pinned the GPU continuously, and a
                # machine that busy stops scheduling the keyboard hook thread
                # inside its ~300ms deadline - so Windows evicted the hook and
                # every hotkey died. It also made Whisper hallucinate ("Thank
                # you.") out of room tone, which is a false trigger waiting to
                # happen. Measured: speech sits at 0.008-0.015, silence <0.001.
                if rms < CFG.get("wake_rms_threshold", 0.004):
                    if debug:
                        log(f"wake: {audio.size / SAMPLE_RATE:4.1f}s "
                            f"rms={rms:.4f} - below threshold, not transcribed")
                    continue
                partial = transcribe(audio)
                if debug:
                    log(f"wake: {audio.size / SAMPLE_RATE:4.1f}s rms={rms:.4f} "
                        f"-> {partial!r}")
                if has_wake_trigger(partial):
                    log(f"wake trigger heard: {partial!r}")
                    start_recording()
                    return
            except Exception as e:
                log(f"wake trigger monitor skipped: {e}")


wake_listener = WakeListener()

# ---------------------------------------------------------------- speech engine
STT_ENGINES = ("whisper", "cohere-2.0", "cohere-nano")
model = None  # Whisper. With a Cohere engine active it loads only if Cohere fails.
_cohere = None
_cohere_name = ""
_engine_problem = ""
_log_file = log  # load_model's `log` parameter may point at the HUD instead
_transcribe_lock = threading.Lock()


def active_engine():
    """Name of the engine doing the transcribing right now."""
    return _cohere_name if _cohere is not None else "whisper"


def engine_status():
    """What the HUD shows: the engine in use, and why if it is not the chosen one."""
    loading = model is None and _cohere is None
    return {"engine": "loading" if loading else active_engine(), "problem": _engine_problem}


def _fall_back_to_whisper(reason):
    """Drop Cohere for the rest of this session. Staying on Whisper, rather than
    retrying Cohere each time, keeps every later dictation fast."""
    global _cohere, _engine_problem
    broken, _cohere = _cohere, None
    if broken is not None:
        try:
            broken.close()
        except Exception as e:
            log(f"{_cohere_name} unload failed: {e}")
    del broken
    # Also needed when Cohere failed halfway through loading: torch holds on to
    # freed VRAM until told otherwise, and Whisper is about to want it.
    gc.collect()
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()
    _engine_problem = f"{_cohere_name} failed: {reason}"
    log(f"{_engine_problem} - using Whisper until restart")
    _emit("engine", engine_status())


def load_model(log=log):
    """Load the configured speech engine. Call once at startup (GUI calls this in a thread)."""
    # Hold the lock so a recording started from the pill during startup waits
    # for this engine instead of loading a second one.
    with _transcribe_lock:
        _load_engine(log)


def _load_engine(log):
    global _cohere, _cohere_name
    if model is not None or _cohere is not None:
        return
    want = CFG["stt_engine"]
    if want != "whisper":
        _cohere_name = want
        reason = None
        try:
            if want not in STT_ENGINES:
                raise ValueError(f"unknown stt_engine, use one of {', '.join(STT_ENGINES)}")
            if CFG["device"] == "cpu":
                raise RuntimeError("needs a GPU, and device is set to cpu")
            log(f"Loading {want} (first run downloads it, please wait)...")
            import cohere_stt
            _cohere = cohere_stt.CohereEngine(want, CFG["language"], log=log)
        except Exception as e:
            # Only the text leaves this block: the exception keeps the half-built
            # model, and its VRAM, alive for as long as it is referenced.
            reason = f"{type(e).__name__}: {e}"
        if reason is None:
            _log_file(f"Model '{want}' loaded on GPU.")
            _emit("engine", engine_status())
            return
        _fall_back_to_whisper(reason)
    _load_whisper(log)
    _emit("engine", engine_status())


def _load_whisper(log=log, cpu=False):
    global model
    log("Loading Whisper model (first run downloads it, please wait)...")
    _device = CFG["device"]
    if _device in ("auto", "cuda") and not cpu:
        try:
            model = WhisperModel(CFG["whisper_model"], device="cuda", compute_type="float16")
            log(f"Model '{CFG['whisper_model']}' loaded on GPU.")
            return
        except Exception as e:
            log(f"GPU load failed ({e}); falling back to CPU.")
    model = WhisperModel(CFG["whisper_model"], device="cpu", compute_type="int8")
    log(f"Model '{CFG['whisper_model']}' loaded on CPU (int8).")


def warmup(log=log):
    """Dummy transcription so the first real dictation isn't slow (CUDA kernel warmup)."""
    if _cohere is not None:
        return  # CohereEngine warms itself up while loading
    try:
        t0 = time.time()
        list(model.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), beam_size=1)[0])
        log(f"warmup done in {time.time()-t0:.1f}s")
    except Exception as e:
        log(f"warmup failed: {e}")


# ---------------------------------------------------------------- vocabulary
VOCAB_PATH = Path(__file__).parent / "vocab.txt"
_vocab_cache = {"mtime": 0.0, "words": []}


def get_vocab():
    """Custom terms from vocab.txt, reloaded automatically when the file changes."""
    try:
        m = VOCAB_PATH.stat().st_mtime
        if m != _vocab_cache["mtime"]:
            words = [w.strip() for w in VOCAB_PATH.read_text(encoding="utf-8").splitlines()
                     if w.strip() and not w.strip().startswith("#")]
            _vocab_cache.update(mtime=m, words=words)
            log(f"vocab loaded: {len(words)} terms")
    except FileNotFoundError:
        _vocab_cache["words"] = []
    return _vocab_cache["words"]


def transcribe(audio: np.ndarray) -> str:
    """Speech to text with the active engine. Every caller comes through here:
    dictation, ask mode, the wake phrase and the voice submit monitor."""
    with _transcribe_lock:
        if _cohere is not None:
            try:
                return _cohere.transcribe(audio)
            except Exception as e:
                reason = f"{type(e).__name__}: {e}"
            # Outside the except block so the failed call's tensors are freed
            # before Whisper needs the VRAM.
            _fall_back_to_whisper(reason)
        if model is None:
            _load_whisper()
        try:
            return _transcribe_whisper(audio)
        except Exception as e:
            if model.model.device != "cuda":
                raise
            log(f"Whisper failed on GPU ({type(e).__name__}: {e}); retrying on CPU")
        _load_whisper(cpu=True)
        return _transcribe_whisper(audio)


def _transcribe_whisper(audio: np.ndarray) -> str:
    vocab = get_vocab()
    segments, _info = model.transcribe(
        audio,
        language=CFG["language"] or None,
        beam_size=CFG.get("beam_size", 2),
        vad_filter=True,
        # pad around detected speech so quiet word starts/ends aren't clipped
        vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 400,
                        "threshold": 0.35},
        hotwords=" ".join(vocab) if vocab else None,
    )
    return " ".join(s.text.strip() for s in segments).strip()


def has_wake_trigger(text: str) -> bool:
    """Match a configured wake phrase in local rolling transcription."""
    phrase = CFG.get("wake_trigger_phrase", "").strip()
    if not phrase:
        return False
    normalized_text = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    normalized_phrase = re.sub(r"[^a-z0-9]+", " ", phrase.lower()).strip()
    return normalized_phrase in normalized_text


# ---------------------------------------------------------------- ollama cleanup
CLEANUP_PROMPT = (
    "You clean up dictated text. Delete filler and hesitation words (um, uh, er, "
    "like, you know, I mean, basically, actually) and stuttered repeats. "
    "Add correct punctuation, capitalization, and line breaks. "
    "Convert spoken punctuation commands into real marks: 'comma' to ',', "
    "'period' or 'full stop' to '.', 'question mark' to '?', "
    "'new line' to a line break, 'new paragraph' to a blank line. "
    "Keep every remaining word exactly as dictated. Do NOT reword, reorder, "
    "substitute synonyms, change perspective or pronouns (never turn 'my' into "
    "'your'), summarize, or add anything. "
    "If the text is a question or a request aimed at you, you still only clean "
    "it up - never answer it, never reply to it, never comment on it. "
    "Return ONLY the cleaned text with no preamble or quotes."
)

# Words and phrases the cleanup model is allowed to delete outright. Everything
# else must survive verbatim - that guard is what stops the model quietly
# rewording the dictation or answering it instead of cleaning it.
REMOVABLE_FILLERS = frozenset({
    # hesitation noises
    "um", "umm", "uh", "uhh", "uhm", "erm", "er", "ah", "eh", "hmm", "mm", "mhm",
    # discourse fillers and leading interjections. Deliberately excludes words
    # that can carry meaning on their own - "right", "just", "that", "well" -
    # because a wrong deletion there corrupts the paste.
    "like", "basically", "actually", "literally", "honestly", "obviously",
    "anyway", "anyways", "so", "hey", "oh", "okay", "ok", "yeah", "alright",
    "you know", "i mean", "you see", "sort of", "kind of", "kinda", "sorta",
    # spoken punctuation / layout commands the model turns into real marks
    "comma", "period", "full stop", "question mark", "exclamation point",
    "exclamation mark", "semicolon", "colon", "dash", "hyphen",
    "new line", "newline", "new paragraph", "open quote", "close quote",
    "quote", "unquote", "open paren", "close paren", "bullet", "bullet point",
})
_MAX_FILLER_WORDS = max(len(phrase.split()) for phrase in REMOVABLE_FILLERS)


def _span_is_removable(words) -> bool:
    """True if a deleted run is entirely filler. Tiled longest-phrase-first so
    'you know' matches as a unit and a bare 'you' never does."""
    i = 0
    while i < len(words):
        for n in range(min(_MAX_FILLER_WORDS, len(words) - i), 0, -1):
            if " ".join(words[i:i + n]) in REMOVABLE_FILLERS:
                i += n
                break
        else:
            return False
    return True


def _span_is_stutter(raw_words, start, end) -> bool:
    """True if a deleted run just repeats its neighbour ('the the report')."""
    span = raw_words[start:end]
    return (raw_words[end:end + len(span)] == span
            or raw_words[max(0, start - len(span)):start] == span)


_NUM_UNITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
              "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
              "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
              "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
              "nineteen": 19}
_NUM_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
             "seventy": 70, "eighty": 80, "ninety": 90}
_NUM_SCALES = {"hundred": 100, "thousand": 1000, "million": 1000000}


def _fold_numbers(words):
    """Collapse spoken number runs into digits so 'thirty six' compares equal to
    '36'. Applied to both sides, so it only has to be consistent, not correct -
    dictation says sizes out loud and the model writes them as numerals."""
    out, i, n = [], 0, len(words)
    while i < n:
        if words[i] not in _NUM_UNITS and words[i] not in _NUM_TENS:
            out.append(words[i])
            i += 1
            continue
        total = current = 0
        while i < n:
            word = words[i]
            if word in _NUM_UNITS:
                current += _NUM_UNITS[word]
            elif word in _NUM_TENS:
                current += _NUM_TENS[word]
            elif word in _NUM_SCALES:
                scale = _NUM_SCALES[word]
                if scale == 100:
                    current = max(current, 1) * 100
                else:
                    total += max(current, 1) * scale
                    current = 0
            elif (word == "and" and i + 1 < n
                  and (words[i + 1] in _NUM_UNITS or words[i + 1] in _NUM_TENS)):
                pass  # "one hundred and twenty"
            else:
                break
            i += 1
        out.append(str(total + current))
    return out


def _word_is_stutter_drop(raw_words, i, start, end) -> bool:
    """True if raw_words[i] duplicates an adjacent copy that SURVIVES this
    deletion (lies outside [start, end)). Requiring a surviving twin stops
    'the the' collapsing to nothing."""
    word = raw_words[i]
    if i + 1 < len(raw_words) and raw_words[i + 1] == word and i + 1 >= end:
        return True
    if i - 1 >= 0 and raw_words[i - 1] == word and i - 1 < start:
        return True
    return False


def _span_is_droppable(raw_words, start, end) -> bool:
    """True if every word in a deleted run is individually droppable - filler
    phrase or stutter repeat. SequenceMatcher merges adjacent deletions into a
    single opcode, so a run like ['uh', 'the'] is neither wholly filler nor
    wholly stutter and both whole-span predicates reject it. Walk it instead,
    longest-filler-phrase first so 'you know' still matches as a unit."""
    i = start
    while i < end:
        for n in range(min(_MAX_FILLER_WORDS, end - i), 0, -1):
            if " ".join(raw_words[i:i + n]) in REMOVABLE_FILLERS:
                i += n
                break
        else:
            if not _word_is_stutter_drop(raw_words, i, start, end):
                return False
            i += 1
    return True


def is_cleanup_preserving(raw: str, cleaned: str) -> bool:
    """Allow punctuation, filler removal, and stutter removal - but never word
    substitutions, reordering, or additions."""
    raw_words = _fold_numbers(re.findall(r"[a-z0-9]+", raw.lower()))
    cleaned_words = _fold_numbers(re.findall(r"[a-z0-9]+", cleaned.lower()))
    matcher = SequenceMatcher(None, raw_words, cleaned_words, autojunk=False)

    for tag, raw_start, raw_end, _, _ in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "delete" and (_span_is_removable(raw_words[raw_start:raw_end])
                                or _span_is_stutter(raw_words, raw_start, raw_end)
                                or _span_is_droppable(raw_words, raw_start, raw_end)):
            continue
        return False
    return True


_SPOKEN_PUNCT_CUES = ("comma", "period", "full stop", "question mark",
                      "new line", "new paragraph", "exclamation")

# A long stretch carrying no internal punctuation is where dictated commas go
# missing. Generous on purpose - plenty of correct sentences are punctuation
# free, and this only decides whether to spend one model call.
_MAX_UNPUNCTUATED_RUN = 20


def needs_cleaning(raw: str) -> bool:
    """True when the text plausibly has something to clean.

    Deliberately biased toward True: a false positive costs one model call,
    a false negative silently ships uncleaned text. Already-clean text is
    exactly where a small cleanup model does damage, because with nothing to
    strip it starts answering the dictation instead of returning it.

    Measured against dataset/ (35 real samples, 2026-08-05): 19 skipped, 16
    sent to the model - filler 5, stutter 4, lowercase-start 5, long-run 1,
    no-terminal-punct 1. The lowercase-start and long-run rules are what the
    2026-08-05 widening added; together they recovered 6 samples that the
    terminal-punctuation check alone had waved through uncleaned."""
    if not raw or not raw.strip():
        return False
    words = re.findall(r"[a-z0-9]+", raw.lower())
    if not words:
        return False
    # Filler phrases, longest first so 'you know' matches as a unit.
    for i in range(len(words)):
        for n in range(min(_MAX_FILLER_WORDS, len(words) - i), 0, -1):
            if " ".join(words[i:i + n]) in REMOVABLE_FILLERS:
                return True
    # Stutter: an immediately repeated word.
    if any(words[i] == words[i + 1] for i in range(len(words) - 1)):
        return True
    # Spoken punctuation commands still need converting to real marks.
    joined = " ".join(words)
    if any(cue in joined for cue in _SPOKEN_PUNCT_CUES):
        return True
    stripped = raw.strip()
    # Anything reaching here has no fillers, no stutters and no spoken cues -
    # the checks below are what is left to catch, and they are the reason the
    # gate does not simply trust terminal punctuation.
    #
    # A lowercase sentence opening means Whisper never capitalized it.
    first_alpha = next((c for c in stripped if c.isalpha()), "")
    if first_alpha.islower():
        return True
    # A bare lowercase 'i' is always a capitalization miss.
    if re.search(r"\bi\b", stripped):
        return True
    # A long unpunctuated run is almost always missing commas.
    if any(len(run.split()) > _MAX_UNPUNCTUATED_RUN
           for run in re.split(r"[,.;:!?\n]", stripped)):
        return True
    # No terminal punctuation is the usual sign Whisper left it raw.
    return stripped[-1] not in ".!?"


def cleanup(text: str) -> str:
    if not CFG["cleanup_enabled"] or not text:
        return text
    if CFG.get("cleanup_skip_when_clean", True) and not needs_cleaning(text):
        log("cleanup skipped: nothing to clean")
        return text
    # Send the contract with every request so it remains authoritative even
    # when an older custom Ollama model has a stale baked-in system prompt.
    msgs = [{"role": "system", "content": CLEANUP_PROMPT}]
    msgs.append({"role": "user", "content": text})
    try:
        r = requests.post(
            f"{CFG['ollama_url']}/api/chat",
            json={
                "model": CFG["ollama_model"],
                "messages": msgs,
                "stream": False,
                "options": {"temperature": 0.1},
            },
            timeout=CFG["ollama_timeout_sec"],
        )
        r.raise_for_status()
        cleaned = r.json()["message"]["content"].strip()
        # Preserve dictation if the model begins answering instead of cleaning.
        if (cleaned and 0.3 < len(cleaned) / max(len(text), 1) < 3.0
                and is_cleanup_preserving(text, cleaned)):
            return cleaned
        log("cleanup rejected non-preserving model output")
    except Exception as e:
        log(f"Ollama cleanup skipped: {e}")
    return text


# ---------------------------------------------------------------- model pin
# Ollama evicts a model once its keep_alive TTL lapses, so the first dictation
# after an idle stretch pays the load cost all over again. A heartbeat that
# refreshes a rolling TTL keeps the cleanup model resident - cheap at 815 MB
# for the 1B, deliberate at ~6 GB if the gemma quality tier is selected.
#
# Every FlowLocal exit path calls os._exit(0), which bypasses atexit, so the
# release has to be wired into each of them by hand.
_pin_stop = threading.Event()
_pin_thread = None


def _pin_request(keep_alive, timeout):
    """Load or release the cleanup model. Posting no prompt makes Ollama apply
    keep_alive without generating anything."""
    r = requests.post(
        f"{CFG['ollama_url']}/api/generate",
        json={"model": CFG["ollama_model"], "keep_alive": keep_alive},
        timeout=timeout,
    )
    r.raise_for_status()


def _pin_heartbeat():
    interval = CFG["cleanup_pin_interval_sec"]
    ttl = f"{CFG['cleanup_pin_ttl_sec']}s"
    announce = True
    while not _pin_stop.is_set():
        try:
            _pin_request(ttl, CFG["ollama_timeout_sec"])
            if announce:
                log(f"cleanup model pinned: {CFG['ollama_model']} (ttl {ttl})")
                announce = False
        except Exception as e:
            # Ollama down, or the model was never pulled. Keep beating rather
            # than giving up - cleanup() already degrades to raw whisper, and
            # Ollama usually comes back. Re-announce when it does.
            log(f"cleanup pin heartbeat failed: {e}")
            announce = True
        _pin_stop.wait(interval)


def start_model_pin():
    if not (CFG["cleanup_enabled"] and CFG["cleanup_pin_enabled"]):
        return
    global _pin_thread
    if _pin_thread is not None and _pin_thread.is_alive():
        return
    _pin_stop.clear()
    _pin_thread = threading.Thread(target=_pin_heartbeat, daemon=True)
    _pin_thread.start()


def release_model_pin():
    """Drop the cleanup model on quit so it stops holding VRAM once FlowLocal is
    gone. Wired into every real exit path - but NOT into the duplicate-instance
    guard, which must leave the already-running instance's model alone."""
    _pin_stop.set()
    if not (CFG["cleanup_enabled"] and CFG["cleanup_pin_enabled"]):
        return
    try:
        _pin_request(0, 5)
        log("cleanup model released")
    except Exception as e:
        log(f"cleanup model release failed: {e}")


# ---------------------------------------------------------------- integrations
def append_to_vault(text: str):
    """Opt-in: append transcript to Obsidian vault so personal-rag indexes it."""
    if not CFG.get("vault_append_enabled") or not text:
        return
    try:
        p = Path(CFG["vault_append_path"])
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"- **{time.strftime('%Y-%m-%d %H:%M')}** {text}\n")
        log("vault: appended")
    except Exception as e:
        log(f"vault append failed: {e}")


def save_training_pair(audio: np.ndarray, raw_text: str):
    """Opt-in: save wav + raw transcript pairs to dataset/ for future fine-tuning.

    Returns the timestamp stamp so save_cleanup_pair() can file the cleaned
    text against the same dictation, or None when saving is off or failed."""
    if not CFG.get("save_training_data") or not raw_text:
        return None
    try:
        import wave
        ddir = Path(__file__).parent / "dataset"
        ddir.mkdir(exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        with wave.open(str(ddir / f"{ts}.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
        (ddir / f"{ts}.txt").write_text(raw_text, encoding="utf-8")
        log(f"dataset: saved pair {ts}")
        return ts
    except Exception as e:
        log(f"dataset save failed: {e}")
        return None


def save_failed_audio(audio: np.ndarray):
    """Every engine failed: keep the recording so the words are not lost."""
    try:
        import wave
        folder = Path(__file__).parent / "recovered"
        folder.mkdir(exist_ok=True)
        path = folder / f"{time.strftime('%Y%m%d_%H%M%S')}.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
        log(f"transcription failed, recording kept: {path}")
    except Exception as e:
        log(f"could not keep the failed recording: {e}")


def save_cleanup_pair(stamp, raw_text: str, cleaned_text: str):
    """Opt-in: record what cleanup actually did, as a real training pair.

    The .txt written above is whisper's raw output - the INPUT half of a cleanup
    pair. Until this existed the OUTPUT half only ever reached the Obsidian
    vault, unlinked from its source, so `dataset/` could train ASR but never
    cleanup. These files are the genuine article: real dictation, the real
    model, the shipped guard's verdict. They beat anything a teacher model
    generates after the fact, and they accumulate for free while you dictate.

    `changed=false` rows matter as much as the rest - a cleanup model's hardest
    lesson is returning already-clean text untouched."""
    if not (CFG.get("save_training_data") and stamp) or not raw_text:
        return
    try:
        ddir = Path(__file__).parent / "dataset"
        rec = {
            "raw": raw_text,
            "cleaned": cleaned_text,
            "model": CFG["ollama_model"],
            "stt": active_engine(),
            "changed": cleaned_text.strip() != raw_text.strip(),
            "gated_out": not needs_cleaning(raw_text),
        }
        (ddir / f"{stamp}.cleanup.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        log(f"dataset cleanup-pair save failed: {e}")


# ---------------------------------------------------------------- ask mode (personal-rag)
def rag_query(q: str):
    """POST the raw question to personal-rag. Tries localhost, then tailnet IPs."""
    for base in CFG.get("rag_urls", []):
        try:
            r = requests.post(base.rstrip("/") + "/query",
                              json={"query": q, "k": CFG.get("rag_k", 5)}, timeout=6)
            r.raise_for_status()
            return r.json().get("results", [])
        except Exception as e:
            log(f"rag: {base} failed: {e}")
    return None


def ask_rag(q: str) -> str:
    """Dictated question -> personal-rag chunks -> local LLM answer."""
    results = rag_query(q)
    if results is None:
        return "[FlowLocal] personal-rag unreachable - is `uv run rag serve` running?"
    chunks = [c for c in results if c.get("score", 0) >= 0.4]
    if not chunks:
        return "[FlowLocal] no relevant notes found."
    context = "\n\n".join(
        f"[{c.get('file_path', '?')} > {c.get('heading_path', '')}]\n{c.get('content', '')[:1200]}"
        for c in chunks[:5])
    try:
        r = requests.post(
            f"{CFG['ollama_url']}/api/chat",
            json={
                "model": CFG.get("ask_model", CFG["ollama_model"]),
                "messages": [
                    {"role": "system",
                     "content": "Answer the question using ONLY the provided notes. "
                                "Be concise. If the notes don't contain the answer, say so."},
                    {"role": "user", "content": f"NOTES:\n{context}\n\nQUESTION: {q}"},
                ],
                "stream": False,
                "options": {"temperature": 0.2},
            },
            timeout=CFG.get("ask_timeout_sec", 30),
        )
        r.raise_for_status()
        return r.json()["message"]["content"].strip()
    except Exception as e:
        log(f"ask: answer generation failed: {e}")
        return "[FlowLocal] answer generation failed - see flowlocal.log."


# ---------------------------------------------------------------- tts (tts-daemon)
_tts_speaking = threading.Event()


def tts_is_speaking() -> bool:
    return _tts_speaking.is_set()


def tts_speak(text: str):
    """Speak text via the shared tts-daemon (Kokoro, WSL localhost:8123).
    Fire-and-forget: daemon down or disabled -> silent no-op."""
    if not CFG.get("tts_enabled", True) or not text:
        return

    def _post():
        _tts_speaking.set()
        try:
            requests.post(
                CFG.get("tts_url", "http://127.0.0.1:8123/speak"),
                json={"text": text[:CFG.get("tts_max_chars", 1500)]},
                timeout=CFG.get("tts_timeout_sec", 60),
            )
        except Exception as e:
            log(f"tts: daemon unreachable, skipped: {e}")
        finally:
            _tts_speaking.clear()

    threading.Thread(target=_post, daemon=True).start()


# ---------------------------------------------------------------- inject
def inject_text(text: str):
    if not text:
        return
    old_clip = None
    if CFG["restore_clipboard"]:
        try:
            old_clip = pyperclip.paste()
        except Exception:
            pass
    pyperclip.copy(text)
    time.sleep(0.05)
    keyboard.send("ctrl+v")
    if old_clip is not None:
        def _restore():
            time.sleep(1.0)
            try:
                pyperclip.copy(old_clip)
            except Exception:
                pass
        threading.Thread(target=_restore, daemon=True).start()


# ---------------------------------------------------------------- submit trigger
def strip_submit_trigger(text: str) -> tuple[str, bool]:
    """Remove a spoken final submit phrase and report whether to press Enter."""
    phrase = CFG.get("submit_trigger_phrase", "").strip()
    if not CFG.get("submit_trigger_enabled", False) or not phrase:
        return text, False
    match = re.search(
        rf"(?:\s*[,;:\-]?\s*){re.escape(phrase)}\s*[.!?]*\s*$",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return text, False
    return text[:match.start()].rstrip(), True


def has_submit_trigger(text: str) -> bool:
    """Check partial speech recognition for the configured final phrase."""
    phrase = CFG.get("submit_trigger_phrase", "").strip()
    if not phrase:
        return False
    normalized_text = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    normalized_phrase = re.sub(r"[^a-z0-9]+", " ", phrase.lower()).strip()
    return normalized_phrase in normalized_text


# ---------------------------------------------------------------- feedback
_beep_lock = threading.Lock()


def _resolve_output_device():
    """Beep output index by name substring, or None for system default.

    Mirrors _resolve_input_device. Prefers the WASAPI entry when a device
    appears under several host APIs: MME truncates names to 31 chars (so a
    full-name substring can miss it entirely) and adds the most latency.
    """
    want = str(CFG.get("output_device", "auto") or "auto").strip()
    if want.lower() in ("auto", "default", ""):
        return None
    matches = [
        (i, dev)
        for i, dev in enumerate(sd.query_devices())
        if dev["max_output_channels"] > 0 and want.lower() in dev["name"].lower()
    ]
    for i, dev in matches:
        if "wasapi" in sd.query_hostapis(dev["hostapi"])["name"].lower():
            return i
    if matches:
        return matches[0][0]
    log(f"output device {want!r} not found - using system default")
    return None


def _render_beep(freq: int, ms: int):
    """Play lead-in silence + tone as ONE continuous output stream.

    Root cause of the historical first-beep failure: the wireless headset
    sink powers down after idle and takes far longer than the tone itself to
    wake, so the entire first tone rendered after a pause fell inside the
    wake window - which is also why an immediate second beep always played,
    and why API choice, tone length up to 250ms, Windows power plans, USB
    suspend, and per-device power-save all made no difference. A 37Hz pulse
    60ms ahead failed for the same reason: 60ms of lead is far below
    wireless wake latency, and it played as a separate render session.

    The silence here is not a gap before playback - it is actively rendered
    audio that opens the stream and starts the sink waking, so the tone
    arrives on an awake device. A permanent keep-alive stream would also
    work but drains the headset battery and previously coincided with
    dictation clipping, so it stays out.
    """
    sr = 48000
    lead_ms = 0 if _keepalive_active() else max(
        0, int(CFG.get("beep_wake_lead_ms", 1000))
    )
    t = np.arange(int(sr * ms / 1000)) / sr
    tone = 0.4 * np.sin(2 * np.pi * freq * t)
    fade = min(int(sr * 0.005), tone.size // 2)
    if fade:
        tone[:fade] *= np.linspace(0.0, 1.0, fade)
        tone[-fade:] *= np.linspace(1.0, 0.0, fade)
    buf = np.concatenate(
        [np.zeros(int(sr * lead_ms / 1000)), tone]
    ).astype(np.float32)
    with _beep_lock:  # overlapping beeps would fight for the output device
        sd.play(buf, sr, blocking=True, device=_resolve_output_device())


# ---------------------------------------------------------------- output keep-alive
_keepalive_stream = None
_keepalive_lock = threading.Lock()


def _keepalive_active():
    s = _keepalive_stream
    return bool(s is not None and s.active)


def start_output_keepalive():
    """Hold the output sink awake with an endless silent stream.

    The monitor's HDMI audio powers down after idle and takes over a second
    to wake, swallowing whatever plays meanwhile. Baked lead-in silence was
    a bad trade: 1000ms still missed the first beep after long idle, yet
    made every beep feel laggy. With the sink held awake, beeps play
    instantly and the lead is skipped entirely.

    The old keep-alive experiment's 'dictation clipping' had a concrete
    mechanism: sd._terminate() ran with the stream open, corrupting live
    PortAudio state. All re-enumeration now goes through _reset_portaudio(),
    which closes this stream first and reopens it after.
    """
    if not CFG.get("output_keepalive", True):
        return

    def _run():
        global _keepalive_stream
        # PortAudio needs COM on the opening thread (see beep()); park here
        # afterwards so the COM apartment outlives the stream.
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            with _keepalive_lock:
                if _keepalive_stream is not None:
                    return
                s = sd.OutputStream(
                    samplerate=48000, channels=1, dtype="float32",
                    device=_resolve_output_device(),
                    blocksize=4800,  # 100ms of zeros per callback - negligible CPU
                    callback=lambda out, *_: out.fill(0),
                )
                s.start()
                _keepalive_stream = s
            log("output keep-alive up - sink held awake, beeps need no lead")
            while _keepalive_stream is s:
                time.sleep(1.0)
        except Exception as e:
            log(f"output keep-alive failed ({e}) - beeps fall back to wake lead")
        finally:
            ctypes.windll.ole32.CoUninitialize()

    threading.Thread(target=_run, daemon=True).start()


def stop_output_keepalive():
    global _keepalive_stream
    with _keepalive_lock:
        s, _keepalive_stream = _keepalive_stream, None
    if s is not None:
        try:
            s.abort()
            s.close()
        except Exception:
            pass


def _reset_portaudio():
    """Re-enumerate PortAudio's device table without corrupting live streams.

    Terminating PortAudio while any stream is open is undefined behavior -
    it is what clipped dictation during the old keep-alive experiment. Close
    the keep-alive first, re-init, then bring it back.
    """
    stop_output_keepalive()
    sd._terminate()
    sd._initialize()
    start_output_keepalive()


SOUNDS_DIR = Path(__file__).parent / "sounds"
_prepared_beeps = {}  # (src name, lead_ms, src mtime) -> padded wav path


def list_beep_sounds():
    """Filenames of every selectable sound - anything *.wav in sounds/."""
    if not SOUNDS_DIR.is_dir():
        return []
    return sorted(p.name for p in SOUNDS_DIR.glob("*.wav"))


def _prepared_beep(kind: str):
    """Padded WAV path for the configured beep_sound_<kind>, or None.

    The wake-lead silence is baked into a copy under sounds/_cache,
    rebuilt whenever the source file or beep_wake_lead_ms changes, so a
    dropdown change or a swapped file just works on the next beep.
    """
    name = str(CFG.get(f"beep_sound_{kind}", "") or f"{kind}.wav")
    src = SOUNDS_DIR / name
    if not src.exists():
        return None
    # keep-alive holds the sink awake, so no wake lead is needed
    lead_ms = 0 if _keepalive_active() else max(
        0, int(CFG.get("beep_wake_lead_ms", 1000))
    )
    key = (src.name, lead_ms, src.stat().st_mtime)
    cached = _prepared_beeps.get(key)
    if cached and Path(cached).exists():
        return cached
    import wave

    with wave.open(str(src), "rb") as w:
        params = w.getparams()
        frames = w.readframes(w.getnframes())
    pad_frames = int(params.framerate * lead_ms / 1000)
    pad = b"\x00" * (pad_frames * params.sampwidth * params.nchannels)
    out = SOUNDS_DIR / "_cache" / f"{src.stem}_{lead_ms}ms.wav"
    out.parent.mkdir(exist_ok=True)
    with wave.open(str(out), "wb") as w:
        w.setparams(params)
        w.writeframes(pad + frames)
    _prepared_beeps[key] = str(out)
    return str(out)


def beep(kind: str):
    """Feedback sound: sounds/<kind>.wav, else a synth tone.

    Files play through winsound.PlaySound because it follows the LIVE
    Windows default output. PortAudio snapshots the default endpoint once
    at init, so after the wireless headset powers on/off and Windows flips
    the default device, a sounddevice beep aimed at "default" hits a stale
    endpoint and dies silently - which is why beeps kept breaking whenever
    the headset came and went. PlaySound has no such cache.
    """
    if not CFG["beep_feedback"]:
        return

    def _run():
        try:
            path = _prepared_beep(kind)
            if path:
                winsound.PlaySound(
                    path,
                    winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
                )
                return
        except Exception as e:
            log(f"beep sound failed ({e}); falling back to tone")
        freq = {"start": 880, "stop": 660, "error": 220,
                "ask": 990, "micdead": 150, "submit": 740}.get(kind, 440)
        ms = max(1, int(CFG.get("beep_ms", 250)))
        # PortAudio needs COM initialized on whichever thread opens the
        # stream: from a bare background thread the open dies with host
        # error -9999 (WDM-KS usbTerminalGUID) while the identical call
        # succeeds on the main thread.
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            _render_beep(freq, ms)
        except Exception as e:
            log(f"beep fallback (sounddevice failed: {e})")
            winsound.Beep(freq, ms)
        finally:
            ctypes.windll.ole32.CoUninitialize()

    threading.Thread(target=_run, daemon=True).start()


# ---------------------------------------------------------------- pipeline
_rec_mode = "dictate"  # mode captured when recording begins
_voice_submit_stop = None


def _monitor_voice_submit(stop_event: threading.Event):
    """Stop normal dictation after Whisper hears the final submit phrase."""
    interval = CFG.get("voice_submit_check_interval_sec", 1.5)
    window_sec = CFG.get("voice_submit_audio_window_sec", 8)
    while not stop_event.wait(interval):
        if get_state() != State.RECORDING:
            return
        try:
            partial = transcribe(recorder.snapshot(window_sec))
            if has_submit_trigger(partial):
                log(f"voice submit trigger heard: {partial!r}")
                stop_and_process(sound="submit")
                return
        except Exception as e:
            log(f"voice submit monitor skipped: {e}")


def start_recording(mode=None):
    global _rec_mode, _voice_submit_stop
    if get_state() != State.IDLE:
        return
    _rec_mode = mode or CFG.get("recording_mode", "dictate")
    if _rec_mode not in ("dictate", "ask"):
        _rec_mode = "dictate"
    wake_listener.stop()
    set_state(State.RECORDING)
    try:
        recorder.start()
        # Beep AFTER the mic is open, never before. Opening the input stream
        # churns PortAudio's device setup, and the start tone was being cut
        # while its output stream was still initialising - which is exactly why
        # the stop beep (which races nothing, the pipeline sleeps 0.35s first)
        # always played and the start beep did not. Beeping here also means the
        # tone only fires once recording genuinely began; a mic failure now
        # gets the error beep instead of a misleading start beep. Ask mode
        # gets its own sound so the triggered mode is audible.
        beep("ask" if _rec_mode == "ask" else "start")
        log("recording started")
        if (_rec_mode == "dictate" and CFG.get("voice_submit_trigger_enabled", True)):
            _voice_submit_stop = threading.Event()
            threading.Thread(
                target=_monitor_voice_submit, args=(_voice_submit_stop,), daemon=True
            ).start()
    except Exception as e:
        log(f"Mic error: {e}")
        beep("error")
        set_state(State.IDLE)


def stop_and_process(sound: str = "stop"):
    """sound: which feedback plays for this stop - the voice submit monitor
    passes "submit" so its confirmation REPLACES the stop sound (PlaySound
    is one-at-a-time per process; back-to-back sounds would cut each other
    off rather than queue)."""
    global _voice_submit_stop
    if get_state() != State.RECORDING:
        return
    if _voice_submit_stop is not None:
        _voice_submit_stop.set()
        _voice_submit_stop = None
    set_state(State.PROCESSING)
    beep(sound)

    def _work():
        audio, raw_text = None, None
        try:
            # tail capture: user releases the key while still finishing the last
            # word - keep the mic open a beat so it isn't clipped
            time.sleep(float(CFG.get("tail_capture_sec", 0.5)))
            audio, duration = recorder.stop()
            log(f"pipeline: {duration:.1f}s audio, {audio.size} samples")
            if duration < CFG["min_recording_sec"] or audio.size == 0:
                log("pipeline: too short, skipped")
                return
            # A gated-off wireless headset still opens, still fills the buffer,
            # and still reports the right duration - it just delivers zeros.
            # Whisper's VAD then returns '' in 0.0s and the dictation vanishes
            # with no clue why, which is indistinguishable from "said nothing".
            # Say so out loud instead, and skip the pointless Whisper pass.
            rms = float(np.sqrt(np.mean(np.square(audio))))
            if rms < CFG.get("mic_silence_rms", 0.0001):
                # Warn but keep going. A dead mic costs nothing here - Whisper
                # returns '' from zeros in 0.0s - whereas returning early would
                # throw away real dictation whenever this misfires, and it does
                # misfire: a live headset mic in a quiet room measured 0.000059
                # against a confirmed-dead 0.000015. Diagnosing must never cost
                # the user a transcript.
                log(f"pipeline: mic near-silent (rms={rms:.6f}, {duration:.1f}s)"
                    f" - if you spoke and nothing appears, the mic has gated "
                    f"off; power-cycle the headset")
                # audible version of the line above - without it a gated mic
                # just looks like FlowLocal silently ate the dictation
                beep("micdead")
            t0 = time.time()
            raw_text = transcribe(audio)
            log(f"pipeline: {active_engine()} done in {time.time()-t0:.1f}s -> {raw_text!r}")
            if not raw_text:
                return
            if _rec_mode == "ask":
                answer = ask_rag(raw_text)
                inject_text(answer)
                tts_speak(answer)
                _emit("transcript", f"Q: {raw_text}\nA: {answer}")
                log("pipeline: ask answered")
                return
            stamp = save_training_pair(audio, raw_text)
            text, should_submit = strip_submit_trigger(raw_text)
            if not text:
                log("pipeline: submit trigger without dictation, skipped")
                return
            t1 = time.time()
            # Capture cleanup's input separately from the saved .txt - the wake
            # or submit trigger has been stripped by here, and the pair has to
            # reflect what the model was actually handed.
            pre_cleanup = text
            text = cleanup(text)
            log(f"pipeline: cleanup done in {time.time()-t1:.1f}s -> {text!r}")
            save_cleanup_pair(stamp, pre_cleanup, text)
            inject_text(text)
            log("pipeline: injected")
            if should_submit:
                # Let the destination application receive the clipboard paste
                # before submitting its input with Enter.
                time.sleep(0.1)
                keyboard.send("enter")
                log("pipeline: submitted")
            _emit("transcript", text)
            append_to_vault(text)
        except Exception as e:
            log(f"Pipeline ERROR: {type(e).__name__}: {e}")
            if raw_text is None and audio is not None and audio.size:
                save_failed_audio(audio)
            beep("error")
        finally:
            set_state(State.IDLE)
            wake_listener.start()
            # This pipeline just held the GIL for seconds - a Whisper pass, then
            # an Ollama cleanup that can sit on its full timeout - so our
            # (Python) hook callback could not run inside the ~300ms
            # LowLevelHooksTimeout and Windows will have evicted the keyboard
            # hook. That kills F24 and right-ctrl silently: dictate once, and the
            # hotkeys are dead until the watchdog notices up to a minute later.
            # Reinstall here, where the heavy work actually ends.
            #
            # This is the one place that covers every recording - hotkey, wake
            # trigger, or HUD button - because they all funnel through _work().
            # Doing it in _hotkey_worker instead fired too early: stop_and_process
            # only spawns this thread and returns, so the reinstall landed before
            # the eviction rather than after it.
            #
            # Skip while a hold is down: unhook_all() would drop the pending
            # release and wedge _hold_down True. The watchdog covers that case.
            if not _hold_down:
                try:
                    _install_key_hooks()
                except Exception as e:
                    log(f"hook reinstall failed: {type(e).__name__}: {e}")

    threading.Thread(target=_work, daemon=True).start()


# ---------------------------------------------------------------- hotkeys
_hold_down = False

# These callbacks run ON the low-level keyboard hook thread. Windows silently
# evicts a WH_KEYBOARD_LL hook whose callback overruns LowLevelHooksTimeout
# (~300ms by default), and once it does EVERY hotkey dies - F24 toggle and
# right-ctrl hold alike - with no error, until the process restarts. Opening the
# mic and stopping the wake listener are both slow enough to trip that, so the
# hook must never do the work itself; it only queues it. A single worker keeps
# press/release strictly ordered, which a thread-per-event would not.
_hotkey_q = queue.Queue()


def _hotkey_worker():
    while True:
        fn = _hotkey_q.get()
        try:
            fn()
        except Exception as e:
            log(f"hotkey handler ERROR: {type(e).__name__}: {e}")


threading.Thread(target=_hotkey_worker, daemon=True).start()


def _dispatch(fn):
    """Hand hotkey work off the hook thread. Must stay O(microseconds)."""
    _hotkey_q.put(fn)


def _on_hold_press(_e):
    """Right Ctrl = pure hold-to-talk dictation. Ask mode is NOT overloaded onto
    this key - a double-tap used to flip into ask mode and was firing by accident
    during normal dictation (speech got answered instead of transcribed). Ask now
    lives on its own hotkey (`ask_hotkey`, default ctrl+alt+space)."""
    global _hold_down
    if _hold_down:  # key auto-repeat
        return
    _hold_down = True
    _dispatch(start_recording)


def _on_hold_release(_e):
    global _hold_down
    if not _hold_down:  # release without a matching press we handled
        return
    _hold_down = False
    # too-short recordings are dropped by min_recording_sec
    _dispatch(stop_and_process)


def _on_toggle():
    _dispatch(_toggle_work)


def _toggle_work():
    if get_state() == State.RECORDING:
        stop_and_process()
    else:
        start_recording()


def _on_ask_toggle():
    """Press once, ask your question out loud, press again -> answer typed at cursor."""
    _dispatch(_ask_toggle_work)


def _ask_toggle_work():
    if get_state() == State.RECORDING:
        stop_and_process()
    else:
        start_recording("ask")


_last_hook_event = 0.0


def _note_hook_event(_e=None):
    """Liveness probe. Runs on the hook thread, so it must stay trivial."""
    global _last_hook_event
    _last_hook_event = time.time()


def _key_name(name):
    """Canonical form for comparing a configured key to a live event name.

    The raw hooks below compare event names directly, and that comparison is
    case- and alias-sensitive in a way add_hotkey never was. A real F24 press
    arrives as name 'f24' (scan 118), so a config of "F24" - the natural way to
    write it, and what a G-key mapped to F24 needs - never matched and the
    toggle silently did nothing. Normalizing both sides restores the
    case-insensitivity add_hotkey gave us for free, and also folds aliases like
    "Right Ctrl" -> "right ctrl" and "ESC" -> "esc".
    """
    try:
        return keyboard.normalize_name(str(name).strip())
    except Exception:
        # normalize_name rejects None and unknown names; fall back to a plain
        # casefold so an exotic key still compares sanely instead of raising
        # inside the hook callback (which would kill the hook).
        return str(name or "").strip().lower()


def _install_key_hooks():
    """(Re)install every keyboard hook. Safe to call repeatedly - the watchdog
    calls it to recover a hook Windows threw away."""
    keyboard.unhook_all()
    keyboard.hook(_note_hook_event)
    hold = CFG["hold_hotkey"]
    if hold:
        # Raw hook with exact name match. on_press_key("right ctrl") resolves
        # to scan code 29, shared by BOTH ctrl keys - it would fire on left ctrl
        # too (breaking ctrl+c etc). Event names distinguish left/right.
        hold_n = _key_name(hold)

        def _hold_hook(e):
            if _key_name(e.name) != hold_n:
                return
            if e.event_type == "down":
                _on_hold_press(e)
            elif e.event_type == "up":
                _on_hold_release(e)

        keyboard.hook(_hold_hook)
    # Everything below is a raw hook, deliberately - NOT add_hotkey.
    # add_hotkey registrations do not survive keyboard.unhook_all() and
    # re-registering: the raw hooks come back, the hotkeys silently do not. So
    # every refresh of these hooks permanently killed the toggle until the
    # process restarted, while raw-hook keys like right ctrl kept working. That
    # is the whole reason F24 - and the middle click mapped to it - kept
    # "detaching" while hold-to-talk stayed rock solid.
    tog = CFG["toggle_hotkey"]
    if tog:
        tog_down = [False]  # list, not a bool: closure needs to mutate it

        tog_n = _key_name(tog)

        def _toggle_hook(e):
            if _key_name(e.name) != tog_n:
                return
            if e.event_type == "down":
                if tog_down[0]:  # key auto-repeat while held
                    return
                tog_down[0] = True
                _on_toggle()
            elif e.event_type == "up":
                tog_down[0] = False

        keyboard.hook(_toggle_hook)
    ask = CFG.get("ask_hotkey")
    if ask:
        # "ctrl+alt+space" -> modifiers checked live, main key drives the edge.
        _parts = [p.strip() for p in ask.split("+") if p.strip()]
        ask_main, ask_mods = _key_name(_parts[-1]), _parts[:-1]
        ask_down = [False]

        def _ask_hook(e):
            if _key_name(e.name) != ask_main:
                return
            if e.event_type == "down":
                if ask_down[0]:
                    return
                if not all(keyboard.is_pressed(m) for m in ask_mods):
                    return
                ask_down[0] = True
                _on_ask_toggle()
            elif e.event_type == "up":
                ask_down[0] = False

        keyboard.hook(_ask_hook)
    _note_hook_event()


def _hook_watchdog():
    """Windows evicts a low-level keyboard hook whose callback misses its
    ~300ms deadline - including when the machine is merely too busy for the
    hook thread to be scheduled. Nothing raises and nothing is logged; every
    hotkey simply stops working until restart. This is how the F24 toggle kept
    "detaching".

    This is now only a backstop - _hotkey_worker reinstalls as soon as the
    pipeline that trips the eviction finishes, which covers the common case.

    There is no API to ask whether our hook is still installed, and the old
    "user active but our hook is silent" inference was wrong in both directions.
    GetLastInputInfo cannot tell keyboard input from mouse input, so ordinary
    mouse-only work looked identical to a dead hook: it fired every 90s all day,
    thousands of log lines that trimmed the log's own history away. And it was
    too slow for real evictions, leaving hotkeys dead for up to two minutes.

    Reinstalling is idempotent and costs microseconds, so stop trying to detect
    the eviction and just refresh on a cadence when our hook has gone quiet.
    Log rarely - a false positive is now harmless, but noise is not."""
    last_log = 0.0
    while True:
        time.sleep(30)
        try:
            # Never swap hooks mid-recording or mid-hold - unhook_all() would
            # drop the pending release event and wedge _hold_down True.
            if get_state() != State.IDLE or _hold_down:
                continue
            silent_for = time.time() - _last_hook_event
            if silent_for <= 60:
                continue
            _install_key_hooks()
            if time.time() - last_log > 600:
                log(f"hooks refreshed (no keyboard events in {silent_for:.0f}s)")
                last_log = time.time()
        except Exception as e:
            log(f"hook watchdog error: {type(e).__name__}: {e}")


def setup_hotkeys():
    if _CFG_DEFAULTED:
        log(f"config: {len(_CFG_DEFAULTED)} key(s) absent from config.json, "
            f"using defaults: {', '.join(_CFG_DEFAULTED)}")
    _install_key_hooks()
    if CFG["hold_hotkey"]:
        log(f"Hold-to-talk: {CFG['hold_hotkey']}")
    if CFG["toggle_hotkey"]:
        log(f"Toggle: {CFG['toggle_hotkey']}")
    if CFG.get("ask_hotkey"):
        log(f"Ask (personal-rag): {CFG['ask_hotkey']}")
    threading.Thread(target=_hook_watchdog, daemon=True).start()
    log("hook watchdog armed")
    start_model_pin()
    start_output_keepalive()
    wake_listener.start()


# ---------------------------------------------------------------- tray
def _make_icon(state):
    color = {
        State.IDLE: (90, 90, 90),
        State.RECORDING: (220, 50, 50),
        State.PROCESSING: (240, 180, 30),
    }[state]
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([8, 8, 56, 56], fill=color)
    # mic glyph
    d.rounded_rectangle([26, 16, 38, 38], radius=6, fill=(255, 255, 255))
    d.line([32, 40, 32, 48], fill=(255, 255, 255), width=3)
    d.line([24, 48, 40, 48], fill=(255, 255, 255), width=3)
    return img


def _quit(icon, _item):
    icon.stop()
    release_model_pin()
    os._exit(0)


def run_tray():
    global _tray_icon
    _tray_icon = pystray.Icon(
        "FlowLocal",
        _make_icon(State.IDLE),
        "FlowLocal - idle",
        menu=pystray.Menu(
            pystray.MenuItem("Toggle recording", lambda i, m: _on_toggle()),
            pystray.MenuItem("Quit", _quit),
        ),
    )
    _tray_icon.run()  # blocks


# ---------------------------------------------------------------- main
def main():
    load_model()
    warmup()
    setup_hotkeys()
    log("FlowLocal ready. Dictate into any app. Ctrl+C or tray > Quit to exit.")
    run_tray()


if __name__ == "__main__":
    main()
