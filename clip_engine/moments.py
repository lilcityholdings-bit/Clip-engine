"""Where to look for clips in a long video.

YouTube publishes a "most replayed" graph for popular videos (yt-dlp exposes it as
`heatmap`: [{"start_time", "end_time", "value"}] with value 0-1). The peaks are
the moments viewers rewatch, which is exactly what clips should be made of. We
transcribe a few minutes around the top peaks instead of just the start of the
video, and tell Claude which lines sit on a peak.
"""
import re

WINDOW_PAD_SEC = 150       # transcribe 2.5 minutes either side of each peak
MAX_PEAKS = 4
REPLAYED_THRESHOLD = 0.7   # share of the top peak's value that counts as "most replayed"


def peaks(heatmap: list[dict], count: int = MAX_PEAKS, min_gap: float = 2 * WINDOW_PAD_SEC) -> list[float]:
    """Centers of the highest heatmap points, at least min_gap seconds apart."""
    chosen: list[float] = []
    for point in sorted(heatmap, key=lambda p: p.get("value", 0), reverse=True):
        center = (point["start_time"] + point["end_time"]) / 2
        if all(abs(center - c) >= min_gap for c in chosen):
            chosen.append(center)
        if len(chosen) == count:
            break
    return chosen


def windows(heatmap: list[dict], duration: float, count: int = MAX_PEAKS) -> list[tuple[float, float]]:
    """Sorted, non-overlapping (start, end) windows around the top peaks. [] without a heatmap."""
    spans = sorted((max(0.0, c - WINDOW_PAD_SEC), min(duration or c + WINDOW_PAD_SEC, c + WINDOW_PAD_SEC))
                   for c in peaks(heatmap or [], count))
    return merge(spans)


