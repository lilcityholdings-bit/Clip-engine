"""Videos you hand to the engine yourself: a file uploaded from your phone, or a link.

Some campaigns give clippers a source video to download (a Google Drive or Dropbox file, or a
download button) instead of a channel to watch. Those videos are queued here and clipped before
anything the engine finds on its own.
"""
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import db

VIDEO_EXTENSIONS = (".mp4", ".mov", ".mkv", ".webm", ".m4v")
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
ALLOWED_EXTENSIONS = VIDEO_EXTENSIONS + IMAGE_EXTENSIONS
MAX_PIECES = 60  # most files picked at once: 30 pairs of a before and an after
MAX_VIDEOS = 50  # most clips asked for in one go. There is no daily limit on videos you add yourself
BATCH_KEY = "manual_batches"
BATCH_MAX_AGE_HOURS = 24
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "10000"))  # the free space usually decides first
WORK_ROOM = 300 * 1024 * 1024  # kept free next to an upload, for the clips and the database
CHUNK = 1024 * 1024
QUEUE_KEY = "manual_queue"


class UploadError(ValueError):
    """Something the owner can fix; the message says what."""


def upload_dir(data_dir: Path) -> Path:
    return data_dir / "uploads"


BIG = 1_000_000_000  # bytes: bigger files land on the server's own disk, because the saved storage is small


def big_dir() -> Path:
    """Where huge originals wait until a smaller copy is made. Emptied by a restart, unlike uploads/."""
    return Path(os.environ.get("BIG_UPLOAD_DIR") or Path(tempfile.gettempdir()) / "clip-engine-big")


def extension(filename: str) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise UploadError("Upload a video (.mp4, .mov, .mkv, .webm, .m4v) or a photo (.jpg, .png, .webp).")
    return ext


def is_image(path) -> bool:
    return Path(str(path)).suffix.lower() in IMAGE_EXTENSIONS


def check_room(folder: Path, size: int) -> None:
    """Refuse a file that won't fit, before any of it is sent, and say what would."""
    fits = shutil.disk_usage(folder).free - WORK_ROOM
    if fits < size:
        raise UploadError(f"There isn't enough space for this video. It is {size / 1e9:.1f} GB and there is room for "
                          f"{max(0, fits) / 1e9:.1f} GB. Delete some old clips you don't need, then try again.")


def save_upload(stream, length: int, filename: str, data_dir: Path) -> Path:
    """Copy `length` bytes from the request to a new file under uploads/, a megabyte at a time,
    so a large video never has to fit in memory."""
    ext = extension(filename)
    if length <= 0:
        raise UploadError("The file is empty.")
    if length > MAX_UPLOAD_MB * 1024 * 1024:
        raise UploadError(f"That file is over {MAX_UPLOAD_MB} MB. Use a link instead, or trim it first.")
    folder = upload_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    check_room(folder, length)
    path = folder / f"{secrets.token_hex(8)}{ext}"
    remaining = length
    try:
        with open(path, "wb") as out:
            while remaining:
                block = stream.read(min(CHUNK, remaining))
                if not block:
                    raise UploadError("The upload was cut off. Try again on a steady connection.")
                out.write(block)
                remaining -= len(block)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


MAX_PART = 40 * 1024 * 1024  # the phone sends up to 32 MB at a time
_part_lock = threading.Lock()


