"""Narration: a voice added to a finished clip, from words the owner has read and can change, or from their own recording.

The clip as it was made is always kept, so the narration can be changed or taken off. The work runs in its own process
(`python -m clip_engine narrate <clip> <write|make>`) because the voice and the listener need memory only while they work.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import wave
from pathlib import Path

from . import campaigns, manual, media, overlays, speech
from .config import Settings

log = logging.getLogger(__name__)

ME = "me"  # the owner's own recording
START_SEC = 0.3
WORDS_PER_SEC = 2.6
FASTEST = 1.2  # a script that is a little too long is read this much faster at most
MAX_SCRIPT = 1200
MAX_RECORDING_MB = 30
STUCK_SEC = 15 * 60
NOT_GOOD = "It is just not good enough"
WHY = {"start": "The start is boring", "dull": "Not exciting enough", "untrue": "Something isn't true",
       "match": "Doesn't match the video", "long": "Too long", "voice": "I don't like the voice"}
OPEN = ("review", "ready", "queued")  # nothing has gone out yet


class NarrationError(ValueError):
    """What went wrong, in words for the owner."""


def info(conn: sqlite3.Connection, clip_id: int) -> dict:
    """{"state": "", "writing", "making", "written", "done" or "failed", "script", "voice", "words", "message",
    "fresh": Claude wrote these words and the owner hasn't said yes or no, "ok": the owner kept the voice, "rejected": [{"script", "why"}]}"""
    row = conn.execute("SELECT narration FROM clips WHERE id = ?", (clip_id,)).fetchone()
    got = {"state": "", "script": "", "voice": "", "words": True, "message": "", "fresh": False, "ok": False, "rejected": [],
           **json.loads(row["narration"] or "{}")} if row else {}
    if got and got["state"] in ("writing", "making") and time.time() - got.get("at", 0) > STUCK_SEC:
        got.update(state="failed", message="That stopped before it finished. Try again.")
    return got


def _set(conn: sqlite3.Connection, clip_id: int, **changes) -> dict:
    new = {**info(conn, clip_id), **changes, "at": time.time()}
    conn.execute("UPDATE clips SET narration = ? WHERE id = ?", (json.dumps(new), clip_id))
    conn.commit()
    return new


def busy(conn: sqlite3.Connection, clip_id: int) -> bool:
    """One change at a time: a voice and a hook both make the clip's file again."""
    from . import hooks
    return info(conn, clip_id)["state"] in ("writing", "making") or hooks.info(conn, clip_id)["state"] in ("setting", "writing")


def lessons(conn: sqlite3.Connection, clip_id: int) -> list[str]:
    """What the owner disliked in the narration of other clips, newest first."""
    rows = conn.execute("SELECT narration FROM clips WHERE id != ? AND narration LIKE '%\"why\"%' ORDER BY id DESC LIMIT 10", (clip_id,))
    return list(dict.fromkeys(r["why"] for row in rows for r in reversed(json.loads(row[0]).get("rejected", []))))[:6]


def stills(video: Path, work: Path, times: list[float]) -> list[tuple[float, bytes]]:
    work.mkdir(parents=True, exist_ok=True)
    try:
        return [(t, media.frame_at(video, work / "look.jpg", t)) for t in times]
    finally:
        for left in work.iterdir():
            left.unlink()
        work.rmdir()


def trouble_words(exc: BaseException) -> str:
    from . import ai
    known = ai.trouble(exc)
    message = known[1].split(" Your video")[0] if known else "That didn't work. Try again in a minute."
    return message.replace(", then tap Try again", "").replace(" I'll try again by myself in about an hour.", " Try again in a few minutes.")


def _clip(conn: sqlite3.Connection, clip_id: int) -> sqlite3.Row:
    """The clip, if its sound can still be changed."""
    row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
    if row is None or not row["file_path"] or not Path(row["file_path"]).exists():
        raise NarrationError("That clip's video is not here any more.")
    states = [r["status"] for r in conn.execute("SELECT status FROM posts WHERE clip_id = ?", (clip_id,))]
    if "posted" in states or not any(s in OPEN for s in states):
        raise NarrationError("This clip was already posted, so its sound can't be changed here.")
    return row


def allowed(campaign) -> bool:
    """Your own clips always; a campaign's only when you said its rules allow added sound."""
    return campaign is None or campaign.personal or campaign.allow_narration


def _campaign(settings: Settings, campaign_id: str | None):
    if not campaign_id:
        return None
    found = next((c for c in campaigns.load(settings.data_dir) if c.id == campaign_id), None)
    if found is None:
        raise NarrationError("That clip's campaign was deleted, so I can't check whether it allows narration.")
    return found


def clean_script(text: str) -> str:
    return re.sub(r"[ \t]+", " ", re.sub(r"[\x00-\x09\x0b-\x1f]", " ", text.replace("\r\n", "\n"))).strip()[:MAX_SCRIPT]


def word_limit(seconds: float) -> int:
    return max(3, int((seconds - START_SEC - 0.3) * WORDS_PER_SEC))


def recording_path(settings: Settings, clip_id: int) -> Path:
    return settings.data_dir / "clips" / f"voice-{clip_id}.rec"


def save_recording(stream, length: int, settings: Settings, clip_id: int) -> None:
    if length <= 0:
        raise NarrationError("Nothing was recorded. Try again.")
    if length > MAX_RECORDING_MB * 1024 * 1024:
        raise NarrationError("That recording is too long.")
    path = recording_path(settings, clip_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    with open(part, "wb") as out:
        left = length
        while left and (block := stream.read(min(manual.CHUNK, left))):
            out.write(block)
            left -= len(block)
    if left:
        part.unlink()
        raise NarrationError("The recording did not arrive completely. Try again.")
    part.replace(path)


def ask(conn: sqlite3.Connection, settings: Settings, clip_id: int, what: str, script: str = "", voice: str = "",
        words: bool = True, start=None) -> None:
    """Check what was asked and start it. Raises NarrationError in plain words."""
    row = _clip(conn, clip_id)
    if not allowed(_campaign(settings, row["campaign_id"])):
        raise NarrationError("Narration is off for this campaign.")
    if busy(conn, clip_id):
        raise NarrationError("I'm still working on this one. Give it a minute.")
    script = clean_script(script)
    if what == "make":
        if voice == ME:
            if not recording_path(settings, clip_id).exists():
                raise NarrationError("Record your voice first.")
        elif voice not in speech.VOICES:
            raise NarrationError("Choose a voice.")
        elif not re.search(r"\w", script):
            raise NarrationError("Write what the voice should say first, or tap Write it for me.")
    _set(conn, clip_id, state="writing" if what == "write" else "making", script=script, words=words, message="", fresh=False, ok=False,
         **({"voice": voice} if voice else {}))
    (start or _start)(clip_id, what)


def keep(conn: sqlite3.Connection, clip_id: int) -> None:
    if info(conn, clip_id)["state"] == "done":
        _set(conn, clip_id, ok=True)


def reject(conn: sqlite3.Connection, settings: Settings, clip_id: int, why: list[str], more: str = "", start=None) -> None:
    """The owner turned the words or the voice down. New words are written with their reason in mind; if only the voice is
    wrong, the words stay and another voice can be picked. No reason given just means: not good enough."""
    row = _clip(conn, clip_id)
    if not allowed(_campaign(settings, row["campaign_id"])):
        raise NarrationError("Narration is off for this campaign.")
    if busy(conn, clip_id):
        raise NarrationError("I'm still working on this one. Give it a minute.")
    got, more = info(conn, clip_id), clean_script(more)[:300]
    why = [w for w in why if w in WHY]
    take_off(conn, settings, clip_id)
    if got["voice"] == ME or (why == ["voice"] and not more):
        _set(conn, clip_id, state="written", fresh=False, ok=False, message=(
            "Your voice is off the clip. Record it again when you are ready." if got["voice"] == ME else
            "Pick another voice below, then add it again."))
        return
    reason = "; ".join([*(WHY[w] for w in why if w != "voice"), *([more] if more else [])]) or NOT_GOOD
    _set(conn, clip_id, state="writing", script="", fresh=False, ok=False, message="",
         rejected=[*got["rejected"], *([{"script": got["script"], "why": reason}] if got["script"] else [])][-5:])
    (start or _start)(clip_id, "write")


def _start(clip_id: int, what: str) -> None:
    child = subprocess.Popen([sys.executable, "-m", "clip_engine", "narrate", str(clip_id), what])
    import threading
    threading.Thread(target=child.wait, daemon=True).start()  # so finished ones don't pile up


def run(conn: sqlite3.Connection, settings: Settings, clip_id: int, what: str, claude=None) -> bool:
    """Do what was asked and note how it went. Never raises."""
    try:
        if what == "write":
            _set(conn, clip_id, script=_write(conn, settings, clip_id, claude), state="written", fresh=True)
        else:
            _make(conn, settings, clip_id)
            from . import checks
            checks.run(conn, settings, clip_id)
        return True
    except NarrationError as exc:
        message = str(exc)
    except Exception as exc:
        log.exception("narration of clip %s failed", clip_id)
        message = trouble_words(exc) if what == "write" else "That didn't work. Try again in a minute."
    _set(conn, clip_id, state="failed", message=message)
    return False


def _write(conn: sqlite3.Connection, settings: Settings, clip_id: int, claude) -> str:
    from . import ai
    row = _clip(conn, clip_id)
    campaign = _campaign(settings, row["campaign_id"])
    if claude is None:
        import anthropic
        claude = anthropic.Anthropic()
    video, work = Path(row["plain_path"] or row["file_path"]), settings.work_dir / f"narrate{clip_id}"
    seconds = media.duration(video)
    frames = stills(video, work, [seconds * (n + 0.5) / 8 for n in range(8)])
    got = info(conn, clip_id)
    about = "; ".join(x for x in (campaign.label, campaign.niche, campaign.rules) if x) if campaign else ""
    script = clean_script(ai.write_narration(claude, frames, seconds, word_limit(seconds), about, row["title"], got["script"],
                                             row["hook_text"] or "", got["rejected"], lessons(conn, clip_id)))
    if not script:
        raise NarrationError("I couldn't think of anything true to say about this one. Write it yourself, or tell me what it is about.")
    return script


def _speak(script: str, voice: str, room: float, data_dir: Path, out: Path) -> list[dict]:
    import numpy as np
    sound, words = speech.say(script, voice, data_dir)
    length = len(sound) / speech.RATE
    if room < length <= room * FASTEST:
        sound, words = speech.say(script, voice, data_dir, min(FASTEST + 0.05, length / room * 1.03))
        length = len(sound) / speech.RATE
    if length > room + 0.15:
        spare = max(1, round(len(script.split()) * (1 - room / length)))
        raise NarrationError(f"That takes {length:.0f} seconds to say and the clip has room for {room:.0f}. Take out about "
                             f"{spare} word{'s' if spare != 1 else ''}.")
    with wave.open(str(out), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(speech.RATE)
        f.writeframes((np.clip(sound, -1, 1) * 32767).astype("<i2").tobytes())
    return words


def _make(conn: sqlite3.Connection, settings: Settings, clip_id: int) -> None:
    row, asked = _clip(conn, clip_id), info(conn, clip_id)
    campaign = _campaign(settings, row["campaign_id"])
    plain = Path(row["plain_path"] or row["file_path"])
    seconds, token = media.duration(plain), secrets.token_hex(16)
    out, voice = plain.with_name(f"{token}.mp4"), plain.with_name(f"{token}.voice")  # the listener makes its own .wav beside it
    room = seconds - START_SEC
    try:
        if asked["voice"] == ME:
            recording = recording_path(settings, clip_id)
            try:
                media.voice_only(recording, voice, room)
            except RuntimeError:
                raise NarrationError("I couldn't open that recording. Record it again.") from None
            words = media.transcribe(voice, settings.whisper_model)[1] if asked["words"] else []
        else:
            words = _speak(asked["script"], asked["voice"], room, settings.data_dir, voice)
        spoken = [{**w, "start": float(w["start"]) + START_SEC, "end": min(seconds, float(w["end"]) + START_SEC)} for w in words]
        fmt = "short" if media._dimensions(plain)[1] > media._dimensions(plain)[0] else "long"
        over = overlays.items(settings.data_dir, campaign.id if campaign else campaigns.OWN_ID)
        captions = media.captions_ass(spoken, 0, seconds, fmt, **(overlays.room(over) if over else {})) if asked["words"] and spoken else ""
        media.add_voice(plain, voice, out, START_SEC, captions)
        _clip(conn, clip_id)  # it may have been posted or deleted meanwhile
        old = row["file_path"]
        conn.execute("UPDATE clips SET file_path = ?, media_token = ?, plain_path = ? WHERE id = ?", (str(out), token, str(plain), clip_id))
        _set(conn, clip_id, state="done", message="")
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    finally:
        voice.unlink(missing_ok=True)
    if old != str(plain):
        Path(old).unlink(missing_ok=True)


def take_off(conn: sqlite3.Connection, settings: Settings, clip_id: int) -> None:
    row = _clip(conn, clip_id)
    if busy(conn, clip_id):
        raise NarrationError("I'm still working on this one. Give it a minute.")
    if row["plain_path"]:
        plain = Path(row["plain_path"])
        conn.execute("UPDATE clips SET file_path = ?, media_token = ?, plain_path = NULL WHERE id = ?", (str(plain), plain.stem, clip_id))
        _set(conn, clip_id, state="written", message="", fresh=False, ok=False)
        Path(row["file_path"]).unlink(missing_ok=True)


def forget(conn: sqlite3.Connection, settings_clips: Path, clip_id: int) -> None:
    """The clip's video is going: remove what narration kept beside it."""
    row = conn.execute("SELECT plain_path FROM clips WHERE id = ?", (clip_id,)).fetchone()
    if row and row["plain_path"]:
        Path(row["plain_path"]).unlink(missing_ok=True)
        conn.execute("UPDATE clips SET plain_path = NULL WHERE id = ?", (clip_id,))
    for name in (f"voice-{clip_id}.rec", f"head-{clip_id}.mp4"):
        (settings_clips / name).unlink(missing_ok=True)


def computer_voice(got: dict) -> bool:
    return got.get("state") == "done" and got.get("voice") in speech.VOICES
