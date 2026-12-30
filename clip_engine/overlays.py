"""Banners, logos and other pictures the owner puts on top of a campaign's clips.

Each campaign has its own set, so a promo code's banner only ever lands on that campaign's clips. They are added after the
video is cropped and captioned, so they are never cut off, and the words move out of their way.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import shutil
import subprocess
from pathlib import Path

from . import manual, media

log = logging.getLogger(__name__)

STILL, MOVING = {".png", ".jpg", ".jpeg", ".webp"}, {".gif", ".mp4", ".mov", ".webm", ".m4v", ".mkv"}
MAX_MB = 100
MAX_ITEMS = 5
W, H = 1080, 1920
PLACES = {"top": "Top", "top left": "Top left", "top right": "Top right", "middle": "Middle", "bottom": "Bottom"}
SIZES = {"small": 280, "medium": 560, "large": 900}  # width in pixels of a 1080 wide clip
WHOLE = "whole"  # made for the full tall screen: laid over it exactly
TOP_EDGE, BOTTOM_EDGE, SIDE = 120, 1560, 60  # the apps' own buttons and text cover what is outside these
MAX_HEIGHT = 480


def _folder(data_dir: Path, campaign_id: str) -> Path:
    return data_dir / "overlays" / hashlib.sha256(campaign_id.encode()).hexdigest()[:20]


def items(data_dir: Path, campaign_id: str) -> list[dict]:
    """This campaign's overlays, bottom one first. "path" is where the file is."""
    folder = _folder(data_dir, campaign_id)
    try:
        saved = json.loads((folder / "items.json").read_text())
    except FileNotFoundError:
        return []
    everything = [{**i, "path": str((folder / i["file"]).resolve())} for i in saved]
    if any("crop" not in i for i in everything):  # added before empty edges were trimmed
        for i in everything:
            if "crop" not in i:
                i["crop"] = _visible(i, Path(i["path"]))
        _save(data_dir, campaign_id, everything)
    return everything


def _save(data_dir: Path, campaign_id: str, everything: list[dict]) -> None:
    folder = _folder(data_dir, campaign_id)
    new = folder / "items.new"
    new.write_text(json.dumps([{k: v for k, v in i.items() if k != "path"} for i in everything]))
    new.replace(folder / "items.json")  # in one go: a clip being made never reads half a file


def _input(item: dict, path: str) -> list[str]:
    """ffmpeg input options. These decoders are the ones that keep see-through parts of .webm files."""
    decoder = {"vp9": ["-c:v", "libvpx-vp9"], "vp8": ["-c:v", "libvpx"]}.get(item["codec"], [])
    return [*(["-stream_loop", "-1"] if item["moving"] else ["-loop", "1"]), *decoder, "-i", path]


def _key(item: dict) -> str:
    return f"chromakey=0x{item['green']}:0.17:0.06,despill=type=green," if item["green"] else ""


def _frames(item: dict, path: Path, seconds: float) -> list:
    """A few small RGBA frames spread over the file."""
    import numpy as np
    w, h = max(2, round(160 * min(1, item["w"] / item["h"]))), max(2, round(160 * min(1, item["h"] / item["w"])))
    out = []
    for at in ([seconds * f for f in (0.1, 0.35, 0.6, 0.85)] if item["moving"] and seconds > 0.3 else [0]):
        decoder = _input({**item, "moving": True}, str(path))[2:-2]
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{at:.2f}", *decoder, "-i", str(path), "-frames:v", "1", "-vf",
                              f"{_key(item)}scale={w}:{h},format=rgba", "-f", "rawvideo", "-"], capture_output=True).stdout
        if len(raw) == w * h * 4:
            out.append(np.frombuffer(raw, np.uint8).reshape(h, w, 4))
    return out


def _visible(item: dict, path: Path) -> list[int]:
    """x, y, width, height of the part that ever has something on it. Banner files often sit in a big empty picture, and
    would come out tiny if that were counted. The whole move is watched, so nothing that slides or grows is cut off."""
    import numpy as np
    whole = [0, 0, item["w"], item["h"]]
    scale = min(1, 480 / max(item["w"], item["h"]))
    w, h = max(2, round(item["w"] * scale)), max(2, round(item["h"] * scale))
    decoder = _input({**item, "moving": True}, str(path))[2:-2]
    try:
        raw = subprocess.run(["ffmpeg", "-v", "error", *decoder, "-t", "30", "-i", str(path), "-vf",
                              f"{'fps=8,' if item['moving'] else ''}{_key(item)}scale={w}:{h},format=rgba", "-f", "rawvideo", "-"],
                             capture_output=True, timeout=90).stdout
    except subprocess.TimeoutExpired:
        return whole
    count = len(raw) // (w * h * 4)
    if not count:
        return whole
    seen = np.frombuffer(raw, np.uint8, count * w * h * 4).reshape(count, h, w, 4)[..., 3].max(axis=0) > (90 if item["green"] else 24)
    rows, cols = seen.any(axis=1).nonzero()[0], seen.any(axis=0).nonzero()[0]
    if not len(rows):
        return whole
    edge = 2  # small pixels of slack, for soft edges
    x, y = max(0, int((cols[0] - edge) / scale)), max(0, int((rows[0] - edge) / scale))
    right, bottom = min(item["w"], int((cols[-1] + 1 + edge) / scale)), min(item["h"], int((rows[-1] + 1 + edge) / scale))
    return [x, y, right - x, bottom - y]


