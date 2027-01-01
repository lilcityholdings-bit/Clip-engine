"""Claude calls: turn trends into search topics, and pick clip moments."""
from __future__ import annotations

import json
import logging

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the Anthropic library takes ~45 MB; only the clip-making process needs it
    import anthropic

from . import moments

log = logging.getLogger(__name__)

MODEL = "claude-opus-5-5"
# Re-run a declined request on Anthropic's recommended fallback model.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# Clips Claude scores below this are never posted: weak clips drag down the whole channel.
MIN_CLIP_SCORE = 6
# When the owner needs a minimum number of clips from one video, the next best moments can fill in down to this score.
MIN_SPARE_SCORE = 4

EVERGREEN_TOPICS = [
    "space", "history", "science", "technology", "psychology",
    "nature documentary", "economics", "lecture", "interview", "health",
]

TITLE_STYLE_GUIDE = {
    "question": "Ask a question the clip answers.",
    "number": "Lead with a specific number or statistic from the clip.",
    "bold_claim": "State the clip's most surprising claim directly.",
    "curiosity_gap": "Hint at a payoff without giving it away (no clickbait lies).",
    "how_to": "Frame it as how to do or understand something.",
}


# How a clip should open. One text for every step that chooses a moment or writes its words, so they agree.
OPENING_RULES = (
    "How to open a clip (most viewers decide in about 2 seconds, and they see before they hear):\n"
    "- Picture first. Open on the most striking picture the moment has, with some movement in it, then write words that fit "
    "that exact picture. What is seen, said and written in the first seconds must be about the same thing; if they "
    "don't match, choose another start or other words.\n"
    "- Topic at once. A stranger must know what the clip is about from the first line and the on-screen words. Vague teases that "
    "fit any video ('You won't believe this', 'Wait for it', 'This is crazy') are not allowed.\n"
    "- Then a gap. Set what people expect against what really happens (it looks easy, but...; everyone does X, this does Y; "
    "before and after), so they need the rest of the clip to close it. Never give the answer away in the opening, and only "
    "promise what the clip really shows.\n"
    "- Pick the angle that gives the biggest honest contrast: what this will change; a test and its result; how it was done; look "
    "at this; something few people know; most people have this wrong.\n"
    "- Hold them for 5 seconds. Something already happens in the first second, the picture or the story changes by second 3, and by "
    "second 5 there is a new reason to stay. No logo, greeting, menu, loading, walking up or explaining first.\n"
    "- Easy words. Short, active, for a 12-year-old, with one possible meaning. Where it fits, speak to 'you' and to something the "
    "viewer wants or struggles with, and name something they already know instead of a technical term.\n"
    "- hook_text is 3 to 5 words, big on screen. It adds to the first spoken line instead of repeating it or the title.\n"
    "If rules or instructions given to you ask for plain wording, no hype or no on-screen words, those win over this."
)


BEFORE_AFTER = ("If two pieces are the before and the after of the same thing, keep them in one video, the before first and the after "
                "right behind it: the change is the payoff. Then set before_after to true, so the before is kept to a few seconds; otherwise false. ")


class ClaudeRefused(RuntimeError):
    pass


def trouble(exc: BaseException) -> tuple[str, str] | None:
    """(kind, words for the owner) when Claude itself couldn't be used, so the video isn't to blame. kind is "account"
    (nothing works until the owner acts) or "busy" (it passes by itself). None for any other problem."""
    import anthropic  # heavy; the always-on part never needs it

    text = str(exc).lower()
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return "account", ("Your Claude key isn't working. Check ANTHROPIC_API_KEY in Railway, then tap Try again. Your video "
                           "is saved.")
    if isinstance(exc, anthropic.APIStatusError) and (
            exc.status_code == 402 or any(x in text for x in ("credit balance", "billing", "usage limit", "spend limit"))):
        return "account", ("Your Claude credit has run out. Add credit in the Claude Console under Billing, then tap Try again. "
                           "Your video is saved.")
    if isinstance(exc, anthropic.APIConnectionError) or (
            isinstance(exc, anthropic.APIStatusError) and (exc.status_code in (408, 409, 429) or exc.status_code >= 500)):
        return "busy", "Claude is busy right now. I'll try again by myself in about an hour. Your video is saved."
    return None


def _json_call(client: anthropic.Anthropic, prompt: str | list, schema: dict, effort: str) -> dict:
    """prompt: plain text, or a list of content blocks (text and images)."""
    response = client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        betas=[FALLBACK_BETA],
        fallbacks="default",
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason == "refusal":
        raise ClaudeRefused(getattr(response.stop_details, "explanation", None) or "request declined")
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)


def trend_topics(client: anthropic.Anthropic, trending_titles: list[str], past_topics: list[str]) -> list[str]:
    """Map what's trending on YouTube to search terms for licensed archive footage."""
    if not trending_titles:
        return EVERGREEN_TOPICS
    schema = {
        "type": "object",
        "properties": {"topics": {"type": "array", "items": {"type": "string"}}},
        "required": ["topics"],
        "additionalProperties": False,
    }
    prompt = (
        "These videos are trending on YouTube right now:\n"
        + "\n".join(f"- {t}" for t in trending_titles[:50])
        + "\n\nWe clip openly licensed long-form videos (lectures, talks, documentaries, "
        "interviews, public-domain films) from the Internet Archive. Give 8 short search "
        "phrases (1-3 words each) for subjects that ride these trends and that such "
        "videos are likely to cover. Skip celebrity names, brands, sports matches and "
        "music, which won't have licensed footage.\n"
        f"Topics that have worked before, for reference: {', '.join(past_topics[:15]) or 'none yet'}."
    )
    topics = _json_call(client, prompt, schema, effort="low")["topics"]
    cleaned = [t.strip().lower() for t in topics if t.strip()]
    return cleaned or EVERGREEN_TOPICS


