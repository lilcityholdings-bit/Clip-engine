"""One production cycle (find → clip → upload) and one scoring cycle (views → strategy).

Two source modes:
- campaign mode (any live clipping campaigns configured): clip the newest videos
  of creators who pay per view, and learn which campaigns earn the most.
- archive mode (no campaigns): clip public-domain videos from the Internet Archive.
"""
from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import urlsplit

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the Anthropic library takes ~45 MB; only the clip-making process needs it
    import anthropic

from . import ai, campaigns, checks, db, example, hooks, manual, media, moments, narrate, overlays, policy, sources, strategy, trends
from .config import Settings
from .db import clips_today, posts_today
from .layout import Layout, fit
from .platforms import ALL_PLATFORMS, PublishError, is_manual, next_slot, slot_at
from .youtube import YouTube

log = logging.getLogger(__name__)
MIN_CAMPAIGN_VIDEO_SEC = 5 * 60
MAX_ATTEMPTS = 3


@dataclass
class Job:
    arms: dict[str, str]
    src: sources.Source
    footer: str                 # appended to every clip's description
    campaign: campaigns.Campaign | None = None
    item: dict | None = None    # the queued video you handed over, if this job came from one
    whole: bool = False         # videos built from several of your files: each is posted as one clip, uncut
    windows: list | None = None  # whole jobs: where each built video starts and ends in the working file
    titles: list | None = None   # whole jobs: the caption of each built video


def attribution(src: sources.Source, fmt: str) -> str:
    lines = [
        f'Clip from "{src.title}" by {src.creator}.',
        f"Source: {src.page_url}",
        f"License: {sources.license_name(src.license_url)} ({src.license_url})",
        "Changes: trimmed, reformatted and captioned.",
    ]
    if "by-sa" in src.license_url.lower():
        lines.append("This clip is shared under the same license.")
    if fmt == "short":
        lines.append("#Shorts")
    return "\n".join(lines)


def _seen(conn: sqlite3.Connection, identifier: str) -> bool:
    return conn.execute("SELECT 1 FROM sources WHERE identifier = ?", (identifier,)).fetchone() is not None


# --- archive mode ----------------------------------------------------------

def candidate_topics(conn: sqlite3.Connection, claude: anthropic.Anthropic, yt: YouTube | None) -> list[str]:
    best = [r["arm"] for r in strategy.leaderboard(conn) if r["dimension"] == "topic"][:5]
    try:
        trending = yt.trending_titles() if yt else []
    except Exception:
        log.exception("could not load trending videos; using evergreen topics")
        trending = []
    topics = ai.trend_topics(claude, trending, best)
    return list(dict.fromkeys(topics + best))


def find_archive_source(conn: sqlite3.Connection, topic: str) -> sources.Source | None:
    for identifier in sources.search(topic):
        if _seen(conn, identifier):
            continue
        try:
            src = sources.fetch(identifier)
        except Exception:
            log.exception("metadata failed for %s", identifier)
            continue
        if src:
            return src
    return None


def archive_job(conn: sqlite3.Connection, claude: anthropic.Anthropic, yt: YouTube | None,
                music: list[str] | None = None) -> Job | None:
    arms = strategy.plan(conn, candidate_topics(conn, claude, yt), music=music)
    src = find_archive_source(conn, arms["topic"])
    for fallback in ai.EVERGREEN_TOPICS:
        if src:
            break
        log.info("no new licensed video for %r, trying %r", arms["topic"], fallback)
        arms["topic"] = fallback
        src = find_archive_source(conn, fallback)
    if not src:
        return None
    return Job(arms, src, attribution(src, arms["format"]))


# --- campaign mode ---------------------------------------------------------

def find_campaign_source(conn: sqlite3.Connection, campaign: campaigns.Campaign) -> sources.Source | None:
    """Newest video from the campaign's sources that hasn't been clipped yet."""
    for source_url in campaign.sources:
        try:
            videos = campaigns.latest_videos(source_url)
        except Exception:
            log.exception("could not list %s", source_url)
            continue
        for url in videos:
            if not url or _seen(conn, url):
                continue
            if policy.watermarked(url):
                log.info("skipping %s: videos from that app carry a watermark", url)
                continue
            try:
                src = campaigns.describe(campaign, url)
            except Exception:
                log.exception("could not read %s", url)
                continue
            if src.duration >= MIN_CAMPAIGN_VIDEO_SEC:
                return src
    return None


def campaign_job(conn: sqlite3.Connection, live: list[campaigns.Campaign],
                 music: list[str] | None = None) -> Job | None:
    remaining = list(live)
    while remaining:
        ids = [c.id for c in remaining]
        campaign = campaigns.by_id(remaining)[strategy.choose(conn, "campaign", ids)]
        formats = [f for f in campaign.formats if f in strategy.FORMATS] or ["short"]
        arms = strategy.plan(conn, [campaign.id], subject_dim="campaign", formats=formats,
                             music=music if campaign.allow_music else None)
        src = find_campaign_source(conn, campaign)
        if src:
            return Job(arms, src, campaigns.caption_lines(campaign, src, arms["format"]), campaign)
        log.info("campaign %s has no new videos", campaign.id)
        remaining.remove(campaign)
    return None


def _with_notes(rules: str, notes: str) -> str:
    """The campaign's rules plus the owner's own instructions for this video, which Claude must follow."""
    if not notes:
        return rules
    mine = (f"The owner's own instructions for this video (follow them, as long as they don't break the rules "
            f"above): {notes}")
    return f"{rules}\n\n{mine}" if rules else mine


def manual_job(conn: sqlite3.Connection, live: list[campaigns.Campaign],
               music: list[str] | None = None, claude: anthropic.Anthropic | None = None) -> Job | None:
    """The oldest video you handed over (uploaded or by link) whose campaign is still live."""
    by_id = campaigns.by_id(live)
    while (item := manual.pop(conn)) is not None:
        manual.claim(conn, item)  # until its clips are made, a restart puts it back in the queue
        campaign = by_id.get(item.get("campaign_id"))
        if campaign is None:
            log.info("dropping %s: its campaign isn't live", item)
            manual.discard(item)
            continue
        whole, windows, titles = False, None, None
        try:
            if item["kind"] == "project":
                src, windows, titles = _build_project(item, campaign, claude)
                whole = True
            elif item["kind"] == "file":
                path = Path(item["ref"])
                src = sources.Source(
                    identifier=f"upload:{path.stem}", title=item.get("title") or path.stem,
                    creator=item.get("creator") or ("" if campaign.personal else campaign.name), license_url=campaign.program_url,
                    video_url=str(path), duration=media.duration(path), page=campaign.program_url)
            else:
                if (_seen(conn, item["ref"]) and not item.get("redo")) or policy.watermarked(item["ref"]):
                    log.info("dropping %s: already clipped or watermarked", item["ref"])
                    continue
                src = campaigns.describe(campaign, item["ref"])
                if item.get("creator"):
                    src.creator = item["creator"]
        except Exception:
            log.exception("could not read the video you added: %s", item)
            if item["kind"] == "file" and not Path(item["ref"]).exists():
                _note(conn, f'"{item.get("title") or "Your video"}" was lost when the app restarted. Please add it again.')
            if item["kind"] == "url":
                _note(conn, f"Could not read the link {item['ref'][:80]}. YouTube often blocks the server; download the "
                            "video to your phone and upload the file instead.")
            manual.discard(item)
            continue
        formats = [f for f in campaign.formats if f in strategy.FORMATS] or ["short"]
        arms = strategy.plan(conn, [campaign.id], subject_dim="campaign", formats=formats,
                             music=music if campaign.allow_music else None)
        if whole:
            arms["format"] = "short"  # the video is built vertical
        return Job(arms, src, campaigns.caption_lines(campaign, src, arms["format"]), campaign, item, whole, windows, titles)
    manual.release(conn)
    return None


def finish(claude, video: Path, start: float, end: float, clip: dict, words: list[dict], campaign, rules: str, lessons: str, work: Path, needed: bool = False, at=None) -> dict:
    """What makes a cut hold people: zooms, strong words, a call to action and, when the hook is weak, a better one. {} if Claude can't be asked."""
    try:
        work.mkdir(parents=True, exist_ok=True)
        seconds = end - start
        count = max(4, min(14, round(seconds / 1.5)))
        frames = [(t, media.frame_at(video, work / "finish.jpg", at(t) if at else start + t)) for t in (seconds * (n + 0.3) / count for n in range(count))]
        said = " ".join(w["word"].strip() for w in words if w["start"] >= start - 0.05 and w["end"] <= end + 0.05)
        return ai.finish(claude, frames, seconds=seconds, title=clip["title"], hook=clip.get("hook_text", ""), said=said, rules=rules,
                         own_words=campaigns.hooks_allowed(campaign), lessons=lessons)
    except Exception as exc:
        if needed and ai.trouble(exc):  # without a grade it can't be made: wait until Claude can be asked
            raise
        log.exception("could not put the last touches on %s", clip["title"])
        return {}


STORY_CUTS = 3  # cut as a story once, then up to twice more while the grade is too low

HOPELESS = 25    # a story this far below the score needed is not worth more tries


def _points(touch: dict) -> int:
    return (touch.get("grades") or {}).get("score", 0)


def _length(parts: list) -> float:
    return sum(b - a for a, b in parts)


def _said(words: list[dict], parts: list) -> list[dict]:
    """The words of a clip made of these parts. Each part starts a new caption, so two sentences never run together."""
    out, at = [], 0.0
    for part in parts:
        new = [{**w, "start": w["start"] + at, "end": w["end"] + at} for w in moments.retime(words, [part]) if w["end"] > 0.1]
        out += [{**w, "opens": True} for w in new[:1]] + new[1:]
        at += part[1] - part[0]
    return out


def _moment_in(parts: list, t: float) -> float:
    """Where in the whole video second t of a clip made of these parts comes from."""
    for a, b in parts:
        if t < b - a:
            return a + max(t, 0)
        t -= b - a
    return parts[-1][1] - 0.05


