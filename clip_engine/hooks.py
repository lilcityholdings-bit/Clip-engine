"""The big words on screen for the first 3 seconds of a finished clip: three to choose from, your own, or new ones.

The clip's first seconds are kept without a hook (`clips/head-<id>.mp4`, made with the clip), so the hook can be swapped
without the original video. Only the strip where the hook sits is replaced, on the clip and on its copy without narration,
so a voice and its words stay as they are.
"""
from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import time
from pathlib import Path

from . import campaigns, checks, media, narrate, overlays
from .config import Settings
from .narrate import NarrationError

log = logging.getLogger(__name__)

HEAD_SEC = media.HOOK_SECONDS + 0.2
STRIP = 620  # how much of the picture's height a hook of four lines can take
MAX_HOOK = 60
WHY = {"dull": "Not exciting enough", "untrue": "Not true", "unclear": "Hard to understand"}


def head_path(folder: Path, clip_id: int) -> Path:
    return folder / f"head-{clip_id}.mp4"


def info(conn: sqlite3.Connection, clip_id: int) -> dict:
    """{"options", "rejected", "look", "state": "" | "setting" | "writing" | "failed", "message", "text"}"""
    row = conn.execute("SELECT hooks FROM clips WHERE id = ?", (clip_id,)).fetchone()
    got = {"options": [], "rejected": [], "look": None, "state": "", "message": "", "text": "", **(json.loads(row["hooks"] or "{}") if row else {})}
    if got["state"] in ("setting", "writing") and time.time() - got.get("at", 0) > narrate.STUCK_SEC:
        got.update(state="failed", message="That stopped before it finished. Try again.")
    return got


def save(conn: sqlite3.Connection, clip_id: int, **changes) -> None:
    conn.execute("UPDATE clips SET hooks = ? WHERE id = ?", (json.dumps({**info(conn, clip_id), **changes, "at": time.time()}), clip_id))
    conn.commit()


def clean(text: str) -> str:
    return " ".join(narrate.clean_script(text).split())[:MAX_HOOK].strip()


def can_change(conn: sqlite3.Connection, clip_id: int) -> bool:
    row = conn.execute("SELECT file_path FROM clips WHERE id = ?", (clip_id,)).fetchone()
    return bool(row and row["file_path"] and head_path(Path(row["file_path"]).parent, clip_id).exists())


def ask(conn: sqlite3.Connection, settings: Settings, clip_id: int, what: str, text: str = "", why: list[str] | None = None, start=None) -> None:
    """what: "hook" puts `text` on the clip; "hooks" turns down the ones shown (why, in words) and writes three new ones."""
    row = narrate._clip(conn, clip_id)
    if not campaigns.hooks_allowed(narrate._campaign(settings, row["campaign_id"])):
        raise NarrationError("The hook is turned off for this campaign.")
    if narrate.busy(conn, clip_id):
        raise NarrationError("I'm still working on this one. Give it a minute.")
    if what == "hook":
        if not can_change(conn, clip_id):
            raise NarrationError("The hook on this clip can't be changed. Make a new version instead.")
        if not (text := clean(text)):
            raise NarrationError("Type the words first.")
        save(conn, clip_id, state="setting", text=text, message="")
    else:
        got = info(conn, clip_id)
        reason = "; ".join([*(why or []), *([clean_reason] if (clean_reason := narrate.clean_script(text)[:300]) else [])]) or narrate.NOT_GOOD
        shown = list(dict.fromkeys(filter(None, [row["hook_text"], *got["options"]])))
        save(conn, clip_id, state="writing", message="", rejected=[*got["rejected"], {"script": " / ".join(shown), "why": reason}][-5:])
    (start or narrate._start)(clip_id, what)


def run(conn: sqlite3.Connection, settings: Settings, clip_id: int, what: str, claude=None) -> bool:
    try:
        if what == "hook":
            _put(conn, settings, clip_id)
            checks.run(conn, settings, clip_id)
        else:
            _write(conn, settings, clip_id, claude)
        return True
    except NarrationError as exc:
        message = str(exc)
    except Exception as exc:
        log.exception("hook of clip %s failed", clip_id)
        message = narrate.trouble_words(exc) if what == "hooks" else "That didn't work. Try again in a minute."
    save(conn, clip_id, state="failed", message=message)
    return False


def _write(conn: sqlite3.Connection, settings: Settings, clip_id: int, claude) -> None:
    from . import ai
    row, got = narrate._clip(conn, clip_id), info(conn, clip_id)
    campaign = narrate._campaign(settings, row["campaign_id"])
    if claude is None:
        import anthropic
        claude = anthropic.Anthropic()
    video = Path(row["plain_path"] or row["file_path"])
    seconds = media.duration(video)
    frames = narrate.stills(video, settings.work_dir / f"hook{clip_id}", [0.2, min(1.5, seconds / 6), *(seconds * f for f in (0.3, 0.5, 0.7, 0.9))])
    new = ai.opening_words(claude, frames, row["title"], campaign.rules if campaign else "", got["rejected"])
    if not new:
        raise NarrationError("I couldn't think of a better one. Type your own.")
    save(conn, clip_id, state="", options=new)


def _put(conn: sqlite3.Connection, settings: Settings, clip_id: int) -> None:
    row, got = narrate._clip(conn, clip_id), info(conn, clip_id)
    folder = Path(row["file_path"]).parent
    head, over = head_path(folder, clip_id), overlays.items(settings.data_dir, row["campaign_id"] or campaigns.OWN_ID)
    room = overlays.room(over) if over else {"hook_top": 260, "words_up": 0}
    olds = {k: row[k] for k in ("file_path", "plain_path") if row[k]}
    new = {k: folder / f"{secrets.token_hex(16)}.mp4" for k in olds}
    try:
        for key, old in olds.items():
            words = media.captions_ass([], 0, HEAD_SEC, "short", got["text"], look=got["look"], **room)
            media.swap_hook(Path(old), head, new[key], words, max(0, room["hook_top"] - 60), STRIP)
        narrate._clip(conn, clip_id)  # it may have been posted or deleted meanwhile
        conn.execute("UPDATE clips SET file_path = ?, media_token = ?, plain_path = ?, hook_text = ? WHERE id = ?", (
            str(new["file_path"]), new["file_path"].stem, str(new["plain_path"]) if "plain_path" in new else None, got["text"], clip_id))
        save(conn, clip_id, state="", message="", options=list(dict.fromkeys([*got["options"], got["text"]]))[-4:])
    except BaseException:
        for path in new.values():
            path.unlink(missing_ok=True)
        raise
    for old in olds.values():
        Path(old).unlink(missing_ok=True)