def _line(seg: dict, prev: dict | None) -> str:
    """One transcript line with markers for signals Claude can't hear or see."""
    gap = "\n[... skipped part of the video ...]\n" if prev and prev.get("window", 0) != seg.get("window", 0) else ""
    tags = []
    if seg.get("replayed"):
        tags.append("MOST REPLAYED")
    if seg.get("energy", 1.0) >= 1.6:
        tags.append("LOUD")
    tag = f" <{', '.join(tags)}>" if tags else ""
    return f"{gap}[{seg['start']:.1f}-{seg['end']:.1f}]{tag} {seg['text'].strip()}"


def pick_clips(client: anthropic.Anthropic, transcript: list[dict], *, count: int, want: int = 0,
               recent_titles: list[str] | None = None, **how) -> list[dict]:
    """The best moments of a video with talking. For many clips, each stretch of the video is searched by itself."""
    spans = moments.parts(transcript[-1]["end"] if transcript else 0, count, how["max_sec"])
    pieces = [p for a, b in spans if (p := [s for s in transcript if a <= s["start"] < b])]
    if len(pieces) < 2:
        return _pick_clips(client, transcript, count=count, want=want, recent_titles=recent_titles, **how)
    found, problem = [], None
    for piece in pieces:
        try:
            found += _pick_clips(client, piece, count=-(-count // len(pieces)) + 1, want=-(-want // len(pieces)),
                                 recent_titles=[c["title"] for c in found] + (recent_titles or []), **how)
        except Exception as exc:
            if trouble(exc):
                raise
            log.exception("one stretch of the video could not be searched")
            problem = exc
    if problem and not found:
        raise problem
    return keep_best(found, how["min_sec"], how["max_sec"], how["fmt"], count, want, [s["end"] for s in transcript])


def _pick_clips(
    client: anthropic.Anthropic,
    transcript: list[dict],
    *,
    source_title: str,
    fmt: str,
    min_sec: int,
    max_sec: int,
    title_style: str,
    count: int,
    rules: str = "",
    track_record: str = "",
    trends: str = "",
    recent_titles: list[str] | None = None,
    want: int = 0,
) -> list[dict]:
    """Choose the most watchable self-contained moments and write metadata for them.

    want: when the owner needs at least this many clips from the video (to post through the day), Claude is told
    to return that many even if the extra ones are weaker, down to MIN_SPARE_SCORE.

    transcript: [{"start": float, "end": float, "text": str}, ...]
    """
    lines = "\n".join(_line(s, transcript[i - 1] if i else None) for i, s in enumerate(transcript))
    schema = {
        "type": "object",
        "properties": {
            "clips": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "start": {"type": "number"},
                        "end": {"type": "number"},
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "hook_text": {"type": "string"},
                        "hashtags": {"type": "array", "items": {"type": "string"}},
                        "score": {"type": "integer"},
                        "why": {"type": "string"},
                    },
                    "required": ["start", "end", "title", "description", "tags", "hook_text", "hashtags", "score", "why"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["clips"],
        "additionalProperties": False,
    }
    kind = "YouTube Short (vertical, under 60 seconds)" if fmt == "short" else "regular YouTube video"
    prompt = (
        f"Transcript of \"{source_title}\" with timestamps in seconds:\n\n{lines}\n\n"
        f"Pick up to {count} moments to post as a {kind}. Each must be {min_sec}-{max_sec} "
        "seconds long, make sense on its own without the rest of the video, open with a "
        "strong hook in the first 3 seconds, and start and end on sentence boundaries "
        "(use the timestamps above). Start right on the peak line or action: no greeting, "
        "intro, setup or throat-clearing before it, and end as soon as the payoff lands "
        "(shorter is better than padded). Prefer moments that trigger a reaction: a laugh, "
        "shock, hype, a surprising reveal or curiosity (never rage bait or exaggeration "
        "that the footage doesn't support). Also prefer surprising facts, strong opinions, "
        "clear explanations and emotional moments. Don't overlap clips.\n"
        "Markers: <MOST REPLAYED> means YouTube viewers rewatch that part most, a strong "
        "sign it's the best material. <LOUD> means the speaker got louder than usual "
        "(laughing, shouting, excitement). Never make a clip that crosses a "
        "'skipped part of the video' line.\n\n"
        f"Title style: {TITLE_STYLE_GUIDE[title_style]} Keep titles under 70 characters, "
        "accurate to what's said, with no ALL CAPS words or emoji spam. "
        "Description: 1-2 sentences in the channel's own voice that add something: why this "
        "moment matters, the context a stranger needs, or a question for viewers. Not just a "
        "summary of what's said (platforms reward an original angle; attribution is added "
        "separately). "
        "Tags: 5-10 search terms. "
        "hook_text: 3-5 words shown on screen for the first 3 seconds, written as described below. "
        "score: 1-10, how likely a stranger scrolling past watches this to the end and "
        "shares it. Be harsh: 5 is an average clip, 8+ is rare. Only return moments that "
        "are genuinely strong; returning fewer clips is better than weak ones. "
        "why: one short plain sentence a 10-year-old understands, saying why people will watch this moment.\n\n"
        "How to judge a moment, in this order: (1) the first line alone makes a stranger stop: a surprise, a bold "
        "claim, a question, a conflict or something going wrong; (2) there is a payoff inside the clip: the answer, "
        "the punchline, the result, the reaction; (3) it needs no earlier context: no 'he', 'that' or 'as I said' "
        "pointing at something the viewer never saw; (4) someone would send it to a friend. A moment missing its hook "
        "or its payoff scores 5 at most. Read the whole transcript before choosing, compare the candidates, and move "
        "each start as late and each end as early as the moment allows.\n\n" + OPENING_RULES
    )
    want = min(want, count)
    if want > 1:
        prompt += (
            f"\n\nThe owner will post these through the day, so return at least {want} different moments (up to "
            f"{count}): after the strongest, take the next best ones even if they score lower, as long as they are "
            "still worth posting and don't overlap. This overrides the earlier line about returning fewer clips."
        )
    if trends:
        prompt += (
            "\n\nWhat's trending right now:\n" + trends + "\n"
            "Use this to write the title, hook and hashtags in today's language: borrow a "
            "trending phrase or title format when it honestly fits what's said in the clip, "
            "and prefer moments that connect to a hot topic. Never misrepresent the clip to "
            "chase a trend."
        )
    prompt += (
        "\n\nhashtags: 3-5 hashtags for the caption, mixing 1-2 trending ones that genuinely "
        "fit with specific ones for the topic (include the # sign). Every hashtag must be "
        "about this clip; never use generic ones like #fyp, #viral, #reels or #explore."
    )
    if recent_titles:
        prompt += (
            "\n\nTitles this channel already used recently. Don't repeat their wording or "
            "structure; near-identical uploads are treated as mass-produced spam:\n"
            + "\n".join(f"- {t}" for t in recent_titles[:40])
        )
    if track_record:
        prompt += (
            "\n\nHow this channel's past clips actually performed (learn from the winners' "
            "choice of moment, hook and title; avoid what the losers did):\n" + track_record
        )
    if rules:
        prompt += f"\n\nThe creator's rules for clips (must follow): {rules}"
    clips = _json_call(client, prompt, schema, effort="high")["clips"]
    return keep_best(clips, min_sec, max_sec, fmt, count, want, [s["end"] for s in transcript])


def fit_length(clip: dict, min_sec: float, max_sec: float, ends: list[float]) -> dict:
    """A moment that runs too long is a good moment with a loose end: stop at the last sentence (or shot) that fits
    instead of throwing it away."""
    if clip["end"] - clip["start"] > max_sec + 3:
        fits = [e for e in ends if min_sec <= e - clip["start"] <= max_sec]
        if fits:
            return {**clip, "end": max(fits)}
    return clip


def keep_best(clips: list[dict], min_sec: float, max_sec: float, fmt: str, count: int, want: int,
              ends: list[float]) -> list[dict]:
    """The strongest clips of the right length, best first and never sharing footage, topped up to `want`."""
    clips = [fit_length(c, min_sec, max_sec, ends) for c in clips]
    valid, spare = [], []
    for c in clips:
        length = c["end"] - c["start"]
        if min_sec - 3 <= length <= max_sec + 3 and c["start"] >= 0:
            if fmt == "short":
                c["end"] = min(c["end"], c["start"] + 59)
            if c["score"] >= MIN_CLIP_SCORE:
                valid.append(c)
            elif c["score"] >= MIN_SPARE_SCORE:
                spare.append(c)
    # Every clip must be different footage: take the best first and skip any that overlaps one already taken.
    valid.sort(key=lambda c: c["score"], reverse=True)
    kept: list[dict] = []
    for c in valid:
        if moments.is_distinct(c, kept):
            kept.append(c)
    spare.sort(key=lambda c: c["score"], reverse=True)
    for c in spare:
        if len(kept) >= want:
            break
        if moments.is_distinct(c, kept):
            kept.append(c)
    return kept[:count]


def _image(jpeg: bytes) -> dict:
    import base64
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.b64encode(jpeg).decode()}}


