"""A look at a finished campaign clip before it is posted: does it follow the campaign's rules? It only warns, never blocks."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from pathlib import Path

from . import campaigns, media, narrate, overlays
from .config import Settings

log = logging.getLogger(__name__)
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
    for tag in (campaign.caption_required or "").split():
        if tag.lower() not in (row["description"] or "").lower():
            found.append(f"The caption is missing {tag}.")
    return found


def run(conn: sqlite3.Connection, settings: Settings, clip_id: int, claude=None) -> None:
    """Check it and keep the answer on the clip. Never raises: a clip without a check is still a clip."""
    try:
        row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
        campaign = next((c for c in campaigns.load(settings.data_dir) if c.id == row["campaign_id"]), None) if row else None
        if campaign is None or campaign.personal or not row["file_path"] or not Path(row["file_path"]).exists():
            return
        video, looked = Path(row["file_path"]), False
        found = measured(settings, campaign, row, video)
        if claude is None and os.environ.get("ANTHROPIC_API_KEY"):
            import anthropic
            claude = anthropic.Anthropic()
        if claude is not None and (campaign.rules or campaign.approved_captions):
            from . import ai
            try:
                seconds, got = media.duration(video), narrate.info(conn, clip_id)
                frames = narrate.stills(video, settings.work_dir / f"check{clip_id}", [0.5, *(seconds * f for f in (0.25, 0.45, 0.65, 0.85))])
                facts = f"{seconds:.0f} seconds, {media.fps(video):.0f} frames a second, vertical"
                said = got["script"] if narrate.computer_voice(got) else ""
                found += ai.check_rules(claude, frames, f"{campaign.name}. {campaign.rules}", row["description"] or "", facts, said)
                looked = True
            except Exception:
                log.exception("could not check clip %s against its rules", clip_id)
        conn.execute("UPDATE clips SET checks = ? WHERE id = ?", (json.dumps({"problems": found[:6], "looked": looked}), clip_id))
        conn.commit()
    except Exception:
        log.exception("could not check clip %s", clip_id)


def info(clip) -> dict:
    """{"problems": [...], "looked": bool}, or {} when it wasn't checked."""
    return json.loads(clip.get("checks") or "{}")