def save_part(stream, length: int, part_id: str, offset: int, total: int, filename: str, data_dir: Path) -> tuple[str, int]:
    """Add one piece of a file that arrives in pieces, so a dropped connection only costs the last piece. Returns
    (id, bytes held so far): the phone carries on from there, whatever it thought it had sent."""
    ext = extension(filename)
    if not 0 < total <= MAX_UPLOAD_MB * 1024 * 1024:
        raise UploadError("The file is empty." if total <= 0 else f"That file is over {MAX_UPLOAD_MB} MB. Trim it first.")
    if not 0 < length <= MAX_PART:
        raise UploadError("The upload was cut off. Try again.")
    folder = big_dir() if total > BIG else upload_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    if part_id:
        path = _part(part_id, data_dir)
        if path is None:  # cleaned up meanwhile: start again
            while length > 0 and (block := stream.read(min(CHUNK, length))):  # an unread body would look like a lost connection
                length -= len(block)
            return "", 0
        if shutil.disk_usage(folder).free < length + WORK_ROOM / 3:  # something else filled the disk meanwhile
            path.unlink(missing_ok=True)
            raise UploadError("The storage filled up during the upload. Delete some old clips you don't need, then try again.")
    else:
        check_room(folder, total)
        part_id = secrets.token_hex(8)
        path = folder / f"part-{part_id}{ext}"
        path.touch()
    at, left = offset, length
    while left and (block := stream.read(min(CHUNK, left))):  # written as it arrives: what got here before a drop is kept
        with _part_lock:
            if at == path.stat().st_size and at + len(block) <= total:  # else it is a repeat, or another try is ahead of this one
                with open(path, "ab") as out:
                    out.write(block)
        at += len(block)
        left -= len(block)
    return part_id, path.stat().st_size


def _part(part_id: str, data_dir: Path) -> Path | None:
    if not re.fullmatch(r"[0-9a-f]{16}", part_id or ""):
        return None
    return next((p for folder in (upload_dir(data_dir), big_dir()) for p in folder.glob(f"part-{part_id}.*")), None)


def finish_parts(part_id: str, total: int, data_dir: Path) -> Path:
    """The complete file, ready to be queued."""
    path = _part(part_id, data_dir)
    if path is None or path.stat().st_size != total:
        raise UploadError("The video did not arrive completely. Choose it again.")
    return path.rename(path.with_name(path.name.removeprefix("part-")))


def clean_link(url: str) -> str:
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise UploadError("Paste the video's link, starting with https://")
    return url


def clean_text(value: str, limit: int = 120) -> str:
    return re.sub(r"\s+", " ", value or "").strip()[:limit]


def queue(conn: sqlite3.Connection) -> list[dict]:
    return json.loads(db.get(conn, QUEUE_KEY, "[]"))


def being_redone(conn: sqlite3.Connection) -> set[int]:
    """Clips a new version was asked for and isn't ready yet. They are kept until it is."""
    inflight = db.get(conn, INFLIGHT_KEY, "")
    return {i["replaces"] for i in queue(conn) + ([json.loads(inflight)] if inflight else []) if i.get("replaces")}


def add(conn: sqlite3.Connection, item: dict, front: bool = False) -> None:
    items = queue(conn)
    db.put(conn, QUEUE_KEY, json.dumps([item] + items if front else items + [item]))


def pop(conn: sqlite3.Connection) -> dict | None:
    items = queue(conn)
    if not items:
        return None
    db.put(conn, QUEUE_KEY, json.dumps(items[1:]))
    return items[0]


# The item being clipped right now is kept here too, so a restart in the middle of a run (a deploy, a crash)
# doesn't lose your upload: on start-up it goes back to the front of the queue.
INFLIGHT_KEY = "manual_inflight"
MAX_RECOVERIES = 3


def claim(conn: sqlite3.Connection, item: dict) -> None:
    db.put(conn, INFLIGHT_KEY, json.dumps(item))


def release(conn: sqlite3.Connection) -> None:
    db.put(conn, INFLIGHT_KEY, "")


def recover_inflight(conn: sqlite3.Connection) -> bool:
    """Put an item that was being clipped when the server stopped back at the front of the queue (a few tries,
    then its files are deleted). Returns True if there was one."""
    raw = db.get(conn, INFLIGHT_KEY, "")
    if not raw:
        return False
    item = json.loads(raw)
    release(conn)
    attempts = item.get("attempts", 0) + 1
    if attempts >= MAX_RECOVERIES:
        discard(item)
        return False
    add(conn, {**item, "attempts": attempts}, front=True)
    return True