def _object(**fields) -> dict:
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


TEXT, NUMBER, WHOLE = {"type": "string"}, {"type": "number"}, {"type": "integer"}
VISUAL_SCHEMA = _object(clips={"type": "array", "items": _object(
    start=NUMBER, end=NUMBER, title=TEXT, hook_text=TEXT, hashtags={"type": "array", "items": TEXT}, score=WHOLE, why=TEXT)})
CHECK_SCHEMA = _object(clips={"type": "array", "items": _object(
    clip=WHOLE, keep={"type": "boolean"}, start=NUMBER, end=NUMBER, title=TEXT, hook_text=TEXT, other_hooks={"type": "array", "items": TEXT}, score=WHOLE, why=TEXT)})


def pick_visual(client: anthropic.Anthropic, frames: list[tuple[float, bytes]], *, source_title: str, duration: float,
                cuts: list[float], lively: list[tuple[float, float]], min_sec: int, max_sec: int, count: int,
                want: int = 0, rules: str = "", track_record: str = "", lines: str = "",
                avoid: list[tuple[float, float]] | None = None, span: tuple[float, float] | None = None) -> list[dict]:
    """Choose clips from a video carried by its picture (no talking, music only, a game with a few remarks).

    frames: (time, JPEG) in order. lively: the stretches where the picture moves most and the sound is loudest.
    span: the stretch of a long video to search, when it isn't all of it.
    """
    first, last = span or (0.0, duration)
    def spans(items) -> str:
        return ", ".join(f"{a:.1f}-{b:.1f}" for a, b in items) or "none"
    ask = min(max(want, 1), count)
    content: list[dict] = [{"type": "text", "text": (
        f"You are cutting short vertical clips (TikTok, Reels, Shorts) from \"{source_title}\", a {duration:.0f} second "
        "video that is carried by its picture: little or nothing is said. You see still frames with their times in "
        "seconds. Work out what happens in the video, then find the moments people would stop scrolling for."
        + (f" You are only searching {first:.0f} to {last:.0f} seconds; the rest is searched separately." if span else ""))}]
    for t, jpeg in frames:
        content += [{"type": "text", "text": f"{t:.1f}s:"}, _image(jpeg)]
    shown = cuts if len(cuts) <= 150 else cuts[::len(cuts) // 150 + 1]
    text = (
        f"Shot changes (seconds): {', '.join(f'{c:.1f}' for c in shown) or 'none, one long shot'}.\n"
        f"Measured liveliest stretches (most movement and sound): {spans(lively)}. A hint only: shaking or a spinning "
        "camera also measures as lively, so trust what you see.\n"
        + (f"The few words spoken:\n{lines}\n" if lines else "")
        + f"\nReturn {ask} to {count} different moments, best first, each {min_sec} to {max_sec} seconds long (the whole "
        f"video if it is shorter) and between {first:.1f} and {last:.1f}. They must not overlap.\n"
        "A good silent clip opens on the action or the most striking picture, never on a build-up, a black screen, a logo "
        "or a menu; something changes or pays off inside it (a reveal, a win, a fail, a before and after, a close "
        "call, a finished result); and it ends just after that payoff. Start and end on a shot change where one is "
        "near.\n"
        "title: at most 80 characters, says plainly what the viewer sees in a way that makes them curious. hook_text: 3 to 5 "
        "words shown on screen for the first 3 seconds. With no voice, these words do the "
        "job of the opening line. Both must be true to the frames: no names, numbers or claims you can't see, no emoji, "
        "no clickbait. hashtags: 3 to 5 specific ones. score: 1 to 10, how likely a stranger watches to the end; 5 is "
        "average. why: one short plain sentence a 10-year-old understands, saying why people will watch it.\n\n"
        + OPENING_RULES)
    if avoid:
        text += (f"\n\nThe owner already rejected the clip(s) at {spans(avoid)} seconds. Unless their instructions ask for "
                 "the same part, choose a clearly different moment.")
    if track_record:
        text += "\n\nHow this channel's past clips performed (learn from the winners):\n" + track_record
    if rules:
        text += f"\n\nRules and instructions (must follow): {rules}"
    content.append({"type": "text", "text": text})
    clips = []
    for c in _json_call(client, content, VISUAL_SCHEMA, effort="high")["clips"]:
        c = {**c, "start": max(first, c["start"]), "end": min(last, c["end"]), "description": "", "tags": []}
        clips.append(moments.snap_to_cuts(c, [first, *cuts, last], min(min_sec, duration), max_sec))
    return keep_best(clips, min(min_sec, duration), max_sec, "short", count, max(want, 1), [*cuts, duration])


def check_clips(client: anthropic.Anthropic, clips: list[dict], frames: list[list[tuple[float, bytes]]],
                words: list[dict], *, min_sec: int, max_sec: int, count: int, want: int = 0, rules: str = "",
                duration: float = 0) -> list[dict]:
    """A second look, like an editor watching the rough cuts: sees the pictures and the exact words of each
    candidate, tightens its start and end, and drops the ones that don't hold up. Returns the best `count`."""
    limits = {"min_sec": min_sec, "max_sec": max_sec, "rules": rules, "duration": duration}
    out: list[dict] = []
    for i in range(0, len(clips), LOOK_AT_ONCE):
        some, stills = clips[i:i + LOOK_AT_ONCE], frames[i:i + LOOK_AT_ONCE]
        try:
            out += _check(client, some, stills, words, **limits)
        except Exception:
            if len(clips) <= LOOK_AT_ONCE:
                raise
            log.exception("could not check some of the cuts; keeping the first choice for those")
            out += some
    shortest = min([min_sec, *(c["end"] - c["start"] for c in clips)])  # a short video is allowed to stay short
    return keep_best(out, shortest, max_sec, "short", count, want, [])


LOOK_AT_ONCE = 8  # cuts in one second look: six pictures each


def _check(client: anthropic.Anthropic, clips: list[dict], frames: list[list[tuple[float, bytes]]], words: list[dict], *,
           min_sec: int, max_sec: int, rules: str, duration: float) -> list[dict]:
    content: list[dict] = [{"type": "text", "text": (
        "You are the final editor for short vertical clips. Another editor proposed the cuts below. For each you see frames "
        "and what is said, with exact times in seconds. Judge each one as a stranger scrolling past, not as "
        "its maker.")}]
    for i, clip in enumerate(clips):
        near = [w for w in words if clip["start"] - 8 <= w["start"] <= clip["end"] + 8]
        said = " ".join(f"[{w['start']:.1f}]{w['word'].strip()}" for w in near) or "(nothing said)"
        content.append({"type": "text", "text": (
            f"Clip {i}: {clip['start']:.1f} to {clip['end']:.1f}. Title: {clip['title']!r}. On-screen hook: "
            f"{clip.get('hook_text', '')!r}. First score: {clip.get('score')}.\nWords from 8 seconds before to 8 seconds "
            f"after it: {said}")})
        for t, jpeg in frames[i]:
            content += [{"type": "text", "text": f"{t:.1f}s:"}, _image(jpeg)]
    content.append({"type": "text", "text": (
        "For every clip answer: do the first two frames, the first words said and the on-screen hook grab, and are they about the "
        "same thing? Would a stranger know the topic by second 2 and want to know what comes next? Is the payoff inside, and does the "
        "clip end right after it? Does it make sense alone? Then set start and end: move the start later past any warm-up "
        "or earlier if the hook is cut off; move the end to just after the payoff; never cut a sentence. Move each by at "
        f"most 8 seconds and keep the length {min_sec} to {max_sec} seconds. keep: false if it is boring, confusing, blurry, "
        "a black or menu screen, or breaks a rule. score: your own honest 1 to 10 (5 is average, 8 is rare). title and "
        "hook_text: keep them if they follow the opening rules below and are true to what is seen and said, otherwise rewrite them to "
        "fit the opening frames. other_hooks: two more hooks for the owner to choose from, each from a clearly different angle (empty if "
        "on-screen words are not allowed). A clip whose opening can't be made clear and gripping scores 5 at most. why: one short plain "
        "sentence a 10-year-old understands, saying why people will watch it.\n\n" + OPENING_RULES
        + (f"\n\nRules and instructions (must follow): {rules}" if rules else ""))})
    verdicts = {v["clip"]: v for v in _json_call(client, content, CHECK_SCHEMA, effort="medium")["clips"]}
    out = []
    for i, clip in enumerate(clips):
        v = verdicts.get(i)
        if v is None:
            out.append(clip)
            continue
        new = {**clip, "score": v["score"] if v["keep"] else min(v["score"], MIN_SPARE_SCORE), "why": v["why"],
               "title": v["title"].strip() or clip["title"], "hook_text": v["hook_text"].strip(),
               "other_hooks": [h.strip() for h in v.get("other_hooks", []) if h.strip()][:2]}
        near = abs(v["start"] - clip["start"]) <= 8.5 and abs(v["end"] - clip["end"]) <= 8.5
        inside = v["start"] >= 0 and (not duration or v["end"] <= duration + 0.1)
        if near and inside and min_sec - 1 <= v["end"] - v["start"] <= max_sec + 1:
            new |= {"start": v["start"], "end": v["end"]}
        out.append(new)
    return out


ARRANGE_SCHEMA = {
    "type": "object",
    "properties": {
        "order": {"type": "array", "items": {"type": "integer"}},
        "before_after": {"type": "boolean"},
        "dropped": {"type": "array", "items": {
            "type": "object",
            "properties": {"piece": {"type": "integer"}, "why": {"type": "string"}},
            "required": ["piece", "why"], "additionalProperties": False}},
    },
    "required": ["order", "dropped", "before_after"],
    "additionalProperties": False,
}


def arrange_pieces(client: anthropic.Anthropic, pieces: list[tuple[str, bytes]], brief: str) -> dict:
    """Look at one frame of each photo or video and decide the order for a short vertical video.

    pieces: (label, JPEG bytes) in upload order. Returns {"order": [piece numbers to keep, in showing
    order], "dropped": [{"piece", "why"}]}. Piece numbers start at 0.
    """
    import base64
    content: list[dict] = [{"type": "text", "text": (
        "You are editing one short vertical social video (YouTube Shorts / TikTok) from the pieces below, "
        f"for this paid campaign: {brief}\n"
        "Each piece is a photo or a video clip; you see one frame of each. Decide the order that tells the clearest, "
        "most watchable story: open on the strongest, most eye-catching shot (the viewer decides in the first second), "
        "group related shots, build to the product or payoff, and end on a clean shot. " + BEFORE_AFTER +
        "Drop a piece only if it is clearly unusable: blurry, nearly black, an accidental shot, a near-duplicate of "
        "another piece (keep the better one), or showing another app's watermark. Keep everything else.")}]
    for i, (label, jpeg) in enumerate(pieces):
        content.append({"type": "text", "text": f"Piece {i}: {label}"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                     "data": base64.b64encode(jpeg).decode()}})
    content.append({"type": "text", "text": (
        "Reply with `order`: the piece numbers to keep, in the order to show them, each at most once; and "
        "`dropped`: each piece left out with a short reason.")})
    return _json_call(client, content, ARRANGE_SCHEMA, effort="low")


