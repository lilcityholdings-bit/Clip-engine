"""Only clips that score high enough are made, and every moment is first cut as a small story."""
import re
import shutil
import subprocess
from urllib.parse import urlencode

import pytest

from clip_engine import ai, db, layout, manual, media, moments, pipeline
from clip_engine.config import Settings
from tests.test_core import FakePub
from tests.test_manual import _campaign
from tests.test_platforms import _get, server  # noqa: F401  (server is a fixture)
from tests.test_smart_cuts import _answers, _moment

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
COLOURS = ("red", "green", "blue", "yellow", "white", "orange", "purple", "gray")


@pytest.fixture(scope="module")
def film(tmp_path_factory):
    """64 silent seconds: a new colour every 8 seconds."""
    out = tmp_path_factory.mktemp("film") / "film.mp4"
    inputs = [x for c in COLOURS for x in ("-f", "lavfi", "-i", f"color={c}:s=320x180:r=30:d=8")]
    subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, "-f", "lavfi", "-i", "sine=f=300:d=64", "-filter_complex",
                    "".join(f"[{n}:v]" for n in range(8)) + "concat=n=8[v]", "-map", "[v]", "-map", "8:a", "-pix_fmt", "yuv420p", str(out)], check=True)
    return out


def _touch(score, **more):
    return {"grades": {"score": score, "start": 7, "hold": 7, "payoff": 7}, "zooms": [], "key_words": [], "hook": "", "cta": "", "fix": "End sooner", "beats": [], **more}


def _make(tmp_path, monkeypatch, film, scores, stories, bar=75, count=1, moments=((8, 24), (32, 48))):
    """Run the whole thing with these grades (in order) and story cuts; returns (conn, clips made, what the story cutter was told)."""
    _campaign(tmp_path)
    (tmp_path / "uploads").mkdir()
    shutil.copy(film, tmp_path / "uploads" / "film.mp4")
    conn = db.connect(tmp_path / "x.db")
    if bar is not None:
        db.put(conn, "min_score", str(bar))
    manual.add(conn, {"kind": "file", "ref": str(tmp_path / "uploads" / "film.mp4"), "campaign_id": "pod", "creator": "", "title": "Film", "count": count, "review": True,
                      "seconds": "10-20"})
    scores, stories, told = iter(scores), iter(stories), []
    monkeypatch.setattr(pipeline, "_visual_clips", lambda *a: a[-1].mkdir(parents=True, exist_ok=True) or ([_moment(x, y) for x, y in moments], False))
    monkeypatch.setattr(media, "transcribe", lambda *a, **k: ([], []))
    monkeypatch.setattr(ai, "caption_from_frames", lambda c, frames, *a: ["He finds the door", "Nobody saw this punch"][:len(frames)])
    monkeypatch.setattr(ai, "finish", lambda *a, **k: _touch(next(scores)))
    monkeypatch.setattr(ai, "story", lambda c, frames, **k: told.append(k) or {"parts": next(stories), "hook_text": "New words"})
    monkeypatch.setattr(pipeline, "_aim", lambda *a: layout.Layout("blur"))
    made = pipeline.produce(conn, Settings(data_dir=tmp_path), _answers(), None, {"tiktok": FakePub("tiktok")}, count)
    return conn, made, told


@needs_ffmpeg
def test_a_story_is_built_from_pieces_with_the_payoff_flashed_first(tmp_path, monkeypatch, film):
    conn, made, told = _make(tmp_path, monkeypatch, film, [62, 80], [[(18, 20), (8, 12), (16, 22)]])
    clip = conn.execute("SELECT * FROM clips").fetchone()
    assert made == 1 and len(told) == 1 and told[0]["fix"] == "End sooner" and told[0]["cuts"]
    assert media.duration(clip["file_path"]) == pytest.approx(12, abs=0.3) and '"seconds": 12' in clip["grades"]
    assert clip["hook_text"] == "New words" and (clip["start_sec"], clip["end_sec"]) == (8, 22)

    def colour(t):
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", clip["file_path"], "-frames:v", "1", "-vf", "crop=40:40:520:960,scale=1:1",
                              "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
        return "blue" if raw[2] > raw[1] else "green"
    assert [colour(t) for t in (1, 4, 9)] == ["blue", "green", "blue"]


@needs_ffmpeg
def test_low_clips_are_never_made_and_the_next_moment_is_tried(tmp_path, monkeypatch, film):
    conn, made, told = _make(tmp_path, monkeypatch, film, [60, 65, 70, 74, 60, 75], [[(8, 20)], [(8, 21)], [(9, 22)], [(32, 46)]], count=2)
    [clip] = conn.execute("SELECT * FROM clips").fetchall()
    assert made == 1 and len(told) == 4 and clip["start_sec"] == 32
    assert "only 1 scored 75 or more. The best of the others got 74" in db.get(conn, "produce_note")