def needed_again(conn: sqlite3.Connection, item: dict) -> bool:
    """True when another waiting item uses the same uploaded file."""
    return any(i.get("ref") == item.get("ref") for i in queue(conn) if i.get("kind") == "file")


def discard(item: dict) -> None:
    """Delete the uploaded file(s) of a queue item that won't be used."""
    if item.get("kind") == "file":
        Path(item["ref"]).unlink(missing_ok=True)
    elif item.get("kind") == "project":
        for name in item.get("files", []):
            Path(name).unlink(missing_ok=True)


# Several files meant to become ONE video arrive one request at a time. They wait here, by batch id,
# until the last one lands; then the whole set is queued as a single "project".

def clean_batch_id(value: str) -> str:
    value = (value or "").strip().lower()
    if value and not re.fullmatch(r"[a-z0-9]{6,40}", value):
        raise UploadError("That upload was not recognised. Reload the page and try again.")
    return value


def _batches(conn: sqlite3.Connection) -> dict:
    return json.loads(db.get(conn, BATCH_KEY, "{}"))


def expire_batches(conn: sqlite3.Connection, now: float | None = None) -> None:
    """Delete the files of a batch that never finished (a dropped connection part-way)."""
    now = time.time() if now is None else now
    batches = _batches(conn)
    fresh = {}
    for batch_id, batch in batches.items():
        if now - batch["at"] > BATCH_MAX_AGE_HOURS * 3600:
            discard({"kind": "project", "files": batch["files"]})
        else:
            fresh[batch_id] = batch
    if fresh != batches:
        db.put(conn, BATCH_KEY, json.dumps(fresh))


def add_to_batch(conn: sqlite3.Connection, batch_id: str, path: Path) -> int:
    """Remember one more file of an unfinished batch; returns how many it holds."""
    expire_batches(conn)
    batches = _batches(conn)
    batch = batches.setdefault(batch_id, {"at": time.time(), "files": []})
    if len(batch["files"]) >= MAX_PIECES:
        Path(path).unlink(missing_ok=True)
        raise UploadError(f"That is more than {MAX_PIECES} files for one video. Use fewer, or make two videos.")
    batch["files"].append(str(path))
    db.put(conn, BATCH_KEY, json.dumps(batches))
    return len(batch["files"])


def clean_length(value: str) -> str:
    """The length chosen for a combined video: "60" (up to a minute) or the default "30" (15 to 30 seconds)."""
    return "60" if (value or "").strip() == "60" else "30"


def clean_captions(value: str) -> list[str]:
    """Captions the owner typed, one per line (150 characters each)."""
    lines = [re.sub(r"[\x00-\x1f\x7f]", " ", line).strip() for line in (value or "").splitlines()]
    return [line[:150] for line in lines if line][:MAX_VIDEOS]


NOTES_MAX = 1500  # talking fills a box faster than typing


def clean_subtitles(text: str) -> list[list]:
    """A subtitle file (.srt or .vtt) as [start, end, words]. Its words become the captions, instead of what was heard."""
    def seconds(stamp: str) -> float:
        h, m, s = (["0"] + stamp.replace(",", ".").split(":"))[-3:]
        return int(h) * 3600 + int(m) * 60 + float(s)
    stamp = r"((?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3})"
    lines = []
    for block in re.split(r"\n\s*\n", (text or "").replace("\r", "")):
        found = re.search(stamp + r"\s*-->\s*" + stamp + r"[^\n]*\n(.+)", block, re.S)
        if found:
            start, end, words = seconds(found[1]), seconds(found[2]), clean_text(re.sub(r"<[^>]*>", "", found[3]), 300)
            if words and end > start:
                lines.append([start, end, words])
    return sorted(lines)[:3000]


def clean_notes(value: str) -> str:
    """The owner's own instructions for how a video should be cut (kept short; control characters removed)."""
    text = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", value or "")).strip()
    return text[:NOTES_MAX]


LENGTH_CHOICES = {"10-20": "10 to 20 seconds", "15-25": "15 to 25 seconds", "25-35": "25 to 35 seconds",
                  "35-58": "35 to 58 seconds"}