CAPTIONS_SCHEMA = {
    "type": "object",
    "properties": {"captions": {"type": "array", "items": {"type": "string"}}},
    "required": ["captions"],
    "additionalProperties": False,
}


def caption_from_frames(client: anthropic.Anthropic, frames: list[bytes], brief: str, notes: str = "") -> list[str]:
    """Write one caption per frame for clips of footage with nothing to read (silent or music only).

    Claude only sees pictures, so the captions describe what is visible, plainly and truthfully. Returns exactly
    len(frames) captions, in order; the caller falls back to something safe when this raises.
    """
    import base64
    content: list[dict] = [{"type": "text", "text": (
        f"Write a caption for each of {len(frames)} different short social clips cut from one video with no speech, "
        f"for this paid campaign: {brief or 'none'}\n"
        "You see one frame from each clip. Each caption is at most 80 characters and says plainly and truthfully what "
        "the viewer sees, in a way that makes someone curious to watch. Describe only what is visible: no claims, "
        "facts, stats, dates, names you can't read on screen, no hashtags, no mentions, no emojis, nothing exaggerated "
        "or clickbait. The captions must differ from each other."
        + (f"\nThe owner's instructions (follow them): {notes}" if notes else ""))}]
    for i, jpeg in enumerate(frames):
        content.append({"type": "text", "text": f"Clip {i}:"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                     "data": base64.b64encode(jpeg).decode()}})
    content.append({"type": "text", "text": f"Reply with `captions`: exactly {len(frames)} captions, in clip order."})
    captions = [str(c).strip() for c in _json_call(client, content, CAPTIONS_SCHEMA, effort="low")["captions"]]
    if len(captions) != len(frames) or not all(captions):
        raise ValueError(f"expected {len(frames)} captions, got {captions!r}")
    return captions