def _story(claude, video: Path, clip: dict, touch: dict, words: list[dict], lines: list[dict], visual: bool, taken: list, lo: float, hi: float, first: float, last: float,
           campaign, rules: str, work: Path) -> dict | None:
    """The same moment cut as a small story (hook, build, turn, payoff), or None when that can't be done."""
    try:
        work.mkdir(parents=True, exist_ok=True)
        a, b = max(first, clip["start"] - 15), min(last, clip["end"] + 15)
        for x, y in taken:  # keep clear of the footage of the clips made so far
            a, b = (max(a, y) if y <= clip["start"] + 0.5 else a), (min(b, x) if x >= clip["end"] - 0.5 else b)
        if b - a < lo:
            return None
        times = [a + 0.1 + (b - a - 0.3) * n / 23 for n in range(24)]
        cuts = [round(a + c, 2) for c in media.scene_cuts(video, start=a, seconds=b - a)]
        said = " ".join(f"[{w['start']:.1f}] {w['word'].strip()}" if n % 6 == 0 else w["word"].strip()
                        for n, w in enumerate(w for w in words if a <= w["start"] < b))
        got = ai.story(claude, [(t, media.frame_at(video, work / "story.jpg", t)) for t in times], start=clip["start"], end=clip["end"],
                       hook=touch.get("hook") or clip.get("hook_text", ""), grades=touch.get("grades"), fix=touch.get("fix", ""), said=said, cuts=cuts, min_sec=lo, max_sec=hi,
                       rules=rules, own_words=campaigns.hooks_allowed(campaign))

        def tidy(t: float) -> float:  # a shot change just beside a cut would flash
            near = min([a, *cuts, b], key=lambda c: abs(c - t))
            return near if abs(near - t) < 0.35 else t

        def whole_line(t: float, side: str) -> float:  # never start or stop in the middle of what someone says
            line = next((s for s in lines if s["start"] + 0.1 < t < s["end"] - 0.1), None)
            return line[side] if line and abs(line[side] - t) <= 2.5 else t
        parts = []
        for x, y in got["parts"]:
            x, y = max(a, x), min(b, y)
            piece = {"start": whole_line(tidy(x), "start"), "end": whole_line(tidy(y), "end")} if visual else snap_to_words({"start": x, "end": y}, words)
            x, y = max(a, piece["start"]), min(b, piece["end"])
            if y - x >= 0.7:
                parts.append((round(x, 3), round(y, 3)))
        later = parts[1:] if parts and _length(parts[:1]) <= 3.5 else parts  # only a short flash at the start may come from later
        if not parts or any(n[0] < p[1] - 0.05 for p, n in zip(later, later[1:])) or not lo - 1 <= _length(parts) <= hi + 2:
            return None
        whole = (min(p[0] for p in parts), max(p[1] for p in parts))
        if not all(moments.is_distinct(p, taken) for p in parts):
            return None
        return {**clip, "start": whole[0], "end": whole[1], "parts": parts if len(parts) > 1 else None, "hook_text": got["hook_text"] or clip.get("hook_text", "")}
    except Exception as exc:
        if ai.trouble(exc):
            raise
        log.exception("could not cut %s as a story", clip["title"])
        return None


def _english(claude, video: Path, segments: list[dict], words: list[dict], work: Path) -> tuple[list[dict], list[dict]]:
    """Captions are in English, also when the video isn't. Lines that can't be put in English are left out, never shown as empty boxes."""
    other = [s for s in segments if moments.foreign(s["text"])]
    if not other:
        return segments, words
    said: list[str] = []
    try:
        work.mkdir(parents=True, exist_ok=True)
        for n in range(0, len(other), 40):
            said += ai.in_english(claude, [(s, media.frame_at(video, work / "line.jpg", (s["start"] + s["end"]) / 2)) for s in other[n:n + 40]])
    except Exception as exc:
        if (ai.trouble(exc) or ("",))[0] == "account":
            raise
        log.exception("could not put the words in English")
    said += [""] * (len(other) - len(said))
    kept = [s for s in segments if s not in other] + [{**s, "text": text} for s, text in zip(other, said) if text and not moments.foreign(text)]
    fresh = [w for s, text in zip(other, said) if text and not moments.foreign(text) for w in moments.spread(text, s["start"], s["end"])]
    own = [w for w in words if not moments.foreign(w["word"]) and not any(s["start"] - 0.05 <= w["start"] < s["end"] for s in other)]
    return sorted(kept, key=lambda s: s["start"]), sorted(own + fresh, key=lambda w: w["start"])


def _aim(claude, video: Path, start: float, end: float, work: Path) -> Layout:
    """How a wide picture with no clear face to follow fills a phone screen: Claude says what matters in each shot."""
    try:
        width, height = media._dimensions(video)
        if width <= height * 1.2:
            return Layout("blur")
        edges = [0.0]
        for cut in media.scene_cuts(video, start=start, seconds=end - start):
            if cut - edges[-1] >= 0.5 and end - start - cut >= 0.3:
                edges.append(cut)
        if len(edges) > 30:  # a montage that fast is best shown whole
            return Layout("blur")
        lengths = [b - a for a, b in zip(edges, [*edges[1:], end - start])]
        seen = ai.aim(claude, [media.frame_at(video, work / "aim.jpg", start + a + n / 2) for a, n in zip(edges, lengths)])
        return fit([(a, n, *s) for a, n, s in zip(edges, lengths, seen)], width, height)
    except Exception:
        log.exception("could not aim the picture; showing it whole")
        return Layout("blur")


def _smooth(videos: list[Path]) -> dict:
    """60 frames a second when every video has them. A rate that can't be read is no reason to lose the video."""
    try:
        return {"rate": 60} if videos and all(media.fps(v) >= 50 for v in videos) else {}
    except Exception:
        log.exception("could not read the frame rate")
        return {}


def _build_project(item: dict, campaign: campaigns.Campaign, claude: anthropic.Anthropic | None = None):
    """Join the files you uploaded (videos and photos) into one vertical video, or into several different ones
    when you asked for more than one. Claude chooses the order and the split (the upload order if it isn't
    available). Returns (source, windows, titles): the working file and, per finished video, where it sits in
    the file and its caption."""
    files = [Path(f) for f in item["files"] if Path(f).exists()]
    if not files:
        raise FileNotFoundError("none of the uploaded files are left")
    stem = Path(files[0]).stem
    work = files[0].parent / f"build-{stem}"
    chosen = manual.seconds_range(item.get("seconds", ""))
    if chosen:  # a length you picked beats the 30/60 choice
        budget = min(chosen[1], media.COMPILATION_MAX_SEC)
    else:
        budget = media.COMPILATION_MAX_SEC if item.get("length") == "60" else media.COMPILATION_DEFAULT_SEC
    base = item.get("title") or campaign.label or "My video"
    smooth, quick = _smooth([f for f in files if not manual.is_image(f)]), set()
    count = max(1, min(item.get("count", 1), len(files), manual.MAX_VIDEOS))
    out = files[0].parent / f"{stem}-combined.mp4"
    try:
        if count > 1:
            groups = arrange_groups(claude, files, campaign, work, count, base, item.get("notes", ""), quick)
            built, windows = media.assemble_many([g for g, _ in groups], out, work, budget, **smooth, **({"quick": quick} if quick else {}))
            titles = [t for _, t in groups]
        else:
            title = base
            if claude is not None and len(files) > 1:
                if item.get("title"):
                    files = arrange(claude, files, campaign, work, item.get("notes", ""), quick)
                else:  # no title typed: Claude orders the files and writes the caption in one go
                    [(files, title)] = arrange_groups(claude, files, campaign, work, 1, base, item.get("notes", ""), quick)[:1]
            built = media.assemble(files, out, work, budget, **smooth, **({"quick": quick} if quick else {}))
            windows, titles = [(0.0, media.duration(built))], [title]
    finally:
        shutil.rmtree(work, ignore_errors=True)
    src = sources.Source(
        identifier=f"upload:{stem}", title=base,
        creator=item.get("creator") or ("" if campaign.personal else campaign.name),
        license_url=campaign.program_url, video_url=str(built), duration=media.duration(built),
        page=campaign.program_url)
    return src, windows, titles


def split_evenly(weights: list[float], count: int) -> list[list[int]]:
    """Cut a list of pieces (with their on-screen seconds) into `count` runs of about equal length, keeping order."""
    count = max(1, min(count, len(weights)))
    target = sum(weights) / count
    groups: list[list[int]] = [[] for _ in range(count)]
    before = 0.0
    for i, w in enumerate(weights):
        groups[min(count - 1, int((before + w / 2) / target))].append(i)
        before += w
    return [g for g in groups if g]


def arrange_groups(claude: anthropic.Anthropic | None, files: list[Path], campaign: campaigns.Campaign, work: Path,
                   count: int, base: str, notes: str = "", quick: set[Path] | None = None) -> list[tuple[list[Path], str]]:
    """Split the files into `count` different videos, each with a caption: Claude looks at a frame of each file
    and decides the split, the order and the captions. Any problem: an even split in upload order, captioned
    "<title> 1", "<title> 2" ..."""
    weights = [media.IMAGE_SEC if manual.is_image(f) else min(media.duration(f), media.COMPILATION_MAX_SEC) for f in files]
    even = [([files[i] for i in run], f"{base} {n}" if count > 1 else base)
            for n, run in enumerate(split_evenly(weights, count), 1)]
    if claude is None:
        return even
    try:
        work.mkdir(parents=True, exist_ok=True)
        pieces = []
        for i, f in enumerate(files):
            photo = manual.is_image(f)
            label = "photo" if photo else f"video, {media.duration(f):.0f} seconds"
            pieces.append((label, media.thumbnail(f, work / f"thumb{i}.jpg", photo)))
        brief = "; ".join(x for x in (campaign.label, campaign.niche, campaign.rules, notes and f"owner's instructions: {notes}") if x)
        result = ai.plan_videos(claude, pieces, brief, count)
        used: set[int] = set()
        groups: list[tuple[list[Path], str]] = []
        for v in result.get("videos", []):
            picked = [i for i in dict.fromkeys(v.get("pieces", []))
                      if isinstance(i, int) and 0 <= i < len(files) and i not in used]
            if not picked:
                continue
            used.update(picked)
            title = manual.clean_text(v.get("title", ""), 100) or (f"{base} {len(groups) + 1}" if count > 1 else base)
            groups.append(([files[i] for i in picked], title))
            if quick is not None and v.get("before_after") and len(picked) > 1:
                quick.add(files[picked[0]])
        for d in result.get("dropped", []):
            log.info("left out piece %s: %s", d.get("piece"), d.get("why"))
        if not groups:
            raise ValueError(f"no usable videos in {result!r}")
        return groups[:count]
    except Exception:
        log.exception("could not plan the videos; splitting evenly in upload order")
        return even


def arrange(claude: anthropic.Anthropic, files: list[Path], campaign: campaigns.Campaign, work: Path,
            notes: str = "", quick: set[Path] | None = None) -> list[Path]:
    """Claude looks at a frame of each file, picks the order, and leaves out unusable ones (blurry,
    duplicate, watermarked). Any problem: keep the upload order, so a video is always made."""
    try:
        work.mkdir(parents=True, exist_ok=True)
        pieces = []
        for i, f in enumerate(files):
            photo = manual.is_image(f)
            label = "photo" if photo else f"video, {media.duration(f):.0f} seconds"
            pieces.append((label, media.thumbnail(f, work / f"thumb{i}.jpg", photo)))
        brief = "; ".join(x for x in (campaign.label, campaign.niche, campaign.rules, notes and f"owner's instructions: {notes}") if x)
        result = ai.arrange_pieces(claude, pieces, brief)
        order = list(dict.fromkeys(i for i in result.get("order", []) if isinstance(i, int) and 0 <= i < len(files)))
        if not order:
            raise ValueError(f"no usable order in {result!r}")
        for d in result.get("dropped", []):
            log.info("left out piece %s: %s", d.get("piece"), d.get("why"))
        if quick is not None and result.get("before_after") and len(order) > 1:
            quick.add(files[order[0]])
        return [files[i] for i in order]
    except Exception:
        log.exception("could not arrange the pieces; keeping the upload order")
        return files


# --- shared ----------------------------------------------------------------

def track_record(conn: sqlite3.Connection, n: int = 5, min_scored: int = 8) -> str:
    """Best and worst scored clips, for Claude to learn from. Empty until there's enough data."""
    turned_down = conn.execute("SELECT title, hook_text, reject_why FROM clips WHERE reject_why != '' ORDER BY id DESC LIMIT 8").fetchall()
    lessons = ("The owner turned these clips down. Don't make the same mistake again:\n" + "\n".join(
        f'- "{(r["title"] or "")[:80]}", hook "{r["hook_text"] or ""}": {r["reject_why"]}' for r in turned_down)) if turned_down else ""
    count = conn.execute("SELECT COUNT(*) FROM clips WHERE scored_at IS NOT NULL").fetchone()[0]
    if count < min_scored:
        return lessons

    def fmt(rows) -> str:
        return "\n".join(f'- {r["views"]:,} views: title "{r["title"]}", hook "{r["hook_text"] or ""}", '
                         f'{r["end_sec"] - r["start_sec"]:.0f}s' for r in rows)

    query = ("SELECT title, hook_text, views, start_sec, end_sec FROM clips WHERE scored_at IS NOT NULL"
             " ORDER BY views {} LIMIT ?")
    best = conn.execute(query.format("DESC"), (n,)).fetchall()
    worst = conn.execute(query.format("ASC"), (min(n, count - n) if count > n else 0,)).fetchall()
    return f"Top performers:\n{fmt(best)}\nWorst performers:\n{fmt(worst)}" + (f"\n{lessons}" if lessons else "")