def clean_seconds(value: str) -> str:
    """The clip length you chose, "10-20" and so on, or "" to let the engine decide."""
    value = (value or "").strip()
    return value if value in LENGTH_CHOICES else ""


def seconds_range(value: str) -> tuple[int, int] | None:
    value = clean_seconds(value)
    if not value:
        return None
    lo, hi = value.split("-")
    return int(lo), int(hi)


_UNITS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
          "seventeen eighteen nineteen").split()
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60}
_PLACE = r"(?:at|from|after|before|first|last|skip|past|around the|remove|cut|the)"


def _digits(text: str) -> str:
    """Spoken numbers as digits: "twenty five" is 25."""
    tens, units = "|".join(_TENS), "|".join(_UNITS[1:10])
    text = re.sub(rf"\b({tens})[\s-]({units})\b", lambda m: str(_TENS[m[1]] + _UNITS.index(m[2])), text)
    text = re.sub(rf"\b({tens})\b", lambda m: str(_TENS[m[1]]), text)
    text = re.sub(rf"\b({'|'.join(_UNITS)})\b", lambda m: str(_UNITS.index(m[1])), text)
    return re.sub(r"\ba few\b", "3", re.sub(r"\b(?:a )?couple(?: of)?\b", "2", text))


def length_for(seconds: float) -> str:
    """The length choice closest to a number of seconds."""
    return min(LENGTH_CHOICES, key=lambda k: abs(sum(map(int, k.split("-"))) / 2 - seconds))


def understand(text: str, options: dict[str, str] | None = None) -> dict:
    """What the owner said or typed, as form choices: how many clips, how long, which campaign, a link, a caption.

    options: campaign id -> name. Anything not mentioned is "" (0 for count). No AI and no cost: the whole sentence
    also goes to Claude as the instructions, so nothing said here is lost if it isn't recognised.
    """
    said = clean_text(text, 2000)
    link = re.search(r"https?://\S+", said)
    url = link[0].rstrip(".,)") if link else ""
    words = _digits(re.sub(r"https?://\S+", " ", said).lower())
    found = {"count": 0, "seconds": "", "campaign": "", "url": url, "caption": ""}

    # length first, so the 30 in "a 30 second clip" isn't taken for a number of clips
    words = re.sub(r"\bhalf a minute\b", "30 seconds", words)
    words = re.sub(r"\b(?:a|1)[\s-]minute\b(?! in\b| mark\b)", "58 seconds", words)
    words = re.sub(r"\bbetween (\d+) and (\d+)", r"\1 to \2", words)
    span = re.search(r"\b(\d+)\s*(?:to|-|or)\s*(\d+)[\s-]*(?:seconds?|secs?)\b", words)
    if span:
        found["seconds"] = length_for((int(span[1]) + int(span[2])) / 2)
        words = words.replace(span[0], " ")
    for m in re.finditer(rf"(?:\b({_PLACE})\s+)?\b(\d+)[\s-]*(?:seconds?|secs?)\b(\s+(?:in|mark)\b)?", words):
        if not found["seconds"] and not m[1] and not m[3]:
            found["seconds"] = length_for(int(m[2]))
    words = re.sub(r"\b\d+[\s-]*(?:seconds?|secs?|minutes?|mins?)\b", " ", words)
    many = re.search(r"\b(\d+)\s+(?:[a-z']+\s+){0,3}?(?:clips?|shorts|reels|tiktoks)\b", words)
    one = re.search(r"\b(?:make|cut|create|give|get|want|need|just|only)\s+(?:me\s+)?(?:a|an|one)\s+(?:[a-z']+\s+){0,3}?clip\b", words)
    if many and int(many[1]):
        found["count"] = min(MAX_VIDEOS, int(many[1]))
    elif one:
        found["count"] = 1

    plain = f" {' '.join(re.findall(r'[a-z0-9]+', said.lower()))} "
    hits = []
    for key, name in (options or {}).items():
        full = " ".join(re.findall(r"[a-z0-9]+", name.lower()))
        if full and f" {full} " in plain:
            hits.append((len(full), key))
    if hits:
        found["campaign"] = max(hits)[1]
    elif re.search(r"\bmy own (?:clips?|videos?|page|channel)\b|\bno campaign\b|\bwithout a campaign\b", plain):
        found["campaign"] = "_own" if "_own" in (options or {}) else ""

    caption = re.search(r"\bcaption\s*(?:should |to |must )?(?:say|says|saying|is|be|:)[:,]?\s+[\"“]?([^\"”.!?]+[!?]?)", said, re.I)
    if caption:
        found["caption"] = caption[1].strip()[:150]
    return found