def opening_words(client: anthropic.Anthropic, frames: list[tuple[float, bytes]], title: str, rules: str = "",
                  rejected: list[dict] | None = None) -> list[str]:
    """Three choices of big on-screen words for the first 3 seconds of a video that is already cut, best first."""
    content: list[dict] = [{"type": "text", "text": (
        "Write the big words shown on screen for the first 3 seconds of this finished short vertical video. You see stills from it, in "
        "order. Think of six, then give the three most likely to make a stranger stop and watch to the end, best first, each from a clearly "
        "different angle. Each must fit the first picture and be true to what the video shows. No emoji, no hashtags. Reply with an empty "
        f"list only if the rules forbid on-screen words.\nCaption of the video: {title}\n\n" + OPENING_RULES
        + (_turned_down(rejected) if rejected else "")
        + (f"\n\nRules and instructions (must follow): {rules}" if rules else ""))}]
    for at, jpeg in frames:
        content += [{"type": "text", "text": f"At {at:.1f}s:"}, _image(jpeg)]
    words = _json_call(client, content, _object(hooks={"type": "array", "items": TEXT}), effort="medium")["hooks"]
    return list(dict.fromkeys(w for h in words if (w := " ".join(h.split())[:60].strip())))[:3]


def finish(client: anthropic.Anthropic, frames: list[tuple[float, bytes]], *, seconds: float, title: str, hook: str, said: str, rules: str,
           own_words: bool, lessons: str = "") -> dict:
    """The last touches on a cut that is about to be made, and an honest grade for it. Times are seconds into the clip."""
    content: list[dict] = [{"type": "text", "text": (
        f"You finish short vertical videos so strangers watch them to the end and then act. This one is {seconds:.1f} seconds long. You see stills "
        f"from it, in order. Title: {title}. Big words on screen for the first 3 seconds: {hook or 'none'}.\nWhat is said: {said or 'nothing'}\n"
        "Answer:\n"
        "- start, hold, payoff: honest grades from 1 to 10 (5 is average, 8 is rare). start: would a stranger stop in the first 2 seconds? hold: is "
        "there a new reason to stay every few seconds, with no dead stretch? payoff: does the ending give what the start promised?\n"
        "- fix: one short sentence, the single change to where it starts, where it ends or its big words that would raise the lowest grade most.\n"
        "- zooms: up to 5 moments, in seconds, where a quick closer look adds force: the hit, the reveal, the reaction, the key word. Never in the "
        "first second, never while something important is near the edge of the picture, at least 3 seconds apart. Use one to wake up a slow "
        "stretch. Empty if the clip is better without.\n"
        "- key_words: up to 8 single words from what is said that carry the meaning (numbers, names, strong verbs), written as said. Empty if nothing is said.\n"
        + ("- beats: 1 to 3 short lines of 2 to 5 words, big on screen for 2 seconds in the middle of the clip, each just before something new, so people stay "
           "to see it (a question the next shot answers, or what is at stake). True to what is shown, never what the captions already say, none in the "
           "first 4 or the last 5 seconds. Empty if the clip is under 12 seconds.\n"
           "- hook_text: if start is below 7 and other big words would clearly lift it, those words (see below). Otherwise empty.\n"
           "- call_to_action: 2 to 6 words shown for the last 2.5 seconds, telling the viewer the one thing to do next that fits this video: use the "
           "campaign's code, try the thing, follow for the next part of this, or answer one real question in the comments. Never beg for likes, never "
           "promise anything the rules don't, never use a code or offer that is not in the rules. Empty if nothing fits honestly or the rules "
           "don't allow it.\n" if own_words else "- beats, hook_text and call_to_action: leave them empty, this campaign allows no added words.\n")
        + "\n" + OPENING_RULES + (f"\n\n{lessons}" if lessons else "") + (f"\n\nRules and instructions (must follow): {rules}" if rules else ""))}]
    for at, jpeg in frames:
        content += [{"type": "text", "text": f"At {at:.1f}s:"}, _image(jpeg)]
    got = _json_call(client, content, _object(start=WHOLE, hold=WHOLE, payoff=WHOLE, fix=TEXT, beats={"type": "array", "items": _object(at=NUMBER, text=TEXT)}, zooms={"type": "array", "items": NUMBER},
                                              key_words={"type": "array", "items": TEXT}, hook_text=TEXT, call_to_action=TEXT), effort="medium")
    zooms: list[float] = []
    for z in sorted(got["zooms"]):
        if 1 <= z <= seconds - 1.5 and (not zooms or z - zooms[-1] >= 3):
            zooms.append(round(z, 2))
    beats: list[tuple[float, str]] = []
    for b in sorted(got.get("beats") or [], key=lambda b: b["at"]) if own_words else []:
        words_shown = " ".join(b["text"].split())[:40]
        if words_shown and 3.5 <= b["at"] <= seconds - 4.8 and (not beats or b["at"] - beats[-1][0] >= 3.5):
            beats.append((round(b["at"], 2), words_shown))
    start, hold, payoff = (max(1, min(10, got[k])) for k in ("start", "hold", "payoff"))
    words = {k: " ".join(got[k].split())[:60].strip() if own_words else "" for k in ("hook_text", "call_to_action")}
    return {"grades": {"score": round(4.5 * start + 3.5 * hold + 2 * payoff), "start": start, "hold": hold, "payoff": payoff},
            "zooms": zooms[:5], "fix": got.get("fix", "").strip()[:300], "beats": beats[:3], "key_words": [k for k in got["key_words"] if k.strip()][:8], "hook": words["hook_text"], "cta": words["call_to_action"][:40]}