def merge(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Sorted spans with the overlapping ones joined."""
    merged: list[tuple[float, float]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def mark_replayed(segments: list[dict], heatmap: list[dict]) -> None:
    """Set segment["replayed"] = True where the segment overlaps a heatmap peak."""
    if not heatmap:
        return
    top = max(p.get("value", 0) for p in heatmap) or 1
    hot = [(p["start_time"], p["end_time"]) for p in heatmap if p.get("value", 0) >= REPLAYED_THRESHOLD * top]
    for s in segments:
        s["replayed"] = any(s["start"] < e and s["end"] > b for b, e in hot)


def same_window(clip: dict, segments: list[dict]) -> bool:
    """A clip must not jump across the gap between two transcribed windows."""
    inside = [s for s in segments if s["end"] > clip["start"] and s["start"] < clip["end"]]
    return bool(inside) and len({s.get("window", 0) for s in inside}) == 1


OVERLAP_TOLERANCE = 0.5  # seconds two clips of the same video may share before they count as the same footage


def overlap(a, b) -> float:
    """Seconds two (start, end) spans, or clips with "start" and "end", have in common."""
    a0, a1 = (a["start"], a["end"]) if isinstance(a, dict) else a
    b0, b1 = (b["start"], b["end"]) if isinstance(b, dict) else b
    return max(0.0, min(a1, b1) - max(a0, b0))


def is_distinct(span, taken) -> bool:
    """True if the clip shares no footage (beyond a split second) with any already chosen."""
    return all(overlap(span, t) <= OVERLAP_TOLERANCE for t in taken)


MIN_SPEECH_WORDS = 20      # fewer than this and the video is treated as having no speech to clip by
VISUAL_MIN_SEC = 5         # shortest clip when cutting by picture alone (short product videos are posted whole)


def has_speech(words: list[dict]) -> bool:
    return len(words) >= MIN_SPEECH_WORDS


def visual_windows(cuts: list[float], duration: float, max_sec: float, count: int,
                   min_sec: float = VISUAL_MIN_SEC) -> list[tuple[float, float]]:
    """Clips for a video with nothing to read, such as silent product footage: cut along the shot changes.

    The video is split into back-to-back pieces that start where one ends. Each piece runs to the last shot
    change within max_sec of its start (or max_sec if a single shot is longer), so a clip ends on a cut
    instead of in the middle of one. Then `count` pieces are taken evenly across the video.
    """
    if duration < min_sec:
        return []
    boundaries = sorted({0.0, *[c for c in cuts if 0 < c < duration], float(duration)})
    pieces: list[tuple[float, float]] = []
    start = 0.0
    while duration - start >= min_sec:
        ends = [b for b in boundaries if min_sec <= b - start <= max_sec]
        end = max(ends) if ends else min(start + max_sec, duration)
        pieces.append((start, end))
        start = end
    if len(pieces) <= count:
        return pieces
    step = len(pieces) / count
    return [pieces[int(i * step)] for i in range(count)]


# --- what the picture and the sound say, for the parts a transcript can't show -------------------------------

BIN_SEC = 0.5               # loudness and motion are measured twice a second
MIN_WORDS_PER_MIN = 40      # talking runs at 120+; below this the picture carries the video, not the words
LONG_VIDEO_WINDOWS = 10     # a video too long to transcribe whole: listen around its loudest moments
LOUD_GAP_SEC = 1.5          # a wordless stretch at least this long can be a laugh, a cheer or a crash
MAX_PAUSE_SEC = 0.9         # a quiet pause longer than this is cut out of a talking clip
KEEP_PAUSE_SEC = 0.15       # but this much of it stays on each side, so words don't collide


def talks_enough(words: list[dict], seconds: float) -> bool:
    """True when a video is carried by its words. A game or product video with a few remarks is not."""
    return has_speech(words) and (seconds <= 0 or len(words) / (seconds / 60) >= MIN_WORDS_PER_MIN)


def spread(text: str, start: float, end: float) -> list[dict]:
    """A line of known words, timed across the seconds it is on screen: longer words take longer."""
    parts = text.split()
    each, at, out = (end - start) / max(1, sum(len(p) + 2 for p in parts)), start, []
    for p in parts:
        out.append({"start": round(at, 3), "end": round(at + each * (len(p) + 2), 3), "word": " " + p})
        at += each * (len(p) + 2)
    return out


def from_subtitles(lines: list[list]) -> tuple[list[dict], list[dict]]:
    """(segments, words) as if they had been heard, from [start, end, words] lines."""
    segments = [{"start": a, "end": b, "text": text, "window": 0, "energy": 1.0} for a, b, text in lines]
    return segments, [w for a, b, text in lines for w in spread(text, a, b)]


def foreign(text: str) -> bool:
    """Written in letters our captions can't show (Japanese, Arabic, Russian...): they would come out as empty boxes."""
    letters = [c for c in text if c.isalpha()]
    return sum(ord(c) > 0x24F for c in letters) > 0.2 * len(letters)


def asked_times(notes: str) -> list[float]:
    """Times (seconds) the owner mentioned: "start at 1:20", "around 12 minutes", "45 seconds in"."""
    text = (notes or "").lower()
    found = []
    for h_or_m, m_or_s, s in re.findall(r"(?<![\d:])(\d{1,2}):(\d{2})(?::(\d{2}))?(?![\d:])", text):
        found.append(int(h_or_m) * 3600 + int(m_or_s) * 60 + int(s) if s else int(h_or_m) * 60 + int(m_or_s))
    for m in re.finditer(r"\b(at|from|around|after|about|past)?\s*(?:the\s+)?(\d+)[\s-]*(min\w*|sec\w*)(?:\s*(?:and\s*)?(\d+)\s*sec\w*)?"
                         r"\s*(in\b|mark\b)?", text):
        if not (m[5] or m[1] in ("at", "from", "around", "after", "past")):
            continue  # "20 seconds long" is a length, not a place
        found.append(int(m[2]) * (60 if m[3].startswith("min") else 1) + int(m[4] or 0))
    return [float(t) for t in dict.fromkeys(found)]


def loud_windows(loud: list[float], duration: float) -> list[tuple[float, float]]:
    """Where to listen in a video too long to transcribe whole: around its loudest half-minutes, and the opening."""
    per = int(30 / BIN_SEC)
    heat = [{"start_time": i * BIN_SEC, "end_time": (i + per) * BIN_SEC, "value": sum(loud[i:i + per]) / per}
            for i in range(0, len(loud), per)]
    if not heat:
        return []
    return merge([(0.0, min(duration, 2.0 * WINDOW_PAD_SEC)), *windows(heat, duration, LONG_VIDEO_WINDOWS)])


def add_sounds(segments: list[dict], loud: list[float]) -> list[dict]:
    """The transcript with a line for each loud stretch where nobody speaks (laughing, cheering, a crash): Claude
    reads only words, so it would never know they are there."""
    said = [_mean(loud, s["start"], s["end"]) for s in segments]
    said = sorted(v for v in said if v)
    if not said:
        return segments
    typical = said[len(said) // 2]
    out = []
    for i, s in enumerate(segments):
        prev = segments[i - 1] if i else None
        if prev and prev.get("window", 0) == s.get("window", 0) and s["start"] - prev["end"] >= LOUD_GAP_SEC \
                and _mean(loud, prev["end"], s["start"]) >= typical:
            out.append({"start": prev["end"], "end": s["start"], "text": "(loud, nobody speaking: laughter, cheering, "
                        "action or music)", "window": s.get("window", 0), "energy": 1.0})
        out.append(s)
    return out


def _mean(values: list[float], start: float, end: float) -> float:
    part = values[max(0, int(start / BIN_SEC)):max(int(start / BIN_SEC) + 1, int(end / BIN_SEC))]
    return sum(part) / len(part) if part else 0.0


def activity(motion: list[float], loud: list[float]) -> list[float]:
    """How much is happening in each half second, 0 to 1, from how much the picture moves and how loud it is."""
    def level(values: list[float]) -> list[float]:
        top = sorted(values)[int(len(values) * 0.95)] if values else 0
        return [min(1.0, v / top) for v in values] if top > 0 else []
    moves, sounds = level(motion), level(loud)
    if not moves or not sounds:
        return moves or sounds
    return [0.6 * m + 0.4 * (sounds[i] if i < len(sounds) else 0) for i, m in enumerate(moves)]


def best_windows(cuts: list[float], active: list[float], duration: float, min_sec: float, max_sec: float, count: int,
                 avoid: list[tuple[float, float]] | None = None) -> list[tuple[float, float]]:
    """The liveliest stretches of a video, best first, each starting and ending on a shot change when there is one.

    A window scores by how much happens in it, with extra weight on its first two seconds (that is what stops a
    scroll). `avoid` is footage the owner already rejected.
    """
    if not active:
        found = visual_windows(cuts, duration, max_sec, count + len(avoid or []))
        fresh = [w for w in found if is_distinct(w, avoid or [])]
        return (fresh or found)[:count]
    if duration <= max_sec:
        return [(0.0, duration)] if duration >= VISUAL_MIN_SEC else []
    shots = sorted({0.0, *[c for c in cuts if 0 < c < duration], float(duration)})
    starts = sorted({*shots, *[float(t) for t in range(0, int(duration), 2)]})
    options = []
    for start in starts:
        ends = [b for b in shots if min_sec <= b - start <= max_sec] or [
            e for e in (start + max_sec, start + min_sec) if e <= duration]
        for end in ends:
            on_cut = 0.05 * ((start in shots) + (end in shots))
            options.append((0.6 * _mean(active, start, end) + 0.4 * _mean(active, start, start + 2) + on_cut, start, end))
    options.sort(key=lambda o: (-o[0], o[1]))
    taken: list[tuple[float, float]] = []
    for blocked in ([*(avoid or [])], []):  # rejected footage only when nothing else is left
        for _, start, end in options:
            if len(taken) < count and is_distinct((start, end), taken + blocked):
                taken.append((start, end))
        if taken:
            break
    return taken


def parts(duration: float, count: int, longest: float, each: int = 8) -> list[tuple[float, float]]:
    """A long video cut in equal stretches to search one by one, so many clips come from all of it and not only from its
    best known part. One stretch for a few clips, and never so short that it has no choice of moments."""
    n = max(1, min(-(-count // each), int(duration // (longest * 4)) if longest else 1))
    return [(duration * i / n, duration * (i + 1) / n) for i in range(n)]


def look_times(active: list[float], duration: float, count: int = 36) -> list[float]:
    """When to take the pictures Claude looks at: spread over the whole video, with extra ones where it is liveliest."""
    if duration <= 0:
        return []
    even = count if not active else count * 2 // 3
    times = [duration * (i + 0.5) / even for i in range(even)]
    for i in sorted(range(len(active)), key=lambda i: -active[i]):
        if len(times) >= count:
            break
        t = (i + 0.5) * BIN_SEC
        if t < duration and all(abs(t - other) >= 1.0 for other in times):
            times.append(t)
    return sorted(times)


def snap_to_cuts(clip: dict, cuts: list[float], min_sec: float, max_sec: float, reach: float = 1.0) -> dict:
    """Move a clip's start and end onto the nearest shot change within a second, if its length stays right."""
    def near(t: float) -> float:
        best = min(cuts, key=lambda c: abs(c - t), default=t)
        return best if abs(best - t) <= reach else t
    for start, end in ((near(clip["start"]), near(clip["end"])), (near(clip["start"]), clip["end"])):
        if min_sec <= end - start <= max_sec:
            return {**clip, "start": start, "end": end}
    return clip


FILLERS = {"um", "umm", "uh", "uhh", "uhm", "erm", "er", "hmm", "mm", "mhm"}


def is_filler(word: dict) -> bool:
    return re.sub(r"[^a-z]", "", word["word"].lower()) in FILLERS


def talking_spans(words: list[dict], start: float, end: float, loud: list[float] | None = None,
                  longest: float = MAX_PAUSE_SEC) -> list[tuple[float, float]]:
    """The parts of a talking clip to keep once long quiet pauses are cut out ([(start, end)] when there are none).
    A pause that isn't quiet (a laugh, a crash) stays: something is happening there. An "um" between two words always goes."""
    heard = [w for w in words if w["start"] >= start - 0.1 and w["end"] <= end + 0.3]
    inside = [w for w in heard if not is_filler(w)]
    ums = [w for w in heard if is_filler(w)]
    if not inside:
        return [(start, end)]
    voice = sum(_mean(loud or [], w["start"], w["end"]) for w in inside) / len(inside)
    spans, at = [], start
    for a, b in zip(inside, inside[1:]):
        quiet = bool(voice) and _mean(loud, a["end"] + BIN_SEC / 2, b["start"]) < 0.4 * voice
        if any(a["end"] - 0.02 <= u["start"] and u["end"] <= b["start"] + 0.02 for u in ums) and b["start"] - a["end"] > 0.2:
            spans.append((at, a["end"] + 0.05))
            at = b["start"] - 0.05
        elif b["start"] - a["end"] > longest and quiet:
            spans.append((at, a["end"] + KEEP_PAUSE_SEC))
            at = b["start"] - KEEP_PAUSE_SEC
    return [*spans, (at, end)]


def retime(words: list[dict], spans: list[tuple[float, float]]) -> list[dict]:
    """The words of the kept parts, timed from the start of the shortened clip."""
    out, at = [], 0.0
    for a, b in spans:
        out += [{**w, "start": w["start"] - a + at, "end": min(w["end"], b) - a + at}
                for w in words if w["start"] >= a - 0.05 and w["start"] < b]
        at += b - a
    return out
