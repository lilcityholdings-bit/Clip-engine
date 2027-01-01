"""Hooks on every short, choosing between them, turning things down with a reason, rule checks, and many clips from one video."""
import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlencode

import pytest

from clip_engine import ai, campaigns, checks, dashboard, db, hooks, manual, media, moments, narrate, pipeline
from clip_engine.config import Settings
from tests.test_core import FakePub
from tests.test_manual import _get, server  # noqa: F401  (server is a fixture)
from tests.test_narrate import _clip, _make, voice  # noqa: F401  (voice is a fixture)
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
    claude = _answers(PLAN, {"hooks": [" Same street.\nNew world ", "Look again", "Look again"]})
    conn, made = _mixed(tmp_path, claude)
    clip = conn.execute("SELECT * FROM clips").fetchone()
    assert made == 1 and clip["hook_text"] == "Same street. New world"
    plan, hook = (c.kwargs["messages"][0]["content"] for c in claude.beta.messages.create.call_args_list[:2])  # the last look comes after
    assert "the before first" in plan[0]["text"] and sum(b["type"] == "image" for b in hook) == 6
    raw = {t: subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", clip["file_path"], "-frames:v", "1", "-vf", "crop=1080:400:0:200",
                              "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout for t in (1, 4)}
    assert max(raw[1]) > 230 and max(raw[4]) < 200  # the words are really on the picture, for the first 3 seconds only


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_campaign_that_forbids_words_gets_no_hook_and_the_owner_is_told(tmp_path):
    claude = _answers(PLAN)
    conn, made = _mixed(tmp_path, claude, approved_captions=["Fixed words #ad"])
    assert made == 1 and conn.execute("SELECT hook_text FROM clips").fetchone()[0] == ""
    asked = [c.kwargs["messages"][0]["content"][0]["text"] for c in claude.beta.messages.create.call_args_list]
    assert not any("Write the big words" in a for a in asked) and "No hook is on the screen" in db.get(conn, "produce_note")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_cut_that_came_back_without_a_hook_gets_one(tmp_path, monkeypatch):
    claude = _answers({"clips": [_moment(9.7, 17.8, hook_text="")]}, {"clips": []}, {"hooks": ["Watch the red one"]})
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


needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _strip(video, at, top, high=400):
    return subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(video), "-frames:v", "1", "-vf", f"crop=1080:{high}:0:{top}",
                           "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout


def _row(conn, cid):
    return conn.execute("SELECT * FROM clips WHERE id = ?", (cid,)).fetchone()


@needs_ffmpeg
def test_another_hook_can_be_put_on_with_or_without_a_voice(tmp_path, voice):  # noqa: F811
    settings = Settings(data_dir=tmp_path)
    conn, _ = _mixed(tmp_path, _answers(PLAN, {"hooks": ["Same street", "Look again", "Two worlds"]}), allow_narration=True)
    cid = 1
    assert hooks.info(conn, cid)["options"] == ["Same street", "Look again", "Two worlds"] and hooks.can_change(conn, cid)
    assert _make(conn, settings, cid, "one two three four")
    before = _row(conn, cid)
    words = _strip(before["file_path"], 1, 1200)
    hooks.ask(conn, settings, cid, "hook", "Mine", start=lambda *a: None)
    with pytest.raises(narrate.NarrationError, match="still working"):  # one change at a time
        narrate.ask(conn, settings, cid, "make", "x", "af_heart", start=lambda *a: None)
    assert hooks.run(conn, settings, cid, "hook")
    after = _row(conn, cid)
    assert after["hook_text"] == "Mine" and after["media_token"] == Path(after["file_path"]).stem != before["media_token"]
    assert not Path(before["file_path"]).exists() and not Path(before["plain_path"]).exists()
    for video in (after["file_path"], after["plain_path"]):
        first = _strip(video, 1, 200)
        assert sum(b > 230 for b in first) and max(_strip(video, 4, 200)) < 200  # on for 3 seconds, then gone
        assert abs(media.duration(Path(video)) - media.duration(Path(after["file_path"]))) < 0.1
    long, short = (sum(b > 230 for b in _strip(v, 1, 200)) for v in (hooks.head_path(tmp_path / "clips", cid), after["file_path"]))
    assert long == 0 < short  # the kept start has no hook on it
    changed = sum(abs(a - b) > 60 for a, b in zip(words, _strip(after["file_path"], 1, 1200)))
    assert max(words) > 230 and changed < len(words) * 0.002  # the words of the voice were left alone
    assert media.has_audio(Path(after["file_path"])) and narrate.info(conn, cid)["state"] == "done"
    pipeline.cleanup_orphans(conn, settings, now=__import__("time").time() + 10 * 86400)
    assert hooks.can_change(conn, cid)
    pipeline.delete_clip(conn, cid)
    assert not list((tmp_path / "clips").iterdir())


@needs_ffmpeg
def test_hooks_turned_down_are_written_again_with_the_reason(tmp_path):
    settings = Settings(data_dir=tmp_path)
    conn, _ = _mixed(tmp_path, _answers(PLAN, {"hooks": ["Same street"]}))
    hooks.ask(conn, settings, 1, "hooks", "mention the car", ["Not exciting enough"], start=lambda *a: None)
    claude = _answers({"hooks": ["This car is gone"]})
    assert hooks.run(conn, settings, 1, "hooks", claude) and hooks.info(conn, 1)["options"] == ["This car is gone"]
    sent = claude.beta.messages.create.call_args.kwargs["messages"][0]["content"][0]["text"]
    assert '"Same street" Why: Not exciting enough; mention the car' in sent
    hooks.ask(conn, settings, 1, "hooks", start=lambda *a: None)  # no reason is fine too
    assert hooks.info(conn, 1)["rejected"][-1]["why"] == narrate.NOT_GOOD
    assert not hooks.run(conn, settings, 1, "hooks", _answers({"hooks": []})) and "Type your own" in hooks.info(conn, 1)["message"]
    with pytest.raises(narrate.NarrationError, match="Type the words"):
        hooks.ask(conn, settings, 1, "hook", "  ", start=lambda *a: None)


@needs_ffmpeg
def test_a_voice_that_is_turned_down_comes_back_with_new_words(server, tmp_path, monkeypatch, voice):  # noqa: F811
    base, _ = server
    _campaign(tmp_path, allow_narration=True)
    conn, settings, cid = _clip(tmp_path, "pod")
    started, sent = [], []
    monkeypatch.setattr(narrate, "_start", lambda *a: started.append(a))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(checks, "run", lambda *a: None)
    monkeypatch.setattr(ai, "_json_call", lambda c, prompt, *a, **k: sent.append(prompt[0]["text"]) or {"script": f"Words {len(sent)}"})

    def post(**form):
        return _get(base + "/clip/narrate", "s3cret", data=urlencode({"id": cid, **form}, doseq=True).encode()).read().decode()
    post(do="write", voice="am_michael")
    assert narrate.run(conn, settings, cid, "write", object())
    page = _get(f"{base}/clip/{cid}", "s3cret").read().decode()
    assert "Do you like it?" in page and "Words 1" in page and "Yes, add this voice" in page and "No, write another" in page
    assert "Writing the words" in post(do="reject", why=["start", "long"], notes="say the car is fast")
    assert narrate.run(conn, settings, cid, "write", object())
    assert '"Words 1" Why: The start is boring; Too long; say the car is fast' in sent[-1]
    post(do="make", notes="Words 2", voice="am_michael", words="on")
    assert narrate.run(conn, settings, cid, "make")
    assert "Do you like how it sounds?" in _get(f"{base}/clip/{cid}", "s3cret").read().decode()
    kept = post(do="keep")
    assert "Do you like how it sounds?" not in kept and "The voice is on" in kept
    with_voice = _row(conn, cid)["file_path"]
    only_voice = post(do="reject", why=["voice"])  # the words stay, the voice comes off, nothing new is written
    assert "Pick another voice" in only_voice and "Words 2" in only_voice and started[-1][1] == "make" and not Path(with_voice).exists()
    assert "Writing the words" in post(do="reject")  # no reason: just not good enough
    assert narrate.info(conn, cid)["rejected"][-1] == {"script": "Words 2", "why": narrate.NOT_GOOD}
    other = conn.execute("INSERT INTO clips (source_identifier, start_sec, end_sec, title, description, tags, arms) VALUES ('s',0,1,'t','d','[]','{}')").lastrowid
    assert "The start is boring; Too long; say the car is fast" in narrate.lessons(conn, other) and not narrate.lessons(conn, cid)


@needs_ffmpeg
def test_a_campaign_clip_is_checked_against_its_rules(tmp_path, monkeypatch):
    camp = _campaign(tmp_path, rules="60 FPS. Banner in every post. ONESTATE19 is for before and after.", caption_required="#OneState")
    conn, settings, cid = _clip(tmp_path, "pod")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    checks.run(conn, settings, cid)
    got = checks.info(dict(_row(conn, cid)))
    text = " ".join(got["problems"])
    assert all(w in text for w in ("30 frames a second", "no sound", "banner or logo", "#OneState", "say it's an ad")) and not got["looked"]
    claude = _answers({"problems": ["The code is for before and after videos, but this is a shootout."]})
    checks.run(conn, settings, cid, claude)
    got = checks.info(dict(_row(conn, cid)))
    assert got["looked"] and "shootout" in got["problems"][-1] and "shootout" in dashboard._heads_up(dict(_row(conn, cid)))
    assert "ONESTATE19 is for" in claude.beta.messages.create.call_args.kwargs["messages"][0]["content"][0]["text"]
    checks.run(conn, settings, cid, _answers())  # Claude not answering keeps what was measured
    assert len(checks.info(dict(_row(conn, cid)))["problems"]) == 5 and camp.id == "pod"
    checks.run(conn, settings, 999)


def test_reasons_for_turning_clips_down_reach_the_next_choice(server, tmp_path):  # noqa: F811
    base, conn = server
    ids = []
    for n in range(3):
        f = tmp_path / f"{n}.mp4"
        f.write_bytes(b"x")
        ids.append(conn.execute("INSERT INTO clips (source_identifier, start_sec, end_sec, title, description, tags, arms, file_path, media_token, checks)"
                                " VALUES ('s', 0, 20, ?, 'd', '[]', '{}', ?, ?, ?)", (f"Clip <{n}>", str(f), str(n) * 32,
                                                                                    json.dumps({"problems": ["Wrong <code>"], "looked": True}))).lastrowid)
        conn.execute("INSERT INTO posts (clip_id, platform, status, scheduled_at) VALUES (?, 'tiktok', 'review', datetime('now'))", (ids[-1],))
    conn.commit()
    page = _get(base + "/quick", "s3cret").read().decode()
    assert page.count('class="one"') == 3 and "Clip &lt;0&gt;" in page and "Wrong &lt;code&gt;" in page and "Wrong <code>" not in page
    assert "Check all 3 fast" in _get(base + "/", "s3cret").read().decode()
    with pytest.raises(Exception, match="401"):
        _get(base + "/quick", "wrong")
    _get(base + "/review/reject", "s3cret", data=urlencode({"id": ids[0], "why": ["Boring start", "Too long"], "notes": "no menus"}, doseq=True).encode())
    assert pipeline.track_record(conn).endswith('"Clip <0>", hook "": Boring start. Too long. no menus')
    assert _get(base + "/quick", "s3cret").read().decode().count('class="one"') == 2


def test_many_clips_come_from_every_part_of_a_long_video(monkeypatch):
    assert moments.parts(3600, 20, 25) == [(0, 1200), (1200, 2400), (2400, 3600)] and moments.parts(3600, 4, 25) == [(0, 3600)]
    assert len(moments.parts(150, 20, 25)) == 1  # too short to split
    talk = [{"start": float(t), "end": t + 20.0, "text": f"Line {t}"} for t in range(0, 3600, 20)]
    asked = []

    def some(client, prompt, schema, effort):
        first = float(prompt.split("with timestamps in seconds:")[1].split("[", 1)[1].split("-")[0])
        asked.append(first)
        if first == 1200:
            raise ValueError("a bad answer for one part")
        return {"clips": [_moment(first + 40 * n, first + 40 * n + 20, score=7) for n in range(9)]}
    monkeypatch.setattr(ai, "_json_call", some)
    how = dict(source_title="Long", fmt="short", min_sec=15, max_sec=25, title_style="question")
    clips = ai.pick_clips(None, talk, count=20, want=20, **how)
    assert asked == [0, 1200, 2400] and len(clips) == 16 and {c["start"] >= 2400 for c in clips} == {True, False}
    asked.clear()
    ai.pick_clips(None, talk, count=4, want=4, **how)
    assert asked == [0]


def test_the_second_look_takes_many_cuts_in_groups(monkeypatch):
    sizes = []

    def look(client, content, schema, effort):
        n = sum(b["type"] == "text" and b["text"].startswith("Clip ") for b in content)
        sizes.append(n)
        return {"clips": [{"clip": i, "keep": True, "start": 0, "end": 0, "title": f"T{len(sizes)}.{i}", "hook_text": "H", "other_hooks": ["A", " ", "B", "C"],
                           "score": 8, "why": "w"} for i in range(n)]}
    monkeypatch.setattr(ai, "_json_call", look)
    cuts = [_moment(100 * n, 100 * n + 20) for n in range(20)]
    got = ai.check_clips(None, cuts, [[(0, b"x")]] * 20, [], min_sec=15, max_sec=25, count=20, want=20)
    assert sizes == [8, 8, 4] and len(got) == 20 and got[0]["other_hooks"] == ["A", "B"] and len({c["title"] for c in got}) == 20


@needs_ffmpeg
def test_a_restart_halfway_only_makes_the_rest(tmp_path, monkeypatch):
    claude = _answers({"clips": [_moment(9.7, 17.8)]}, {"clips": []}, {"clips": [_moment(1, 8)]}, {"clips": []})
    conn, made = _wordless_run(tmp_path, monkeypatch, claude, count=2)
    assert made == 1
    item = manual.take_for_redo(conn, conn.execute("SELECT source_identifier FROM clips").fetchone()[0])
    manual.add(conn, {**item, "count": 2, "attempts": 1})
    pipeline.produce(conn, Settings(data_dir=tmp_path), claude, None, {"tiktok": FakePub("tiktok")}, 2)
    asked = [str(c.kwargs["messages"][0]["content"][-1]) for c in claude.beta.messages.create.call_args_list if "different moments" in str(c)]
    assert "Return 1 to 1 different moments" in asked[-1] and "Return 2 to 2 different moments" in asked[0]


@needs_ffmpeg
def test_60_frames_a_second_are_kept_when_the_campaign_asks(tmp_path):
    conn, _ = _mixed(tmp_path, _answers(PLAN, {"hooks": ["A b c"]}), rules="Footage must be 60 FPS")
    assert round(media.fps(Path(_row(conn, 1)["file_path"]))) == 30  # the files were 30, and it says so
    assert "asks for 60" in _row(conn, 1)["checks"]
    smooth = tmp_path / "s.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=180x320:r=60:d=3", str(smooth)], check=True)
    assert round(media.fps(media.assemble([smooth, smooth], tmp_path / "o.mp4", tmp_path / "w", rate=60))) == 60


