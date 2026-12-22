"""Clips in the style of an example, and learning only from views that could really be read."""
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from clip_engine import campaigns, db, example, layout, manual, media, pipeline
from clip_engine.config import Settings
from tests.test_core import FakePub
from tests.test_manual import _campaign, _get, server  # noqa: F401  (server is a fixture)
from tests.test_smart_cuts import _answers, _lively_video, _moment

LOOK = {"captions": "spoken words", "caption_color": "green", "highlight_color": "white", "caption_place": "middle",
        "caption_size": "large", "words_at_once": 1, "capitals": False, "hook": "black box", "framing": "fills the screen",
        "color": "black and white", "pace": "fast", "moment": "Opens on fast movement.", "writing": "Short and cheeky.",
        "summary": "Black and white with big green words"}
STUDIED = {**LOOK, "seconds": 8.0}


def _clip_file(path, seconds=8, size="270x480"):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=10:d={seconds}", str(path)], check=True)
    return path


def test_captions_follow_the_example():
    words = [{"start": 0.0, "end": 0.5, "word": "Hello"}, {"start": 0.6, "end": 1.0, "word": "you"}]
    ass = media.captions_ass(words, 0, 5, "short", "Wait", look=STUDIED)
    style = next(line for line in ass.splitlines() if line.startswith("Style: Default"))
    assert ",108,&H0060E060," in style and ",1,1,5,0,5," in style  # large, green, in the middle
    assert "Hello" in ass and "HELLO" not in ass and "Hello you" not in ass and media.WHITE + "&}Hello" not in ass and ",Hook,Wait" in ass
    silent = media.captions_ass(words, 0, 5, "short", "Wait", look={**STUDIED, "captions": "none", "hook": "none"})
    assert "Dialogue" not in silent
    assert "HELLO" in media.captions_ass(words, 0, 5, "short", "Wait")  # the usual style is unchanged


@pytest.mark.parametrize("grade", list(media.GRADES))
@pytest.mark.parametrize("kind", ["track", "stack", "blur"])
def test_every_colour_works_with_every_framing(tmp_path, grade, kind):
    src = _clip_file(tmp_path / "s.mp4", 1, "320x180")
    frame = layout.Layout(kind, keys=[(0.0, 0.5)], left=0.3, right=0.7)
    media.render(src, tmp_path / "o.mp4", 0, 0.4, "short", media.captions_ass([], 0, 1, "short", "Hi", look=STUDIED), frame, grade=grade)
    assert media._dimensions(tmp_path / "o.mp4") == (1080, 1920)


def test_an_example_gives_length_and_rules_but_yours_win():
    assert example.length(STUDIED) == (7, 11) and example.length({**STUDIED, "seconds": 400}) == (40, 58)
    said = example.rules(STUDIED)
    assert "never copy" in said and "those win" in said and example.rules(None) == ""


def _upload_example(base, tmp_path, name="ex.mp4", data=None):
    data = data or _clip_file(tmp_path / "e.mp4").read_bytes()
    return json.loads(_get(base + "/example/upload?name=" + name, "s3cret", data=data).read())["example"]


def test_example_is_taken_checked_and_kept_until_used(server, tmp_path):  # noqa: F811
    import urllib.error
    base, conn = server
    _campaign(tmp_path)
    token = _upload_example(base, tmp_path)
    assert example.path_for(tmp_path, token).exists() and example.path_for(tmp_path, "../caps") is None
    with pytest.raises(urllib.error.HTTPError) as bad:
        _upload_example(base, tmp_path, data=b"not a video")
    assert bad.value.code == 400 and "can't be opened" in json.loads(bad.value.read())["message"]
    video = _clip_file(tmp_path / "v.mp4").read_bytes()
    _get(base + f"/manual-video/upload?name=v.mp4&campaign=pod&count=1&example={token}", "s3cret", data=video)
    assert manual.queue(conn)[0]["example"] == token
    pipeline.cleanup_orphans(conn, Settings(data_dir=tmp_path), now=9e9 * 2)
    assert example.path_for(tmp_path, token)  # still waiting for its turn, so it isn't cleaned up


def test_a_link_that_does_not_open_says_what_to_do(tmp_path, monkeypatch):
    monkeypatch.setattr(campaigns, "_ydl", MagicMock(side_effect=RuntimeError("blocked")))
    with pytest.raises(manual.UploadError, match="Save the clip to your phone"):
        example.from_link("https://www.tiktok.com/@a/video/1", tmp_path)