STORY_RULES = (
    "How to keep them to the end. The clip is one small story that a stranger follows without knowing the source:\n"
    "- Hook (0 to 3 seconds): the strongest picture or line, and a question it leaves open. It may be a flash of 1 to 3 seconds taken from later, "
    "then the clip goes back to how it began.\n"
    "- Build: every 2 to 4 seconds something new: another shot, a new fact, a threat, a turn. Each piece answers a little and asks more. Cut everything "
    "that repeats, waits or only looks nice.\n"
    "- Turn: past the middle, something changes: a surprise, a choice, the stakes go up.\n"
    "- Payoff (the last 2 to 5 seconds): the open question is answered, by the strongest line or picture left. End right there. If this footage has no "
    "answer, end on its biggest line, never on a fade, a walk away or half a sentence.\n"
    "- Leave out title cards, logos, credits and black screens: they are where people scroll on.\n"
    "- Long enough to build, short enough that no second is wasted."
)


def story(client: anthropic.Anthropic, frames: list[tuple[float, bytes]], *, start: float, end: float, hook: str, said: str, cuts: list[float], min_sec: float,
          max_sec: float, rules: str, own_words: bool, grades: dict | None = None, fix: str = "") -> dict:
    """The same moment cut as a story: {"parts": [(from, to), ...] in the order shown, "hook_text"}. Times are seconds into the whole video."""
    judged = (f" An honest judge graded that cut, from 1 to 10: start {grades['start']}, hold {grades['hold']}, payoff {grades['payoff']}. The judge's advice: "
              f"{fix or 'none'}. It has to become really better, not just different." if grades else "")
    content: list[dict] = [{"type": "text", "text": (
        f"You edit short vertical clips so strangers watch to the end. A moment was picked from {start:.1f} to {end:.1f} seconds of a longer video.{judged}\n"
        f"Big words planned for the first 3 seconds: {hook or 'none'}.\nYou see stills from that moment and from before and after it. Cut it into a story.\n\n{STORY_RULES}\n\n"
        f"parts: 1 to 6 pieces in the order they are shown, together {min_sec:.0f} to {max_sec:.0f} seconds, each at least 1 second, all between {frames[0][0]:.1f} and "
        f"{frames[-1][0]:.1f}. Keep them in the order they happened, except a flash of the payoff at the start. Never cut inside a sentence, and never join pieces so "
        "that people seem to say or do something they didn't. One part is fine when the moment already runs well.\n"
        f"Shot changes: {', '.join(f'{c:.1f}' for c in cuts) or 'none'}.\nplan: one sentence each for the hook, the turn and the payoff.\n"
        + ("hook_text: the best 3 to 6 big words for the new start.\n" if own_words else "hook_text: empty, this campaign allows no added words.\n")
        + f"What is said:\n{said or 'nothing'}\n\n" + OPENING_RULES + (f"\n\nRules and instructions (must follow): {rules}" if rules else ""))}]
    for at, jpeg in frames:
        content += [{"type": "text", "text": f"{at:.1f}s:"}, _image(jpeg)]
    got = _json_call(client, content, _object(plan=TEXT, parts={"type": "array", "items": _object(start=NUMBER, end=NUMBER)}, hook_text=TEXT), effort="high")
    return {"parts": [(p["start"], p["end"]) for p in got["parts"] if p["end"] - p["start"] >= 0.5][:6],
            "hook_text": " ".join(got["hook_text"].split())[:60] if own_words else ""}


