"""Download, transcribe and render clips with ffmpeg and faster-whisper."""
import os
import re
import subprocess
from pathlib import Path

import requests

from . import layout
from .sources import USER_AGENT

# Only the start of long videos is searched for clips, to bound transcription time.
MAX_TRANSCRIBE_SEC = int(os.environ.get("MAX_TRANSCRIBE_MINUTES", "60")) * 60


def download(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    with requests.get(url, stream=True, headers={"User-Agent": USER_AGENT}, timeout=60) as resp:
        resp.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)
    tmp.rename(dest)
    return dest


def _run(args: list[str], cwd: Path | None = None) -> None:
    result = subprocess.run(args, capture_output=True, text=True, cwd=cwd)
    if result.returncode != 0:
        raise RuntimeError(f"{args[0]} failed: {result.stderr[-2000:]}")


def transcribe(video: Path, model_size: str,
               windows: list[tuple[float, float]] | None = None) -> tuple[list[dict], list[dict]]:
    """Return (segments, words) with times in seconds from the start of the video.

    Only the given (start, end) windows are transcribed, e.g. the most replayed parts
    of a long podcast; by default the first MAX_TRANSCRIBE_MINUTES. Each segment gets
    "window" (its index) and "energy" (loudness relative to the median segment), so
    laughs and raised voices stand out even though Claude only reads the text.
    """
    import numpy as np
    from faster_whisper import WhisperModel  # heavy import, only needed here

    windows = windows or [(0.0, float(MAX_TRANSCRIBE_SEC))]
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, words = [], []
    audio = video.with_suffix(".wav")
    for index, (w_start, w_end) in enumerate(windows):
        _run(["ffmpeg", "-y", "-v", "error", "-ss", f"{w_start:.2f}", "-i", str(video), "-t", f"{w_end - w_start:.2f}",
              "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(audio)])
        samples = _read_wav(audio)  # handed over as numbers: opening the file itself breaks with some PyAV versions
        raw_segments, _ = model.transcribe(samples.astype(np.float32) / 32768.0, word_timestamps=True, vad_filter=True)
        heard = []
        for seg in raw_segments:
            # Over music or noise Whisper invents words. Its own confidence numbers flag those segments.
            if getattr(seg, "no_speech_prob", 0.0) > 0.6 and getattr(seg, "avg_logprob", 0.0) < -1.0:
                continue
            for w in seg.words or []:
                if heard and w.word and not w.word.startswith(" ") and w.start - heard[-1]["end"] < 0.3:
                    heard[-1] = {**heard[-1], "end": float(w.end), "word": heard[-1]["word"] + w.word}  # "$10" + ",000"
                else:
                    heard.append({"start": float(w.start), "end": float(w.end), "word": w.word})
        for line in sentences(heard):
            chunk = samples[int(line["start"] * 16000):int(line["end"] * 16000)]
            rms = float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2))) if len(chunk) else 0.0
            segments.append({"start": line["start"] + w_start, "end": line["end"] + w_start, "text": line["text"],
                             "window": index, "rms": rms})
        words += [{**w, "start": w["start"] + w_start, "end": w["end"] + w_start} for w in heard]
        audio.unlink(missing_ok=True)
    add_energy(segments)
    return segments, words


def sentences(words: list[dict], pause: float = 0.7, longest: float = 12.0) -> list[dict]:
    """The words as lines that end where a sentence or a pause does. Whisper's own lines break anywhere ("a full tank of /
    gas. Anyway"), which hides from Claude where a clip can start and stop."""
    lines, line = [], []
    for i, w in enumerate(words):
        line.append(w)
        after = words[i + 1]["start"] - w["end"] if i + 1 < len(words) else pause
        if w["word"].rstrip(" \"'").endswith((".", "?", "!")) or after >= pause or w["end"] - line[0]["start"] >= longest:
            lines.append({"start": line[0]["start"], "end": w["end"], "text": "".join(x["word"] for x in line)})
            line = []
    return lines


def _read_wav(path: Path):
    import wave

    import numpy as np

    with wave.open(str(path), "rb") as f:
        return np.frombuffer(f.readframes(f.getnframes()), dtype=np.int16)