def _study(path: Path) -> dict:
    """Size, whether it moves, a green background to remove, and which part of its height has something on it."""
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name,width,height:format=duration",
         "-of", "json", str(path)], capture_output=True, text=True, check=True).stdout)
    stream = probe["streams"][0]
    item = {"w": int(stream["width"]), "h": int(stream["height"]), "codec": stream["codec_name"], "green": "",
            "moving": path.suffix.lower() in MOVING}
    seconds = float(probe.get("format", {}).get("duration") or 0)
    frames = _frames(item, path, seconds)
    if not frames:
        raise ValueError("no picture")
    if min(f[..., 3].min() for f in frames) > 250:  # nothing see-through: is it on a green screen?
        for f in frames:
            corners = [f[y, x, :3].astype(int) for y in (1, -2) for x in (1, -2)]
            if all(g > 120 and g > 1.4 * max(r, b) for r, g, b in corners):
                item["green"] = "".join(f"{round(sum(c[i] for c in corners) / 4):02X}" for i in range(3))
                frames = _frames(item, path, seconds)
                break
    seen = sum((f[..., 3] > 100).astype(int) for f in frames) > 0
    if not seen.any():
        raise ValueError("nothing visible")
    rows = seen.any(axis=1).nonzero()[0]
    item["ink"] = [round(float(rows[0] / len(seen)), 3), round(float((rows[-1] + 1) / len(seen)), 3)]
    item["filled"] = round(float(seen.mean()), 3)
    item["crop"] = _visible(item, path)
    return item