def in_english(client: anthropic.Anthropic, lines: list[tuple[dict, bytes]]) -> list[str]:
    """What is said in another language, in English, line for line. Each comes with the picture at that moment."""
    content: list[dict] = [{"type": "text", "text": (
        "These lines were heard in a video that is not in English, by a program that often mishears. Give each one in English for captions. If English "
        "subtitles are printed on the picture, copy those exactly. Otherwise translate what was most likely said, using the pictures and the "
        "other lines: short, natural, spoken English, never more than is said. If you can't tell, give empty text rather than a guess. "
        f"Return exactly {len(lines)} lines, in the same order.")}]
    for n, (line, jpeg) in enumerate(lines, 1):
        content += [{"type": "text", "text": f"{n}. [{line['start']:.1f}-{line['end']:.1f}s] {line['text'].strip()}"}, _image(jpeg)]
    got = _json_call(client, content, _object(lines={"type": "array", "items": TEXT}), effort="medium")["lines"]
    if len(got) != len(lines):
        raise ValueError(f"asked for {len(lines)} lines, got {len(got)}")
    return [" ".join(g.split()) for g in got]


def aim(client: anthropic.Anthropic, frames: list[bytes]) -> list[tuple[float, float]]:
    """For each shot of a wide video, the part a narrow phone picture must keep: (left, right) as fractions of its width."""
    content: list[dict] = [{"type": "text", "text": (
        "A wide video is being cropped to a tall phone screen. Each picture is one shot, in order. For each, say which part from left to right has to "
        "stay visible: left and right, in percent of the width (0 is the left edge, 100 the right edge). Keep it as narrow as the shot allows: "
        "the face and shoulders of the person who matters most (who talks, reacts or acts), or the object it is about. Take in a second person only when "
        "the shot makes no sense without both. Scenery, empty space, walls and people in the background don't count. A game's menu, map or numbers "
        f"count only when the shot is about them. Return exactly {len(frames)} shots.")}]
    for n, jpeg in enumerate(frames, 1):
        content += [{"type": "text", "text": f"Shot {n}:"}, _image(jpeg)]
    got = _json_call(client, content, _object(shots={"type": "array", "items": _object(left=NUMBER, right=NUMBER)}), effort="low")["shots"]
    if len(got) != len(frames):
        raise ValueError(f"asked for {len(frames)} shots, got {len(got)}")
    return [(max(0.0, min(s["left"], s["right"]) / 100), min(1.0, max(s["left"], s["right"]) / 100)) for s in got]


def _turned_down(rejected: list[dict]) -> str:
    return ("\nThe owner turned these down. Fix what they said is wrong, and write something clearly different, with a new start:\n"
            + "\n".join(f'- "{r["script"]}" Why: {r["why"]}' for r in rejected))


def check_rules(client: anthropic.Anthropic, frames: list[tuple[float, bytes]], rules: str, caption: str, facts: str, said: str) -> list[str]:
    """What looks wrong with a finished clip, in plain words: a broken campaign rule, or a start people will scroll past."""
    content: list[dict] = [{"type": "text", "text": (
        "Check this finished clip before it is posted. You see stills from it, in order. List only real problems you can "
        "point at in the stills, the caption or the voice: a rule that is broken, something required that is missing, or a code that belongs to "
        "a different kind of video than this one (if the rules give one code per kind). Also say so if a logo, banner or words cover each "
        "other and can't be read. Don't guess about anything you can't see, don't repeat the rules, and don't give style tips. If nothing is wrong, "
        "reply with an empty list.\nweak_start: judge the first 5 seconds separately, as a stranger scrolling past. Does the first picture stop them, do the big "
        "words fit it and make them curious, and does something change by second 3 to 5? You can't hear it, so never judge the sound. If it is "
        "good enough to keep most people, reply with empty text. If not, one short sentence a 10-year-old understands: what is weak and the one "
        "change that would fix it (other big words, or a new version that starts at something you can see later).\nproblems: at most 4, the worst first, each one short sentence a 10-year-old understands, saying what is wrong and what "
        f"to do.\nThe campaign and its rules: {rules or 'none, this is not for a campaign'}\nCaption: {caption}\nThe clip: {facts}" + (f"\nThe voice says: {said}" if said else ""))}]
    for at, jpeg in frames:
        content += [{"type": "text", "text": f"At {at:.1f}s:"}, _image(jpeg)]
    got = _json_call(client, content, _object(problems={"type": "array", "items": TEXT}, weak_start=TEXT), effort="medium")
    found = [p.strip()[:240] for p in got["problems"] if p.strip()][:4]
    weak = got.get("weak_start", "").strip()[:240]
    return found + ([f"Weak first 5 seconds: {weak}"] if weak else [])