def add_energy(segments: list[dict]) -> None:
    """energy = segment loudness / median loudness (1.0 = typical)."""
    levels = sorted(s.get("rms", 0.0) for s in segments if s.get("rms"))
    median = levels[len(levels) // 2] if levels else 0.0
    for s in segments:
        s["energy"] = round(s.pop("rms", 0.0) / median, 2) if median else 1.0


# ASS colours are &HAABBGGRR.
WHITE, YELLOW, BLACK, SHADOW = "&H00FFFFFF", "&H0000E6FF", "&H00000000", "&H64000000"
HOOK_SECONDS = 3.0
BEAT_SECONDS = 2.2   # words in the middle that give a new reason to stay
CTA_SECONDS = 2.5    # the call to action, at the very end
LABEL_SECONDS = 5.0  # "#Ad" on a paid clip, from its first frame
LABEL_TOP = 815      # between the room for top banners and the hook, and the room for bottom banners and captions
CTA_FROM_SEC = 8.0   # a clip shorter than this has no room for one after its hook
ZOOM, ZOOM_SEC = 1.14, 1.4  # a quick closer look at a big moment
FONTS = Path(__file__).parent / "fonts"  # Montserrat ExtraBold, SIL Open Font License (see the license file beside it)
FONT = "Montserrat ExtraBold"
POP = "{\\fscx82\\fscy82\\t(0,90,\\fscx100\\fscy100)}"  # each new group of words lands with a small pop
COLOURS = {"white": WHITE, "yellow": YELLOW, "black": BLACK, "green": "&H0060E060", "red": "&H003C3CF0",
           "blue": "&H00FFB040", "pink": "&H00B469FF", "orange": "&H00289BFF"}
SIZES = {"small": 64, "medium": 92, "large": 108}
GRADES = {"vivid": "eq=saturation=1.35:contrast=1.06", "black and white": "hue=s=0",
          "warm": "colorbalance=rm=0.07:bm=-0.07", "dark": "eq=brightness=-0.06:contrast=1.1"}


def _ass_time(t: float) -> str:
    t = max(t, 0.0)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _bare(word: str) -> str:
    return re.sub(r"[^\w$%]", "", word).lower()


def _clean(text: str) -> str:
    return text.strip().replace("{", "").replace("}", "").replace("\\", "")


def captions_ass(words: list[dict], start: float, end: float, fmt: str, hook: str = "",
                 center: bool = False, look: dict | None = None, hook_top: int = 260, words_up: int = 0,
                 key_words: list[str] | None = None, cta: str = "", label: str = "",
                 beats: list[tuple[float, str]] | None = None) -> str:
    """Burned-in captions.

    Shorts: 3-word chunks in the lower third with the spoken word highlighted, plus
    an optional hook line at the top for the first few seconds. Long clips: plain
    8-word lines at the bottom. `look` is an example's style (see example.py) and changes the Shorts' text only.
    hook_top and words_up keep the words clear of a banner (see overlays.room). key_words stand out in green. cta: what to do
    next, on screen for the last seconds. label: says the clip is paid for ("#Ad"), on the left from the first frame.
    """
    short = fmt == "short"
    res, size, margin, per_chunk = ((1080, 1920), 92, 520, 3) if short else ((1920, 1080), 54, 60, 8)
    # In the two-person layout, captions sit on the seam between the speakers.
    align = 5 if (short and center) else 2
    margin = 0 if align == 5 else margin
    base, bright, capitals = WHITE, YELLOW, True
    boxed, hook_ink, hook_back = 3, BLACK, WHITE
    if short and look:
        size, per_chunk, capitals = SIZES[look["caption_size"]], look["words_at_once"], look["capitals"]
        base, bright = COLOURS[look["caption_color"]], COLOURS[look["highlight_color"]]
        if per_chunk == 1:
            bright = base  # one word at a time is always "the word being spoken": show it in the example's main color
        if align != 5:
            align, margin = {"top": (8, 480), "middle": (5, 0), "bottom": (2, 520)}[look["caption_place"]]
        if look["captions"] == "none":
            words = []
        if look["hook"] == "none":
            hook = ""
        elif look["hook"] == "black box":
            hook_ink, hook_back = WHITE, BLACK
        elif look["hook"] == "plain":
            boxed, hook_ink, hook_back = 1, WHITE, BLACK
    if align == 2 and short:
        margin = max(margin, words_up)
    elif align == 8 and hook_top > 260:
        margin = max(margin, hook_top + 220)
    edge = WHITE if base == BLACK else BLACK
    # Keep text away from the screen edges and the buttons down the right side of TikTok/Reels.
    side = 110 if short else 60
    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {res[0]}\nPlayResY: {res[1]}\nWrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV\n"
        f"Style: Default,{FONT},{size},{base},{edge},{SHADOW},0,1,{7 if short else 4},{3 if short else 0},{align},{side},{side},{margin}\n"
        f"Style: Hook,{FONT},{88 if short else int(size * 0.9)},{hook_ink},{hook_back},{SHADOW},0,{boxed},{18 if boxed == 3 else 6},0,8,{side},{side},{hook_top}\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Text\n"
    )
    clip_words = [w for w in words if w["start"] >= start - 0.05 and w["end"] <= end + 0.05]
    lines = []
    if short and hook:
        lines.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(min(HOOK_SECONDS, end - start))},Hook,{{\\fad(0,200)}}{_clean(hook)}")
    if short and label:
        lines.append(f"Dialogue: 2,{_ass_time(0)},{_ass_time(min(LABEL_SECONDS, end - start))},Hook,"
                     f"{{\\an7\\pos(50,{LABEL_TOP})\\fs52}}{_clean(label)}")
    if short and cta and end - start >= CTA_FROM_SEC:
        lines.append(f"Dialogue: 1,{_ass_time(end - start - CTA_SECONDS)},{_ass_time(end - start)},Hook,{{\\fad(150,0)}}{_clean(cta)}")
    for at, line in (beats or []) if short else []:  # between the hook and the call to action, in the same place
        lines.append(f"Dialogue: 1,{_ass_time(at)},{_ass_time(min(at + BEAT_SECONDS, end - start))},Hook,{{\\fad(100,150)\\fs72}}{_clean(line)}")
    strong = {_bare(k) for k in key_words or []} - {""} if not look else set()
    chunks: list[list[dict]] = []
    for w in clip_words:  # never the end of one sentence and the start of the next together
        over = not chunks or w.get("opens") or len(chunks[-1]) == per_chunk or (short and re.search(r"[.!?]\W*$", chunks[-1][-1]["word"]))
        chunks.append([w]) if over else chunks[-1].append(w)
    for i, chunk in enumerate(chunks):
        texts = [_clean(w["word"]).upper() if short and capitals else _clean(w["word"]) for w in chunk]
        if not short:
            lines.append(f"Dialogue: 0,{_ass_time(chunk[0]['start'] - start)},"
                         f"{_ass_time(chunk[-1]['end'] - start)},Default,{' '.join(texts)}")
            continue
        # One event per word, so the word being spoken is highlighted.
        next_start = chunks[i + 1][0]["start"] if i + 1 < len(chunks) else None
        for j, w in enumerate(chunk):
            if j + 1 < len(chunk):
                until = chunk[j + 1]["start"]
            else:  # hold the last word through short pauses so captions don't flicker off
                until = min(next_start, w["end"] + 0.6) if next_start is not None else w["end"]
            text = " ".join(f"{{\\c{COLOURS['green'] if _bare(t) in strong else bright}&}}{t}{{\\c{base}&}}" if k == j or _bare(t) in strong else t
                            for k, t in enumerate(texts))
            pop = POP if j == 0 else ""
            lines.append(f"Dialogue: 0,{_ass_time(w['start'] - start)},{_ass_time(until - start)},Default,{pop}{text}")
    return header + "\n".join(lines) + "\n"


