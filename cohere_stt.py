"""Cohere Transcribe speech engine, used when config.json has
"stt_engine": "cohere-2.0" or "cohere-nano".

Needs an NVIDIA GPU and the extra packages in requirements-cohere.txt. Anything
that goes wrong here raises, and app.py falls back to Whisper.

    python cohere_stt.py cohere-2.0      # download the model ahead of time
"""
import os
import sys

# transformers 5.27 fetches GPU kernels from the Hugging Face Hub and runs their
# Python by default, even without trust_remote_code. Only run installed code.
# Read when transformers is imported, so it has to be set first.
os.environ["USE_HUB_KERNELS"] = "NO"

import numpy as np

SAMPLE_RATE = 16000

# Exact revisions that were benchmarked. Apache 2.0, no sign-in needed.
MODELS = {
    "cohere-2.0": ("CohereLabs/cohere-transcribe-2.0",
                   "e7a14c47621a0b2f905fe22e42f601ac0e218201"),
    "cohere-nano": ("CohereLabs/cohere-transcribe-2.0-nano",
                    "d99838e261282b5198596c33d7a106ca66230ff0"),
}
FILES = ["*.json", "*.safetensors", "*.model", "*.txt", "*.jinja"]

# The processor turns audio over 35 s into one batch of chunks, so VRAM grows
# with length (7.5 GB for 8 minutes). Splitting first keeps it flat.
MAX_CHUNK_SEC = 30
SPLIT_SEARCH_SEC = 10
# The voice monitors can ask about a recording that has barely started.
MIN_AUDIO_SEC = 0.1
# On a fraction of a second of silence the model invents a word ("So").
PAD_TO_SEC = 1


def split_audio(audio, limit=MAX_CHUNK_SEC * SAMPLE_RATE, search=SPLIT_SEARCH_SEC * SAMPLE_RATE):
    """Cut audio into pieces of at most `limit` samples, each cut placed at the
    quietest moment of the last `search` samples so words stay whole."""
    frame = SAMPLE_RATE // 10
    parts = []
    while len(audio) > limit:
        region = audio[limit - search:limit]
        energy = np.square(region[:len(region) // frame * frame]).reshape(-1, frame).mean(axis=1)
        energy = np.convolve(energy, np.ones(3), mode="same")
        # the edges only see two frames, which would make them look quiet
        quietest = 1 + int(np.argmin(energy[1:-1]))
        cut = limit - search + quietest * frame + frame // 2
        parts.append(audio[:cut])
        audio = audio[cut:]
    parts.append(audio)
    return parts


class CohereEngine:
    def __init__(self, name, language, log=print):
        import torch
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor
        if not torch.cuda.is_available():
            raise RuntimeError("no CUDA GPU available to torch")
        self._torch = torch
        self._language = language or None
        path = download(name, log)
        self._processor = AutoProcessor.from_pretrained(path, local_files_only=True)
        self._model = AutoModelForSpeechSeq2Seq.from_pretrained(
            path, device_map="cuda", use_kernels=False, local_files_only=True).eval()
        # Warms up CUDA, and makes a bad language code or a broken install fail
        # now instead of on the first dictation.
        self.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))

    def transcribe(self, audio):
        if len(audio) < MIN_AUDIO_SEC * SAMPLE_RATE:
            return ""
        least = PAD_TO_SEC * SAMPLE_RATE
        # pad after splitting: the last piece of a long recording can be tiny too
        pieces = (np.pad(p, (0, max(0, least - len(p)))) for p in split_audio(audio))
        return " ".join(t for t in map(self._piece, pieces) if t)

    def _piece(self, audio):
        # "verbatim" matches what Whisper hands the cleanup step today. "clean"
        # drops "um" but leaves its comma behind ("we should, restart").
        with self._torch.inference_mode():
            x = self._processor.apply_transcription_request(
                audio, language=self._language, transcript_mode="verbatim")
            chunks = x["audio_chunk_index"]
            out = self._model.generate(**x.to(self._model.device, dtype=self._model.dtype))
            return self._processor.decode(
                out, skip_special_tokens=True, audio_chunk_index=chunks)[0].strip()

    def close(self):
        """Let go of the model. app.py then returns the VRAM."""
        self._model = self._processor = None


def download(name, log=print):
    """Local folder of the pinned model, downloading it the first time."""
    from huggingface_hub import snapshot_download
    repo, revision = MODELS[name]
    args = {"revision": revision, "allow_patterns": FILES}
    try:
        return snapshot_download(repo, local_files_only=True, **args)
    except Exception:
        log(f"Downloading {repo} (first run only, please wait)...")
        return snapshot_download(repo, **args)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in MODELS:
        sys.exit(f"usage: python cohere_stt.py {'|'.join(MODELS)}")
    print(download(sys.argv[1]))