def add(stream, length: int, name: str, data_dir: Path, campaign_id: str) -> dict:
    """Keep a banner or logo for this campaign and guess where it belongs. Raises manual.UploadError in plain words."""
    ext = Path(name or "").suffix.lower()
    if ext not in STILL | MOVING:
        raise manual.UploadError("Choose a picture (png, jpg, webp, gif) or a video (mp4, mov, webm).")
    if length <= 0:
        raise manual.UploadError("That file is empty.")
    if length > MAX_MB * 1024 * 1024:
        raise manual.UploadError(f"That file is over {MAX_MB} MB. A banner should be much smaller.")
    have = items(data_dir, campaign_id)
    if len(have) >= MAX_ITEMS:
        raise manual.UploadError(f"You already have {MAX_ITEMS}. Remove one first.")
    folder = _folder(data_dir, campaign_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{secrets.token_hex(8)}{ext}"
    seen = hashlib.sha256()
    try:
        with open(path, "wb") as out:
            left = length
            while left and (block := stream.read(min(manual.CHUNK, left))):
                out.write(block)
                seen.update(block)
                left -= len(block)
        if left:
            raise manual.UploadError("The file did not arrive completely. Try again.")
        if any(hashlib.sha256(Path(i["path"]).read_bytes()).digest() == seen.digest() for i in have if Path(i["path"]).stat().st_size == length):
            raise manual.UploadError("You already added that one. It is in the list below.")
        try:
            item = _study(path)
        except Exception:
            log.exception("could not read the overlay %s", name)
            raise manual.UploadError("That file can't be opened. Try a png picture or an mp4, mov or webm video.") from None
        tall = item["h"] > item["w"] * 1.5
        if tall and item["filled"] > 0.9:
            raise manual.UploadError("That would cover the whole clip. Choose the banner file on its own, with a see-through "
                                     "or green background.")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    taken = {i["place"] for i in have if i["size"] != WHOLE}
    if tall and item["h"] >= 900:
        place, size = "bottom", WHOLE
    elif item["crop"][2] >= item["crop"][3] * 2 and "bottom" not in taken:
        place, size = "bottom", "large"
    else:
        place, size = ("top left" if "top left" not in taken else "top right"), "small"
    item = {**item, "id": path.stem, "file": path.name, "name": re.sub(r"\s+", " ", Path(name).name)[:60], "place": place, "size": size}
    _save(data_dir, campaign_id, [*have, item])
    return item


def change(data_dir: Path, campaign_id: str, item_id: str, place: str, size: str) -> None:
    have = items(data_dir, campaign_id)
    for i in have:
        if i["id"] == item_id and size in (*SIZES, WHOLE) and place in PLACES:
            i.update(place=place, size=size)
            _save(data_dir, campaign_id, have)


def remove(data_dir: Path, campaign_id: str, item_id: str) -> None:
    have = items(data_dir, campaign_id)
    gone = [i for i in have if i["id"] == item_id]
    if gone:
        _save(data_dir, campaign_id, [i for i in have if i["id"] != item_id])
        Path(gone[0]["path"]).unlink(missing_ok=True)


def remove_all(data_dir: Path, campaign_id: str) -> None:
    shutil.rmtree(_folder(data_dir, campaign_id), ignore_errors=True)


def box(item: dict) -> tuple[int, int, int, int]:
    """x, y, width, height on a 1080x1920 clip."""
    if item["size"] == WHOLE:
        scale = min(W / item["w"], H / item["h"])
        w, h = round(item["w"] * scale), round(item["h"] * scale)
        return (W - w) // 2, (H - h) // 2, w, h
    _, _, wide, high = item["crop"]
    scale = min(SIZES[item["size"]] / wide, MAX_HEIGHT / high)
    w, h = max(2, round(wide * scale)), max(2, round(high * scale))
    x = SIDE if item["place"] == "top left" else W - SIDE - w if item["place"] == "top right" else (W - w) // 2
    y = {"middle": (H - h) // 2, "bottom": BOTTOM_EDGE - h}.get(item["place"], TOP_EDGE)
    return x, y, w, h


def room(everything: list[dict]) -> dict:
    """Where the words can go so nothing covers them: captions_ass(hook_top=, words_up=)."""
    hook_top, words_up = 260, 0
    for i in everything:
        _, y, _, h = box(i)
        top, bottom = (y + i["ink"][0] * h, y + i["ink"][1] * h) if i["size"] == WHOLE else (y, y + h)
        if bottom < H * 0.42:
            hook_top = max(hook_top, round(bottom) + 45)
        elif top > H * 0.5:
            words_up = max(words_up, H - round(top) + 35)
    return {"hook_top": hook_top, "words_up": words_up}


def layer(everything: list[dict], first: int) -> tuple[list[str], str]:
    """(ffmpeg inputs, filter that turns [base] into [v]). `first` is the number of the first of these inputs."""
    inputs, graph, under = [], [], "base"
    for n, item in enumerate(everything):
        x, y, w, h = box(item)
        inputs += _input(item, item["path"])
        over = "v" if n == len(everything) - 1 else f"on{n}"
        cut = "" if item["size"] == WHOLE else "crop={2}:{3}:{0}:{1}:exact=1,".format(*item["crop"])
        graph.append(f"[{first + n}:v]{_key(item)}{'format=rgba,' if cut else ''}{cut}scale={w}:{h},format=rgba[pic{n}];"
                     f"[{under}][pic{n}]overlay={x}:{y}:eof_action=repeat[{over}]")
        under = over
    return inputs, ";".join(graph)


def preview(data_dir: Path, campaign_id: str, work: Path) -> bytes:
    """A sample picture (JPEG) with this campaign's overlays and example words in their real places."""
    everything = items(data_dir, campaign_id)
    work.mkdir(parents=True, exist_ok=True)
    subs = work / f"look-{secrets.token_hex(6)}.ass"
    words = [{"start": 0.1 * i, "end": 9.0 if i == 2 else 0.1 * i + 0.1, "word": w} for i, w in enumerate(("Words", "you", "say"))]
    subs.write_text(media.captions_ass(words, 0, 9, "short", "Opening words here", **room(everything)), encoding="utf-8")
    inputs, graph = layer(everything, 1)
    base = f"[0:v]subtitles={subs.name}:fontsdir={media.FONTS}[{'base' if everything else 'v'}]"
    try:
        return subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=0x4a5a78:s={W}x{H}:r=10:d=3", *inputs, "-filter_complex",
             ";".join(p for p in (base, graph, "[v]scale=540:-1[out]") if p), "-map", "[out]", "-ss", "1.6", "-frames:v", "1",
             "-f", "mjpeg", "-q:v", "4", "-"], cwd=work, capture_output=True, check=True, timeout=60).stdout
    finally:
        subs.unlink(missing_ok=True)
