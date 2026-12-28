"""How moments are found and cut: by picture and sound when nobody talks, with a second look before anything is made."""
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from clip_engine import ai, campaigns, db, manual, media, moments, pipeline, policy
from clip_engine.config import Settings
from tests.test_core import FakePub
from tests.test_manual import _campaign, _get, server  # noqa: F401  (server is a fixture)

RING = {"ring": "Ring Drone", "wow": "WoW Forever", "_own": "My own clips (no campaign)"}


@pytest.mark.parametrize("said, count, seconds, campaign", [
    ("Make three clips about twenty seconds each for Ring Drone, start with the funny part", 3, "15-25", "ring"),
    ("make me a 30 second clip", 1, "25-35", ""),
    ("I want a couple of short clips from this for WoW forever please", 2, "", "wow"),
    ("cut out the first 10 seconds and start at 45 seconds", 0, "", ""),  # places in the video, not lengths
    ("give me 9 funny clips, half a minute long", 4, "25-35", ""),  # never more than 4 from one video
    ("two clips between 10 and 20 seconds, one minute in there is a goal", 2, "10-20", ""),
    ("a minute long clip of my own videos", 0, "35-58", "_own"),
    ("just get the part where he falls", 0, "", ""),
    ("", 0, "", ""),
])
def test_what_you_say_fills_in_the_form(said, count, seconds, campaign):
    got = manual.understand(said, RING)
    assert (got["count"], got["seconds"], got["campaign"]) == (count, seconds, campaign)


def test_a_spoken_caption_and_a_typed_link_are_picked_up():
    got = manual.understand("Clip https://youtu.be/abc12345678. The caption should say Watch this drone fly. Two clips", RING)
    assert got["url"] == "https://youtu.be/abc12345678" and got["caption"] == "Watch this drone fly" and got["count"] == 2


def test_places_you_mention_are_found():
    assert moments.asked_times("start at 1:20 and use 1:02:03 too") == [80.0, 3723.0]
    assert moments.asked_times("the bit around 12 minutes, and 45 seconds in") == [720.0, 45.0]
    assert moments.asked_times("make it 20 seconds long") == []


def test_understand_answers_the_page(server, tmp_path):  # noqa: F811
    base, _ = server
    _campaign(tmp_path)
    got = json.loads(_get(base + "/understand", "s3cret", data=b"text=four+clips+for+pod+show").read())
    assert got["count"] == 4 and got["campaign"] == "pod"
    page = _get(base + "/", "s3cret").read().decode()
    assert "Tap and talk" in page and "SpeechRecognition" in page and "Choose a video" in page and "Paste a link" in page