def test_listening_to_an_hour_does_not_look_interrupted(tmp_path):
    import time
    settings = Settings(data_dir=tmp_path)
    conn = db.connect(settings.db_path)
    pipeline._step(conn, 2, "listening")
    old = {**pipeline.status(conn), "at": "2020-01-01T00:00:00"}
    db.put(conn, "produce_status", json.dumps(old))
    assert pipeline.status(conn)["state"] == "failed"
    with pipeline._still_going(settings, every=0.05):
        time.sleep(0.4)
    assert pipeline.status(conn)["state"] == "running" and "listening" in pipeline.status(conn)["text"]


@needs_ffmpeg
def test_the_before_is_over_quickly_and_smooth_video_stays_smooth(tmp_path):
    for name, colour in (("before", "gray"), ("after", "orange")):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color={colour}:s=180x320:r=60:d=9", str(tmp_path / f"{name}.mp4")], check=True)
    files = [tmp_path / "before.mp4", tmp_path / "after.mp4"]
    camp = campaigns.Campaign(id="p", name="P", program_url="https://w", rate_per_1k_views=1, sources=[])
    for says, long in ((True, 13), (False, 18)):
        claude = _answers({"videos": [{"pieces": [0, 1], "title": "Two looks", "before_after": says}], "dropped": []})
        src, _, _ = pipeline._build_project({"kind": "project", "files": [str(f) for f in files], "count": 1}, camp, claude)
        assert abs(src.duration - long) < 0.3 and round(media.fps(Path(src.video_url))) == 60
    claude = _answers({"order": [1, 0], "dropped": [], "before_after": True})
    quick = set()
    assert pipeline.arrange(claude, files, camp, tmp_path / "w", "", quick) == files[::-1] and quick == {files[1]}