def write_narration(client: anthropic.Anthropic, frames: list[tuple[float, bytes]], seconds: float, most_words: int, about: str,
                    title: str, wish: str = "", on_screen: str = "", rejected: list[dict] | None = None,
                    lessons: list[str] | None = None) -> str:
    """What a voice could say over a finished clip. Only what the pictures, the title and the owner's words support."""
    content: list[dict] = [{"type": "text", "text": (
        f"Write the words a narrator says over this {seconds:.0f} second social clip. You see stills from it, in order.\n"
        f"- At most {most_words} words, so they can be spoken in that time. Fewer is fine.\n"
        "- The first sentence is the hook, at most 10 words. It drops the viewer into the conflict, danger, surprise or change you see, and "
        "leaves a question open. Never start with the name of a game, app or brand, 'In this video', a greeting or a plain description "
        "of the scene.\n"
        "- Every next sentence raises the stakes or moves toward the answer; cut any that only describes what is already visible. The "
        "payoff comes near the end, then one short line with the name and code if the campaign has them. No 'follow for more'.\n"
        "- openings: first write three clearly different first sentences. script: start with the strongest of them.\n"
        "- Easy, spoken words and short sentences. Match what is on screen at that moment.\n"
        "- Say only what the pictures, the title or the owner's words below support. Never invent story, names, numbers, prices, "
        "features or results, and never speak as a real person who used something.\n"
        "- Plain sentences only: no emojis, hashtags, stage directions, quotation marks or headings.\n"
        "- If you can't say anything true and useful, reply with empty text.\n"
        f"{OPENING_RULES}\n"
        f"Title of the clip: {title}"
        + (f"\nWords already on screen at the start (add to them, don't repeat them): {on_screen}" if on_screen else "")
        + (f"\nThe campaign and its rules (they win over everything above): {about}" if about else "")
        + (f"\nWhat the owner wants said, or an earlier version to improve: {wish}" if wish else "")
        + (_turned_down(rejected) if rejected else "")
        + ("\nWhat the owner disliked in narration for other clips (avoid it here too): " + "; ".join(lessons) if lessons else ""))}]
    for at, jpeg in frames:
        content += [{"type": "text", "text": f"At {at:.1f}s:"}, _image(jpeg)]
    return _json_call(client, content, _object(openings={"type": "array", "items": TEXT}, script=TEXT), effort="medium")["script"]


VIDEOS_SCHEMA = {
    "type": "object",
    "properties": {
        "videos": {"type": "array", "items": {
            "type": "object",
            "properties": {"pieces": {"type": "array", "items": {"type": "integer"}}, "title": {"type": "string"},
                           "before_after": {"type": "boolean"}},
            "required": ["pieces", "title", "before_after"], "additionalProperties": False}},
        "dropped": {"type": "array", "items": {
            "type": "object",
            "properties": {"piece": {"type": "integer"}, "why": {"type": "string"}},
            "required": ["piece", "why"], "additionalProperties": False}},
    },
    "required": ["videos", "dropped"],
    "additionalProperties": False,
}


def plan_videos(client: anthropic.Anthropic, pieces: list[tuple[str, bytes]], brief: str, count: int) -> dict:
    """Look at one frame of each photo or video and split them into `count` DIFFERENT short vertical videos.

    pieces: (label, JPEG bytes) in upload order; the label says how long a video piece is. Returns
    {"videos": [{"pieces": [numbers in showing order], "title": caption}], "dropped": [{"piece", "why"}]}.
    """
    import base64
    content: list[dict] = [{"type": "text", "text": (
        f"You are editing {count} different short vertical social videos (YouTube Shorts / TikTok / Reels) from the "
        f"pieces below, for this paid campaign: {brief}\n"
        "Each piece is a photo or a video clip; you see one frame of each. A photo counts as about 3 seconds of "
        "screen time, a video piece as its length. Make exactly "
        f"{count} videos, each about 15 to 30 seconds of material, each telling its own clear story. Use each piece "
        "in at most one video, so the videos look different from one another, and give each a similar amount of "
        "material. Within a video put the strongest, most eye-catching shot first, group related shots, and end "
        "on a clean shot. " + BEFORE_AFTER + "Drop a piece only if it is clearly unusable: blurry, nearly black, an accidental shot, a "
        "near-duplicate of another piece (keep the better one), or showing another app's watermark. "
        "Give each video a short caption of at most 80 characters that says plainly and truthfully what the "
        "viewer sees. Describe only what is visible: no claims, facts, stats or dates, no hashtags, no mentions, no "
        "emojis, and nothing exaggerated or clickbait. The captions must differ from each other.")}]
    for i, (label, jpeg) in enumerate(pieces):
        content.append({"type": "text", "text": f"Piece {i}: {label}"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                     "data": base64.b64encode(jpeg).decode()}})
    content.append({"type": "text", "text": (
        f"Reply with `videos`: exactly {count} entries, each with `pieces` (the piece numbers in showing order) "
        "and `title` (the caption); and `dropped`: each piece left out, with a short reason.")})
    return _json_call(client, content, VIDEOS_SCHEMA, effort="low")
