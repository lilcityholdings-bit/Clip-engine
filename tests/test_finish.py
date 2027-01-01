"""The last touches on a cut: score, zooms, strong words, a better hook, a call to action, and no more ums."""
import json
import shutil
import subprocess

import pytest

from clip_engine import ai, campaigns, checks, dashboard, db, hooks, layout, media, moments, pipeline
from clip_engine.config import Settings
from tests.test_hooks import PLAN, _mixed
from tests.test_smart_cuts import _answers

GOT = {"start": 9, "hold": 6, "payoff": 8, "zooms": [0.2, 4, 5, 7.5, 99], "key_words": ["Free", " "], "hook_text": " Better\nhook ",
       "call_to_action": "Use code POD1"}


def _finish(monkeypatch, **more):
    seen = {}
    monkeypatch.setattr(ai, "_json_call", lambda c, content, schema, effort: seen.update(text=content[0]["text"]) or {**GOT, **more})
    return seen


def test_the_last_touches_are_kept_within_the_clip(monkeypatch):
    seen = _finish(monkeypatch)
    got = ai.finish(None, [(0.1, b"x")], seconds=12, title="T", hook="Old", said="it is free", rules="Code POD1", own_words=True)
    assert got["zooms"] == [4, 7.5] and got["key_words"] == ["Free"] and got["hook"] == "Better hook" and got["cta"] == "Use code POD1"
    assert got["grades"] == {"score": 78, "start": 9, "hold": 6, "payoff": 8} and "Code POD1" in seen["text"]
    bare = ai.finish(None, [], seconds=12, title="T", hook="", said="", rules="", own_words=False)
    assert bare["hook"] == bare["cta"] == "" and "allows no added words" in seen["text"]
    _finish(monkeypatch, start=40, hold=10, payoff=10)
    assert ai.finish(None, [], seconds=12, title="T", hook="", said="", rules="", own_words=True)["grades"]["score"] == 100


def test_ums_are_cut_out_but_real_words_stay():
    words = [{"word": w, "start": a, "end": b} for w, a, b in (("I", 0, .3), ("um,", .4, .9), ("won", 1.0, 1.4), ("her", 1.45, 1.7), ("car", 1.75, 2))]
    spans = moments.talking_spans(words, 0, 2)
    assert len(spans) == 2 and spans[0][1] == pytest.approx(.35) and spans[1][0] == pytest.approx(.95)
    assert not any(moments.is_filler({"word": w}) for w in ("her", "human", "a", "I"))


def test_strong_words_are_green_and_the_call_to_action_comes_last():
    words = [{"word": w, "start": n, "end": n + .5} for n, w in enumerate(("it", "is", "free!"))]
    ass = media.captions_ass(words, 0, 10, "short", "Hook", key_words=["FREE"], cta="Use code POD1")
    assert media.COLOURS["green"] + "&}FREE!" in ass and "0:00:07.50,0:00:10.00,Hook" in ass
    assert "POD1" not in media.captions_ass(words, 0, 6, "short", "Hook", cta="Use code POD1")  # too short for both
    assert media.COLOURS["green"] not in media.captions_ass(words, 0, 10, "short", "Hook")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("frame", [layout.Layout("blur"), layout.Layout("track", keys=[(0.0, 0.5)])])
def test_a_zoom_comes_and_goes(tmp_path, frame):
    src = tmp_path / "s.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=4,trim=end_frame=1,loop=120:1", "-t", "4",
                    "-pix_fmt", "yuv420p", str(src)], check=True)
    out = media.render(src, tmp_path / "o.mp4", 0, 4, "short", media.captions_ass([], 0, 4, "short"), frame, zooms=[1.5])
    raw = [subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(out), "-frames:v", "1", "-vf", "scale=90:160", "-f", "rawvideo",
                           "-pix_fmt", "gray", "-"], capture_output=True).stdout for t in (1, 2, 3.5)]

    def apart(a, b):
        return sum(abs(x - y) for x, y in zip(a, b)) / len(a)
    assert apart(raw[0], raw[1]) > 3 > 1 > apart(raw[0], raw[2])


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_made_clip_carries_its_score_and_the_better_hook(tmp_path):
    conn, made = _mixed(tmp_path, _answers(PLAN, {"hooks": ["Old one", "Look again"]}, GOT))
    clip = dict(conn.execute("SELECT * FROM clips").fetchone())
    assert made == 1 and clip["hook_text"] == "Better hook" and json.loads(clip["grades"])["score"] == 78
    assert "78/100" in dashboard._why(clip) and "best guess" in dashboard._why(clip)
    assert hooks.info(conn, clip["id"])["options"][:2] == ["Better hook", "Old one"]


def test_the_best_clip_is_shown_first(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    for n, grades in enumerate((None, '{"score": 40}', '{"score": 90}'), 1):
        conn.execute("INSERT INTO clips (id, source_identifier, start_sec, end_sec, title, description, tags, arms, file_path, media_token, grades)"
                     " VALUES (?, 's', 0, 9, 't', 'd', '[]', '{}', 'f', ?, ?)", (n, str(n), grades))
        conn.execute("INSERT INTO posts (clip_id, platform, status, scheduled_at) VALUES (?, 'tiktok', 'review', datetime('now'))", (n,))
    assert [c["id"] for c in pipeline.awaiting_review(conn)] == [3, 2, 1]


def test_a_paid_clip_says_so_on_the_video_and_your_own_does_not(tmp_path):
    assert campaigns.on_screen_label(campaigns.OWN) == campaigns.on_screen_label(None) == ""
    camp = campaigns.Campaign(id="p", name="P", program_url="https://w", rate_per_1k_views=1, sources=[])
    assert campaigns.on_screen_label(camp) == "#Ad"
    camp.approved_captions = ["Fixed words"]  # no added words allowed
    assert campaigns.on_screen_label(camp) == ""
    camp.own_words = True
    assert campaigns.on_screen_label(camp) == "#Ad"
    ass = media.captions_ass([], 0, 10, "short", "Hook", label="#Ad")
    assert "0:00:00.00,0:00:05.00,Hook" in ass and ass.count("#Ad") == 1 and "#Ad" not in media.captions_ass([], 0, 10, "short", "Hook")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("caption, warned", [("Plain words", True), ("#Ad\nPlain words", False), ("Plain #adventure", True)])
def test_a_caption_that_hides_the_payment_is_pointed_out(tmp_path, caption, warned):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=gray:s=108x192:r=30:d=1", str(tmp_path / "v.mp4")], check=True)
    camp = campaigns.Campaign(id="p", name="P", program_url="https://w", rate_per_1k_views=1, sources=[])
    found = checks.measured(Settings(data_dir=tmp_path), camp, {"description": caption}, tmp_path / "v.mp4")
    assert any("say it's an ad" in f for f in found) == warned