@needs_ffmpeg
def test_every_clip_gets_its_start_and_sharpness_checked(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _campaign(tmp_path)
    conn, settings, cid = _clip(tmp_path)
    small = tmp_path / "small.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=360x640:d=1", str(small)], check=True)
    claude = _answers({"problems": [], "weak_start": "Nothing moves. Start when the car blows up."})
    checks.run(conn, settings, cid, claude, [small])
    got = checks.info(dict(_row(conn, cid)))["problems"]
    assert "360 pixels" in got[0] and got[1] == "Weak first 5 seconds: Nothing moves. Start when the car blows up." and len(got) == 2
    checks.run(conn, settings, cid, _answers({"problems": [], "weak_start": ""}))  # looked at again after a new hook: the size is remembered
    assert len(checks.info(dict(_row(conn, cid)))["problems"]) == 1


def test_a_caption_can_be_changed_until_it_is_posted(server, tmp_path):  # noqa: F811
    base, conn = server

    def clip(campaign, status="review"):
        cid = conn.execute("INSERT INTO clips (source_identifier, campaign_id, start_sec, end_sec, title, description, tags, arms, checks) VALUES"
                           " ('s', ?, 0, 9, 't', 'Old words', '[]', '{}', ?)", (campaign, json.dumps({"problems": ["The caption is missing #pod.", "No sound"]}))).lastrowid
        conn.execute("INSERT INTO posts (clip_id, platform, status, scheduled_at) VALUES (?, 'tiktok', ?, datetime('now'))", (cid, status))
        conn.commit()
        return cid

    def save(cid, text):
        page = _get(base + "/clip/caption", "s3cret", data=urlencode({"id": cid, "text": text}).encode()).read().decode()
        return page, _row(conn, cid)["description"]
    _campaign(tmp_path, caption_required="@pod #pod")
    cid = clip("pod")
    page, now = save(cid, "He <never> saw it\r\nWatch #POD")
    assert now == "He <never> saw it\nWatch #POD\n\n@pod " + campaigns.DISCLOSURE and "He &lt;never&gt; saw it" in page
    assert checks.info(dict(_row(conn, cid)))["problems"] == ["No sound"]
    assert save(cid, now)[1] == now  # saving again adds nothing twice
    assert "Type the caption first" in save(cid, "  ")[0] and save(cid, "x" * 2300)[1] == now
    own = clip(None)
    assert save(own, "Just mine")[1] == "Just mine"
    done = clip(None, "posted")
    assert "already posted" in pipeline.change_caption(conn, Settings(data_dir=tmp_path), done, "New") and _row(conn, done)["description"] == "Old words"
    _campaign(tmp_path, approved_captions=["Fixed one #ad", "Fixed two #ad"])
    page, now = save(cid, "My own words")
    assert "only allows its own captions" in page and "My own words" not in now
    assert save(cid, "Fixed two  #ad")[1] == "Fixed two #ad"
