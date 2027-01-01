"""A look at a finished clip before it is posted: is it sharp, does it start strong, does it follow the campaign's rules?
It only warns, never blocks."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from pathlib import Path

from . import campaigns, manual, media, narrate, overlays
from .config import Settings

log = logging.getLogger(__name__)
MIN_SIDE = 700
SMOOTH = re.compile(r"\b60\s*(?:fps|frames)", re.I)


def wants_60(campaign) -> bool:
    return bool(campaign and SMOOTH.search(campaign.rules or ""))


def measured(settings: Settings, campaign, row, video: Path) -> list[str]:
    """What can be known without asking anybody."""
    found = []
    rate = media.fps(video)
    if wants_60(campaign) and rate < 50:
        found.append(f"This clip is {rate:.0f} frames a second and the campaign asks for 60. Use a 60 FPS video.")
    if media.is_silent(video):
        found.append("This clip has no sound. Add narration if the campaign allows it.")
    if re.search(r"\b(?:banner|logo)\b", campaign.rules or "", re.I) and not overlays.items(settings.data_dir, campaign.id):
        found.append("The rules mention a banner or logo and none is added. Open the campaign's Banner and logo page.")
    if not re.search(r"#ad\b|#sponsored\b|paid partnership|advertisement", row["description"] or "", re.I):
        found.append("The caption doesn't say it's an ad. Put #Ad at the start of it, and turn on the app's paid label when you post.")
    for tag in (campaign.caption_required or "").split():
        if tag.lower() not in (row["description"] or "").lower():
            found.append(f"The caption is missing {tag}.")
    return found


def blurry(files: list[Path]) -> str:
    """A warning when a video the owner gave is too small to look sharp on a phone."""
    side = min((media.narrow_side(f) for f in files if not manual.is_image(f)), default=MIN_SIDE)
    return (f"The video you gave me is small ({side} pixels across), so the clip can look blurry. Use the original file, not a copy "
            "that was sent to you or saved from an app.") if side < MIN_SIDE else ""


def run(conn: sqlite3.Connection, settings: Settings, clip_id: int, claude=None, files: list[Path] | None = None) -> None:
    """Check it and keep the answer on the clip. Never raises: a clip without a check is still a clip."""
    try:
        row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
        own = row is not None and (row["campaign_id"] or campaigns.OWN_ID) == campaigns.OWN_ID
        campaign = campaigns.OWN if own else next((c for c in campaigns.load(settings.data_dir) if row and c.id == row["campaign_id"]), None)
        if campaign is None or not row["file_path"] or not Path(row["file_path"]).exists():
            return
        video, looked = Path(row["file_path"]), False
        soft = blurry(files) if files else info(dict(row)).get("soft", "")
        found = ([soft] if soft else []) + ([] if campaign.personal else measured(settings, campaign, row, video))
        if claude is None and os.environ.get("ANTHROPIC_API_KEY"):
            import anthropic
            claude = anthropic.Anthropic()
        if claude is not None:
            from . import ai
            try:
                seconds, got = media.duration(video), narrate.info(conn, clip_id)
                frames = narrate.stills(video, settings.work_dir / f"check{clip_id}", [*(t for t in (0.1, 1.5, 3.2, 4.8) if t < seconds - 0.2), *(seconds * f for f in (0.5, 0.7, 0.9))])
                facts = f"{seconds:.0f} seconds, {media.fps(video):.0f} frames a second, vertical"
                said = got["script"] if narrate.computer_voice(got) else ""
                found += ai.check_rules(claude, frames, "" if campaign.personal else f"{campaign.name}. {campaign.rules}", row["description"] or "", facts, said)
                looked = True
            except Exception:
                log.exception("could not look at clip %s", clip_id)
        conn.execute("UPDATE clips SET checks = ? WHERE id = ?", (json.dumps({"problems": found[:7], "looked": looked, "soft": soft}), clip_id))
        conn.commit()
    except Exception:
        log.exception("could not check clip %s", clip_id)


def info(clip) -> dict:
    """{"problems": [...], "looked": bool}, or {} when it wasn't checked."""
    return json.loads(clip.get("checks") or "{}")