@needs_ffmpeg
def test_nothing_good_enough_says_so_and_hopeless_moments_are_dropped_early(tmp_path, monkeypatch, film):
    conn, made, told = _make(tmp_path, monkeypatch, film, [30, 40, 30, 30], [[(8, 20)], [(32, 46)]])
    note = db.get(conn, "produce_note")
    assert made == 0 and len(told) == 2 and "none scored 75 or more" in note and "got 40" in note and "Settings" in note


@needs_ffmpeg
@pytest.mark.parametrize("parts", [[], [(8, 9)], [(8, 14), (60, 200)], [(16, 23), (8, 15)]])
def test_an_impossible_story_keeps_the_first_cut(tmp_path, monkeypatch, film, parts):
    conn, made, told = _make(tmp_path, monkeypatch, film, [80, 80], [parts], moments=((8, 24),))
    clip = conn.execute("SELECT * FROM clips").fetchone()
    assert made == 1 and (clip["start_sec"], clip["end_sec"]) in {(8, 24), (8, 23)}


@needs_ffmpeg
def test_zero_turns_it_off(tmp_path, monkeypatch, film):
    conn, made, told = _make(tmp_path, monkeypatch, film, [10], [], bar=0)
    assert made == 1 and told == []


def test_the_score_needed_starts_at_75(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "x.db")
    monkeypatch.delenv("MIN_SCORE")
    assert pipeline.min_score(conn) == 75
    monkeypatch.setenv("MIN_SCORE", "60")
    assert pipeline.min_score(conn) == 60
    db.put(conn, "min_score", "0")
    assert pipeline.min_score(conn) == 0


def test_lines_in_the_middle_stay_clear_of_the_hook_and_the_end(monkeypatch):
    got = {"start": 8, "hold": 8, "payoff": 8, "fix": "x", "zooms": [], "key_words": [], "hook_text": "", "call_to_action": "",
           "beats": [{"at": 1, "text": "Too soon"}, {"at": 6, "text": "Who\nsent them?"}, {"at": 7, "text": "Too close"}, {"at": 18, "text": "Too late"}]}
    ask = dict(seconds=20, title="T", hook="", said="", rules="")
    assert ai.finish(_answers(got), [], own_words=True, **ask)["beats"] == [(6, "Who sent them?")]
    assert ai.finish(_answers(got), [], own_words=False, **ask)["beats"] == []
    ass = media.captions_ass([], 0, 20, "short", "Hook", beats=[(6, "Who sent them?")])
    assert re.search(r"Dialogue: 1,0:00:06\.00,0:00:08\.20,Hook,.*Who sent them\?", ass)


def test_the_story_cutter_gets_the_verdict_and_the_rules():
    claude = _answers({"plan": "p", "parts": [{"start": 1, "end": 9}, {"start": 9, "end": 9.1}], "hook_text": " Who\nis he? "})
    got = ai.story(claude, [(0.0, b"j"), (20.0, b"j")], start=1, end=12, hook="H", said="hi", cuts=[3.0], min_sec=10, max_sec=20, rules="No swearing",
                   own_words=True, grades={"start": 6, "hold": 5, "payoff": 4}, fix="End on the punch")
    text = claude.beta.messages.create.call_args.kwargs["messages"][0]["content"][0]["text"]
    assert got == {"parts": [(1, 9)], "hook_text": "Who is he?"}
    assert all(x in text for x in ("End on the punch", "payoff 4", "No swearing", "Payoff (the last", "10 to 20 seconds"))


def test_the_score_is_picked_under_settings(server):  # noqa: F811
    base = server[0]

    def post(score):
        return _get(f"{base}/settings/score", "s3cret", urlencode({"score": score}).encode()).read().decode()
    assert "score 80 or more" in post("80") and '<option value="80" selected>' in post("80") and "Every clip is made" in post("0")
    assert "Pick a score" in post("lots")


def test_joined_pieces_keep_whole_sentences_apart(tmp_path, monkeypatch):
    words = [w for a, text in ((8, "we make our own"), (20, "so that is why")) for w in moments.spread(text, a, a + 4)]
    said = pipeline._said(words, [(20, 24), (8, 12)])
    assert [w["word"].strip() for w in said] == "so that is why we make our own".split() and said[4]["start"] == 4 and said[4]["opens"]
    shown = [re.sub(r"{.*?}", "", x.split(",,")[-1]).split() for x in media.captions_ass(said, 0, 8, "short").splitlines() if x.startswith("Dialogue")]
    assert shown and not any("WHY" in x and "WE" in x for x in map(lambda s: " ".join(s).upper().split(), shown))
    monkeypatch.setattr(media, "scene_cuts", lambda *a, **k: [])
    monkeypatch.setattr(media, "frame_at", lambda *a: b"j")
    monkeypatch.setattr(ai, "story", lambda *a, **k: {"parts": [(9, 11), (14, 23)], "hook_text": ""})
    lines = [{"start": 8, "end": 12, "text": "a"}, {"start": 20, "end": 24, "text": "b"}]
    got = pipeline._story(None, tmp_path / "v.mp4", _moment(8, 24), {}, words, lines, True, [], 10, 20, 0, 60, None, "", tmp_path)
    assert got["parts"] == [(8, 12), (14, 24)]