def duration(video: Path) -> float:
    """Length of a video file in seconds."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, check=True).stdout.strip()
    return float(out)


def fps(video: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=avg_frame_rate", "-of", "csv=p=0",
                          str(video)], capture_output=True, text=True, check=True).stdout.strip().split(",")[0]
    top, _, under = out.partition("/")
    return float(top) / float(under or 1) if float(under or 1) else 0.0


def narrow_side(video: Path) -> int:
    return min(_dimensions(video))


SHRINK_SIDE = 1440          # a clip is 1080 wide and cut from a wide picture, so keep more than 1080 lines
SHRINK_RATES = (5_000_000, 16_000_000)  # bits a second: below the first it would look soft, above the second is waste


def shrink(video: Path, out: Path, room: int) -> bool:
    """Make a smaller copy of a huge upload (4K originals run to gigabytes) that looks the same in a clip, at most half its
    size and at most `room` bytes. False, and no copy, when that would look soft."""
    size, seconds = video.stat().st_size, duration(video)
    if seconds <= 0:
        return False
    low, high = SHRINK_RATES
    rate = int(min(high, 0.9 * min(room, size / 2) * 8 / seconds))
    if rate < low:
        return False
    small = out.with_name(f"small-{out.name}")
    side = f"min({SHRINK_SIDE},min(iw,ih))"
    try:
        _run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-map", "0:v:0", "-map", "0:a:0?",
              "-vf", f"scale='if(gt(iw,ih),-2,trunc({side}/2)*2)':'if(gt(iw,ih),trunc({side}/2)*2,-2)',format=yuv420p",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-maxrate", str(rate), "-bufsize", str(rate),
              "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-movflags", "+faststart", str(small)])
        if abs(duration(small) - seconds) > 1:
            raise RuntimeError("the smaller copy came out a different length")
        small.replace(out)
        return True
    finally:
        small.unlink(missing_ok=True)


def is_silent(video: Path) -> bool:
    """No sound track, or one with nothing on it."""
    if not has_audio(video):
        return True
    said = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(video), "-vn", "-af", "volumedetect", "-f", "null", "-"],
                          capture_output=True, text=True).stderr
    peak = re.search(r"max_volume: (-?[\d.]+|-inf) dB", said)
    return bool(peak) and float(peak[1]) < -60


def swap_hook(video: Path, head: Path, out: Path, words: str, top: int, high: int) -> None:
    """Put other opening words on a finished clip. head: its first seconds without a hook."""
    subs = out.with_suffix(".ass")
    subs.write_text(words, encoding="utf-8")
    try:
        _run(["ffmpeg", "-y", "-v", "error", "-i", str(video.resolve()), "-i", str(head.resolve()), "-filter_complex",
              f"[1:v]subtitles={subs.name}:fontsdir={FONTS},crop=iw:{high}:0:{top}[strip];"
              f"[0:v][strip]overlay=0:{top}:enable='lt(t,{HOOK_SECONDS + 0.05})':eof_action=pass[v]", "-map", "[v]", "-map", "0:a?", "-c:a", "copy",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out.name], cwd=out.parent)
    finally:
        subs.unlink(missing_ok=True)


def _dimensions(video: Path) -> tuple[int, int]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
         "-of", "csv=p=0", str(video)], capture_output=True, text=True, check=True,
    ).stdout.strip().split(",")
    return int(out[0]), int(out[1])


def plan_layout(video: Path, start: float, end: float) -> layout.Layout:
    """How to frame a Short: stacked two-shot, speaker tracking, or blurred fill."""
    return layout.choose(layout.sample_faces(video, start, end))


MUSIC_EXTENSIONS = {".mp3", ".m4a", ".wav", ".aac", ".ogg"}
MUSIC_VOLUME = 0.22  # the bed sits well under the speech, and ducks further while someone talks


def music_library(data_dir: Path) -> dict[str, Path]:
    """Licensed background tracks in DATA_DIR/music, by name. Only put tracks here that the
    company has a license to use in monetized social videos."""
    folder = Path(os.environ.get("MUSIC_DIR", data_dir / "music"))
    if not folder.is_dir():
        return {}
    return {p.stem: p for p in sorted(folder.iterdir()) if p.suffix.lower() in MUSIC_EXTENSIONS}


def audio_graph(music: bool) -> str:
    """Audio filter: speech normalized to -14 LUFS, optionally over a ducked music bed."""
    if not music:
        return "[0:a]loudnorm=I=-14:TP=-1.5:LRA=11[aout]"
    return (f"[1:a]volume={MUSIC_VOLUME}[bed];[0:a]asplit=2[voice][key];"
            "[bed][key]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=400[ducked];"
            "[voice][ducked]amix=inputs=2:duration=first:normalize=0,"
            "loudnorm=I=-14:TP=-1.5:LRA=11[aout]")


def voice_only(recording: Path, out: Path, longest: float) -> None:
    """A phone recording as a clean sound file: no silence at the start, never longer than the clip."""
    _run(["ffmpeg", "-y", "-v", "error", "-i", str(recording), "-vn", "-af",
          "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.1,highpass=f=70", "-t", f"{longest:.2f}",
          "-ac", "1", "-ar", "48000", "-f", "wav", str(out)])


def add_voice(video: Path, voice: Path, out: Path, at: float, captions: str = "") -> None:
    """Lay a voice over a finished clip. The clip's own sound drops while the voice talks; captions show its words."""
    graph = f"[1:a]aresample=48000,adelay={int(at * 1000)}:all=1,apad,asplit=2[voice][key];" if has_audio(video) else (
        f"[1:a]aresample=48000,adelay={int(at * 1000)}:all=1,apad,loudnorm=I=-14:TP=-1.5:LRA=11[aout]")
    if has_audio(video):
        graph += ("[0:a]aresample=48000,volume=0.6[game];[game][key]sidechaincompress=threshold=0.02:ratio=10:attack=20:release=450[low];"
                  "[voice]volume=1.5[loud];[loud][low]amix=inputs=2:duration=longest:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=11[aout]")
    picture = ["-map", "0:v", "-c:v", "copy"]
    subs = out.with_suffix(".ass")
    if captions:
        subs.write_text(captions, encoding="utf-8")
        graph += f";[0:v]subtitles={subs.name}:fontsdir={FONTS}[v]"
        picture = ["-map", "[v]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    try:
        _run(["ffmpeg", "-y", "-v", "error", "-i", str(video.resolve()), "-i", str(voice.resolve()), "-filter_complex", graph, *picture,
              "-map", "[aout]", "-t", f"{duration(video):.2f}", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart",
              out.name], cwd=out.parent)
    finally:
        subs.unlink(missing_ok=True)


def scene_cuts(video: Path, threshold: float = 0.3, start: float = 0, seconds: float = 0) -> list[float]:
    """Times (seconds, counted from `start`) where the picture changes shot, found on a small copy of the video so it is quick."""
    result = subprocess.run(
        ["ffmpeg", "-v", "info", "-an", *(["-ss", f"{start:.3f}", "-t", f"{seconds:.3f}"] if seconds else []), "-i", str(video), "-vf", f"scale=320:-2,select='gt(scene,{threshold})',showinfo",
         "-f", "null", "-"], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg scene detection failed: {result.stderr[-1000:]}")
    return sorted({round(float(t), 2) for t in re.findall(r"pts_time:([0-9.]+)", result.stderr)})


def _numbers(args: list[str], size: int):
    """Run ffmpeg and yield its raw output `size` bytes at a time, so a long video never fills the memory."""
    proc = subprocess.Popen(["ffmpeg", "-v", "error", *args, "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while len(block := proc.stdout.read(size)) == size:
            yield block
    finally:
        proc.stdout.close()
        proc.kill()
        proc.wait()


def loudness(video: Path) -> list[float]:
    """How loud the video is in each half second (0 is silence). Empty without sound."""
    import numpy as np
    out = []
    for block in _numbers(["-i", str(video), "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le"], 8000):  # 0.5 s
        samples = np.frombuffer(block, dtype=np.int16).astype(np.float64)
        out.append(float(np.sqrt(np.mean(samples ** 2))))
    return out


def motion(video: Path, seconds: float = 0) -> list[float]:
    """How much the picture changes in each half second, on a tiny grey copy. Long videos use key frames only."""
    import numpy as np
    quick = ["-skip_frame", "nokey"] if seconds > 1200 else []
    out, last = [], None
    for block in _numbers([*quick, "-i", str(video), "-an", "-vf", "fps=2,scale=64:36,format=gray", "-f", "rawvideo"], 64 * 36):
        frame = np.frombuffer(block, dtype=np.uint8).astype(np.int16)
        out.append(0.0 if last is None else float(np.mean(np.abs(frame - last))))
        last = frame
    return out


def join_spans(video: Path, out: Path, spans: list[tuple[float, float]], rate: int = 30) -> Path:
    """Copy only the given parts of the video, back to back (used to cut long pauses out of a talking clip)."""
    base = spans[0][0]
    keep = "+".join(f"between(t,{a - base:.3f},{b - base:.3f})" for a, b in spans)
    _run(["ffmpeg", "-y", "-v", "error", "-ss", f"{base:.3f}", "-i", str(video), "-t", f"{spans[-1][1] - base:.3f}",
          "-vf", f"fps={rate},select='{keep}',setpts=N/{rate}/TB", "-af", f"asetpts=PTS-STARTPTS,aselect='{keep}',asetpts=N/SR/TB",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-c:a", "aac", "-b:a", "192k", str(out)])
    return out


def join_parts(video: Path, out: Path, parts: list[tuple[float, float]], rate: int = 30) -> Path:
    """The given parts of a video in the given order, also when one comes from later. The sound fades for a blink at each join, so it doesn't click."""
    sound = has_audio(video)
    inputs, graph = [], []
    for n, (a, b) in enumerate(parts):
        inputs += ["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(video)]
        graph.append(f"[{n}:v:0]fps={rate},setpts=PTS-STARTPTS,setsar=1[v{n}]")
        if sound:
            graph.append(f"[{n}:a:0]asetpts=PTS-STARTPTS,aresample=48000,afade=t=in:d=0.03,afade=t=out:st={b - a - 0.03:.3f}:d=0.03[a{n}]")
    graph.append("".join(f"[v{n}]" + (f"[a{n}]" if sound else "") for n in range(len(parts))) + f"concat=n={len(parts)}:v=1:a={int(sound)}[v]" + ("[a]" if sound else ""))
    _run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(graph), "-map", "[v]", *(["-map", "[a]", "-c:a", "aac", "-b:a", "192k"] if sound else []),
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p", str(out)])
    return out


def has_audio(video: Path) -> bool:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                          "-of", "csv=p=0", str(video)], capture_output=True, text=True).stdout
    return bool(out.strip())


def render(video: Path, out: Path, start: float, end: float, fmt: str, captions: str, *rest, **how) -> Path:
    """One finished clip. See _render for the rest of what it takes."""
    return _render(video, out, start, end, fmt, captions, *rest, **how)


def render_head(video: Path, out: Path, start: float, end: float, captions: str, **how) -> Path:
    """A finished Short's first seconds, made the same way but without its hook, so another hook can go on later."""
    return _render(video, out, start, end, "short", captions, **how)


def _render(video: Path, out: Path, start: float, end: float, fmt: str, captions: str,
           frame: layout.Layout | None = None, music: Path | None = None, grade: str = "", over: list[dict] | None = None,
           zooms: list[float] | None = None) -> Path:
    """Cut [start, end] and format it.

    Shorts are 1080x1920 using the given layout (see layout.py). Long clips are
    1920x1080. Audio is normalized to -14 LUFS, the loudness YouTube and TikTok target.
    over: banners and logos to lay on top (see overlays.py). zooms: seconds into the clip at which the picture jumps closer for a
    moment; words and banners stay where they are.
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    subs = out.with_suffix(".ass")
    subs.write_text(captions, encoding="utf-8")
    if fmt == "short":
        width, height = _dimensions(video)
        graph = layout.filter_graph(frame or plan_layout(video, start, end), width, height, subs.name)
        if zooms:
            near = "+".join(f"between(t,{z:.2f},{z + ZOOM_SEC:.2f})" for z in zooms)
            w, h = int(1080 / ZOOM) // 2 * 2, int(1920 / ZOOM) // 2 * 2
            graph = graph.replace(f",subtitles={subs.name}", f",split[far][close];[close]crop={w}:{h},scale=1080:1920,setsar=1[closer];"
                                  f"[far][closer]overlay=enable='{near}',subtitles={subs.name}")
        if grade in GRADES:  # colour the picture, not the words on top of it
            graph = graph.replace(f"subtitles={subs.name}", f"{GRADES[grade]},subtitles={subs.name}")
    else:
        graph = (
            "[0:v]scale=1920:1080:force_original_aspect_ratio=decrease,"
            f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2,subtitles={subs.name}[v]"
        )
    graph = graph.replace(f"subtitles={subs.name}", f"subtitles={subs.name}:fontsdir={FONTS}")
    inputs = ["-ss", f"{start:.2f}", "-i", str(video.resolve())]
    audio_maps: list[str] = []
    if has_audio(video):
        if music:
            inputs += ["-stream_loop", "-1", "-i", str(Path(music).resolve())]
        graph += ";" + audio_graph(bool(music))
        audio_maps = ["-map", "[aout]"]
    if over and fmt == "short":
        from . import overlays
        more, stacked = overlays.layer(over, inputs.count("-i"))
        inputs += more
        graph = graph.replace("[v]", "[base]") + ";" + stacked
    # Run inside the output folder so the subtitles filter gets a plain file name.
    _run([
        "ffmpeg", "-y", "-v", "error", *inputs,
        "-t", f"{end - start:.2f}", "-filter_complex", graph, "-map", "[v]", *audio_maps,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
        "-movflags", "+faststart", out.name,
    ], cwd=out.parent)
    subs.unlink(missing_ok=True)
    return out


# --- one video from several files -------------------------------------------

IMAGE_SEC = 3.0        # each photo is on screen this long (a slow zoom keeps it moving)
MIN_IMAGE_SEC = 1.5
MAX_IMAGE_SEC = 5.0    # photos are held up to this long when there is too little material for a 15 second video
MIN_VIDEO_SEC = 2.0
BEFORE_SEC = 4.0         # the before of a before-and-after: long enough to see, short enough that nobody leaves before the change
COMPILATION_MIN_SEC = 15.0      # a combined video should not be shorter than this if the material allows
COMPILATION_DEFAULT_SEC = 30.0  # the usual cap: 15 to 30 seconds
COMPILATION_MAX_SEC = 59.0      # the longest option: still under a minute and a Short


def plan_pieces(pieces: list[tuple[bool, float]], budget: float = COMPILATION_DEFAULT_SEC,
                floor: float = COMPILATION_MIN_SEC) -> list[float]:
    """Seconds to use from each (is_photo, length) piece so the video lands between `floor` and `budget`.

    Photos get IMAGE_SEC and videos all of their length, so nothing is cut while it fits. Over the budget,
    everything is shortened in proportion (never below a minimum), videos from their start, and if it still
    doesn't fit the last pieces are dropped. Under the floor, photos are held longer (up to MAX_IMAGE_SEC) to
    reach it; videos can't be stretched, so a very short set stays short.
    """
    want = [IMAGE_SEC if photo else min(length, budget) for photo, length in pieces]
    if sum(want) > budget:
        scale = budget / sum(want)
        shrunk = [int(w * scale * 100) / 100 for w in want]  # rounded down, so the total never creeps over
        want = [max(MIN_IMAGE_SEC, w) if photo else min(length, max(MIN_VIDEO_SEC, w))
                for (photo, length), w in zip(pieces, shrunk)]
        while sum(want) > budget and len(want) > 1:
            want.pop()
    elif sum(want) < floor:
        held = sum(w for (photo, _), w in zip(pieces, want) if photo)
        if held:
            grow = min(MAX_IMAGE_SEC / IMAGE_SEC, 1 + (floor - sum(want)) / held)
            want = [round(w * grow, 2) if photo else w for (photo, _), w in zip(pieces, want)]
    return want


_FIT = (f"split[a][b];[a]{layout.BLUR}[bg];"
        "[b]scale=1080:1920:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2")
_VIDEO_ENCODE = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"]
_AUDIO_ENCODE = ["-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]


def _segment(src: Path, out: Path, seconds: float, photo: bool, index: int, audio: bool, rate: int = 30) -> None:
    """One piece as a 1080x1920 clip: a photo with a slow zoom, or the start of a video, on a blurred fill."""
    silent = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    if photo:
        frames = max(1, round(seconds * rate))
        zoom = (f"min(1+0.10*on/{frames},1.10)" if index % 2 == 0 else f"max(1.10-0.10*on/{frames},1.0)")
        # blown up first so the zoom steps are sub-pixel and don't shimmer
        graph = (f"[0:v]{_FIT},scale=2160:3840,zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                 f":d={frames}:s=1080x1920:fps={rate},format=yuv420p,setsar=1[v]")
        inputs, audio_map = ["-i", str(src), *silent], ["-map", "1:a"]
    else:
        graph = f"[0:v]fps={rate},{_FIT},format=yuv420p,setsar=1[v]"
        if has_audio(src):
            graph += ";[0:a]aresample=48000,aformat=channel_layouts=stereo,apad[a]"
            inputs, audio_map = ["-i", str(src)], ["-map", "[a]"]
        else:
            inputs, audio_map = ["-i", str(src), *silent], ["-map", "1:a"]
    _run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", graph, "-map", "[v]",
          *(audio_map if audio else []), "-t", f"{seconds:.2f}", *_VIDEO_ENCODE, "-r", str(rate), *(_AUDIO_ENCODE if audio else []),
          "-movflags", "+faststart", str(out)])


def thumbnail(src: Path, out: Path, photo: bool) -> bytes:
    """A small JPEG of a photo, or of the middle of a video, for Claude to look at."""
    seek = [] if photo else ["-ss", f"{duration(src) / 2:.2f}"]
    _run(["ffmpeg", "-y", "-v", "error", *seek, "-i", str(src), "-frames:v", "1",
          "-vf", "scale=512:512:force_original_aspect_ratio=decrease", "-q:v", "5", str(out)])
    return out.read_bytes()


def frame_at(src: Path, out: Path, at: float) -> bytes:
    """A small JPEG of the video at a moment, for Claude to look at."""
    _run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(at, 0):.2f}", "-i", str(src), "-frames:v", "1",
          "-vf", "scale=512:512:force_original_aspect_ratio=decrease", "-q:v", "5", str(out)])
    return out.read_bytes()


def assemble(pieces: list[Path], out: Path, work: Path, budget: float = COMPILATION_DEFAULT_SEC,
             audio: bool | None = None, rate: int = 30, quick: set[Path] | None = None) -> Path:
    """Join videos and photos, in the order given, into one 1080x1920 video of 15 to `budget` seconds (30 or 59).

    Every piece is framed the same way (fitted over a blurred copy of itself), photos slowly zoom,
    and the pieces are cut together back to back. The soundtrack is the videos' own sound, with
    silence under photos; a set of photos alone has no audio track. quick: pieces that only set up the next one.
    """
    from . import manual
    work.mkdir(parents=True, exist_ok=True)
    kinds = [manual.is_image(p) for p in pieces]
    lengths = [IMAGE_SEC if photo else min(duration(p), BEFORE_SEC) if p in (quick or ()) else duration(p) for p, photo in zip(pieces, kinds)]
    plan = plan_pieces(list(zip(kinds, lengths)), budget)
    pieces, kinds = pieces[:len(plan)], kinds[:len(plan)]
    if audio is None:
        audio = any(not photo and has_audio(p) for p, photo in zip(pieces, kinds))
    segments = []
    for i, (piece, photo, seconds) in enumerate(zip(pieces, kinds, plan)):
        seg = work / f"seg{i:02d}.mp4"
        _segment(piece, seg, seconds, photo, i, audio, rate)
        segments.append(seg)
    listing = work / "list.txt"
    listing.write_text("".join(f"file '{s.name}'\n" for s in segments), encoding="utf-8")
    _run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listing.name, "-c", "copy",
          "-movflags", "+faststart", str(out.resolve())], cwd=work)
    return out


def assemble_many(groups: list[list[Path]], out: Path, work: Path,
                  budget: float = COMPILATION_DEFAULT_SEC, rate: int = 30,
                  quick: set[Path] | None = None) -> tuple[Path, list[tuple[float, float]]]:
    """Several different videos at once. Each group of pieces is assembled by itself (15 to `budget` seconds) and
    the finished videos are joined into one long working file. Returns that file and each video's (start, end)
    inside it, so every video can be cut out and posted on its own."""
    from . import manual
    work.mkdir(parents=True, exist_ok=True)
    # one soundtrack setting for all of them, or the joined file would mix videos with and without audio
    audio = any(not manual.is_image(p) and has_audio(p) for group in groups for p in group)
    built = [assemble(group, work / f"video{i}.mp4", work / f"group{i}", budget, audio=audio, rate=rate, quick=quick)
             for i, group in enumerate(groups)]
    windows, at = [], 0.0
    for video in built:
        length = duration(video)
        windows.append((round(at, 2), round(at + length, 2)))
        at += length
    listing = work / "videos.txt"
    listing.write_text("".join(f"file '{v.name}'\n" for v in built), encoding="utf-8")
    _run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listing.name, "-c", "copy",
          "-movflags", "+faststart", str(out.resolve())], cwd=work)
    return out, windows
