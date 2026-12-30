"""Every short opens on a hook, whatever way it was made, unless its campaign or its example says no words."""
import shutil
import subprocess

import pytest

from clip_engine import ai, campaigns, dashboard, db, manual, pipeline
from clip_engine.config import Settings
from tests.test_core import FakePub
from tests.test_smart_cuts import _answers, _moment, _wordless_run


def _campaign(tmp_path, **more):
    camp = campaigns.Campaign(id="pod", name="Pod", program_url="https://w", rate_per_1k_views=2, sources=[], platforms=["tiktok"], **more)
    campaigns.save(tmp_path, camp)
    return camp


def _mixed(tmp_path, claude, **more):
    _campaign(tmp_path, **more)
    folder = tmp_path / "uploads"
    folder.mkdir()
    for name, colour in (("before", "gray"), ("after", "orange")):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color={colour}:s=360x640:r=30:d=5", "-pix_fmt", "yuv420p",
                        str(folder / f"{name}.mp4")], check=True)
    conn = db.connect(tmp_path / "x.db")
    manual.add(conn, {"kind": "project", "files": [str(folder / "before.mp4"), str(folder / "after.mp4")], "campaign_id": "pod",
                      "creator": "", "title": "", "count": 1, "review": True})
    made = pipeline.produce(conn, Settings(data_dir=tmp_path), claude, None, {"tiktok": FakePub("tiktok")}, 2)
    return conn, made


PLAN = {"videos": [{"pieces": [0, 1], "title": "One street, two looks"}], "dropped": []}


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_video_mixed_from_several_files_opens_on_a_hook(tmp_path):
    claude = _answers(PLAN, {"hook_text": " Same street.\nNew world "})
    conn, made = _mixed(tmp_path, claude)
    clip = conn.execute("SELECT * FROM clips").fetchone()
    assert made == 1 and clip["hook_text"] == "Same street. New world"
    plan, hook = (c.kwargs["messages"][0]["content"] for c in claude.beta.messages.create.call_args_list)
    assert "the before first" in plan[0]["text"] and sum(b["type"] == "image" for b in hook) == 6
    raw = {t: subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", clip["file_path"], "-frames:v", "1", "-vf", "crop=1080:400:0:200",
                              "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout for t in (1, 4)}
    assert max(raw[1]) > 230 and max(raw[4]) < 200  # the words are really on the picture, for the first 3 seconds only


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_campaign_that_forbids_words_gets_no_hook_and_the_owner_is_told(tmp_path):
    claude = _answers(PLAN)
    conn, made = _mixed(tmp_path, claude, approved_captions=["Fixed words #ad"])
    assert made == 1 and conn.execute("SELECT hook_text FROM clips").fetchone()[0] == ""
    assert claude.beta.messages.create.call_count == 1 and "No hook is on the screen" in db.get(conn, "produce_note")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_cut_that_came_back_without_a_hook_gets_one(tmp_path, monkeypatch):
    claude = _answers({"clips": [_moment(9.7, 17.8, hook_text="")]}, {"clips": []}, {"hook_text": "Watch the red one"})
    conn, made = _wordless_run(tmp_path, monkeypatch, claude)
    assert made == 1 and conn.execute("SELECT hook_text FROM clips").fetchone()[0] == "Watch the red one"


def test_the_voice_is_told_to_open_on_a_hook(monkeypatch):
    seen = {}
    monkeypatch.setattr(ai, "_json_call", lambda c, prompt, schema, effort: seen.update(text=prompt[0]["text"], schema=schema) or {"script": "x"})
    ai.write_narration(None, [], 16, 40, "OneState", "Title", on_screen="One against five")
    assert "Never start with the name of a game" in seen["text"] and ai.OPENING_RULES in seen["text"] and "One against five" in seen["text"]
    assert "openings" in seen["schema"]["properties"]


def test_a_new_campaign_starts_with_the_hook_on_and_a_saved_choice_is_kept():
    box = 'name="own_words" checked'
    assert box in dashboard._campaign_form(None, False, True)
    assert box not in dashboard._campaign_form({"id": "x", "name": "X"}, True, True)