def _lively_video(path, sound=True):
    """24 s: a still grey picture, then 8 s of fast movement (loud) from 10 s, then still again."""
    moving = "testsrc2=s=320x180:r=25:d=8,rotate=t*3"
    args = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=gray:s=320x180:r=25:d=10",
            "-f", "lavfi", "-i", moving, "-f", "lavfi", "-i", "color=gray:s=320x180:r=25:d=6"]
    graph = "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]"
    if sound:
        args += ["-f", "lavfi", "-i", "sine=300:d=24"]
        graph += ";[3:a]volume='if(between(t,10,18),1,0.02)':eval=frame[a]"
    subprocess.run([*args, "-filter_complex", graph, "-map", "[v]", *(["-map", "[a]"] if sound else []),
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


@pytest.mark.parametrize("sound", [True, False])
def test_the_liveliest_part_of_a_wordless_video_is_found(tmp_path, sound):
    video = _lively_video(tmp_path / "v.mp4", sound)
    active = moments.activity(media.motion(video), media.loudness(video))
    [(start, end)] = moments.best_windows(media.scene_cuts(video), active, 24.0, 5, 9, 1)
    assert start == pytest.approx(10, abs=0.6) and end == pytest.approx(18, abs=1)  # not simply the first slice
    [(again, _)] = moments.best_windows(media.scene_cuts(video), active, 24.0, 5, 9, 1, avoid=[(start, end)])
    assert again != start  # a clip you rejected isn't made again


def test_short_or_unmeasured_videos_still_get_cut():
    assert moments.best_windows([], [0.5] * 14, 7.0, 15, 25, 2) == [(0.0, 7.0)]
    assert moments.best_windows([30.0], [], 60.0, 15, 30, 2) == [(0.0, 30.0), (30.0, 60.0)]


def test_long_quiet_pauses_are_cut_but_laughs_stay():
    words = [{"start": 1.0, "end": 2.0, "word": "so"}, {"start": 5.0, "end": 6.0, "word": "then"},
             {"start": 9.0, "end": 10.0, "word": "boom"}]
    loud = [0] * 2 + [100] * 2 + [1] * 6 + [100] * 2 + [90] * 6 + [100] * 2  # quiet from 2 to 5, a laugh from 6 to 9
    spans = moments.talking_spans(words, 1.0, 10.2, loud)
    assert spans == [(1.0, 2.15), (4.85, 10.2)]
    moved = moments.retime(words, spans)
    assert [round(w["start"], 2) for w in moved] == [0.0, 1.3, 5.3]
    assert moments.talking_spans(words, 1.0, 10.2, []) == [(1.0, 10.2)]  # not measured: nothing is cut


def test_the_shortened_clip_keeps_picture_and_sound_the_same_length(tmp_path):
    video = _lively_video(tmp_path / "v.mp4")
    out = media.join_spans(video, tmp_path / "o.mp4", [(2.0, 5.0), (9.0, 14.0)])
    lengths = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=duration", "-of", "csv=p=0", str(out)],
                             capture_output=True, text=True).stdout.split()
    assert len(lengths) == 2 and all(float(x) == pytest.approx(8.0, abs=0.1) for x in lengths)


def test_loud_moments_without_words_are_shown_to_claude():
    segments = [{"start": 0, "end": 2, "text": "watch", "window": 0}, {"start": 6, "end": 8, "text": "wow", "window": 0}]
    assert [s["text"][:5] for s in moments.add_sounds(segments, [50] * 4 + [90] * 8 + [50] * 4)] == ["watch", "(loud", "wow"]
    assert moments.add_sounds(segments, [50] * 4 + [2] * 8 + [50] * 4) == segments and moments.add_sounds(segments, []) == segments


def test_a_clip_never_ends_on_a_sliver_of_the_next_word():
    words = [{"start": 1.0, "end": 1.5, "word": "a"}, {"start": 1.52, "end": 2.0, "word": "b"}, {"start": 2.1, "end": 3, "word": "c"}]
    clip = pipeline.snap_to_words({"start": 1.52, "end": 2.0}, [*words])
    assert clip["end"] == 2.1 and pipeline.snap_to_words({"start": 1.9, "end": 2.6}, words)["end"] == 2.6


def _answers(*payloads):
    client = MagicMock()
    client.beta.messages.create.side_effect = [SimpleNamespace(
        stop_reason="end_turn", stop_details=None, content=[SimpleNamespace(type="text", text=json.dumps(p))]) for p in payloads]
    return client


def _moment(start, end, score=8, **more):
    return {"start": start, "end": end, "title": f"Moment {start}", "description": "", "tags": [], "hook_text": "Wait",
            "hashtags": [], "score": score, "why": "It is funny", **more}


def test_the_second_look_tightens_cuts_and_drops_weak_ones():
    clips = [_moment(10, 30), _moment(50, 75, 7), _moment(100, 120, 6)]
    verdict = {"clips": [
        {"clip": 0, "keep": False, "start": 10, "end": 30, "title": "x", "hook_text": "x", "score": 2, "why": "Boring"},
        {"clip": 1, "keep": True, "start": 53, "end": 72, "title": "Better", "hook_text": "Look", "score": 9, "why": "Big win"},
        {"clip": 2, "keep": True, "start": 300, "end": 320, "title": "Third", "hook_text": "", "score": 7, "why": "ok"}]}
    got = ai.check_clips(_answers(verdict), clips, [[(1.0, b"j")]] * 3, [], min_sec=15, max_sec=25, count=2)
    assert [(c["title"], c["start"], c["end"]) for c in got] == [("Better", 53, 72), ("Third", 100, 120)]  # a wild jump is ignored


def test_a_good_moment_that_runs_long_is_trimmed_to_a_sentence_end():
    client = _answers({"clips": [_moment(10, 60)]})
    seg = [{"start": s, "end": s + 8, "text": "t"} for s in range(10, 60, 8)]
    [clip] = ai.pick_clips(client, seg, source_title="T", fmt="short", min_sec=15, max_sec=25, title_style="question", count=2)
    assert (clip["start"], clip["end"]) == (10, 34)


def _wordless_run(tmp_path, monkeypatch, claude, **item):
    from clip_engine import layout, strategy
    monkeypatch.setattr(strategy, "length_range", lambda arms: (5, 9))
    monkeypatch.setattr(media, "plan_layout", lambda *a: layout.Layout("blur"))
    conn = db.connect(tmp_path / "caps.db")
    _campaign(tmp_path, platforms=["tiktok"])
    folder = tmp_path / "uploads"
    folder.mkdir(exist_ok=True)
    video = _lively_video(folder / "ep1.mp4", sound=False)
    manual.add(conn, {"kind": "file", "ref": str(video), "campaign_id": "pod", "creator": "", "title": "Ep 1", "count": 1,
                      "review": True, **item})
    made = pipeline.produce(conn, Settings(data_dir=tmp_path), claude, None, {"tiktok": FakePub("tiktok")}, 2)
    return conn, made


def test_claude_watches_a_silent_video_and_your_instructions_choose_the_cut(tmp_path, monkeypatch):
    pick = {"clips": [_moment(9.7, 17.8, title="It spins")]}
    check = {"clips": [{"clip": 0, "keep": True, "start": 10, "end": 18, "title": "It spins fast", "hook_text": "Watch it go",
                        "score": 8, "why": "It suddenly starts to spin"}]}
    claude = _answers(pick, check)
    conn, made = _wordless_run(tmp_path, monkeypatch, claude, notes="use the spinning part")
    assert made == 1
    clip = conn.execute("SELECT * FROM clips").fetchone()
    assert (clip["title"], clip["why"], clip["hook_text"]) == ("It spins fast", "It suddenly starts to spin", "Watch it go")
    assert clip["start_sec"] == pytest.approx(10, abs=0.1) and clip["end_sec"] == pytest.approx(18, abs=0.1)
    first, second = (c.kwargs["messages"][0]["content"] for c in claude.beta.messages.create.call_args_list)
    assert sum(b["type"] == "image" for b in first) >= 20 and "use the spinning part" in first[-1]["text"]
    assert sum(b["type"] == "image" for b in second) == 6  # two of them from the first 2 seconds


def test_redo_of_a_silent_video_makes_a_different_clip(tmp_path, monkeypatch):
    down = MagicMock()
    down.beta.messages.create.side_effect = RuntimeError("down")
    conn, made = _wordless_run(tmp_path, monkeypatch, down)
    assert made == 1
    first = conn.execute("SELECT id, start_sec FROM clips").fetchone()
    assert first["start_sec"] == pytest.approx(10, abs=0.6)  # even without Claude it finds the lively part
    assert pipeline.redo(conn, first["id"], "try another part").startswith("Got it")
    assert manual.queue(conn)[0]["avoid"] == [[first["start_sec"], conn.execute("SELECT end_sec FROM clips").fetchone()[0]]]
    assert pipeline.produce(conn, Settings(data_dir=tmp_path), down, None, {"tiktok": FakePub("tiktok")}, 2) == 1
    second = conn.execute("SELECT start_sec, end_sec FROM clips ORDER BY id DESC").fetchone()
    assert second["end_sec"] <= first["start_sec"] + 0.5 or second["start_sec"] >= first["start_sec"] + 5


def test_rejected_clips_free_their_title_and_their_place_in_todays_limit(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    for title, status in (("Big reveal", "rejected"), ("Kept one", "posted")):
        cid = conn.execute("INSERT INTO clips (source_identifier, start_sec, end_sec, title, description, tags, arms)"
                           " VALUES ('s', 0, 1, ?, 'd', '[]', '{}')", (title,)).lastrowid
        conn.execute("INSERT INTO posts (clip_id, platform, status, scheduled_at) VALUES (?, 'tiktok', ?, datetime('now'))",
                     (cid, status))
    assert policy.recent_titles(conn) == ["Kept one"] and db.clips_today(conn) == 1


def test_a_length_said_in_a_redo_is_used(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "x.db")
    cid = conn.execute("INSERT INTO clips (source_identifier, start_sec, end_sec, title, description, tags, arms)"
                       " VALUES ('upload:v', 0, 30, 't', 'd', '[]', '{}')").lastrowid
    (tmp_path / "v.mp4").write_bytes(b"v")
    manual.keep_for_redo(conn, "upload:v", {"kind": "file", "ref": str(tmp_path / "v.mp4"), "campaign_id": "pod"})
    pipeline.redo(conn, cid, "make it fifteen seconds")
    assert manual.queue(conn)[0]["seconds"] == "10-20"


def test_a_very_long_video_is_heard_where_it_is_loudest():
    loud = [10.0] * 14400  # two hours
    loud[12000:12100] = [500.0] * 100  # something happens at 1:40:00
    spans = moments.loud_windows(loud, 7200.0)
    assert spans[0][0] == 0 and any(a <= 6000 <= b for a, b in spans)


def test_a_few_remarks_do_not_make_a_talking_video():
    assert not moments.talks_enough([{}] * 60, 600) and moments.talks_enough([{}] * 900, 600)
    assert campaigns.OWN.personal


def test_transcript_lines_end_where_sentences_do():
    said = "a full tank of gas. Anyway let us go"
    words = [{"start": i * 0.5, "end": i * 0.5 + 0.4, "word": f" {w}"} for i, w in enumerate(said.split())]
    words[-2] = {**words[-2], "end": 3.6}
    words[-1] = {"start": 6.0, "end": 6.4, "word": " go"}
    assert [x["text"] for x in media.sentences(words)] == [" a full tank of gas.", " Anyway let us", " go"]
    assert media.sentences([]) == []


def test_every_step_that_picks_or_checks_a_clip_uses_the_same_opening_rules():
    """The owner's hook lessons: picture first, topic at once, then a gap. A campaign's own rules still come last and win."""
    calls = _answers({"clips": [_moment(10, 30)]}, {"clips": [_moment(10, 30)]}, {"clips": []})
    seg = [{"start": s, "end": s + 5, "text": "t"} for s in range(0, 60, 5)]
    ai.pick_clips(calls, seg, source_title="T", fmt="short", min_sec=15, max_sec=25, title_style="question", count=1, rules="NO HYPE")
    ai.pick_visual(calls, [(1.0, b"j")], source_title="T", duration=60, cuts=[], lively=[], min_sec=15, max_sec=25, count=1, rules="NO HYPE")
    ai.check_clips(calls, [_moment(10, 30)], [[(10.2, b"j")]], [], min_sec=15, max_sec=25, count=1, rules="NO HYPE")
    for call in calls.beta.messages.create.call_args_list:
        said = call.kwargs["messages"][0]["content"]
        said = said if isinstance(said, str) else said[-1]["text"]
        assert said.count(ai.OPENING_RULES) == 1 and said.index(ai.OPENING_RULES) < said.index("NO HYPE")
        assert "2-6 words" not in said and "2 to 6" not in said
    assert "those win over this" in ai.OPENING_RULES