REDO_KEY = "redo_sources"
REDO_DAYS = 3


def keep_for_redo(conn: sqlite3.Connection, identifier: str, item: dict) -> None:
    """Keep an upload (its files) for a few days so a rejected clip can be redone with new instructions."""
    import time
    kept = _redo(conn)
    kept[identifier] = {"item": item, "until": time.time() + REDO_DAYS * 86400}
    db.put(conn, REDO_KEY, json.dumps(kept))


def _redo(conn: sqlite3.Connection) -> dict:
    try:
        return json.loads(db.get(conn, REDO_KEY, "{}") or "{}")
    except ValueError:
        return {}


def take_for_redo(conn: sqlite3.Connection, identifier: str) -> dict | None:
    """The kept upload for a source, removed from the store (it goes back in the queue), or None if it is gone."""
    kept = _redo(conn)
    entry = kept.pop(identifier, None)
    if entry is None:  # another clip of the same video is being redone: share its file
        inflight = db.get(conn, INFLIGHT_KEY, "")
        waiting = queue(conn) + ([json.loads(inflight)] if inflight else [])
        return next((i for i in waiting if i.get("kind") == "file" and f"upload:{Path(i['ref']).stem}" == identifier), None)
    db.put(conn, REDO_KEY, json.dumps(kept))
    item = entry["item"]
    if item.get("kind") == "file" and not Path(item["ref"]).exists():
        return None
    if item.get("kind") == "project" and not any(Path(f).exists() for f in item.get("files", [])):
        return None
    return item


def expire_redo(conn: sqlite3.Connection) -> None:
    """Delete kept uploads older than REDO_DAYS."""
    import time
    kept = _redo(conn)
    live = {k: v for k, v in kept.items() if v.get("until", 0) > time.time()}
    for k, v in kept.items():
        if k not in live:
            discard(v["item"])
    if live != kept:
        db.put(conn, REDO_KEY, json.dumps(live))


def redo_files(conn: sqlite3.Connection) -> list[str]:
    out: list[str] = []
    for v in _redo(conn).values():
        item = v["item"]
        out += [item["ref"]] if item.get("kind") == "file" else item.get("files", [])
    return out


def clean_count(value: str) -> int:
    """How many different videos to make from a set of files, or clips from one video: 1 to MAX_VIDEOS."""
    try:
        return max(1, min(MAX_VIDEOS, int(value)))
    except (TypeError, ValueError):
        return 1


def finish_batch(conn: sqlite3.Connection, batch_id: str, item: dict) -> int:
    """Queue the batch's files, in the order they were uploaded, as one video to build. Returns the file count."""
    batches = _batches(conn)
    batch = batches.pop(batch_id, None)
    db.put(conn, BATCH_KEY, json.dumps(batches))
    if not batch or not batch["files"]:
        raise UploadError("Those files did not arrive. Try again.")
    if len(batch["files"]) == 1 and not is_image(batch["files"][0]):
        # one video has nothing to be combined with: cut it into clips instead
        add(conn, {**item, "kind": "file", "ref": batch["files"][0],
                   "title": item.get("title") or Path(batch["files"][0]).stem[:60]})
    else:
        add(conn, {**item, "kind": "project", "files": batch["files"]})
    return len(batch["files"])