def niche_of(campaign: campaigns.Campaign | None, arms: dict) -> str:
    if campaign and not campaign.personal:
        return campaign.niche or campaign.name
    return arms.get("topic", "education")


PLAIN_CAPTIONS = (" Titles and captions must be plain and descriptive: say what the clip shows. Quote only words "
                  "that are actually spoken in the clip. No claims, superlatives, predictions or invented lines, "
                  "and no hype hooks.")


def caption_rules(campaign: campaigns.Campaign | None) -> str:
    """The campaign's rules for Claude. A campaign with a strict disclosure layout also gets the plain-caption rule."""
    if campaign is None:
        return ""
    return campaign.rules + (PLAIN_CAPTIONS if campaign.disclosure_line else "")


def approved_caption(conn: sqlite3.Connection, campaign: campaigns.Campaign) -> str:
    """The next of the campaign's approved captions, in turn, so consecutive clips don't repeat one."""
    made = conn.execute("SELECT COUNT(*) FROM clips WHERE campaign_id = ?", (campaign.id,)).fetchone()[0]
    return campaign.approved_captions[made % len(campaign.approved_captions)]


CAPTION_MAX = 2200  # the most TikTok and Instagram take


def change_caption(conn: sqlite3.Connection, settings: Settings, clip_id: int, text: str) -> str:
    """The owner's own caption for a clip that isn't posted yet. Returns what is wrong with it, or "" when it was saved.
    What a paid campaign needs in every caption (its tags and the ad label) is put back if it was left out."""
    text = "\n".join(line.rstrip() for line in re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", "", text or "").split("\n")).strip()
    row = conn.execute("SELECT campaign_id, checks FROM clips WHERE id = ?", (clip_id,)).fetchone()
    if row is None or clip_detail(conn, clip_id) is None:
        return "That clip is gone."
    if conn.execute("SELECT 1 FROM posts WHERE clip_id = ? AND status IN ('posted', 'posting')", (clip_id,)).fetchone():
        return "This clip is already posted. Change its caption in the app you posted it on."
    if not text:
        return "Type the caption first."
    own = (row["campaign_id"] or campaigns.OWN_ID) == campaigns.OWN_ID
    campaign = None if own else next((c for c in campaigns.load(settings.data_dir) if c.id == row["campaign_id"]), None)
    if not own and campaign is None:
        return "That clip's campaign was deleted, so I can't check what its caption must have."
    if campaign and campaign.approved_captions:
        same = {" ".join(c.split()): c for c in campaign.approved_captions}
        if " ".join(text.split()) not in same:
            return "This campaign only allows its own captions, word for word. To use another one, add it to the campaign first."
        text = same[" ".join(text.split())]
    elif campaign:
        missing = [t for t in campaign.caption_required.split() if t.lower() not in text.lower()]
        label = campaign.disclosure_line or campaigns.DISCLOSURE
        if label.lower() not in text.lower():
            missing.append(label)
        text = "\n\n".join(filter(None, [text, " ".join(missing)]))
    if len(text) > CAPTION_MAX:
        return f"That is too long. Keep it under {CAPTION_MAX} letters."
    checked = json.loads(row["checks"] or "{}")
    if checked:
        checked["problems"] = [p for p in checked.get("problems", []) if not p.startswith("The caption is missing")]
    conn.execute("UPDATE clips SET description = ?, checks = ? WHERE id = ?", (text, json.dumps(checked) if checked else row["checks"], clip_id))
    conn.commit()
    return ""


def compose_description(clip: dict, footer: str) -> str:
    """Clip description, then its hashtags, then credit and disclosure."""
    tags = " ".join(policy.clean_hashtags(clip.get("hashtags", [])))
    return "\n\n".join(part for part in (clip["description"], tags, footer) if part)


# New accounts that suddenly post a lot look like spam, so output ramps up:
# (days since the first clip, clips per day). After the last step, MAX_CLIPS_PER_DAY applies.
RAMP = [(7, 4)]


def daily_clip_limit(conn: sqlite3.Connection, settings: Settings) -> int:
    if db.get(conn, "ramp", "on") != "on":
        return settings.max_clips_per_day
    first = conn.execute("SELECT MIN(created_at) FROM clips").fetchone()[0]
    days = (datetime.utcnow() - datetime.fromisoformat(first)).days if first else 0
    for until_day, limit in RAMP:
        if days < until_day:
            return min(limit, settings.max_clips_per_day)
    return settings.max_clips_per_day


def review_mode(conn: sqlite3.Connection) -> bool:
    """When on (the default), new clips wait on the dashboard until approved."""
    return db.get(conn, "review_mode", "on") == "on"


def min_score(conn: sqlite3.Connection) -> int:
    """No clip that Claude grades below this (out of 100) is made. 0 makes them all."""
    return int(db.get(conn, "min_score", "") or os.environ.get("MIN_SCORE") or 75)


def awaiting_review(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT c.id, c.title, c.description, c.campaign_id, c.media_token, c.ai_score, c.hook_text, c.why, c.grades, c.checks,"
        " COALESCE(json_extract(c.grades, '$.seconds'), c.end_sec - c.start_sec) AS seconds, GROUP_CONCAT(p.platform, ', ') AS platforms,"
        " MIN(p.scheduled_at) AS scheduled_at"
        " FROM clips c JOIN posts p ON p.clip_id = c.id WHERE p.status = 'review'"
        " GROUP BY c.id ORDER BY COALESCE(json_extract(c.grades, '$.score'), 0) DESC, c.id").fetchall()  # the best first
    redone = manual.being_redone(conn)
    rows = [r for r in rows if r["id"] not in redone]
    return [dict(r) for r in rows]


def auto_platforms(conn: sqlite3.Connection) -> set[str]:
    """Platforms connected for automatic posting (recorded at startup); the rest are posted by hand."""
    return set(filter(None, (db.get(conn, "auto_platforms") or "").split(",")))


def post_to(conn: sqlite3.Connection) -> list[str]:
    """Accounts new clips go to, as ticked under Settings (all of them until you change it)."""
    saved = db.get(conn, "post_to")
    chosen = ALL_PLATFORMS if saved is None else saved.split(",")
    return [p for p in ALL_PLATFORMS if p in chosen]


def set_post_to(conn: sqlite3.Connection, chosen: list[str]) -> None:
    db.put(conn, "post_to", ",".join(p for p in ALL_PLATFORMS if p in chosen))


LOCAL_ZONE = "America/New_York"


def parse_local_time(value: str, now: datetime | None = None) -> str:
    """A time picked on the dashboard (Eastern time, "2026-11-17T15:30") as the UTC text the database keeps.
    A time already past means now; more than 30 days ahead is refused."""
    try:
        picked = datetime.strptime((value or "").strip(), "%Y-%m-%dT%H:%M")
    except ValueError:
        raise ValueError("Pick a date and a time.") from None
    now = now or datetime.now(timezone.utc)
    when = picked.replace(tzinfo=ZoneInfo(LOCAL_ZONE)).astimezone(timezone.utc)
    if when > now + timedelta(days=30):
        raise ValueError("Pick a time within the next 30 days.")
    return max(when, now).strftime("%Y-%m-%d %H:%M:%S")


def reschedule(conn: sqlite3.Connection, post_id: int, when: str) -> None:
    """Change the posting time of a post that hasn't gone out. `when` is UTC text from parse_local_time."""
    conn.execute("UPDATE posts SET scheduled_at = ? WHERE id = ? AND status IN ('review', 'queued', 'ready')",
                 (when, post_id))
    conn.commit()


def approve(conn: sqlite3.Connection, clip_id: int, only: list[str] | None = None, at: str | None = None) -> None:
    """Approve a reviewed clip, on every platform it was made for or only those in `only` (the
    rest are skipped). Automatic platforms are queued (keeping the scheduled slot if it's still
    ahead); phone-posted platforms move to "Ready to post"."""
    auto = auto_platforms(conn)
    for post_id, platform in conn.execute("SELECT id, platform FROM posts WHERE clip_id = ? AND status = 'review'",
                                          (clip_id,)).fetchall():
        if only is not None and platform not in only:
            conn.execute("UPDATE posts SET status = 'skipped' WHERE id = ?", (post_id,))
        elif platform in auto and at:
            conn.execute("UPDATE posts SET status = 'queued', scheduled_at = ? WHERE id = ?", (at, post_id))
        elif platform in auto:
            conn.execute("UPDATE posts SET status = 'queued', scheduled_at = MAX(scheduled_at, datetime('now'))"
                         " WHERE id = ?", (post_id,))
        else:
            conn.execute("UPDATE posts SET status = 'ready' WHERE id = ?", (post_id,))
    conn.commit()


def ready_to_post(conn: sqlite3.Connection) -> list[dict]:
    """Approved clips waiting for you to post them from your phone, with their open posts."""
    rows = conn.execute(
        "SELECT c.id, c.title, c.description, c.campaign_id, c.media_token, c.hook_text, p.id AS post_id,"
        " p.platform, p.scheduled_at FROM clips c JOIN posts p ON p.clip_id = c.id WHERE p.status = 'ready'"
        " ORDER BY p.scheduled_at, c.id, p.platform").fetchall()
    clips: dict[int, dict] = {}
    redone = manual.being_redone(conn)
    for r in rows:
        if r["id"] in redone:
            continue
        clip = clips.setdefault(r["id"], {k: r[k] for k in ("id", "title", "description", "campaign_id",
                                                              "media_token", "hook_text", "scheduled_at")} | {"posts": []})
        clip["posts"].append({"id": r["post_id"], "platform": r["platform"]})
    return list(clips.values())


def scheduled_posts(conn: sqlite3.Connection) -> list[dict]:
    """Approved clips the engine will post by itself, with the platform and when."""
    rows = conn.execute(
        "SELECT p.id, p.platform, p.scheduled_at, c.title, c.campaign_id, c.id AS clip_id, c.media_token"
        " FROM posts p JOIN clips c ON c.id = p.clip_id"
        " WHERE p.status = 'queued' ORDER BY p.scheduled_at, p.id").fetchall()
    return [dict(r) for r in rows]


def post_now(conn: sqlite3.Connection, post_id: int) -> None:
    """Skip the wait: the next 5-minute check posts it."""
    conn.execute("UPDATE posts SET scheduled_at = datetime('now') WHERE id = ? AND status = 'queued'", (post_id,))
    conn.commit()


CLIP_COLUMNS = ("c.id, c.title, c.description, c.campaign_id, c.media_token, c.file_path, c.created_at, c.ai_score, c.why, c.grades, c.hook_text, c.checks,"
                " COALESCE(json_extract(c.grades, '$.seconds'), c.end_sec - c.start_sec) AS seconds")


def _clip_info(conn: sqlite3.Connection, c) -> dict | None:
    """One clip with its posts and a plain state: waiting (for your approval), approved (ready to post or
    scheduled) or posted. A clip with nothing open and nothing posted (rejected, deleted, expired) is None."""
    posts = [dict(p) for p in conn.execute(
        "SELECT id, platform, status, scheduled_at, url, views FROM posts WHERE clip_id = ? ORDER BY id", (c["id"],))]
    statuses = {p["status"] for p in posts}
    if "review" in statuses:
        state = "waiting"
    elif statuses & {"ready", "queued"}:
        state = "approved"
    elif "posted" in statuses:
        state = "posted"
    else:
        return None
    path = Path(c["file_path"]) if c["file_path"] else None
    return {**dict(c), "posts": posts, "state": state, "has_video": bool(path and path.exists())}


HIDDEN_KEY = "hidden_clips"


def hide_clip(conn: sqlite3.Connection, clip_id: int) -> None:
    """Take a clip off the Your clips list. Its posts stay up and keep being tracked."""
    hidden = set(json.loads(db.get(conn, HIDDEN_KEY, "[]")))
    hidden.add(int(clip_id))
    db.put(conn, HIDDEN_KEY, json.dumps(sorted(hidden)[-500:]))


def clip_library(conn: sqlite3.Connection, days: int = 14) -> list[dict]:
    """Every recent clip you can still act on or look back at, newest first, for the Your clips section."""
    hidden = set(json.loads(db.get(conn, HIDDEN_KEY, "[]")))
    rows = conn.execute(f"SELECT {CLIP_COLUMNS} FROM clips c WHERE c.created_at >= datetime('now', ?) ORDER BY c.id DESC",
                        (f"-{days} days",)).fetchall()
    redone = manual.being_redone(conn)
    return [{**info, "redone": info["id"] in redone} for info in (_clip_info(conn, r) for r in rows if r["id"] not in hidden) if info]


def clip_detail(conn: sqlite3.Connection, clip_id: int) -> dict | None:
    row = conn.execute(f"SELECT {CLIP_COLUMNS} FROM clips c WHERE c.id = ?", (clip_id,)).fetchone()
    return _clip_info(conn, row) if row else None


def save_manual_post(conn: sqlite3.Connection, post_id: int, url: str) -> None:
    """Record the link of a clip you posted yourself; views are tracked from it."""
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("Paste the full link to your post (starting with https://).")
    row = conn.execute("SELECT platform FROM posts WHERE id = ?", (post_id,)).fetchone()
    sites = {"tiktok": ("tiktok.com",), "instagram": ("instagram.com",), "youtube": ("youtube.com", "youtu.be")}
    host = (urlsplit(url).hostname or "").lower()
    if row and not any(host == s or host.endswith("." + s) for s in sites.get(row["platform"], (host,))):
        app = {"tiktok": "TikTok", "instagram": "Instagram", "youtube": "YouTube"}[row["platform"]]
        raise ValueError(f"That isn't a {app} link. Open your post in {app}, tap Share, Copy link, then try again.")
    conn.execute("UPDATE posts SET status = 'posted', url = ?, external_id = ?, posted_at = datetime('now'),"
                 " error = NULL WHERE id = ? AND status = 'ready'", (url, url, post_id))
    conn.commit()
    cleanup_files(conn)


def skip_manual_post(conn: sqlite3.Connection, post_id: int) -> None:
    conn.execute("UPDATE posts SET status = 'skipped' WHERE id = ? AND status = 'ready'", (post_id,))
    conn.commit()
    cleanup_files(conn)


def expire_stale(conn: sqlite3.Connection, days: int = 7) -> None:
    """Clips nobody posted within a week are dropped, so old files don't fill the disk."""
    conn.execute("UPDATE posts SET status = 'expired' WHERE status IN ('ready', 'review')"
                 " AND scheduled_at < datetime('now', ?)", (f"-{days} days",))
    conn.commit()
    cleanup_files(conn)


def delete_clip(conn: sqlite3.Connection, clip_id: int) -> None:
    """Delete a clip that hasn't been posted yet: it is taken off every list it is waiting in and its video is
    removed. Posts that already went out are left alone."""
    conn.execute("UPDATE posts SET status = 'rejected' WHERE clip_id = ? AND status IN ('review', 'queued', 'ready')",
                 (clip_id,))
    conn.commit()
    cleanup_files(conn)


def delete_clip_video(conn: sqlite3.Connection, clip_id: int) -> None:
    """Delete the saved video of a clip (kept after posting so it could be posted again). The posts that went
    out stay on record; the clip just can't be posted again, and anything still waiting for it is removed."""
    delete_clip(conn, clip_id)
    row = conn.execute("SELECT file_path FROM clips WHERE id = ?", (clip_id,)).fetchone()
    if row and row["file_path"]:
        narrate.forget(conn, Path(row["file_path"]).parent, clip_id)
        Path(row["file_path"]).unlink(missing_ok=True)
        conn.execute("UPDATE clips SET file_path = NULL WHERE id = ?", (clip_id,))
        conn.commit()


def reject(conn: sqlite3.Connection, clip_id: int, why: str = "") -> None:
    """Turn a clip down. What the owner says is wrong with it is passed on when the next clips are chosen."""
    conn.execute("UPDATE clips SET reject_why = ? WHERE id = ?", (manual.clean_notes(why)[:300], clip_id))
    conn.execute("UPDATE posts SET status = 'rejected' WHERE clip_id = ? AND status = 'review'", (clip_id,))
    conn.commit()
    cleanup_files(conn)


def redo(conn: sqlite3.Connection, clip_id: int, notes: str, seconds: str = "") -> str:
    """Queue a clip's video again with the owner's changes. Returns a message for the owner. The clip is only removed once
    its new version is made: when that fails, or scores too low, the old one is still there."""
    notes = manual.clean_notes(notes)
    seconds = manual.clean_seconds(seconds) or manual.understand(notes)["seconds"]
    if not notes and not seconds:
        return "Say what you want changed first."
    notes = notes or f"make it {manual.LENGTH_CHOICES[seconds]} long"
    row = conn.execute("SELECT source_identifier, title, start_sec, end_sec FROM clips WHERE id = ?", (clip_id,)).fetchone()
    if row is None:
        return "That clip is gone."
    if conn.execute("SELECT 1 FROM posts WHERE clip_id = ?", (clip_id,)).fetchone() and not conn.execute(
            "SELECT 1 FROM posts WHERE clip_id = ? AND status != 'rejected'", (clip_id,)).fetchone():
        return "That clip was already deleted or sent back."
    if clip_id in manual.being_redone(conn):
        return "A new version is already on its way."
    item = manual.take_for_redo(conn, row["source_identifier"])
    if item is None:
        return "The original video is no longer saved (it is kept for 3 days). Upload it again with your instructions."
    earlier = (f" (an earlier version of this started at {row['start_sec']:.0f}s and ended at {row['end_sec']:.0f}s "
               f"and was rejected)" if item.get("kind") != "project" else " (an earlier version was rejected)")
    manual.add(conn, {**item, "count": 1, "review": True, "redo": True, "replaces": clip_id, "attempts": 0,
                      "seconds": seconds or item.get("seconds", ""), "notes": manual.clean_notes(f"{notes}{earlier}"),
                      "avoid": [*item.get("avoid", []), [row["start_sec"], row["end_sec"]]]})
    conn.execute("UPDATE clips SET reject_why = ? WHERE id = ?", (notes[:300], clip_id))
    conn.commit()
    return "Got it. A new version is being made with your changes. Your old clip stays until the new one is ready."


def snap_to_words(clip: dict, words: list[dict]) -> dict:
    """Start exactly on the first spoken word and end just after the last, so there's no dead air (and no sliver of
    the word before or after)."""
    inside = [i for i, w in enumerate(words) if w["start"] >= clip["start"] - 0.3 and w["end"] <= clip["end"] + 0.3]
    if inside:
        first, last = inside[0], inside[-1]
        before = words[first - 1]["end"] if first else 0.0
        after = words[last + 1]["start"] if last + 1 < len(words) else float("inf")
        clip["start"] = max(0.0, min(words[first]["start"], max(before, words[first]["start"] - 0.05)))
        clip["end"] = max(words[last]["end"], min(after, words[last]["end"] + 0.25))
    return clip


def _measure(what: str, run, *args) -> list[float]:
    """A measurement that only makes the choice better: without it the engine still picks clips."""
    try:
        return run(*args)
    except Exception:
        log.exception("could not measure the %s", what)
        return []


def _rejected_spans(item: dict | None) -> list[tuple[float, float]]:
    return [tuple(s) for key in ("avoid", "have") for s in (item or {}).get(key, [])]


def _visual_clips(claude, video: Path, src: sources.Source, item: dict | None, segments: list[dict], loud: list[float],
                  lo: int, hi: int, count: int, want: int, rules: str, record: str, work: Path) -> tuple[list[dict], bool]:
    """Clips for a video carried by its picture. Claude looks at stills from all of it and picks the moments; if it
    can't be asked, the liveliest stretches are used. Returns (clips, whether Claude picked them)."""
    cuts = _measure("shot changes", media.scene_cuts, video)
    active = moments.activity(_measure("movement", media.motion, video, src.duration), loud)
    avoid = _rejected_spans(item)
    hi = min(hi, 58)
    try:
        work.mkdir(parents=True, exist_ok=True)
        spans, clips = moments.parts(src.duration, count, hi), []
        lively = moments.best_windows(cuts, active, src.duration, lo, hi, 5 * len(spans)) if active else []
        for a, b in spans:  # one, unless many clips were asked for from a long video
            whole = len(spans) == 1
            busy = active if whole else active[int(a / moments.BIN_SEC):int(b / moments.BIN_SEC)]
            frames = [(t + a, media.frame_at(video, work / "look.jpg", t + a)) for t in moments.look_times(busy, b - a)]
            lines = "\n".join(f"[{s['start']:.1f}-{s['end']:.1f}] {s['text'].strip()}"
                              for s in [s for s in segments if a <= s["start"] < b][:200])
            try:
                clips += ai.pick_visual(
                    claude, frames, source_title=src.title, duration=src.duration, cuts=[c for c in cuts if a <= c <= b],
                    lively=[w for w in lively if a <= w[0] < b], min_sec=lo, max_sec=hi,
                    count=count if whole else -(-count // len(spans)) + 1, want=want if whole else -(-want // len(spans)),
                    rules=rules, track_record=record, lines=lines, avoid=avoid, span=None if whole else (a, b))
            except Exception as exc:
                if whole or ai.trouble(exc):
                    raise
                log.exception("could not search %.0f-%.0f of %s", a, b, src.identifier)
        if clips:
            return ai.keep_best(clips, min(lo, src.duration), hi, "short", count, max(want, 1), [*cuts, src.duration]), True
    except Exception as exc:
        if (ai.trouble(exc) or ("",))[0] == "account":
            raise  # no credit: wait for the owner instead of making guesses
        log.exception("Claude could not look at %s; using its liveliest parts", src.identifier)
    spans = moments.best_windows(cuts, active, src.duration, lo, hi, count, avoid)
    return [{"start": a, "end": b, "title": "", "description": "", "tags": [], "hook_text": "", "hashtags": [],
             "score": None} for a, b in spans], False


def _opening(claude, video: Path, clip: dict, rules: str, work: Path) -> dict:
    """The clip with opening words, for a clip that has none yet, such as a video built from several files. Without Claude's answer it goes out with none, as before."""
    length = clip["end"] - clip["start"]
    try:
        work.mkdir(parents=True, exist_ok=True)
        times = [clip["start"] + t for t in (0.2, min(1.5, length / 6), *(length * f for f in (0.3, 0.5, 0.7, 0.9)))]
        frames = [(t - clip["start"], media.frame_at(video, work / "open.jpg", t)) for t in times]
        best, *others = ai.opening_words(claude, frames, clip["title"], rules) or [""]
        return {**clip, "hook_text": best, "other_hooks": others}
    except Exception:
        log.exception("could not write opening words for %s", clip["title"])
        return clip


def _second_look(claude, video: Path, clips: list[dict], words: list[dict], work: Path, duration: float, **limits) -> list[dict]:
    """Have Claude watch the rough cuts before any is made. Without its answer the first choice stands."""
    count = limits["count"]
    if not clips:
        return clips
    try:
        work.mkdir(parents=True, exist_ok=True)
        frames = []
        for c in clips:
            length = c["end"] - c["start"]
            times = [c["start"] + 0.2, c["start"] + min(1.5, length / 6), *(c["start"] + length * f for f in (0.25, 0.5, 0.75)), c["end"] - 0.3]
            frames.append([(t, media.frame_at(video, work / "check.jpg", t)) for t in times])
        return ai.check_clips(claude, clips, frames, words, duration=duration, **limits)
    except Exception:
        log.exception("could not check the cuts; keeping the first choice")
        return clips[:count]


def _without_pauses(video: Path, clip: dict, words: list[dict], loud: list[float], out: Path, shortest: float,
                    look: dict | None = None):
    """(video, start, end, words) to render: a copy with long quiet pauses cut out, or the original as it is."""
    spans = moments.talking_spans(words, clip["start"], clip["end"], loud, 0.5 if (look or {}).get("pace") == "fast" else moments.MAX_PAUSE_SEC)
    words = [w for w in words if not moments.is_filler(w)]
    as_is = (video, clip["start"], clip["end"], words)
    pace = (look or {}).get("pace")
    if pace == "slow":
        return as_is
    length = sum(b - a for a, b in spans)
    if len(spans) < 2 or length < min(shortest, 10):
        return as_is
    try:
        return media.join_spans(video, out, spans, **_smooth([video])), 0.0, length, moments.retime(words, spans)
    except Exception:
        log.exception("could not cut the pauses out; keeping the clip as it is")
        return as_is


MAX_UPLOAD_ATTEMPTS = 3
MIN_TRIMMED_CLIP_SEC = 5.0  # a clip left shorter than this once a campaign's skipped start and end are cut is dropped
MAX_CLIPS_PER_UPLOAD = manual.MAX_VIDEOS  # each clip is different footage: campaigns count the same footage posted more than 5 times as spam
DEFAULT_CLIPS_PER_UPLOAD = 4  # when you didn't say how many
MIN_CLIPS_PER_UPLOAD = 2  # and at least this many when the video has the material, so there is something to post through the day
STALE_STATUS_MINUTES = 45


def set_status(conn: sqlite3.Connection, state: str, text: str) -> None:
    """What clip-making is doing, for the dashboard: state is running, done, failed or idle."""
    db.put(conn, "produce_status", json.dumps({"state": state, "text": text, "at": datetime.utcnow().isoformat()}))


def _step(conn: sqlite3.Connection, number: int, text: str) -> None:
    """Where a run has got to, so a long wait doesn't look stuck."""
    set_status(conn, "running", f"Step {number} of 4: {text}.")


def _settle(conn: sqlite3.Connection, job: Job, video: Path, settings: Settings) -> Path:
    """Move a huge upload from the server's own disk, which a restart empties, to the saved storage: as a smaller copy when
    that looks as good, else as it is if it fits. Otherwise it is clipped from where it is."""
    _step(conn, 1, "making a smaller copy of your big video. This can take 10 minutes or more")
    folder = manual.upload_dir(settings.data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    room = shutil.disk_usage(folder).free - manual.WORK_ROOM
    home = folder / f"{video.stem}.mp4"  # the same stem: it is how the clips know their video
    try:
        with _still_going(settings):
            if media.shrink(video, home, room):
                video.unlink(missing_ok=True)
            elif video.stat().st_size < room:
                home = Path(shutil.move(video, folder / video.name))
            else:
                return video
    except Exception:
        log.exception("could not make a smaller copy; using the original")
        return video
    job.src.video_url = job.item["ref"] = str(home)
    manual.claim(conn, job.item)
    return home


@contextlib.contextmanager
def _still_going(settings: Settings, every: float = 600):
    """Listening to an hour of video is one long step. Keep its status fresh, so it isn't taken for interrupted."""
    over = threading.Event()

    def beat() -> None:
        while not over.wait(every):
            conn = db.connect(settings.db_path)
            try:
                saved = json.loads(db.get(conn, "produce_status") or "{}")
                if saved.get("state") == "running" and not over.is_set():
                    set_status(conn, "running", saved["text"])
            except sqlite3.Error:
                log.exception("could not refresh the status")
            finally:
                conn.close()
    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        over.set()
        thread.join(timeout=35)


def status(conn: sqlite3.Connection) -> dict:
    """The latest status. A "running" that is too old means the process was cut off (e.g. by a deploy)."""
    saved = json.loads(db.get(conn, "produce_status") or "{}")
    if saved.get("state") == "running" and \
            datetime.utcnow() - datetime.fromisoformat(saved["at"]) > timedelta(minutes=STALE_STATUS_MINUTES):
        return {**saved, "state": "failed", "text": "Clip-making was interrupted. Tap Make clips now to try again."}
    return saved


def chain_next(conn: sqlite3.Connection, made: int) -> bool:
    """After a run that made clips (or used up a video that had none), go straight on to the next video you queued instead of waiting hours."""
    if made and manual.queue(conn):
        db.put(conn, "run_now", "1")
        return True
    return False


def _note(conn: sqlite3.Connection, text: str) -> None:
    """Why the last run made no clips, in words for the owner."""
    log.info(text)
    db.put(conn, "produce_note", text)


def nothing_to_do(conn: sqlite3.Connection, settings: Settings) -> str:
    """Why there is no point starting a clip run right now ("" if there is something to clip).
    Checked before the heavy process is started, so idle hours cost nothing."""
    if manual.queue(conn):
        return ""  # no daily limit on videos you add yourself
    limit = daily_clip_limit(conn, settings)
    if clips_today(conn) >= limit:
        return f"Today's limit of {limit} automatic clips is reached. You can still add your own videos."
    live = campaigns.live(campaigns.load(settings.data_dir))
    if not live:
        return "" if settings.archive_mode else "Add a campaign first, then tap Make clips now."
    if not any(c.sources for c in live):
        return ("Nothing to clip yet. Upload a video under Add your own video, or add the creator's channel "
                "link to the campaign.")
    return ""


def produce(conn: sqlite3.Connection, settings: Settings, claude: anthropic.Anthropic, yt: YouTube | None,
            publishers: dict, max_clips: int) -> int:
    """Find a source, cut the best clips and queue them on every enabled platform. Returns clips queued."""
    db.put(conn, "produce_note", "")
    if not publishers:
        _note(conn, "No posting account is set up.")
        return 0
    remaining = min(max_clips, daily_clip_limit(conn, settings) - clips_today(conn))
    if remaining <= 0 and not manual.queue(conn):
        _note(conn, "Today's clip limit is reached. More can be made tomorrow.")
        return 0

    live = campaigns.live(campaigns.load(settings.data_dir))
    library = media.music_library(settings.data_dir)
    tracks = sorted(library)
    # Your own videos (kept in the queue) are clipped even with no campaign: they use the built-in "My own clips".
    job = manual_job(conn, live + [campaigns.OWN], tracks, claude)
    if not job and remaining > 0:
        if live:
            job = campaign_job(conn, live, tracks)
        elif settings.archive_mode:
            job = archive_job(conn, claude, yt, tracks)
    if not job:
        _note(conn, "No new video to clip. Upload one under Add your own video, or wait for the creator's next "
                    "upload." if live else "Add a campaign first, or upload a video as My own clips.")
        return 0
    asked = 0
    if job.item:
        # a video you handed over is used once: make as many clips as you asked for, whatever today's limit is
        asked = min(int(job.item.get("count") or 0), MAX_CLIPS_PER_UPLOAD)
        if asked and job.item.get("attempts") and not job.whole:  # a restart stopped it halfway: only make the rest
            asked = max(1, asked - conn.execute("SELECT COUNT(*) FROM clips c WHERE source_identifier = ? AND " + db.NOT_REJECTED,
                                                (job.src.identifier,)).fetchone()[0])
        remaining = asked or DEFAULT_CLIPS_PER_UPLOAD
    src, arms, campaign = job.src, job.arms, job.campaign
    log.info("plan %s using %s", arms, src.identifier)

    key = hashlib.sha1(src.identifier.encode()).hexdigest()[:16]
    work = settings.work_dir / key
    out_dir = settings.data_dir / "clips"
    chosen = post_to(conn)
    platforms = [p for p in (campaign.platforms if campaign else publishers) if p in publishers and p in chosen]
    if not platforms:
        _note(conn, "None of this campaign's platforms are ticked under Settings, Post new clips to.")
        if job.item:
            manual.add(conn, job.item, front=True)  # keep your video for when an account is ticked
            manual.release(conn)
        return 0
    conn.execute(
        "INSERT OR IGNORE INTO sources (identifier, title, creator, license_url, source_url, topic)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (src.identifier, src.title, src.creator, src.license_url, src.page_url,
         arms.get("topic") or arms.get("campaign")),
    )
    conn.commit()

    first_slot = next_slot(int(arms["post_hour"]))  # the clips of one run go out through the day, 3 hours apart
    queued = 0
    finished = False
    outage = False
    try:
        _step(conn, 1, "opening your video")
        if src.identifier.startswith("upload:"):
            video = Path(src.video_url)  # a file you uploaded: already on the disk
            if not job.whole and video.parent == manual.big_dir():
                video = _settle(conn, job, video, settings)
        else:
            try:
                if campaign:
                    video = campaigns.download(src.video_url, work / "source.mp4")
                else:
                    video = media.download(src.video_url, work / "source.mp4")
            except Exception:
                if not (job.item and job.item.get("kind") == "url"):
                    raise
                log.exception("could not download the link you added: %s", src.video_url)
                _note(conn, f"Could not download {src.video_url[:80]}. YouTube often blocks the server; download the "
                            "video to your phone and upload the file instead.")
                conn.execute("DELETE FROM sources WHERE identifier = ?", (src.identifier,))  # so the link can be tried again
                conn.commit()
                finished = True
                return 0
        notes = (job.item or {}).get("notes", "")
        lo, hi = strategy.length_range(arms)
        if job.item and (length := manual.seconds_range(job.item.get("seconds", ""))):
            lo, hi = length  # the length you asked for, instead of one the engine is testing
        look = None
        if job.item and not job.whole:
            try:
                look = example.look_for(conn, claude, job.item, settings.data_dir, settings.whisper_model, work)
            except Exception as exc:
                if (ai.trouble(exc) or ("",))[0] == "account":
                    raise
                log.exception("could not study the example")
                job.item.pop("example", None)
                _note(conn, "I could not copy the style of your example, so these are in the usual style.")
            if look:
                arms["format"] = "short"
                if not length:
                    lo, hi = example.length(look)
                _note(conn, f"Style copied from your example: {look['summary']}")
        _step(conn, 2, "listening to it and watching it. This is the longest part")
        # Go straight to the most replayed parts when YouTube has that data.
        windows = moments.windows(src.heatmap, src.duration)
        segments, words, loud = [], [], []
        given = (job.item or {}).get("subtitles") if not job.whole else None
        if given:  # the exact words came with the video
            loud = _measure("sound", media.loudness, video) if media.has_audio(video) else []
            segments, words = moments.from_subtitles(given)
        elif not job.whole and media.has_audio(video):  # a silent file can't be transcribed
            loud = _measure("sound", media.loudness, video)
            if not windows and src.duration > media.MAX_TRANSCRIBE_SEC:
                windows = moments.loud_windows(loud, src.duration)  # too long to hear it all: listen where it is loudest
            if windows:  # and always where you said to look
                windows = moments.merge([*windows, *((max(0.0, t - 60), min(src.duration or t + 120, t + 120))
                                                     for t in moments.asked_times(notes) if not src.duration or t < src.duration)])
            with _still_going(settings):
                segments, words = media.transcribe(video, settings.whisper_model, windows or None)
            segments, words = _english(claude, video, segments, words, work)
        heard = sum(b - a for a, b in windows) or min(src.duration, media.MAX_TRANSCRIBE_SEC)
        talking = moments.talks_enough(words, heard) and not given  # a film or trailer with subtitles is carried by its picture too
        _step(conn, 3, "choosing the best moments")
        # Clips of this same video that you already have (you are redoing one of them, or asked again): never repeat them.
        redone = manual.being_redone(conn) | {(job.item or {}).get("replaces")}
        have = [(r["start_sec"], r["end_sec"]) for r in conn.execute(
            "SELECT id, start_sec, end_sec FROM clips c WHERE source_identifier = ? AND " + db.NOT_REJECTED,
            (src.identifier,)) if r["id"] not in redone] if job.item and not job.whole else []
        if have:
            notes = (f"{notes} (Other clips from this video already use these seconds, so choose footage outside them: "
                     + ", ".join(f"{a:.0f}-{b:.0f}" for a, b in have) + ")").strip()
            job.item["have"] = have
        rules = "\n\n".join(filter(None, (_with_notes(caption_rules(campaign), notes), example.rules(look))))
        bar = min_score(conn) if arms["format"] == "short" and not job.whole else 0
        extra = min(remaining + (6 if bar else 3), 2 * remaining)  # spares: some are dropped by the second look or graded too low
        want = min(asked or MIN_CLIPS_PER_UPLOAD, remaining) if job.item else 0
        visual = False
        if job.whole:
            # Built from your own files: the whole video is the clip, never cut up or re-framed.
            visual, recent = True, []
            spans = job.windows or [(0.0, src.duration)]
            names = job.titles or [src.title] * len(spans)
            clips = [{"start": a, "end": min(b, a + media.COMPILATION_MAX_SEC), "title": t, "description": "",
                      "tags": [], "hook_text": "", "hashtags": [], "score": None}
                     for (a, b), t in zip(spans, names)][:remaining]
        elif talking or (moments.has_speech(words) and campaign is None):
            moments.mark_replayed(segments, src.heatmap)
            recent = policy.recent_titles(conn)
            short = arms["format"] == "short"
            clips = ai.pick_clips(
                claude, moments.add_sounds(segments, loud), source_title=src.title, fmt=arms["format"],
                min_sec=lo, max_sec=hi, title_style=arms["title_style"], count=extra if short else remaining,
                rules=rules, track_record=track_record(conn), recent_titles=recent,
                trends=trends.as_prompt(trends.brief(conn, claude, niche_of(campaign, arms), settings.trend_region)),
                want=want,
            )
            if short:
                clips = _second_look(claude, video, clips, words, work, src.duration, min_sec=lo, max_sec=hi,
                                     count=extra, want=want, rules=rules)
        elif campaign is not None:
            # Carried by the picture (silent, music only, or a game with a few remarks): Claude looks at it.
            visual, recent = True, []
            if not moments.has_speech(words):
                segments, words = [], []  # over music Whisper invents a few words: never burn those in as captions
            mine = [c for c in (job.item or {}).get("caption", []) if c]
            fixed_words = bool(campaign.approved_captions)
            most = (extra if bar else remaining) if fixed_words or not mine else min(remaining, len(mine))
            clips, picked = _visual_clips(claude, video, src, job.item, segments, loud, lo, hi, most, min(want or most, most),
                                          rules, track_record(conn), work)
            if picked:
                clips = _second_look(claude, video, clips, words, work, src.duration, min_sec=min(lo, int(src.duration)),
                                     max_sec=min(hi, 58), count=most, want=min(want or 1, most), rules=rules)
            if mine and not fixed_words:
                clips = [{**c, "title": t} for c, t in zip(clips, mine)]
            elif not picked and clips and not fixed_words:
                try:
                    frames = [media.frame_at(video, work / f"cap{n}.jpg", (c["start"] + c["end"]) / 2)
                              for n, c in enumerate(clips)]
                    captions = ai.caption_from_frames(
                        claude, frames, "; ".join(x for x in (campaign.label, campaign.niche, campaign.rules) if x), notes)
                except Exception:
                    log.exception("could not caption %s from its pictures", src.identifier)
                    captions = [f"{src.title} ({n})" if len(clips) > 1 else src.title for n in range(1, len(clips) + 1)]
                clips = [{**c, "title": t} for c, t in zip(clips, captions)]
            log.info("%s is carried by its picture; %d clips picked by %s", src.identifier, len(clips),
                     "Claude" if picked else "movement and sound")
        else:
            _note(conn, f'No speech was found in "{src.title}", so there was nothing to pick clips from.')
            finished = True
            return 0
        if arms["format"] == "short" and campaigns.hooks_allowed(campaign) and not (look and look["hook"] == "none"):
            # Every short opens on a hook: one that has none by now (mixed from several files, or a fallback cut) gets one.
            clips = [c if (c.get("hook_text") or "").strip() else _opening(claude, video, c, rules, work) for c in clips]
        _step(conn, 4, "making the clips")
        no_hook = False
        taken: list[tuple[float, float]] = list(have)  # the footage of the clips made so far: each must be different
        weak: list[int] = []  # the scores of moments that were not good enough to make
        tries = itertools.count()
        first, last = (campaign.trim_start, src.duration - campaign.trim_end) if campaign else (0.0, src.duration)

        def graded(clip: dict):
            """What would be rendered for this cut, and Claude's grade for it, before any time is spent on making it."""
            cut, start, end, spoken, at = video, clip["start"], clip["end"], words, None
            if parts := clip.get("parts"):  # joined only once it is good enough
                start, end, spoken, at = 0.0, _length(parts), _said(words, parts), lambda t: _moment_in(parts, t)
            elif not visual and arms["format"] == "short":
                cut, start, end, spoken = _without_pauses(video, clip, words, loud, work / f"tight{next(tries)}.mp4", lo, look)
            return cut, start, end, spoken, (finish(claude, cut, start, end, clip, spoken, campaign, rules, track_record(conn), work, needed=bool(bar), at=at)
                                             if arms["format"] == "short" else {})
        for clip in clips:
            if queued >= remaining:
                break  # the rest were spares
            if remaining > 1:
                _step(conn, 4, f"making clip {queued + 1} of {min(remaining, queued + len(clips) - clips.index(clip))}" + (f", if it scores {bar} or more" if bar else ""))
            if not visual and not moments.same_window(clip, segments):
                log.info("skipping clip that crosses a transcript gap: %s", clip["title"])
                continue
            if campaign and (campaign.trim_start or campaign.trim_end) and not job.whole:
                # The campaign's footage opens and closes with cards nobody should open a clip on: keep clear of them.
                clip = {**clip, "start": max(clip["start"], campaign.trim_start),
                        "end": min(clip["end"], src.duration - campaign.trim_end)}
                if clip["end"] - clip["start"] < MIN_TRIMMED_CLIP_SEC:
                    log.info("skipping clip that falls inside the skipped start or end: %s", clip["title"])
                    continue
            fixed = approved_caption(conn, campaign) if campaign and campaign.approved_captions else ""
            if fixed:
                # The campaign dictates the caption: use it exactly, with no hashtags, tags, links, credit lines
                # or on-screen hook text of our own, and don't treat its repeats as spam.
                clip = {**clip, "title": fixed.split("\n")[0][:100], "description": fixed, "tags": [], "hashtags": [],
                        "hook_text": clip.get("hook_text", "") if campaign.own_words else ""}
                no_hook = not campaign.own_words
            elif not job.whole:  # videos made together are different on purpose
                twin = policy.near_duplicate(clip["title"], recent)
                if twin and not (job.item or {}).get("redo"):  # a clip you asked to have redone may sound like its sister
                    log.info("skipping clip that looks like a repeat of %r: %s", twin, clip["title"])
                    continue
                recent.append(clip["title"])
            clip = snap_to_words(clip, words) if not visual else dict(clip)
            if campaign and not job.whole:  # snapping to a word must not reach back into the skipped start or end
                clip["start"] = max(clip["start"], campaign.trim_start)
                if campaign.trim_end:
                    clip["end"] = min(clip["end"], src.duration - campaign.trim_end)
            if not moments.is_distinct((clip["start"], clip["end"]), taken):
                log.info("skipping clip that repeats footage of one already made: %s", clip["title"])
                continue
            description = fixed
            if not fixed and campaign and campaign.disclosure_line:
                # The campaign wants "caption text / #Ad on its own line / up to 3 hashtags" and nothing else.
                text = campaigns.disclosed_caption(clip["title"], [], campaign.disclosure_line)
                plain = text.split("\n")[0]
                tags = policy.clean_hashtags(clip.get("hashtags", []))
                clip = {**clip, "title": plain}
                description = campaigns.disclosed_caption(plain, tags, campaign.disclosure_line)
            if arms["format"] == "short":
                clip["end"] = min(clip["end"], clip["start"] + 59)
            slot = slot_at(first_slot, queued).strftime("%Y-%m-%d %H:%M:%S")
            token = secrets.token_hex(16)
            cut, start, end, spoken, touch = graded(clip)
            for n in range(STORY_CUTS if bar else 0):  # always once: a moment is not yet a story
                if n and (_points(touch) >= bar or _points(touch) < bar - HOPELESS):
                    break
                if not (better := _story(claude, video, clip, touch, words, segments, visual, taken, lo, min(hi, 57), first, last, campaign, rules, work)):
                    break
                again = graded(better)
                if _points(again[4]) >= _points(touch):
                    clip, (cut, start, end, spoken, touch) = better, again
            if _points(touch) < bar:
                log.info("not making a clip that scores %s: %s", _points(touch), clip["title"])
                weak.append(_points(touch))
                continue
            taken.extend(clip.get("parts") or [(clip["start"], clip["end"])])
            if clip.get("parts"):
                cut = media.join_parts(video, work / f"story{next(tries)}.mp4", clip["parts"], **_smooth([video]))
            if touch.get("grades"):
                touch["grades"]["seconds"] = round(end - start, 1)
            if job.whole:
                frame = Layout("blur")
            else:
                frame = media.plan_layout(cut, start, end) if arms["format"] == "short" else None
            if look and look["framing"].startswith("whole"):
                frame = Layout("blur")
            elif look and frame and frame.kind == "blur" and look["framing"].startswith("fills"):
                frame = Layout("track", keys=[(0.0, 0.5)])  # nobody to follow: the middle of the picture
            if frame and frame.kind == "blur" and not job.whole and not (look and look["framing"].startswith("whole")):
                frame = _aim(claude, cut, start, end, work)
            if touch.get("hook"):
                clip = {**clip, "hook_text": touch["hook"], "other_hooks": list(filter(None, [clip.get("hook_text"), *clip.get("other_hooks", [])]))[:2]}
            over = overlays.items(settings.data_dir, campaign.id) if campaign else []  # this campaign's banner and logo
            extras = {**({"grade": look["color"]} if look else {}), **({"over": over} if over else {}), **({"zooms": touch["zooms"]} if touch.get("zooms") and not (frame and frame.kind == "stack") else {})}
            words_too = {k: touch[v] for k, v in (("key_words", "key_words"), ("cta", "cta"), ("beats", "beats")) if touch.get(v)}
            words_too["label"] = campaigns.on_screen_label(campaign)

            def captions(hook: str) -> str:
                return media.captions_ass(spoken, start, end, arms["format"], hook, center=bool(frame and frame.kind == "stack"), look=look,
                                          **(overlays.room(over) if over else {}), **words_too)
            out = media.render(cut, out_dir / f"{token}.mp4", start, end, arms["format"], captions(clip.get("hook_text", "")),
                               frame=frame, music=library.get(arms.get("music", "none")), **extras)
            cur = conn.execute(
                "INSERT INTO clips (source_identifier, campaign_id, start_sec, end_sec, title, description, tags,"
                " arms, file_path, media_token, ai_score, hook_text, why, grades) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (src.identifier, campaign.id if campaign and not campaign.personal else None, clip["start"], clip["end"], clip["title"],
                 description or compose_description(clip, job.footer), json.dumps(clip["tags"]), json.dumps(arms),
                 str(out), token, clip.get("score"), clip.get("hook_text", ""), (clip.get("why") or "")[:200],
                 json.dumps(touch["grades"]) if touch.get("grades") else None),
            )
            reviewing = review_mode(conn) or bool(job.item and job.item.get("review"))
            for platform in platforms:
                by_hand = is_manual(publishers.get(platform))
                status = "review" if reviewing else ("ready" if by_hand else "queued")
                conn.execute("INSERT INTO posts (clip_id, platform, status, scheduled_at) VALUES (?, ?, ?, ?)",
                             (cur.lastrowid, platform, status, slot))
            conn.commit()
            if arms["format"] == "short" and campaigns.hooks_allowed(campaign):
                hooks.save(conn, cur.lastrowid, look=look, options=list(dict.fromkeys(filter(None, [clip.get("hook_text"), *clip.get("other_hooks", [])]))))
                try:  # its first seconds without the hook, so another one can be put on later
                    media.render_head(cut, hooks.head_path(out_dir, cur.lastrowid), start, min(end, start + hooks.HEAD_SEC),
                                      captions(""), frame=frame, **extras)
                except Exception:
                    log.exception("clip %s was made, but its hook can't be changed", cur.lastrowid)
            checks.run(conn, settings, cur.lastrowid, claude, [Path(f) for f in job.item["files"]] if job.item and job.item.get("files") else [video])
            queued += 1
            log.info("queued clip %s for %s at %s: %s", cur.lastrowid, platforms, slot, clip["title"])
        finished = True
        old = (job.item or {}).get("replaces")
        if old and queued:
            delete_clip(conn, old)
        if 0 < queued < asked:
            why = (f"only {queued} scored {bar} or more. The best of the others got {max(weak)}, so I didn't make them" if weak
                   else f"only {queued} part{'s were' if queued > 1 else ' was'} good enough")
            _note(conn, f"You asked for {asked}, but {why}. {db.get(conn, 'produce_note', '')}".strip())
        if queued and no_hook:
            _note(conn, f"{db.get(conn, 'produce_note', '')} No hook is on the screen, because this campaign has it turned off. If its "
                        "rules allow your own words on the video, open the campaign and tick \"Start with a big hook on the screen\".".strip())
        if not queued and old:
            _note(conn, "I couldn't make a better version" + (f": the best try scored {max(weak)}, and you asked for {bar} or more" if weak else "")
                  + ". I kept your old clip. It is under Your clips.")
        elif not queued and weak:
            _note(conn, f'I made no clips from "{src.title}": none scored {bar} or more, even after cutting them again. The best got {max(weak)}. Try '
                        "another video, or lower the score under Settings.")
        elif not queued:
            _note(conn, f'No moment in "{src.title}" was strong enough to post. Try a different video.')
    except Exception as exc:
        outage = ai.trouble(exc) is not None
        raise
    finally:
        conn.execute("UPDATE sources SET processed_at = datetime('now') WHERE identifier = ?", (src.identifier,))
        conn.commit()
        shutil.rmtree(work, ignore_errors=True)
        if job.whole:
            Path(src.video_url).unlink(missing_ok=True)  # the combined copy; your own files are kept for a retry
        if job.item and outage and not queued:  # not the video's fault: it keeps its place and all its tries
            if job.item.get("kind") == "url":
                conn.execute("DELETE FROM sources WHERE identifier = ?", (src.identifier,))
                conn.commit()
            manual.add(conn, job.item, front=True)
        elif job.item and job.item.get("kind") in ("file", "project"):
            attempts = job.item.get("attempts", 0) + 1
            if (queued or (finished and job.item.get("replaces"))) and job.item.get("review"):
                manual.keep_for_redo(conn, src.identifier, {**job.item, "redo": False, "replaces": None, "attempts": 0})  # a few days
            elif finished or queued or attempts >= MAX_UPLOAD_ATTEMPTS:
                if not manual.needed_again(conn, job.item):
                    manual.discard(job.item)  # used (or given up on): free the disk
            else:  # it failed part-way: keep your upload and try it again on the next run
                manual.add(conn, {**job.item, "attempts": attempts}, front=True)
        manual.release(conn)
    return queued


def publish_due(conn: sqlite3.Connection, settings: Settings, publishers: dict) -> int:
    """Post every queued clip whose time has come. Returns the number posted."""
    due = conn.execute(
        "SELECT p.id AS post_id, p.platform, p.attempts, c.id AS clip_id, c.title, c.description, c.tags,"
        " c.campaign_id, c.file_path, c.media_token, c.arms FROM posts p JOIN clips c ON c.id = p.clip_id"
        " WHERE p.status = 'queued' AND p.scheduled_at <= datetime('now') ORDER BY p.scheduled_at"
    ).fetchall()
    posted = 0
    camps = campaigns.by_id(campaigns.load(settings.data_dir))
    for row in due:
        pub = publishers.get(row["platform"])
        if pub is None:
            continue
        if posts_today(conn, row["platform"]) >= pub.daily_limit:
            continue
        path = Path(row["file_path"] or "")
        public_url = f"{settings.public_base_url}/media/{row['media_token']}.mp4" if settings.public_base_url else ""
        clip = dict(row)
        campaign = camps.get(row["campaign_id"])
        if campaign is not None:
            clip["paid_label"] = campaign.paid_label
        try:
            if not path.exists():
                raise PublishError("rendered file is missing")
            external_id, url = pub.publish(clip, path, public_url)
        except Exception as exc:
            attempts = row["attempts"] + 1
            status = "failed" if attempts >= MAX_ATTEMPTS else "queued"
            # Retry later: push the slot back an hour.
            conn.execute("UPDATE posts SET attempts = ?, status = ?, error = ?,"
                         " scheduled_at = datetime('now', '+1 hour') WHERE id = ?",
                         (attempts, status, repr(exc)[:500], row["post_id"]))
            conn.commit()
            log.exception("%s post of clip %s failed (attempt %s)", row["platform"], row["clip_id"], attempts)
            if status == "failed":
                notify(settings.digest_webhook_url,
                       f"clip-engine: {row['platform']} gave up on clip {row['clip_id']} after {attempts} tries: {exc!r}")
            continue
        conn.execute("UPDATE posts SET status = 'posted', external_id = ?, url = ?, posted_at = datetime('now'),"
                     " error = NULL WHERE id = ?", (external_id, url, row["post_id"]))
        conn.commit()
        posted += 1
        log.info("posted clip %s to %s: %s", row["clip_id"], row["platform"], url)
    expire_stale(conn)
    return posted


REPOST_DAYS = 14          # a campaign clip's video is kept this long so it can be posted again
MAX_POSTS_PER_CLIP = 5    # campaigns often count the same video posted more than 5 times as spam


def cleanup_files(conn: sqlite3.Connection) -> None:
    """Delete rendered files once no post of that clip is still queued. A campaign clip that was posted keeps its
    file for REPOST_DAYS so it can be posted again (for example when a submission window was missed); clips that
    were rejected, skipped or never posted are deleted at once."""
    rows = conn.execute(
        "SELECT id, file_path FROM clips WHERE file_path IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM posts WHERE posts.clip_id = clips.id AND posts.status IN ('queued', 'review', 'ready'))"
        " AND (campaign_id IS NULL OR created_at < datetime('now', ?) OR NOT EXISTS"
        " (SELECT 1 FROM posts WHERE posts.clip_id = clips.id AND posts.status = 'posted'))", (f"-{REPOST_DAYS} days",)
    ).fetchall()
    for r in rows:
        narrate.forget(conn, Path(r["file_path"]).parent, r["id"])
        Path(r["file_path"]).unlink(missing_ok=True)
        conn.execute("UPDATE clips SET file_path = NULL WHERE id = ?", (r["id"],))
    conn.commit()


def repostable(conn: sqlite3.Connection) -> list[dict]:
    """Recent campaign clips that were posted, whose video is still here and that may still be posted again, with
    the accounts each can go to (those it was made for, without an open post already)."""
    clips = conn.execute(
        "SELECT id, title, campaign_id, file_path FROM clips WHERE campaign_id IS NOT NULL AND file_path IS NOT NULL"
        " AND created_at >= datetime('now', ?) ORDER BY id DESC", (f"-{REPOST_DAYS} days",)).fetchall()
    out = []
    for c in clips:
        if not Path(c["file_path"]).exists():
            continue
        posts = conn.execute("SELECT platform, status FROM posts WHERE clip_id = ?", (c["id"],)).fetchall()
        if not any(p["status"] == "posted" for p in posts):
            continue  # nothing has gone out yet: it is still waiting for approval or to be posted
        used = sum(p["status"] in ("posted", "ready", "queued") for p in posts)
        busy = {p["platform"] for p in posts if p["status"] in ("ready", "queued")}
        platforms = [p for p in ALL_PLATFORMS if p in {x["platform"] for x in posts} and p not in busy]
        if platforms and used < MAX_POSTS_PER_CLIP:
            out.append({"id": c["id"], "title": c["title"], "campaign_id": c["campaign_id"], "platforms": platforms,
                        "left": MAX_POSTS_PER_CLIP - used})
    return out


def repost(conn: sqlite3.Connection, clip_id: int, platform: str) -> str:
    """Post a clip again on one account. Hand-posted accounts get it under Ready to post; an automatic
    account posts it at the next check. Returns "ready" or "queued"."""
    for c in repostable(conn):
        if c["id"] == clip_id and platform in c["platforms"]:
            status = "queued" if platform in auto_platforms(conn) else "ready"
            conn.execute("INSERT INTO posts (clip_id, platform, status, scheduled_at) VALUES (?, ?, ?, datetime('now'))",
                         (clip_id, platform, status))
            conn.commit()
            return status
    raise ValueError("That clip can't be posted again: it is already waiting to be posted, it was posted "
                     f"{MAX_POSTS_PER_CLIP} times, or its video is gone.")


ORPHAN_HOURS = 24  # leftover files are only removed once they are this old, so nothing being written is touched


def cleanup_orphans(conn: sqlite3.Connection, settings: Settings, now: float | None = None) -> int:
    """Delete files nothing uses any more, so the volume doesn't slowly fill: uploads that are not waiting in the
    queue, being clipped or part of an unfinished upload; leftover work folders; and rendered clips no clip points
    to. Files newer than ORPHAN_HOURS are left alone. Returns how many were removed."""
    import time as _time
    cutoff = (now or _time.time()) - ORPHAN_HOURS * 3600
    manual.expire_redo(conn)
    keep: set[Path] = {Path(f).resolve() for f in manual.redo_files(conn)}
    inflight = db.get(conn, manual.INFLIGHT_KEY, "")
    for item in manual.queue(conn) + ([json.loads(inflight)] if inflight else []):
        for ref in ([item["ref"]] if item.get("kind") == "file" else item.get("files", [])):
            keep.add(Path(ref).resolve())
        if item.get("example") and (waiting := example.path_for(settings.data_dir, item["example"])):
            keep.add(waiting.resolve())
    for batch in manual._batches(conn).values():
        keep.update(Path(f).resolve() for f in batch["files"])
    for column in ("file_path", "plain_path"):
        keep.update(Path(r[0]).resolve() for r in conn.execute(f"SELECT {column} FROM clips WHERE {column} IS NOT NULL"))
    keep.update(hooks.head_path(settings.data_dir / "clips", r[0]).resolve() for r in conn.execute("SELECT id FROM clips WHERE file_path IS NOT NULL"))

    removed = 0

    def old(path: Path) -> bool:
        try:
            return path.stat().st_mtime < cutoff
        except OSError:
            return False
    for folder in (manual.upload_dir(settings.data_dir), manual.big_dir(), settings.work_dir, settings.data_dir / "clips"):
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if path.resolve() in keep or not old(path):
                continue
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
            removed += 1
    if removed:
        log.info("removed %d leftover files", removed)
    return removed


def score(conn: sqlite3.Connection, settings: Settings, publishers: dict) -> int:
    """Once a clip's posts are old enough, sum views across platforms and update the strategy."""
    cutoff = (datetime.utcnow() - timedelta(hours=settings.score_after_hours)).strftime("%Y-%m-%d %H:%M:%S")
    clips = conn.execute(
        "SELECT id, arms, campaign_id, (SELECT MIN(posted_at) FROM posts WHERE posts.clip_id = clips.id AND status = 'posted')"
        " <= datetime('now', '-7 days') AS old FROM clips WHERE scored_at IS NULL"
        " AND EXISTS (SELECT 1 FROM posts WHERE posts.clip_id = clips.id AND posted_at >= datetime('now', '-14 days'))"
        " AND NOT EXISTS (SELECT 1 FROM posts WHERE posts.clip_id = clips.id AND posts.status IN ('queued', 'review', 'ready'))"
        " AND EXISTS (SELECT 1 FROM posts WHERE posts.clip_id = clips.id AND posts.status = 'posted')"
        " AND (SELECT MIN(posted_at) FROM posts WHERE posts.clip_id = clips.id AND status = 'posted') <= ?",
        (cutoff,),
    ).fetchall()
    if not clips:
        return 0
    ids = [c["id"] for c in clips]
    marks = ",".join("?" * len(ids))
    posts = conn.execute(f"SELECT id, clip_id, platform, external_id FROM posts WHERE status = 'posted'"
                         f" AND clip_id IN ({marks})", ids).fetchall()
    stats: dict[int, tuple[int, int]] = {}
    unread: set[int] = {p["clip_id"] for p in posts if p["platform"] not in publishers}
    for platform, pub in publishers.items():
        mine = [p for p in posts if p["platform"] == platform]
        if not mine:
            continue
        try:
            got = pub.stats([p["external_id"] for p in mine])
        except Exception:
            log.exception("could not read %s stats", platform)
            got = {}
        for p in mine:
            if p["external_id"] not in got:  # not known is not the same as nobody watched
                unread.add(p["clip_id"])
                continue
            views, subs = got[p["external_id"]]
            conn.execute("UPDATE posts SET views = ? WHERE id = ?", (views, p["id"]))
            total = stats.get(p["clip_id"], (0, 0))
            stats[p["clip_id"]] = (total[0] + views, total[1] + subs)
    rates = {c.id: c.rate_per_1k_views for c in campaigns.load(settings.data_dir)}
    scored = 0
    for c in clips:
        if c["id"] not in stats or (c["id"] in unread and not c["old"]):
            continue  # its views can't be read (yet): learning "0 views" from that would teach the wrong lesson
        views, subs = stats[c["id"]]
        scored += 1
        rate = rates.get(c["campaign_id"]) if c["campaign_id"] else None
        strategy.record(conn, c["arms"], strategy.reward(views, subs, rate))
        conn.execute("UPDATE clips SET views = ?, subscribers_gained = ?, scored_at = datetime('now') WHERE id = ?",
                     (views, subs, c["id"]))
    conn.commit()
    return scored


def refresh_views(conn: sqlite3.Connection, publishers: dict, days: int = 30) -> None:
    """Keep view counts on recent posts current for the dashboard and earnings."""
    posts = conn.execute("SELECT id, platform, external_id, posted_at >= datetime('now', '-3 days') AS fresh"
                         " FROM posts WHERE status = 'posted' AND posted_at >= datetime('now', ?)",
                         (f"-{days} days",)).fetchall()
    for platform, pub in publishers.items():
        # Phone posts are read from public pages one by one, so only the newest are refreshed hourly.
        mine = [p for p in posts if p["platform"] == platform and (p["fresh"] or not is_manual(pub))]
        if not mine:
            continue
        try:
            got = pub.stats([p["external_id"] for p in mine])
        except Exception:
            log.exception("could not refresh %s views", platform)
            continue
        for p in mine:
            if p["external_id"] in got:  # otherwise keep the last count that was read
                conn.execute("UPDATE posts SET views = ? WHERE id = ?", (got[p["external_id"]][0], p["id"]))
        if hasattr(pub, "retention"):
            try:
                kept = json.loads(db.get(conn, "retention", "{}"))
                kept.update(pub.retention([p["external_id"] for p in mine]))
                db.put(conn, "retention", json.dumps(kept))
            except Exception:
                log.exception("could not read %s watch-through", platform)
    conn.commit()


def earnings(conn: sqlite3.Connection, settings: Settings) -> list[dict]:
    """Estimated payout per campaign, from the latest view counts on every platform."""
    rates = {c.id: c.rate_per_1k_views for c in campaigns.load(settings.data_dir)}
    rows = conn.execute(
        "SELECT c.campaign_id, COUNT(DISTINCT c.id) AS clips, COUNT(p.id) AS posts,"
        " COALESCE(SUM(p.views), 0) AS views FROM clips c JOIN posts p ON p.clip_id = c.id"
        " WHERE c.campaign_id IS NOT NULL AND p.status = 'posted' GROUP BY c.campaign_id ORDER BY views DESC"
    ).fetchall()
    return [
        {"campaign": r["campaign_id"], "clips": r["clips"], "posts": r["posts"], "views": r["views"],
         "estimated_usd": round(r["views"] * rates.get(r["campaign_id"], 0) / 1000, 2)}
        for r in rows
    ]


def pending_submissions(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT p.id, c.campaign_id, p.platform, p.url, c.title, p.posted_at, c.id AS clip_id FROM posts p"
        " JOIN clips c ON c.id = p.clip_id"
        " WHERE c.campaign_id IS NOT NULL AND p.status = 'posted' AND p.submitted_at IS NULL AND p.url != ''"
        " ORDER BY p.posted_at"
    ).fetchall()
    return [dict(r) for r in rows]


def submit_deadline(posted_at: str | None, minutes: int, now: datetime | None = None):
    """(deadline, minutes left) for a post a campaign only accepts within `minutes` of posting; None if no limit.
    posted_at is the UTC text the database keeps; minutes left is 0 once the window has closed."""
    if not minutes or not posted_at:
        return None
    deadline = datetime.fromisoformat(posted_at).replace(tzinfo=timezone.utc) + timedelta(minutes=minutes)
    now = now or datetime.now(timezone.utc)
    return deadline, max(0, int((deadline - now).total_seconds() // 60))


def mark_submitted(conn: sqlite3.Connection, post_ids: list[int]) -> None:
    conn.executemany("UPDATE posts SET submitted_at = datetime('now') WHERE id = ?", [(i,) for i in post_ids])
    conn.commit()


def notify(webhook_url: str, text: str, http=None) -> None:
    """Best-effort message to the Discord/Slack webhook; never raises."""
    if not webhook_url:
        return
    try:
        import requests

        (http or requests).post(webhook_url, json={"content": text[:1900], "text": text}, timeout=30)
    except Exception:
        log.exception("could not send notification")


PLATFORM_LABELS = {"youtube": "YouTube", "tiktok": "TikTok", "instagram": "Instagram"}


def send_alerts(conn: sqlite3.Connection, webhook_url: str, dashboard_url: str, http=None) -> int:
    """Message your phone once when clips are waiting for approval and once when a clip you post
    yourself is due. Returns how many things were announced."""
    if not webhook_url:
        return 0
    alerted = json.loads(db.get(conn, "alerted", "[]"))
    seen = set(alerted)
    lines, new = [], []
    waiting = conn.execute("SELECT DISTINCT c.id, c.title FROM clips c JOIN posts p ON p.clip_id = c.id"
                           " WHERE p.status = 'review' ORDER BY c.id").fetchall()
    fresh = [r for r in waiting if f"review:{r['id']}" not in seen]
    if fresh:
        lines.append(f"{len(fresh)} new clip{'s' if len(fresh) > 1 else ''} waiting for your approval: "
                     + "; ".join(r["title"] for r in fresh[:5]))
        new += [f"review:{r['id']}" for r in fresh]
    due = conn.execute("SELECT p.id, p.platform, c.title FROM posts p JOIN clips c ON c.id = p.clip_id"
                       " WHERE p.status = 'ready' AND p.scheduled_at <= datetime('now') ORDER BY p.id").fetchall()
    for r in due:
        if f"ready:{r['id']}" not in seen:
            lines.append(f"Time to post on {PLATFORM_LABELS.get(r['platform'], r['platform'])}: {r['title']}")
            new.append(f"ready:{r['id']}")
    if not lines:
        return 0
    if dashboard_url:
        lines.append(f"Open the dashboard: {dashboard_url}")
    body = "\n".join(lines)
    import requests  # local import keeps the module light for tests

    resp = (http or requests).post(webhook_url, json={"content": body[:1900], "text": body}, timeout=30)
    resp.raise_for_status()
    db.put(conn, "alerted", json.dumps((alerted + new)[-500:]))
    return len(new)


def send_digest(conn: sqlite3.Connection, webhook_url: str, http=None) -> int:
    """Post links awaiting submission to a Discord/Slack-style webhook, then mark them sent.

    Whop has no API for submitting clips, so new links go to your phone
    ready to paste into each campaign.
    """
    pending = pending_submissions(conn)
    if not pending or not webhook_url:
        return 0
    lines = ["New clips to submit:"] + [f"[{p['campaign_id']}] {p['platform']}: {p['url']}" for p in pending]
    body = "\n".join(lines)
    import requests  # local import keeps the module light for tests

    resp = (http or requests).post(webhook_url, json={"content": body[:1900], "text": body}, timeout=30)
    resp.raise_for_status()
    mark_submitted(conn, [p["id"] for p in pending])
    return len(pending)
