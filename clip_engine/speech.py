"""A computer voice that runs on the app's own server, with no account and no bill.

The voice is Kokoro (Apache 2.0). It is downloaded once into DATA_DIR/voice, pinned to one exact version. How words sound
comes from the separate program espeak-ng, started the same way as ffmpeg.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
from pathlib import Path

import numpy as np
import requests

log = logging.getLogger(__name__)

RATE = 24000
HOP = 600  # samples per step of the model's word timing
MAX_TOKENS = 500
GAP_SEC = 0.12  # breath between sentences
SOURCE = ("https://huggingface.co/onnx-community/Kokoro-82M-v1.0-ONNX-timestamped/resolve/"
          "dd4401a9add81ac692d20e240d22ec9dda82cc29/")
FILES = {  # path: sha256, so nothing but these exact files is ever used
    "onnx/model_quantized.onnx": "c0c02b3299fd97c34ea92a98e6d41eaa1a739c8f77bf685aac34bd7b34c1132c",
    "tokenizer.json": "77a02c8e164413299b4b4c403b14f8e0e1c1b727db4d46a09d6327b861060a34",
    "voices/af_heart.bin": "d583ccff3cdca2f7fae535cb998ac07e9fcb90f09737b9a41fa2734ec44a8f0b",
    "voices/af_bella.bin": "f69d836209b78eb8c66e75e3cda491e26ea838a3674257e9d4e5703cbaf55c8b",
    "voices/am_michael.bin": "1d1f21dd8da39c30705cd4c75d039d265e9bc4a2a93ed09bc9e1b1225eb95ba1",
    "voices/am_fenrir.bin": "c27989f741f7ee34d273a39d8a595cc0837d35f5ced9a29b7cc162614616df43",
}
VOICES = {"am_michael": "Man, calm", "am_fenrir": "Man, strong", "af_heart": "Woman, warm", "af_bella": "Woman, lively"}

# espeak-ng writes sounds a little differently from the way Kokoro was taught them.
SOUNDS = [("ʔˌn\u0329", "tn"), ("ʔn\u0329", "tn"), ("a^ɪ", "I"), ("a^ʊ", "W"), ("d^ʒ", "ʤ"), ("e^ɪ", "A"), ("t^ʃ", "ʧ"), ("ɔ^ɪ", "Y"),
          ("o^ʊ", "O"), ("ə^l", "ᵊl"), ("ə^ʊ", "O"), ("ʲo", "jo"), ("ʲə", "jə"), ("ʲ", ""), ("ɜːɹ", "ɜɹ"), ("ɜː", "ɜɹ"), ("ɪə", "iə"),
          ("ɚ", "əɹ"), ("e", "A"), ("r", "ɹ"), ("x", "k"), ("ç", "k"), ("ɐ", "ə"), ("ɬ", "l"), ("\u0303", ""), ("ː", ""),
          ("o", "ɔ"), ("ɾ", "T"), ("ʔ", "t"), ("^", "")]
BREAK = re.compile(r"((?<!\d)[,.:;!?…—]+|[,.:;!?…—]+(?!\d))")


def _fetch(folder: Path, name: str) -> Path:
    path = folder / name
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    part, seen = path.with_suffix(path.suffix + ".part"), hashlib.sha256()
    with requests.get(SOURCE + name, stream=True, timeout=60) as r, open(part, "wb") as out:
        r.raise_for_status()
        for block in r.iter_content(1 << 20):
            seen.update(block)
            out.write(block)
    if seen.hexdigest() != FILES[name]:
        part.unlink()
        raise RuntimeError(f"{name} is not the voice file we expect")
    part.replace(path)
    return path


def _sounds(text: str) -> str:
    text = re.sub(r"\$([\d,.]*\d)((?: (?:hundred|thousand|million|billion))?)", r"\1\2 dollars", text)
    out = subprocess.run(["espeak-ng", "-q", "--ipa", "--tie=^", "-v", "en-us", "--stdin"], input=text + "\n", capture_output=True,
                         text=True, encoding="utf-8", check=True).stdout
    out = re.sub(r"\([a-z-]+\)", "", " ".join(out.split()))  # "(en)" marks a switch of language
    for theirs, ours in SOUNDS:
        out = out.replace(theirs, ours)
    return out.replace("\u0329", "")


def _parts(sentence: str) -> list[tuple[list[str], str, str]]:
    """[(words as written, their sounds, the punctuation after them)]"""
    pieces = BREAK.split(sentence)
    out = []
    for i in range(0, len(pieces), 2):
        words = pieces[i].split()
        mark = pieces[i + 1][0] if i + 1 < len(pieces) else ""
        said = _sounds(pieces[i]) if re.search(r"\w", pieces[i]) else ""
        if said:
            out.append((words, said, mark))
    return out


def _spread(words: list[str], sounds: list[tuple[float, float]]) -> list[dict]:
    """Give each written word its time. Usually one written word is one spoken word; "$10,000" is several and "of the" can
    be one, and then the time is shared out by length."""
    if len(words) == len(sounds):
        return [{"word": w, "start": a, "end": b} for w, (a, b) in zip(words, sounds)]
    start, end = sounds[0][0], sounds[-1][1]
    total, at, out = sum(len(w) + 1 for w in words), start, []
    for w in words:
        until = at + (end - start) * (len(w) + 1) / total
        out.append({"word": w, "start": at, "end": until})
        at = until
    return out


def sentences(text: str) -> list[str]:
    text = re.sub(r"[’‘]", "'", text).replace("...", "…")
    text = re.sub(r"[^\w\s'$%&@#+,.:;!?…—–/()-]", " ", text).replace("–", "—").replace(" - ", " — ").replace("#", " ")
    out: list[str] = []
    for s in re.split(r"(?<=[.!?…])\s+|\n+", text.strip()):
        words = s.split()
        out += [" ".join(words[i:i + 40]) for i in range(0, len(words), 40)]
    return out


def say(text: str, voice: str, data_dir: Path, speed: float = 1.0) -> tuple[np.ndarray, list[dict]]:
    """(sound at RATE, words with start and end in seconds)."""
    import onnxruntime  # comes with faster-whisper; heavy, only needed here

    if voice not in VOICES:
        raise ValueError(f"no voice called {voice}")
    folder = data_dir / "voice"
    vocab = json.loads(_fetch(folder, "tokenizer.json").read_text(encoding="utf-8"))["model"]["vocab"]
    style = np.fromfile(_fetch(folder, f"voices/{voice}.bin"), np.float32).reshape(-1, 1, 256)
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 2
    model = onnxruntime.InferenceSession(str(_fetch(folder, "onnx/model_quantized.onnx")), options, providers=["CPUExecutionProvider"])
    sound, words, at = [], [], 0.0
    for sentence in sentences(text):
        parts = _parts(sentence)
        tokens, spots = [], []  # spots: for each part, the token range of each spoken word
        for _, said, mark in parts:
            mine = []
            for w in said.split():
                ids = [vocab[c] for c in w if c in vocab]
                mine.append((len(tokens), len(tokens) + len(ids)))
                tokens += [*ids, vocab[" "]]
            if mark in vocab and tokens:
                tokens[-1:] = [vocab[mark], vocab[" "]]
            spots.append(mine)
        tokens = tokens[:-1][:MAX_TOKENS]
        if not tokens:
            continue
        wave, lasts = model.run(["waveform", "durations"], {
            "input_ids": np.array([[0, *tokens, 0]], np.int64), "style": style[min(len(tokens), len(style) - 1)],
            "speed": np.array([speed], np.float32)})
        edges = np.concatenate([[0], np.cumsum(lasts[0])]) * HOP / RATE  # edges[i + 1] is where token i starts (0 is the silence)
        wave = wave[0]
        loud = np.flatnonzero(np.abs(wave) > 0.01)
        first, last = (max(0, loud[0] - 480), min(len(wave), loud[-1] + 1200)) if len(loud) else (0, len(wave))
        for (written, _, _), mine in zip(parts, spots):
            times = [(float(edges[min(a, len(tokens)) + 1]), float(edges[min(b, len(tokens)) + 1])) for a, b in mine]
            length = (last - first) / RATE
            words += [{"word": w["word"], **{k: round(at + min(length, max(0.0, w[k] - first / RATE)), 3) for k in ("start", "end")}}
                      for w in _spread(written, times)]
        sound += [wave[first:last], np.zeros(int(GAP_SEC * RATE), np.float32)]
        at += (last - first) / RATE + GAP_SEC
    if not sound:
        raise ValueError("nothing to say")
    return np.concatenate(sound), words