def _run(tmp_path, monkeypatch, claude, **item):
    seen = {}
    monkeypatch.setattr(media, "plan_layout", lambda *a: layout.Layout("blur"))

    def fake(video, out, start, end, fmt, captions, frame=None, music=None, grade=""):
        seen.update(length=end - start, captions=captions, frame=frame.kind, grade=grade)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"x")
        return out
    monkeypatch.setattr(media, "render", fake)
    conn = db.connect(tmp_path / "caps.db")
    _campaign(tmp_path, platforms=["tiktok"])
    folder = tmp_path / "uploads"
    folder.mkdir(exist_ok=True)
    manual.add(conn, {"kind": "file", "ref": str(_lively_video(folder / "ep1.mp4", sound=False)), "campaign_id": "pod", "creator": "",
                      "title": "Ep 1", "count": 1, "review": True, **item})
    pipeline.produce(conn, Settings(data_dir=tmp_path), claude, None, {"tiktok": FakePub("tiktok")}, 1)
    return conn, seen


def test_clips_are_made_in_the_examples_style_and_the_example_is_deleted(tmp_path, monkeypatch):
    (tmp_path / "uploads").mkdir()
    token = "example-" + "a" * 16
    _clip_file(tmp_path / "uploads" / f"{token}.mp4")
    check = {"clips": [{"clip": 0, "keep": True, "start": 10, "end": 18, "title": "Go", "hook_text": "Look", "score": 8, "why": "w"}]}
    claude = _answers(LOOK, {"clips": [_moment(10, 18)]}, check)
    conn, seen = _run(tmp_path, monkeypatch, claude, example=token)
    assert seen["length"] == pytest.approx(8, abs=0.3) and seen["frame"] == "track" and seen["grade"] == "black and white"
    asked = json.dumps(claude.beta.messages.create.call_args_list[1].kwargs["messages"])
    assert "Opens on fast movement." in asked and "7 to 11 seconds" in asked
    assert example.path_for(tmp_path, token) is None  # studied once, then deleted
    assert "Black and white with big green words" in db.get(conn, "produce_note")
    assert example.for_item(conn, tmp_path, "last")["look"]["pace"] == "fast"
    pipeline.redo(conn, 1, "another part")
    assert manual.queue(conn)[0]["look"]["color"] == "black and white"  # Redo keeps the style


def test_clips_are_still_made_when_the_example_cannot_be_studied(tmp_path, monkeypatch):
    claude = MagicMock()
    claude.beta.messages.create.side_effect = RuntimeError("down")
    conn, seen = _run(tmp_path, monkeypatch, claude, example="example-" + "b" * 16)
    assert seen["grade"] == "" and "usual style" in db.get(conn, "produce_note")


# --- learning from views

def _posted(conn, clip_id, url, hours):
    conn.execute("INSERT INTO clips (id, source_identifier, start_sec, end_sec, title, description, tags, arms)"
                 " VALUES (?, 's', 0, 20, 't', 'd', '[]', '{\"format\": \"short\"}')", (clip_id,))
    conn.execute("INSERT INTO posts (clip_id, platform, status, external_id, posted_at, scheduled_at, views)"
                 " VALUES (?, 'tiktok', 'posted', ?, datetime('now', ?), datetime('now'), 1900)", (clip_id, url, f"-{hours} hours"))


def test_views_that_cannot_be_read_are_not_learned_as_zero(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    _posted(conn, 1, "u1", 60)
    _posted(conn, 2, "u2", 60)
    pub = SimpleNamespace(stats=lambda ids: {"u2": (500, 0)}, manual=True)
    assert pipeline.score(conn, Settings(data_dir=tmp_path), {"tiktok": pub}) == 1
    rows = {r["id"]: (r["views"], bool(r["scored_at"])) for r in conn.execute("SELECT id, views, scored_at FROM clips")}
    assert rows[2] == (500, True) and rows[1][1] is False  # tried again later
    pipeline.refresh_views(conn, {"tiktok": pub})
    assert [r[0] for r in conn.execute("SELECT views FROM posts ORDER BY id")] == [1900, 500]  # the last known count stays


def test_real_speech_can_be_read_by_the_installed_versions(tmp_path):
    """Runs the real speech model on nothing but noise-free tone: it only has to open the sound without crashing."""
    from faster_whisper import WhisperModel
    try:
        WhisperModel("base", device="cpu", compute_type="int8")
    except Exception:
        pytest.skip("the speech model can't be downloaded here")
    video = _lively_video(tmp_path / "v.mp4")
    segments, words = media.transcribe(video, "base", [(0.0, 5.0)])
    assert isinstance(segments, list) and isinstance(words, list)
